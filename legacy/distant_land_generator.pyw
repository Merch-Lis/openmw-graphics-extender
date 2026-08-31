#!/usr/bin/env python3
"""Distant Land Generator — MGEXEgui-style front-end for OpenMW's
mge-exact distant statics bake (Karl's patched engine, --distant-statics).

The mge-exact model (2026-07-13): one session-resident layer of 4x4-cell
supercells, three size classes (near/far/very far, each a minimum static
size and an end distance) exactly like MGE XE's mesh classes. The engine
loads the whole bake once at startup and never touches it again; saves
don't read it. Regeneration is incremental — per-supercell state hashes
skip everything unchanged, so a re-run after a small mod change is fast.

Two plugin-selection modes (per spec):
  * "Use current load order" — import the active content list from the MO2
    profile's openmw.cfg (openmwplayer keeps it synced with MO2).
  * Manual selection — check/uncheck freely; Select all / Clear provided.

The tool runs generation in an isolated scratch --config dir (copy of
openmw.cfg with content= rewritten to the selection, copy of settings.cfg
with a windowed [Video] override) so it never disturbs the play config for
generation itself. It DOES deliberately write the coupling keys into the
real settings.cfg: the distant-land cache dir (the in-game toggle) and the
six distant-statics class settings (synced on Generate) - these MUST match
between generation and gameplay or state hashes look stale. It never
touches [Video]/[GUI] or the plugin/content config. Generation is
interruptible and resumable (already-written chunks are served from disk on
the next run).
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

# Everything relevant to the generator lives in ITS OWN folder (Karl's
# layout rule): exe, _internal, settings json, and the .pyw source share
# one directory. Redeploys must replace program files only and PRESERVE
# the settings json.
if getattr(sys, "frozen", False):
    TOOL_DIR = os.path.dirname(sys.executable)
else:
    TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(TOOL_DIR, "distant_land_generator.json")

DEFAULTS = {
    "profile_cfg": r"D:\Games\Positive\Mods\Morrowind\Mods\Mod Organizer 2\profiles\OpenMW\openmw.cfg",
    "engine_exe": r"D:\Games\Positive\Mods\Morrowind\Mods\OpenMW\OpenMW 0.51.0 Kart wip-merged\openmw.exe",
}

CONTENT_EXTS = (".esm", ".esp", ".omwgame", ".omwaddon", ".omwscripts")


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    for k, v in DEFAULTS.items():
        state.setdefault(k, v)
    return state


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except OSError:
        pass


def parse_openmw_cfg(path):
    """Return (all lines, ordered content names, data dirs)."""
    lines, content, data_dirs = [], [], []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            lines.append(line.rstrip("\n"))
            m = re.match(r"^content=(.+)$", line.strip())
            if m:
                content.append(m.group(1).strip())
            m = re.match(r'^data="?(.+?)"?$', line.strip())
            if m:
                data_dirs.append(m.group(1))
    return lines, content, data_dirs


def discover_plugins(data_dirs):
    """All content files present across the data dirs (name -> mtime)."""
    found = {}
    for d in data_dirs:
        try:
            for name in os.listdir(d):
                if name.lower().endswith(CONTENT_EXTS):
                    found.setdefault(name, os.path.getmtime(os.path.join(d, name)))
        except OSError:
            continue
    return found


class GeneratorGUI:
    def __init__(self, root):
        self.root = root
        self.state = load_state()
        self.proc = None
        self.scratch = None
        self.plugins = []  # list of dicts: name, var(tk.BooleanVar), in_load_order, order_idx
        self.sort_mode = tk.StringVar(value="load order")

        root.title("OpenMW Distant Land Generator")
        root.geometry("760x640")

        # Plug and play: this app folder lives INSIDE the OpenMW folder, so
        # the engine is found by location - no configured exe path.
        self.engine_exe = os.path.join(os.path.dirname(TOOL_DIR), "openmw.exe")
        self.misplaced = not os.path.isfile(self.engine_exe)
        if self.misplaced and os.path.isfile(self.state.get("engine_exe") or ""):
            self.engine_exe = self.state["engine_exe"]
            self.misplaced = False

        # --- paths frame
        paths = ttk.LabelFrame(root, text="Paths")
        paths.pack(fill="x", padx=8, pady=4)
        self.profile_var = tk.StringVar(value=self.state["profile_cfg"])
        ttk.Label(paths, text="Profile openmw.cfg").grid(row=0, column=0, sticky="w", padx=4, pady=2)
        ttk.Entry(paths, textvariable=self.profile_var, width=78).grid(row=0, column=1, sticky="we", padx=4)
        ttk.Button(paths, text="...", width=3,
                   command=lambda: self._browse(self.profile_var)).grid(row=0, column=2, padx=2)
        paths.columnconfigure(1, weight=1)
        ttk.Button(paths, text="Load plugin list", command=self.load_plugins).grid(
            row=0, column=3, padx=6)

        # --- plugins frame
        plugf = ttk.LabelFrame(root, text="Plugins included in generation")
        plugf.pack(fill="both", expand=True, padx=8, pady=4)
        btns = ttk.Frame(plugf)
        btns.pack(fill="x", pady=2)
        ttk.Button(btns, text="Use current load order", command=self.use_load_order).pack(side="left", padx=4)
        ttk.Button(btns, text="Select all", command=lambda: self._set_all(True)).pack(side="left", padx=4)
        ttk.Button(btns, text="Clear selected", command=lambda: self._set_all(False)).pack(side="left", padx=4)
        ttk.Label(btns, text="Sort:").pack(side="left", padx=(16, 2))
        for mode in ("load order", "name", "type"):
            ttk.Radiobutton(btns, text=mode, value=mode, variable=self.sort_mode,
                            command=self.refresh_list).pack(side="left")

        listwrap = ttk.Frame(plugf)
        listwrap.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(listwrap, highlightthickness=0)
        scroll = ttk.Scrollbar(listwrap, orient="vertical", command=self.canvas.yview)
        self.inner = ttk.Frame(self.canvas)
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=scroll.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.canvas.bind_all("<MouseWheel>",
                             lambda e: self.canvas.yview_scroll(int(-e.delta / 120), "units"))

        # --- run frame
        runf = ttk.LabelFrame(root, text="Generation")
        runf.pack(fill="x", padx=8, pady=4)
        # MGE XE three-class model: each class = (minimum static size,
        # end distance). Statics whose scaled radius is at least the class
        # min size stay visible out to the class end distance; end 0 means
        # visible to the horizon (unlimited).
        classes = ttk.Frame(runf)
        classes.pack(fill="x", padx=4, pady=2)
        ttk.Label(classes, text="Size class").grid(row=0, column=0, sticky="w", padx=4)
        ttk.Label(classes, text="Min static size (game units)").grid(row=0, column=1, padx=4)
        ttk.Label(classes, text="Visible until (game units, 0 = horizon; MGE XE draws all to horizon)").grid(row=0, column=2, padx=4)
        self.class_vars = {}
        for row, (label, sizekey, endkey) in enumerate((
                ("Near (small statics)", "min size near", "end near"),
                ("Far (medium statics)", "min size far", "end far"),
                ("Very far (landmarks)", "min size very far", "end very far")), start=1):
            ttk.Label(classes, text=label).grid(row=row, column=0, sticky="w", padx=4, pady=1)
            for col, key in ((1, sizekey), (2, endkey)):
                var = tk.StringVar(value=self.state.get(key) or self.CLASS_DEFAULTS[key])
                var.trace_add("write", lambda *a, k=key, v=var: self._save_class(k, v))
                self.class_vars[key] = var
                ttk.Spinbox(classes, textvariable=var, width=10, from_=0, to=500000,
                            increment=50 if col == 1 else 4096).grid(row=row, column=col, padx=4, pady=1)
        ttk.Button(classes, text="Defaults", width=8, command=self._reset_class_defaults).grid(
            row=1, column=3, rowspan=3, padx=8)
        self.progress = ttk.Progressbar(runf, mode="determinate")
        self.progress.pack(fill="x", padx=4, pady=4)
        self.status_var = tk.StringVar(value="Idle. Standard usage: Load plugin list, "
                                             "'Use current load order', then Generate.")
        ttk.Label(runf, textvariable=self.status_var).pack(anchor="w", padx=4)
        runbtns = ttk.Frame(runf)
        runbtns.pack(fill="x", pady=4)
        self.gen_btn = ttk.Button(runbtns, text="Generate distant land", command=self.generate)
        self.gen_btn.pack(side="left", padx=4)
        self.stop_btn = ttk.Button(runbtns, text="Stop", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=4)
        ttk.Button(runbtns, text="View warnings", command=self.view_warnings).pack(side="left", padx=4)
        # In-game toggle: adds/removes the 'object paging disk cache dir'
        # line in the REAL settings.cfg files. Off = bone-stock OpenMW paging.
        self.toggle_var = tk.BooleanVar(value=self._read_ingame_toggle())
        ttk.Checkbutton(runbtns, text="Distant land enabled in-game", variable=self.toggle_var,
                        command=self._apply_ingame_toggle).pack(side="left", padx=16)

        self.logbox = tk.Text(root, height=8, state="disabled", font=("Consolas", 8))
        self.logbox.pack(fill="x", padx=8, pady=(0, 8))

        if os.path.isfile(self.profile_var.get()):
            self.load_plugins()
        self._show_baked_info()
        if self.misplaced:
            self.status_var.set("openmw.exe not found - place the 'Distant Land Generator' folder "
                                "inside your OpenMW folder (next to openmw.exe).")

    def _show_baked_info(self):
        # Surface what generation is currently on disk (where the game's
        # settings point), so its age/size is visible before pressing Generate.
        try:
            cache_dir = None
            for p in self._settings_paths():
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    m = re.search(r"object paging disk cache dir\s*=\s*(.+)", f.read())
                    if m:
                        cache_dir = m.group(1).strip()
                        break
            if not cache_dir:
                return
            ds = os.path.join(cache_dir, "distant-statics")
            meshes = [e for e in os.scandir(ds) if e.name.endswith(".osgb")]
            if not meshes:
                return
            gb = sum(e.stat().st_size for e in meshes) / 1024**3
            newest = max(e.stat().st_mtime for e in meshes)
            self._log(f"current generation on disk: {len(meshes)} supercells, {gb:.2f} GB, "
                      f"baked {time.strftime('%Y-%m-%d %H:%M', time.localtime(newest))} "
                      f"({ds})")
        except OSError:
            pass

    # ---------- in-game distant land toggle
    CACHE_KEY = "object paging disk cache dir"

    def _settings_paths(self):
        profile = os.path.join(os.path.dirname(self.profile_var.get()), "settings.cfg")
        docs = os.path.join(os.path.expanduser("~"), "Documents", "My Games", "OpenMW", "settings.cfg")
        return [p for p in (profile, docs) if os.path.isfile(p)]

    def _read_ingame_toggle(self):
        paths = self._settings_paths()
        if not paths:
            return False
        with open(paths[0], "r", encoding="utf-8", errors="replace") as f:
            return self.CACHE_KEY in f.read()

    # Engine defaults (settings-default.cfg / defaults.bin), MGE XE-like:
    # near = small statics to fog range, far = medium statics twice that,
    # very far = landmarks to the horizon.
    CLASS_DEFAULTS = {
        "min size near": "150", "end near": "0",
        "min size far": "400", "end far": "0",
        "min size very far": "1000", "end very far": "0",
    }

    def _save_class(self, key, var):
        v = var.get().strip()
        if v:
            self.state[key] = v
            save_state(self.state)

    def _reset_class_defaults(self):
        for key, var in self.class_vars.items():
            var.set(self.CLASS_DEFAULTS[key])

    def _sync_settings_to_game(self):
        # Write the chosen class settings into the real game settings.cfg
        # files. The engine's save-load refresh (phase 3) recomputes state
        # hashes from these same keys, so generation and gameplay MUST agree
        # or every supercell would look stale on every load.
        pairs = [(("distant statics " + key).encode(), var.get().strip())
                 for key, var in self.class_vars.items() if var.get().strip()]
        pairs.append((b"object paging disk cache dir",
                      os.path.join(TOOL_DIR, "distant-land-cache")))
        if not pairs:
            return  # blank fields => generation uses the game's own values; nothing to sync
        for p in self._settings_paths():
            with open(p, "rb") as f:
                raw = f.read()
            eol = b"\r\n" if raw.count(b"\r\n") > raw.count(b"\n") // 2 else b"\n"
            lines = raw.split(eol)
            for key, value in pairs:
                val = key + b" = " + value.encode()
                for i, ln in enumerate(lines):
                    # exact-key match: "object paging min size" must not hit
                    # "object paging min size merge factor" etc.
                    if ln.split(b"=")[0].strip() == key:
                        lines[i] = val
                        break
                else:
                    for i, ln in enumerate(lines):
                        if ln.strip() == b"[Terrain]":
                            lines.insert(i + 1, val)
                            break
                    else:
                        lines += [b"[Terrain]", val]
            with open(p, "wb") as f:
                f.write(eol.join(lines))
        synced = ", ".join(f"{k.decode()} = {v}" for k, v in pairs)
        self._log(f"synced game settings: {synced} (generation and gameplay now match)")

    def _apply_ingame_toggle(self):
        # refuse while the game is running (it rewrites settings.cfg on exit)
        try:
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq openmw.exe", "/NH"],
                                 capture_output=True, text=True, timeout=10).stdout
        except OSError:
            out = ""
        if "openmw.exe" in out:
            messagebox.showwarning("Game running",
                                   "Close OpenMW first - the running game would overwrite the setting on exit.")
            self.toggle_var.set(not self.toggle_var.get())
            return
        enable = self.toggle_var.get()
        # the cache lives INSIDE the app's folder: everything the app produces
        # travels with it, and each engine's app instance owns its own cache
        cache_dir = os.path.join(TOOL_DIR, "distant-land-cache")
        changed = []
        for p in self._settings_paths():
            with open(p, "rb") as f:
                raw = f.read()
            eol = b"\r\n" if raw.count(b"\r\n") > raw.count(b"\n") // 2 else b"\n"
            lines = [ln for ln in raw.split(eol) if self.CACHE_KEY.encode() not in ln]
            if enable:
                key = self.CACHE_KEY.encode()
                new_line = key + b" = " + cache_dir.encode()
                anchor = b"[Terrain]"
                for i, ln in enumerate(lines):
                    if ln.strip() == anchor:
                        lines.insert(i + 1, new_line)
                        break
                else:
                    lines += [anchor, new_line]
            with open(p, "wb") as f:
                f.write(eol.join(lines))
            changed.append(p)
        self._log(("enabled" if enable else "disabled") + " in-game distant land in: " + "; ".join(changed))

    # ---------- plugin list handling
    def _browse(self, var):
        path = filedialog.askopenfilename(initialfile=var.get())
        if path:
            var.set(path)

    def load_plugins(self):
        cfg = self.profile_var.get()
        if not os.path.isfile(cfg):
            messagebox.showerror("Error", f"openmw.cfg not found:\n{cfg}")
            return
        _, load_order, data_dirs = parse_openmw_cfg(cfg)
        discovered = discover_plugins(data_dirs)
        order_index = {name: i for i, name in enumerate(load_order)}
        names = list(load_order) + sorted(n for n in discovered if n not in order_index)
        self.plugins = [
            {
                "name": n,
                "var": tk.BooleanVar(value=n in order_index),
                "in_load_order": n in order_index,
                "order_idx": order_index.get(n, 10_000),
            }
            for n in names
        ]
        self.state["profile_cfg"] = cfg
        save_state(self.state)
        self.refresh_list()
        self.status_var.set(f"{len(load_order)} plugins in load order, "
                            f"{len(names) - len(load_order)} extra found in data dirs.")

    def refresh_list(self):
        for w in self.inner.winfo_children():
            w.destroy()
        mode = self.sort_mode.get()
        plugins = list(self.plugins)
        if mode == "name":
            plugins.sort(key=lambda p: p["name"].lower())
        elif mode == "type":
            plugins.sort(key=lambda p: (os.path.splitext(p["name"])[1].lower(), p["name"].lower()))
        else:
            plugins.sort(key=lambda p: (p["order_idx"], p["name"].lower()))
        for p in plugins:
            suffix = "" if p["in_load_order"] else "   (not in current load order)"
            ttk.Checkbutton(self.inner, text=p["name"] + suffix, variable=p["var"]).pack(anchor="w")

    def use_load_order(self):
        for p in self.plugins:
            p["var"].set(p["in_load_order"])

    def _set_all(self, value):
        for p in self.plugins:
            p["var"].set(value)

    # ---------- generation
    def _selected_content(self):
        # generation order = load order for known plugins, then extras in list order
        ordered = sorted(self.plugins, key=lambda p: (p["order_idx"], p["name"].lower()))
        return [p["name"] for p in ordered if p["var"].get()]

    def build_scratch(self):
        content = self._selected_content()
        if not content:
            raise RuntimeError("No plugins selected.")
        scratch = os.path.join(tempfile.gettempdir(), "omw-distant-land-gen")
        cfgdir = os.path.join(scratch, "config")
        datadir = os.path.join(scratch, "data")
        os.makedirs(cfgdir, exist_ok=True)
        os.makedirs(datadir, exist_ok=True)

        lines, _, _ = parse_openmw_cfg(self.profile_var.get())
        out = [ln for ln in lines if not ln.strip().startswith("content=")]
        out += [f"content={c}" for c in content]
        with open(os.path.join(cfgdir, "openmw.cfg"), "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(out) + "\n")

        # settings.cfg: copy the real one (manifest-relevant [Terrain] keys and
        # the cache dir MUST match gameplay), override only the window
        settings_src = os.path.join(os.path.dirname(self.profile_var.get()), "settings.cfg")
        settings = ""
        if os.path.isfile(settings_src):
            with open(settings_src, "r", encoding="utf-8", errors="replace") as f:
                settings = f.read()
        for shortkey, var in self.class_vars.items():
            value = var.get().strip()
            key = "distant statics " + shortkey
            if not value:
                continue
            try:
                float(value)
            except ValueError:
                raise RuntimeError(f"'{key}' is not a number: {value}")
            if shortkey.startswith("end") and 0 < float(value) < 500:
                raise RuntimeError(
                    f"'{key}' of {value} game units is smaller than a crate - "
                    "this is almost certainly a typo (use plain digits, e.g. 24576, "
                    "no thousands separators; 0 = visible to the horizon).")
            # exact-key anchored: "min size near" must not hit other keys
            pat = r"(?m)^" + re.escape(key) + r"\s*=\s*[0-9.]+"
            if re.search(pat, settings):
                settings = re.sub(pat, f"{key} = {value}", settings)
            else:
                settings = settings.replace(
                    "[Terrain]", f"[Terrain]\n{key} = {value}", 1)
            self.state[shortkey] = value
            save_state(self.state)
        settings = re.sub(r"window mode = \d+", "window mode = 2", settings)
        settings = re.sub(r"resolution x = \d+", "resolution x = 640", settings)
        settings = re.sub(r"resolution y = \d+", "resolution y = 480", settings)
        with open(os.path.join(cfgdir, "settings.cfg"), "w", encoding="utf-8", newline="\n") as f:
            f.write(settings)

        # Option-2 semantics (Karl, 2026-07-13): the cache ALWAYS lives in the
        # folder of the app instance that runs the generation. Generate forces
        # the scratch config to this app's cache and syncs the game settings
        # to match - whichever engine's app you bake from owns the result.
        self.cache_dir = os.path.join(TOOL_DIR, "distant-land-cache")
        pat = r"(?m)^object paging disk cache dir\s*=.*$"
        if re.search(pat, settings):
            settings = re.sub(pat, "object paging disk cache dir = " + self.cache_dir.replace(chr(92), chr(92) * 2), settings)
        else:
            settings = settings.replace("[Terrain]", "[Terrain]" + chr(10)
                                        + "object paging disk cache dir = " + self.cache_dir, 1)
        with open(os.path.join(cfgdir, "settings.cfg"), "w", encoding="utf-8", newline=chr(10)) as f:
            f.write(settings)
        return scratch

    def generate(self):
        try:
            self.scratch = self.build_scratch()
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Error", str(e))
            return
        if not os.path.isfile(self.engine_exe):
            messagebox.showerror("Error", "openmw.exe not found. Place the 'Distant Land Generator' "
                                          "folder inside your OpenMW folder (next to openmw.exe).")
            return
        # A full-world mge-exact bake is small (measured ~0.6 GB at default
        # classes); warn only when the drive is genuinely tight.
        try:
            free_gb = shutil.disk_usage(os.path.dirname(self.cache_dir)).free / 1024**3
            if free_gb < 5:
                if not messagebox.askyesno(
                        "Low disk space",
                        f"The distant land folder's drive has {free_gb:.1f} GB free.\n\n"
                        "A full-world generation needs roughly 1-2 GB. If space runs out, some areas "
                        "will be missing until you free space and generate again.\n\nStart anyway?"):
                    self.status_var.set("Generation cancelled (low disk space).")
                    return
        except OSError:
            pass
        # Generation and gameplay must agree on the class settings (the
        # engine's state hashes fold them in). Couple them: write the chosen
        # values into the real game settings.cfg so they can never drift.
        self._sync_settings_to_game()
        # v9: generation runs through the STANDALONE tool (no game boot, no
        # window, no frame clock - the freeze class cannot occur). It must
        # sit beside the engine exe (it shares the engine's DLLs); the app
        # ships a bundled copy and installs/updates it there automatically.
        tool = os.path.join(os.path.dirname(self.engine_exe), "openmw-distantlandtool.exe")
        bundled = os.path.join(TOOL_DIR, "openmw-distantlandtool.exe")
        if os.path.isfile(bundled):
            try:
                def sha(p):
                    with open(p, "rb") as f:
                        return hashlib.sha256(f.read()).hexdigest()
                if not os.path.isfile(tool) or sha(tool) != sha(bundled):
                    shutil.copy2(bundled, tool)
                    self._log("installed bundled openmw-distantlandtool.exe beside openmw.exe")
            except OSError as e:
                self._log(f"could not install bundled generator tool: {e}")
        if not os.path.isfile(tool):
            messagebox.showerror("Error", "generator tool not found: " + tool)
            return
        logpath = os.path.join(self.scratch, "config", "openmw-distantlandtool.log")
        try:
            os.remove(logpath)
        except OSError:
            pass
        cmd = [tool, "--distant-statics",
               "--config", os.path.join(self.scratch, "config"), "--replace", "config",
               "--user-data", os.path.join(self.scratch, "data")]
        self.proc = subprocess.Popen(cmd, cwd=os.path.dirname(self.engine_exe),
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.gen_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self.status_var.set("Generation starting...")
        self._log(f"launched: {' '.join(cmd)}")
        threading.Thread(target=self._watch, args=(logpath,), daemon=True).start()

    def _watch(self, logpath):
        # Liveness is judged by the LOG ADVANCING over time (size delta),
        # never by the process merely existing - a deadlocked engine holds
        # its RAM and its log forever. If the log freezes for 90s the GUI
        # says so plainly instead of sitting on "Engine starting...".
        pat = re.compile(r"Distant land generation: (\d+)/(\d+)")
        done_pat = re.compile(r"Distant land generation complete")
        last_size = 0
        last_growth = time.monotonic()
        started = time.monotonic()
        cache_cur = os.path.join(self.cache_dir, "distant-statics")
        size_txt = ""
        last_measure = 0.0
        n = total = 0
        while self.proc and self.proc.poll() is None:
            chunk = ""
            try:
                size_now = os.path.getsize(logpath)
                if size_now != last_size:
                    with open(logpath, "r", encoding="utf-8", errors="replace") as f:
                        f.seek(last_size if size_now >= last_size else 0)
                        chunk = f.read()
                        last_size = f.tell()
                    last_growth = time.monotonic()
            except OSError:
                pass
            for line in chunk.splitlines():
                m = pat.search(line)
                if m:
                    n, total = int(m.group(1)), int(m.group(2))
                if done_pat.search(line):
                    self.root.after(0, self.status_var.set, "Generation complete - finishing up.")
            # No projection: per-point cost falls ~3x over the run, so linear
            # extrapolation from early points is misleading (it once read
            # ~102 GB for a ~25 GB bake). Report only facts: bytes written,
            # and a warning when the drive is ACTUALLY low.
            if n and total and time.monotonic() - last_measure > 10:
                last_measure = time.monotonic()
                try:
                    gb = sum(e.stat().st_size for e in os.scandir(cache_cur)) / 1024**3
                    size_txt = f" - {gb:.2f} GB written"
                    free_gb = shutil.disk_usage(cache_cur).free / 1024**3
                    if free_gb < 10:
                        size_txt += f" - WARNING: only {free_gb:.1f} GB free on the cache drive!"
                except OSError:
                    pass
            if n:
                self.root.after(0, self._set_progress, n, total, size_txt)
            stalled = time.monotonic() - last_growth
            if stalled > 90:
                self.root.after(0, self.status_var.set,
                                f"ENGINE FROZEN: no log activity for {int(stalled)}s - "
                                "press Stop and Generate to retry (generation resumes).")
            elif stalled > 20 and self.progress["value"] == 0:
                elapsed = int(time.monotonic() - started)
                self.root.after(0, self.status_var.set,
                                f"Engine loading... alive, log active {int(stalled)}s ago ({elapsed}s total; "
                                "content loading takes a minute before the progress bar moves)")
            threading.Event().wait(2.0)
        rc = self.proc.returncode if self.proc else None
        self.root.after(0, self._finished, rc)

    def _set_progress(self, n, total, size_txt=""):
        self.progress.config(maximum=total, value=n)
        self.status_var.set(f"Generating: {n}/{total} supercells{size_txt}")

    def _finished(self, rc):
        self.gen_btn.config(state="normal")
        self.stop_btn.config(state="disabled")
        # Plain-language verdict from the LOG content; the numeric exit code
        # (OS process protocol: 0 = ended normally) goes to the log pane only.
        completed = False
        disk_failed = False
        try:
            logpath = os.path.join(self.scratch, "config", "openmw-distantlandtool.log")
            with open(logpath, "r", encoding="utf-8", errors="replace") as f:
                logtext = f.read()
            completed = "Distant land generation complete" in logtext
            disk_failed = "Distant land generation FAILED" in logtext
            # A pre-mge-exact tool silently IGNORES --distant-statics and
            # runs the retired streaming bake instead (observed 2026-07-13:
            # 4.9 GB of wrong-format cache). The supercell mode always logs
            # its kickoff line; its absence means the tool is stale.
            if (completed or disk_failed) and "Distant statics generation" not in logtext:
                self.status_var.set("WRONG TOOL: openmw-distantlandtool.exe beside openmw.exe is an old "
                                    "version that ignores the distant-statics mode. Replace it with this "
                                    "app's bundled copy and press Generate again.")
                self._log("stale tool detected: log has no 'Distant statics generation' kickoff line")
                return
        except (OSError, TypeError):
            pass
        if disk_failed:
            self.status_var.set("Generation INCOMPLETE - some chunks could not be saved, most likely "
                                "the disk is full. Free up space and press Generate to fill the gaps.")
        elif completed:
            self.status_var.set("Generation COMPLETE - the whole world is baked. "
                                "You can close this tool and play.")
        elif rc == 0:
            self.status_var.set("Engine closed before finishing (stopped or interrupted). "
                                "Generation is resumable - press Generate to continue.")
        else:
            self.status_var.set(f"Engine CRASHED (exit code {rc}). Check View warnings; "
                                "generation is resumable - press Generate to retry.")
        self._log(f"engine exited with code {rc} ({'complete' if completed else 'not complete'})")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self._log("stop requested")

    def view_warnings(self):
        if not self.scratch:
            return
        logpath = os.path.join(self.scratch, "config", "openmw.log")
        try:
            with open(logpath, "r", encoding="utf-8", errors="replace") as f:
                warn = [ln for ln in f if " W] " in ln or " E] " in ln]
        except OSError:
            warn = []
        win = tk.Toplevel(self.root)
        win.title(f"Warnings from last run ({len(warn)})")
        win.geometry("820x400")
        text = tk.Text(win, font=("Consolas", 8))
        text.pack(fill="both", expand=True)
        text.insert("1.0", "".join(warn[-2000:]) or "No warnings.")
        text.config(state="disabled")

    def _log(self, msg):
        self.logbox.config(state="normal")
        self.logbox.insert("end", msg + "\n")
        self.logbox.see("end")
        self.logbox.config(state="disabled")


def main():
    if "--dry-run" in sys.argv:
        # headless self-test: build the scratch config and print the command
        root = tk.Tk()
        root.withdraw()
        gui = GeneratorGUI(root)
        scratch = gui.build_scratch()
        print("scratch:", scratch)
        print("content lines:", len(gui._selected_content()))
        print("cmd:", os.path.join(os.path.dirname(gui.engine_exe), "openmw-distantlandtool.exe"),
              "--distant-statics --config", os.path.join(scratch, "config"),
              "--replace config --user-data", os.path.join(scratch, "data"))
        return
    root = tk.Tk()
    GeneratorGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
