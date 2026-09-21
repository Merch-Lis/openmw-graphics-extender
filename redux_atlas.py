"""redux_atlas - the Redux fog pass's water depth atlas, baked from a load order (the companion app's copy of
scripts/bake_water_depth_atlas.py + sim_area.Terrain + bake_coastline.read_land_records, self-contained: numpy and
Pillow only).

WHAT IT MAKES (both 8-bit RGB PNGs, read by MGE_fog_volumetric.omwfx's shallow-water fade beyond the near grid):
  textures/mge/redux_water_depth_index.png  512 x 512. Pixel (cx + 256, cy + 256) describes exterior cell (cx, cy):
      B = class: 0 = no tile (no LAND record, or the whole cell deeper than 510 u), 1 = tile, 2 = the whole cell at or
      above the water plane (depth 0). R, G = the tile column and row in the atlas when B == 1.
  textures/mge/redux_water_depth_atlas.png  N x N. Tile (tx, ty) = the cell's 65 x 65 vertices (ESM order, north up);
      texel value = round(min(depth, 510) / 2), depth = max(WATER - height, 0), WATER = -1 (the exterior plane).
  textures/mge/redux_water_depth_meta.json  counts, sizes and the FINGERPRINT of the load order the atlas was baked
      from (the content list in order + each plugin's size and mtime), so a re-bake can be skipped when nothing changed.

THE LOAD ORDER comes from an openmw.cfg: content= names resolved across the data= directories (a later data directory
wins for the same name), in content order; a later plugin's LAND record for a cell replaces an earlier one. The VHGT
decode transcribes OpenMW's components/esm3/loadland.cpp:322-337 (rows accumulate down column 0, columns accumulate
along each row from column 1, then times 8).

Byte identity with scripts/bake_water_depth_atlas.py on the same openmw.cfg is the gate (simulations/check_ogx_atlas_bake.py).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
import time

import numpy as np
from PIL import Image

CELL = 8192.0
LAND_SIZE = 65
HEIGHT_SCALE = 8
VHGT_SIZE = 4 + LAND_SIZE * LAND_SIZE + 3
WATER = -1.0
TILE = 65
RANGE = 510.0
INDEX_ORIGIN = -256
INDEX_SIZE = 512
LAND_EXTS = (".esm", ".esp", ".omwaddon")
FILES = ("redux_water_depth_index.png", "redux_water_depth_atlas.png", "redux_water_depth_meta.json")


def content_files(cfg_path):
    """The load order's plugin paths in content order (content= names resolved across data= dirs, later dir wins)."""
    with open(cfg_path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    data_dirs = [m.group(1).strip().strip('"') for m in re.finditer(r"^data=(.+)$", text, re.MULTILINE)]
    names = [m.group(1).strip() for m in re.finditer(r"^content=(.+)$", text, re.MULTILINE)]
    resolve = {}
    for d in data_dirs:
        if not os.path.isdir(d):
            continue
        for n in names:
            p = os.path.join(d, n)
            if os.path.exists(p):
                resolve[n] = p
    return [resolve[n] for n in names if n in resolve and os.path.splitext(n)[1].lower() in LAND_EXTS]


def fingerprint(cfg_path):
    """sha1 over the load order: each plugin's name, size and mtime in content order."""
    h = hashlib.sha1()
    for p in content_files(cfg_path):
        st = os.stat(p)
        h.update(f"{os.path.basename(p).lower()}|{st.st_size}|{int(st.st_mtime)}\n".encode("utf-8"))
    return h.hexdigest()


def read_land_records(path):
    """Yield (cellX, cellY, heights[65][65]) for every LAND record of one TES3 file."""
    with open(path, "rb") as f:
        data = f.read()
    if data[0:4] != b"TES3":
        raise ValueError(f"{path}: not a TES3 file")
    pos = 0
    while pos + 16 <= len(data):
        name = data[pos:pos + 4]
        (size,) = struct.unpack_from("<I", data, pos + 4)
        body = pos + 16
        if body + size > len(data):
            raise ValueError(f"{path}: record overruns the file at {pos}")
        if name == b"LAND":
            sub = body
            cx = cy = None
            heights = None
            while sub < body + size:
                sname = data[sub:sub + 4]
                (ssize,) = struct.unpack_from("<I", data, sub + 4)
                payload = sub + 8
                if sname == b"INTV" and ssize == 8:
                    cx, cy = struct.unpack_from("<ii", data, payload)
                elif sname == b"VHGT" and ssize == VHGT_SIZE:
                    (offset,) = struct.unpack_from("<f", data, payload)
                    deltas = np.frombuffer(data, dtype=np.int8, count=LAND_SIZE * LAND_SIZE, offset=payload + 4).astype(np.int64)
                    d = deltas.reshape(LAND_SIZE, LAND_SIZE)
                    row0 = offset + np.cumsum(d[:, 0])
                    hh = np.zeros_like(d)
                    hh[:, 1:] = np.cumsum(d[:, 1:], axis=1)
                    heights = (row0[:, None] + hh) * float(HEIGHT_SCALE)
                sub = payload + ssize
            if cx is not None and heights is not None:
                yield cx, cy, heights
        pos = body + size


def load_terrain(cfg_path, log=None):
    """(cx, cy) -> 65 x 65 float32 heights, merged over the load order (later plugin wins)."""
    cells = {}
    n_files = 0
    for p in content_files(cfg_path):
        try:
            for cx, cy, h in read_land_records(p):
                cells[(cx, cy)] = np.asarray(h, dtype=np.float32)
            n_files += 1
        except Exception as e:  # a plugin without LAND, or not TES3
            if log:
                log(f"skipped {os.path.basename(p)}: {e}")
    if log:
        log(f"{len(cells)} land cells from {n_files} plugins")
    return cells


def classify(h):
    """0 deep (every vertex deeper than RANGE), 1 tile, 2 land (every vertex at or above the plane)"""
    d = np.maximum(WATER - h, 0.0)
    if d.max() <= 0.0:
        return 2
    if d.min() > RANGE:
        return 0
    return 1


def bake(cells):
    keys = sorted(k for k, v in cells.items() if classify(np.asarray(v, float)) == 1)
    n_tiles = len(keys)
    side = int(np.ceil(np.sqrt(n_tiles)))
    size = side * TILE
    atlas = np.zeros((size, size), np.uint8)
    index = np.zeros((INDEX_SIZE, INDEX_SIZE, 3), np.uint8)
    counts = {"deep_or_none": 0, "tile": 0, "land": 0, "outside_index": 0}
    tiles = {}
    for n, (cx, cy) in enumerate(keys):
        tiles[(cx, cy)] = (n % side, n // side)
    for (cx, cy), v in cells.items():
        h = np.asarray(v, float)
        cls = classify(h)
        ix, iy = cx - INDEX_ORIGIN, cy - INDEX_ORIGIN
        if not (0 <= ix < INDEX_SIZE and 0 <= iy < INDEX_SIZE):
            counts["outside_index"] += 1
            continue
        if cls == 2:
            index[iy, ix] = (0, 0, 2)
            counts["land"] += 1
        elif cls == 0:
            index[iy, ix] = (0, 0, 0)
            counts["deep_or_none"] += 1
        else:
            tx, ty = tiles[(cx, cy)]
            index[iy, ix] = (tx, ty, 1)
            counts["tile"] += 1
            d = np.maximum(WATER - h, 0.0)
            atlas[ty * TILE:ty * TILE + TILE, tx * TILE:tx * TILE + TILE] = np.round(np.minimum(d, RANGE) / 2.0).astype(np.uint8)
    if side > 255:
        raise ValueError("tile coordinates must fit a byte")
    meta = {"tiles": n_tiles, "side": side, "atlas_size": size, "tile": TILE, "range": RANGE,
            "index_origin": INDEX_ORIGIN, "index_size": INDEX_SIZE, "water": WATER, "counts": counts}
    return index, atlas, meta


def find_data_folder(cfg_path):
    """The registered data directory that holds the Redux fog pass (where the atlas lives), or None."""
    with open(cfg_path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    for m in re.finditer(r"^data=(.+)$", text, re.MULTILINE):
        d = m.group(1).strip().strip('"')
        if os.path.isfile(os.path.join(d, "shaders", "MGE_fog_volumetric.omwfx")):
            return d
    return None


def current_fingerprint(data_folder):
    """The fingerprint recorded in the folder's atlas meta, or None (a shipped atlas without one, or no atlas)."""
    try:
        with open(os.path.join(data_folder, "textures", "mge", "redux_water_depth_meta.json"), encoding="utf-8") as f:
            return json.load(f).get("fingerprint")
    except (OSError, ValueError):
        return None


def bake_atlas(cfg_path, out_dir, log=None, keep_backup=True):
    """Bake the load order of `cfg_path` into `out_dir`/textures/mge/ (the three files; the previous three kept as .bak
    when keep_backup). Returns the meta dict (with the fingerprint and the timing)."""
    t0 = time.time()
    cells = load_terrain(cfg_path, log)
    index, atlas, meta = bake(cells)
    meta["fingerprint"] = fingerprint(cfg_path)
    meta["source_cfg"] = os.path.abspath(cfg_path)
    meta["baked"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    out = os.path.join(out_dir, "textures", "mge")
    os.makedirs(out, exist_ok=True)
    if keep_backup:
        for name in FILES:
            p = os.path.join(out, name)
            if os.path.isfile(p):
                shutil.copy2(p, p + ".bak")
    Image.fromarray(index, "RGB").save(os.path.join(out, FILES[0]), optimize=True)
    Image.fromarray(np.repeat(atlas[..., None], 3, axis=2), "RGB").save(os.path.join(out, FILES[1]), optimize=True)
    with open(os.path.join(out, FILES[2]), "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=1)
    meta["seconds"] = round(time.time() - t0, 1)
    if log:
        log(f"atlas {meta['atlas_size']} x {meta['atlas_size']}, {meta['tiles']} tiles, {meta['seconds']} s -> {out}")
    return meta
