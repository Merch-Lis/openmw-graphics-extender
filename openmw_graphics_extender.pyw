#!/usr/bin/env python3
"""Distant Land Generator: MGEXEgui-style front-end for OpenMW's
mge-exact distant statics bake (the patched engine, --distant-statics).

The mge-exact model: one session-resident layer of 4x4-cell supercells,
three size classes (near/far/very far, each a minimum static size and an
end distance) exactly like MGE XE's mesh classes. The engine loads the
whole bake once at startup and never touches it again; saves don't read
it. Regeneration is incremental: per-supercell state hashes skip
everything unchanged, so a re-run after a small mod change is fast.

Two plugin-selection modes:
  * "Use current load order" - import the active content list from the MO2
    profile's openmw.cfg (openmwplayer keeps it synced with MO2).
  * Manual selection - check/uncheck freely; Select all / Clear provided.

The tool runs generation in an isolated scratch --config dir (copy of
openmw.cfg with content= rewritten to the selection, copy of settings.cfg
with a windowed [Video] override) so it never disturbs the play config for
generation itself. It deliberately writes the coupling keys into the
real settings.cfg: the distant-land cache dir (the in-game toggle) and the
six distant-statics class settings (synced on Generate); these must match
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
from tkinter import filedialog, font as tkfont, messagebox, ttk

# Everything relevant to the generator lives in its own folder: exe,
# _internal, settings json, and the .pyw source share one directory.
# Redeploys must replace program files only and preserve the settings json.
if getattr(sys, "frozen", False):
    TOOL_DIR = os.path.dirname(sys.executable)
else:
    TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(TOOL_DIR, "distant_land_generator.json")

DEFAULTS = {
    "profile_cfg": "",
    # no path baked in: the engine is found by location (the app sits beside
    # openmw.exe) or set on the Paths tab. A baked personal path made a fresh
    # install's app run the distant-land tool beside another engine, whose
    # defaults.bin lacked the fork's keys.
    "engine_exe": "",
}

CONTENT_EXTS = (".esm", ".esp", ".omwgame", ".omwaddon", ".omwscripts")

# Config backups: the first time each config file is changed in a session, a
# copy goes here before the write, so an unwanted change is always one file
# copy away from being undone. Newest BACKUP_KEEP survive; older ones are
# removed as new ones arrive. Module level so a test harness can redirect it.
BACKUP_DIR = os.path.join(TOOL_DIR, "Config backups")
BACKUP_KEEP = 10

# Defaults for the shadow controls on the Lighting tab. These are stock
# OpenMW's own values (files/settings-default.cfg) and also what this project
# recommends, so one table serves both jobs: what a control shows when the key
# is absent, and what its Default button gives.
SHADOW_DEFAULTS = {"shadow map resolution": "1024",
                   "maximum shadow map distance": "8192",
                   "split point uniform logarithmic ratio": "0.5"}


def _detect_tier():
    # The Redux Plus build of this app carries an "ogx_tier.txt" marker,
    # packaged into _internal by its own PyInstaller spec ("redux-plus"
    # inside); the Redux build carries "redux". One source builds all three
    # variants; the marker is the only difference between the specs, so a
    # trimmed app can never again exist without source (it did once, and
    # was lost).
    for base in (getattr(sys, "_MEIPASS", None), TOOL_DIR):
        if not base:
            continue
        try:
            with open(os.path.join(base, "ogx_tier.txt"), encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            pass
    return "full"


TIER = _detect_tier()


def _asset(name):
    """Path to a bundled asset: the PyInstaller bundle first, the folder beside
    the exe second. The bundled copy is what makes the window icon survive a
    deploy that only carried the exe and _internal (a Redux Plus
    launch copy showed Tk's default feather)."""
    for base in (getattr(sys, "_MEIPASS", None), TOOL_DIR):
        if base:
            path = os.path.join(base, name)
            if os.path.isfile(path):
                return path
    return os.path.join(TOOL_DIR, name)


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
        self._backed_up = set()      # config files already backed up this launch
        self.plugins = []  # list of dicts: name, var(tk.BooleanVar), in_load_order, order_idx
        self.sort_mode = tk.StringVar(value="load order")

        root.title("OpenMW Graphics Extender")
        try:
            root.iconbitmap(_asset("ogx.ico"))
        except tk.TclError:
            pass  # icon missing: cosmetic only
        try:
            # iconphoto is the reliable path for the taskbar icon (some Tk
            # builds ignore/mangle multi-page .ico via iconbitmap); keep a
            # reference or Tk garbage-collects the image.
            self._icon_img = tk.PhotoImage(file=_asset("ogx.png"))
            root.iconphoto(True, self._icon_img)
        except tk.TclError:
            pass
        # Fonts scale with the true display dpi (per-monitor awareness
        # enabled in main()). The window is sized to the laid-out content
        # at the end of __init__, as large as necessary and no larger.
        self.ui_scale = root.winfo_fpixels("1i") / 96.0
        root.tk.call("tk", "scaling", root.winfo_fpixels("1i") / 72.0)
        # Readable tab separation: roomy per-tab padding + a gap between
        # tabs (the theme default crams the labels edge-to-edge).
        style = ttk.Style(root)
        style.configure("TNotebook.Tab",
                        padding=(int(16 * self.ui_scale), int(6 * self.ui_scale)))
        style.configure("TNotebook",
                        tabmargins=(int(6 * self.ui_scale), int(4 * self.ui_scale),
                                    int(6 * self.ui_scale), 0))
        # Section headings: bold, over a rule dark enough to actually read.
        # ttk's LabelFrame draws its border as a themed element, so its
        # hairline cannot be restyled - _section() replaces it.
        heading_font = tkfont.nametofont("TkDefaultFont").copy()
        heading_font.configure(weight="bold")
        style.configure("Heading.TLabel", font=heading_font)
        # bold row labels inside a section - same weight, different role
        style.configure("FieldLabel.TLabel", font=heading_font)

        # This app folder lives inside the OpenMW folder, so the engine is
        # found by location; no configured exe path is needed.
        self.engine_exe = os.path.join(os.path.dirname(TOOL_DIR), "openmw.exe")
        self.misplaced = not os.path.isfile(self.engine_exe)
        if self.misplaced and os.path.isfile(self.state.get("engine_exe") or ""):
            self.engine_exe = self.state["engine_exe"]
            self.misplaced = False

        # --- tabs
        nb = ttk.Notebook(root)
        nb.pack(fill="both", expand=True, padx=4, pady=4)
        # each tab scrolls when its content outgrows the window (the tester,
        #: the Lighting tab was cut off at the screen clamp)
        self._scroll_pages = []
        self._wheel_areas = {}
        root.bind_all("<MouseWheel>", self._on_wheel)
        page_dl, tab_dl = self._scrollable_tab(nb, "Distant Land")
        page_fog, tab_fog = self._scrollable_tab(nb, "Fog")
        _page_light, tab_light = self._scrollable_tab(nb, "Lighting")
        _page_water, tab_water = self._scrollable_tab(nb, "Water")
        page_oego, tab_oego = self._scrollable_tab(nb, "OEGO")
        _page_paths, tab_paths = self._scrollable_tab(nb, "Paths")
        if TIER == "redux-plus":
            # Trimmed build: distant land and the Kart optimisations need
            # the patched engine; a stock install has neither. The frames
            # are still constructed (their widgets and reads are harmless)
            # so the rest of __init__ needs no tier branches.
            nb.hide(page_dl)
            nb.hide(page_oego)
            nb.select(page_fog)
            root.title(root.title() + " (Redux Plus)")
        elif TIER == "redux":
            # The Redux build: a stock install with stock shaders - no distant
            # land, no OEGO, no fog constants and no water switches to rewrite
            # (the fog pass's own dials are in F2). What remains: the two
            # openmw.cfg blocks (Lighting) and the water depth atlas bake.
            nb.hide(page_dl)
            nb.hide(page_fog)
            nb.hide(_page_water)
            nb.hide(page_oego)
            _page_depth, tab_depth = self._scrollable_tab(nb, "Water")
            self._build_depth_tab(tab_depth)
            # the Redux Fog tab: the engine-fog block the pass is calibrated to, as a settings.cfg button
            # (Karl, 2026-09-21); placed before Lighting, the Water tab before Paths
            _page_rfog, tab_rfog = self._scrollable_tab(nb, "Fog")
            self._build_redux_fog_tab(tab_rfog)
            nb.insert(_page_light, _page_rfog)
            nb.insert(_page_paths, _page_depth)
            nb.select(_page_rfog)
            root.title(root.title() + " (Redux)")

        # --- OEGO tab: Kart's engine-level performance features
        oegof = self._section(
            tab_oego, "OpenMW Experimental Graphics Optimizations by Kartoffels")
        self.oego_vars = {}
        occf = ttk.Frame(oegof)
        occf.pack(fill="x", padx=4, pady=2)
        for key, label, default in (
                ("occlusion culling", "Occlusion culling (hidden objects are skipped before draw)", True),
                ("occlusion culling terrain", "Use terrain as occluder", True),
                ("occlusion culling statics", "Use buildings/statics as occluders", True),
                ("occlusion debug overlay", "Debug: show the occlusion depth buffer overlay", False),
                ("soft shadows", "Soft shadows (8-tap PCSS-style filtering; softer edges, slight GPU cost)", False)):
            var = tk.BooleanVar(value=default)
            self.oego_vars[key] = var
            ttk.Checkbutton(occf, text=label, variable=var).pack(anchor="w", padx=4, pady=1)
        marow = ttk.Frame(oegof)
        marow.pack(fill="x", padx=8, pady=2)
        ttk.Label(marow, text="Occlusion safety margin (higher = objects hidden only when "
                              "safely obscured, cures edge flicker; 0 = no margin, hide "
                              "the instant they are covered):").pack(side="left")
        self.oego_vars["occlusion test margin"] = tk.StringVar(value="2.0")
        ttk.Spinbox(marow, textvariable=self.oego_vars["occlusion test margin"], width=5,
                    from_=0, to=16, increment=0.5).pack(side="left", padx=4)
        ttk.Button(marow, text="Default", width=7,
                   command=lambda: self.oego_vars["occlusion test margin"].set("2.0")).pack(side="left", padx=2)
        shrow = ttk.Frame(oegof)
        shrow.pack(fill="x", padx=8, pady=4)
        ttk.Label(shrow, text="Shadow update interval (1 = every frame; N = reuse shadow maps for N-1 frames):").pack(side="left")
        self.oego_vars["shadow update interval"] = tk.StringVar(value="1")
        ttk.Spinbox(shrow, textvariable=self.oego_vars["shadow update interval"], width=4,
                    from_=1, to=8, increment=1).pack(side="left", padx=4)
        ttk.Button(shrow, text="Default", width=7,
                   command=lambda: self.oego_vars["shadow update interval"].set("1")).pack(side="left", padx=2)
        oegobtns = ttk.Frame(oegof)
        oegobtns.pack(fill="x", pady=4)
        ttk.Button(oegobtns, text="Update OpenMW settings.cfg",
                   command=lambda: self.apply_oego("default")).pack(side="left", padx=4)
        ttk.Button(oegobtns, text="Update MO2 settings.cfg",
                   command=lambda: self.apply_oego("mo2")).pack(side="left", padx=4)
        self.oego_status_var = tk.StringVar(value="")
        ttk.Label(oegof, textvariable=self.oego_status_var, justify="left").pack(anchor="w", padx=6, pady=2)

        # --- paths tab
        paths = self._section(tab_paths, "Paths")
        self._migrate_legacy_profile_cfg()
        self.profile_var = tk.StringVar(value=self.state.get("profile_cfg") or "")

        ttk.Label(paths, text="OpenMW (openmw.exe)").grid(row=0, column=0, sticky="w", padx=4, pady=2)
        self.engine_var = tk.StringVar(value=self.engine_exe)
        ttk.Entry(paths, textvariable=self.engine_var, width=78, state="readonly").grid(
            row=0, column=1, sticky="we", padx=4)
        ttk.Button(paths, text="Locate...", command=self._pick_openmw).grid(row=0, column=2, padx=2)

        ttk.Label(paths, text="Mod Organizer 2 (ModOrganizer.exe)").grid(row=1, column=0, sticky="w", padx=4, pady=2)
        self.mo2_var = tk.StringVar(value=self.state.get("mo2_dir") or "")
        ttk.Entry(paths, textvariable=self.mo2_var, width=78, state="readonly").grid(
            row=1, column=1, sticky="we", padx=4)
        ttk.Button(paths, text="Locate...", command=self._pick_mo2).grid(row=1, column=2, padx=2)

        ttk.Label(paths, text="MO2 profile").grid(row=2, column=0, sticky="w", padx=4, pady=2)
        self.mo2_profile_var = tk.StringVar(value=self.state.get("mo2_profile") or "")
        self.mo2_profile_box = ttk.Combobox(paths, textvariable=self.mo2_profile_var,
                                            state="readonly", width=40)
        self.mo2_profile_box.grid(row=2, column=1, sticky="w", padx=4)
        self.mo2_profile_box.bind("<<ComboboxSelected>>", lambda e: self._mo2_profile_chosen())

        ttk.Label(paths, text="Configuration in use").grid(
            row=3, column=0, sticky="w", padx=4, pady=2)
        self.resolved_var = tk.StringVar(value="")
        ttk.Entry(paths, textvariable=self.resolved_var, width=78, state="readonly").grid(
            row=3, column=1, sticky="we", padx=4)
        ttk.Label(paths, justify="left", text=(
            "The app reads/writes the selected MO2 profile's configuration when Mod Organizer 2\n"
            "is set above; otherwise the OpenMW default location (Documents\\My Games\\OpenMW)."
        )).grid(row=4, column=0, columnspan=3, sticky="w", padx=4, pady=4)
        paths.columnconfigure(1, weight=1)

        # --- logs & diagnostics frame
        logf = self._section(tab_paths, "Logs & diagnostics")
        self.log_path_vars = []
        for r, label in enumerate((
                "OpenMW log (openmw.log)",
                "OpenMW crash dumps (openmw-crash.dmp)",
                "MO2 log (openmw.log)",
                "MO2 crash dumps (openmw-crash.dmp)")):
            ttk.Label(logf, text=label).grid(row=r, column=0, sticky="w", padx=4, pady=2)
            var = tk.StringVar(value="")
            self.log_path_vars.append(var)
            ttk.Entry(logf, textvariable=var, width=78, state="readonly").grid(
                row=r, column=1, sticky="we", padx=4)
            ttk.Button(logf, text="Open", command=lambda v=var: self._open_folder(v.get())).grid(
                row=r, column=2, padx=2)
        ttk.Label(logf, justify="left", text=(
            "When launched via Mod Organizer 2, logs and dumps go to the MO2 locations."
        )).grid(row=4, column=0, columnspan=3, sticky="w", padx=4, pady=4)
        logf.columnconfigure(1, weight=1)

        self._mo2_refresh_profiles(initial=True)
        self._resolve_profile_cfg()

        # --- plugins frame
        plugf = self._section(tab_dl, "Plugins included in generation", expand=True)
        btns = ttk.Frame(plugf)
        btns.pack(fill="x", pady=2)
        ttk.Button(btns, text="Load plugin list", command=self.load_plugins).pack(side="left", padx=4)
        ttk.Button(btns, text="Use current load order", command=self.use_load_order).pack(side="left", padx=4)
        ttk.Button(btns, text="Select all", command=lambda: self._set_all(True)).pack(side="left", padx=4)
        ttk.Button(btns, text="Clear selected", command=lambda: self._set_all(False)).pack(side="left", padx=4)
        ttk.Label(btns, text="Sort:").pack(side="left", padx=(16, 2))
        for mode in ("load order", "name", "type"):
            ttk.Radiobutton(btns, text=mode, value=mode, variable=self.sort_mode,
                            command=self.refresh_list).pack(side="left")

        listwrap = ttk.Frame(plugf)
        listwrap.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(listwrap, highlightthickness=0, height=int(240 * self.ui_scale))
        scroll = ttk.Scrollbar(listwrap, orient="vertical", command=self.canvas.yview)
        self.inner = ttk.Frame(self.canvas)
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=scroll.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        # the list is inside the Distant Land tab, so the dispatcher reaches it
        # first while the pointer is over the plugins
        self._wheel_target(self.canvas, self.inner)

        # --- run frame
        runf = self._section(tab_dl, "Generation")
        # MGE XE three-class model: each class = (minimum static size,
        # end distance). Statics whose scaled radius is at least the class
        # min size stay visible out to the class end distance; end 0 means
        # visible to the horizon (unlimited).
        classes = ttk.Frame(runf)
        classes.pack(fill="x", padx=4, pady=2)
        ttk.Label(classes, text="Size class").grid(row=0, column=0, sticky="w", padx=4)
        ttk.Label(classes, text="Min static size (game units)").grid(row=0, column=1, sticky="w", padx=4)
        ttk.Label(classes, text="Visible until (game units, 0 = horizon)").grid(row=0, column=2, sticky="w", padx=4)
        self.class_vars = {}
        for row, (label, sizekey, endkey) in enumerate((
                ("Near (small statics)", "min size near", "end near"),
                ("Far (medium statics)", "min size far", "end far"),
                ("Very far (landmarks)", "min size very far", "end very far")), start=1):
            ttk.Label(classes, text=label).grid(row=row, column=0, sticky="w", padx=4, pady=1)
            # spinbox + its Default button packed tightly in one cell, like
            # the value/Default pairs on the other tabs
            for col, key in ((1, sizekey), (2, endkey)):
                var = tk.StringVar(value=self.state.get(key) or self.CLASS_DEFAULTS[key])
                var.trace_add("write", lambda *a, k=key, v=var: self._save_class(k, v))
                self.class_vars[key] = var
                cell = ttk.Frame(classes)
                cell.grid(row=row, column=col, sticky="w", padx=4, pady=1)
                ttk.Spinbox(cell, textvariable=var, width=10, from_=0, to=500000,
                            increment=50 if col == 1 else 4096).pack(side="left")
                ttk.Button(cell, text="Default", width=7,
                           command=lambda k=key, v=var: v.set(self.CLASS_DEFAULTS[k])).pack(
                    side="left", padx=2)
        midrow = ttk.Frame(runf)
        midrow.pack(fill="x", padx=4, pady=(6, 2))
        ttk.Label(midrow, text="Mid-range cutoff (size/distance; objects smaller than this "
                               "on screen vanish before the distant-land band; lower = "
                               "small objects visible farther):").pack(side="left")
        self.midrange_var = tk.StringVar(value="0.01")
        ttk.Spinbox(midrow, textvariable=self.midrange_var, width=7, from_=0.001, to=0.5,
                    increment=0.005).pack(side="left", padx=4)
        ttk.Button(midrow, text="Default", width=7,
                   command=lambda: self.midrange_var.set("0.01")).pack(side="left", padx=2)
        ttk.Button(midrow, text="Apply now", command=self.apply_midrange).pack(side="left", padx=8)
        thrrow = ttk.Frame(runf)
        thrrow.pack(fill="x", padx=4, pady=(6, 2))
        ttk.Label(thrrow, text="Distant chunk read threads",
                  style="FieldLabel.TLabel").pack(side="left")
        self.threads_var = tk.StringVar(value="4")
        ttk.Combobox(thrrow, textvariable=self.threads_var, width=5, state="readonly",
                     values=[str(n) for n in range(1, 9)]).pack(side="left", padx=6)
        ttk.Button(thrrow, text="Default", width=7,
                   command=lambda: self.threads_var.set("4")).pack(side="left", padx=2)
        ttk.Button(thrrow, text="Apply now", command=self.apply_threads).pack(side="left", padx=8)
        # one line, as the tester asked: 747 px, inside the window's existing
        # 1001 px request and narrower than this tab's mid-range label
        ttk.Label(runf, justify="left", text=(
            "How many pieces of generated distant land are read from disk at once after a load: "
            "higher = quicker DL load, but uses more processing power.")).pack(
            anchor="w", padx=4, pady=(0, 2))
        self._threads_read_current()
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
        # line in the real settings.cfg files. Off = stock OpenMW paging.
        self.toggle_var = tk.BooleanVar(value=self._read_ingame_toggle())
        ttk.Checkbutton(runbtns, text="Distant land enabled in-game (also switches on the engine's distant terrain)", variable=self.toggle_var,
                        command=self._apply_ingame_toggle).pack(side="left", padx=16)
        ttk.Button(runbtns, text="Flush the DL cache", command=self.flush_cache).pack(side="left", padx=4)
        self.cache_size_var = tk.StringVar(value="")
        ttk.Label(runbtns, textvariable=self.cache_size_var).pack(side="left", padx=4)

        # --- fog tab: the MGE fog envelope, written to settings.cfg as
        # [Fog] 'mge fog start cells' / 'mge fog end cells' (the engine feeds
        # them to the fog shader; no shader-file editing, no rebake)
        fogf = self._section(tab_fog, "Fog distance")
        ttk.Label(fogf, justify="left", text=(
            "Distances are in CELLS. One cell is 8192 game units.\n"
            "The fog thickens gradually between these two distances.")).pack(anchor="w", padx=6, pady=4)
        fogrow1 = ttk.Frame(fogf)
        fogrow1.pack(fill="x", padx=4, pady=2)
        ttk.Label(fogrow1, text="Clear air up to (cells) - everything nearer than this is crisp, "
                                "no haze at all:").pack(side="left")
        self.fog_start_var = tk.StringVar(value=self.state.get("mge fog start cells") or "2")
        ttk.Spinbox(fogrow1, textvariable=self.fog_start_var, width=6, from_=0.5, to=100,
                    increment=0.5).pack(side="left", padx=4)
        ttk.Button(fogrow1, text="Default", width=7,
                   command=lambda: self.fog_start_var.set("2")).pack(side="left", padx=2)
        fogrow2 = ttk.Frame(fogf)
        fogrow2.pack(fill="x", padx=4, pady=2)
        ttk.Label(fogrow2, text="Fully fogged at (cells) - nothing is visible past this distance; "
                                "raise it to reveal farther landmarks:").pack(side="left")
        self.fog_end_var = tk.StringVar(value=self.state.get("mge fog end cells") or "5")
        ttk.Spinbox(fogrow2, textvariable=self.fog_end_var, width=6, from_=1, to=100,
                    increment=0.5).pack(side="left", padx=4)
        ttk.Button(fogrow2, text="Default", width=7,
                   command=lambda: self.fog_end_var.set("5")).pack(side="left", padx=2)
        self.fog_hint_var = tk.StringVar(value=self._fog_hint())
        ttk.Label(fogf, textvariable=self.fog_hint_var, justify="left").pack(anchor="w", padx=6, pady=4)
        if TIER != "redux-plus":
            # the underwater envelope: the patched engine's own two keys
            # (a stock engine has no reader for them), same unit, relative
            # to the water surface
            ttk.Label(fogf, justify="left", text=(
                "Underwater, the same two distances measured from the water surface\n"
                "(negative = the haze starts above the camera, i.e. immediately).")).pack(anchor="w", padx=6, pady=(8, 2))
            uwrow1 = ttk.Frame(fogf)
            uwrow1.pack(fill="x", padx=4, pady=2)
            ttk.Label(uwrow1, text="Underwater clear water up to (cells):").pack(side="left")
            self.uwfog_start_var = tk.StringVar(value=self.state.get("mge underwater fog start cells") or "-0.5")
            ttk.Spinbox(uwrow1, textvariable=self.uwfog_start_var, width=6, from_=-5, to=20,
                        increment=0.1).pack(side="left", padx=4)
            ttk.Button(uwrow1, text="Default", width=7,
                       command=lambda: self.uwfog_start_var.set("-0.5")).pack(side="left", padx=2)
            uwrow2 = ttk.Frame(fogf)
            uwrow2.pack(fill="x", padx=4, pady=2)
            ttk.Label(uwrow2, text="Underwater fully fogged at (cells):").pack(side="left")
            self.uwfog_end_var = tk.StringVar(value=self.state.get("mge underwater fog end cells") or "0.3")
            ttk.Spinbox(uwrow2, textvariable=self.uwfog_end_var, width=6, from_=0.05, to=20,
                        increment=0.1).pack(side="left", padx=4)
            ttk.Button(uwrow2, text="Default", width=7,
                       command=lambda: self.uwfog_end_var.set("0.3")).pack(side="left", padx=2)
        ttk.Label(fogf, justify="left", text=(
            "The buttons below also set the fog model these distances depend on:\n"
            "exponential fog, radial fog and sky blending on, distant fog off.")).pack(anchor="w", padx=6, pady=(8, 2))
        fogbtns = ttk.Frame(fogf)
        fogbtns.pack(fill="x", pady=4)
        if TIER == "redux-plus":
            # Stock engine: the envelope is not a settings key - it is two
            # constants at the top of the installed mge_fog.glsl. One
            # target, the install itself (the trimmed build's documented
            # behaviour; see the Redux Plus package readme).
            ttk.Button(fogbtns, text="Apply",
                       command=lambda: self.apply_fog("shader")).pack(side="left", padx=4)
            self._fog_read_shader()
        else:
            ttk.Button(fogbtns, text="Update OpenMW settings.cfg",
                       command=lambda: self.apply_fog("default")).pack(side="left", padx=4)
            ttk.Button(fogbtns, text="Update MO2 settings.cfg",
                       command=lambda: self.apply_fog("mo2")).pack(side="left", padx=4)
        ttk.Label(tab_fog, justify="left", text=(
            "Weather still varies the fog around these values.")).pack(
            anchor="w", padx=12, pady=4)

        # --- lighting tab: point-light falloff model, written as
        # fallback=LightAttenuation_* lines to both real openmw.cfg files
        # (profile + Documents). The shader always evaluates
        # 1/(constant + linear*d + quadratic*d^2), so the model choice only
        # changes coefficients.
        glf = self._section(tab_light, "General lighting settings")
        ttk.Button(glf, text="Apply general lighting settings",
                   command=self.apply_general_lighting).pack(anchor="w", padx=6, pady=2)
        ttk.Label(glf, justify="left", text=(
            "Anti-aliased alpha test; soft particles; weather particle occlusion; "
            "lighting applied to environment maps.")).pack(anchor="w", padx=6, pady=2)
        self.general_lighting_status_var = tk.StringVar(value="")
        ttk.Label(glf, textvariable=self.general_lighting_status_var,
                  justify="left").pack(anchor="w", padx=6, pady=2)

        lightf = self._section(tab_light, "Light falloff model (torches, lamps, spells)")
        ttk.Label(lightf, justify="left", text=(
            "How a light's brightness falls off with distance from the source.\n"
            "  - Linear: even, gentle wash.\n"
            "  - Quadratic: brighter at the source, dies faster at the pool's edge.\n"
            "'Constant' caps the peak brightness right at the source.")).pack(anchor="w", padx=6, pady=4)
        self.light_model_var = tk.StringVar(value="")
        modelrow = ttk.Frame(lightf)
        modelrow.pack(fill="x", padx=4, pady=2)
        ttk.Radiobutton(modelrow, text="Linear", value="linear",
                        variable=self.light_model_var,
                        command=self._light_preset).pack(side="left", padx=4)
        ttk.Radiobutton(modelrow, text="Quadratic", value="quadratic",
                        variable=self.light_model_var,
                        command=self._light_preset).pack(side="left", padx=4)
        vals = ttk.Frame(lightf)
        vals.pack(fill="x", padx=4, pady=4)
        self.light_vars = {}
        for col, (key, label, tip) in enumerate((
                ("constant", "Constant", "peak brightness cap at the source (higher = dimmer peak)"),
                ("linear", "Linear", "even falloff coefficient (0 = term off)"),
                ("quadratic", "Quadratic", "distance-squared falloff coefficient (0 = term off)"))):
            ttk.Label(vals, text=label).grid(row=0, column=3 * col, sticky="e", padx=(8, 2))
            var = tk.StringVar(value="")
            var.trace_add("write", lambda *a: self.light_model_var.set(
                self._light_match_preset()))
            self.light_vars[key] = var
            ttk.Spinbox(vals, textvariable=var, width=8, from_=0, to=64,
                        increment=0.01).grid(row=0, column=3 * col + 1, padx=2)
            ttk.Button(vals, text="Default", width=7,
                       command=lambda k=key: self._light_field_default(k)).grid(
                row=0, column=3 * col + 2, padx=(2, 8))
        lightbtns = ttk.Frame(lightf)
        lightbtns.pack(fill="x", pady=4)
        ttk.Button(lightbtns, text="Update OpenMW openmw.cfg",
                   command=lambda: self.apply_light("default")).pack(side="left", padx=4)
        ttk.Button(lightbtns, text="Update MO2 openmw.cfg",
                   command=lambda: self.apply_light("mo2")).pack(side="left", padx=4)
        self.light_status_var = tk.StringVar(value="")
        ttk.Label(lightf, textvariable=self.light_status_var, justify="left").pack(anchor="w", padx=6, pady=2)
        self._light_read_current()

        # --- the weather palette: the openmw.cfg fallback colours the port's
        # weather look is built on. Both tiers - engine-standard fallback
        # lines, and the stock-exe sky classifier needs them most. One button,
        # writing every openmw.cfg the app knows (profile + Documents), like
        # the mid-range and read-threads buttons do for settings.cfg.
        palf = self._section(tab_light, "Weather palette")
        ttk.Button(palf, text="Apply MGG weather palette",
                   command=self.apply_palette).pack(anchor="w", padx=6, pady=2)
        self.palette_status_var = tk.StringVar(value="")
        ttk.Label(palf, textvariable=self.palette_status_var,
                  justify="left").pack(anchor="w", padx=6, pady=2)
        self._palette_read_current()

        # --- post-processing precision (Full only: the 16-bit chain is a
        # fork engine capability - stock 0.51 has no fp16 post path and no
        # reader for 'hdr chain', so on RP the option would write an inert
        # key; hidden there like the displaced-geometry option)
        if TIER == "full":
            ppf = self._section(tab_light, "Post-processing precision")
            self.hdr_chain_var = tk.BooleanVar(value=self._read_hdr_chain())
            ttk.Checkbutton(ppf, text="16-bit effects chain (settings.cfg: 'hdr chain')",
                            variable=self.hdr_chain_var,
                            command=self._apply_hdr_chain).pack(anchor="w", padx=6, pady=2)
            ttk.Label(ppf, justify="left", text=(
                "Renders screen effects at 16-bit instead of 8-bit, removing colour banding in fog,\n"
                "sky and water. Slightly heavier on the GPU. Takes effect next game start."
            )).pack(anchor="w", padx=6, pady=2)

        # --- shadows (cloud fade)
        shf = self._section(tab_light, "Shadows")
        ttk.Button(shf, text="Apply general shadows settings",
                   command=self.apply_general_shadows).pack(anchor="w", padx=6, pady=2)
        ttk.Label(shf, justify="left", text=(
            "Shadow maps, fade start, normal offset distance, polygon offset factor, "
            "scene bounds.")).pack(anchor="w", padx=6, pady=2)
        self.general_shadows_status_var = tk.StringVar(value="")
        ttk.Label(shf, textvariable=self.general_shadows_status_var,
                  justify="left").pack(anchor="w", padx=6, pady=(2, 8))
        self.shadowfade_var = tk.BooleanVar(value=True)
        self.shadowfade_status_var = tk.StringVar(value="")
        if TIER != "redux":
            # the cloud-cover fade is an option line in the installed compatibility shaders (the overlay);
            # Redux runs the stock shaders and has no such line (Karl, 2026-09-21)
            shfrow = ttk.Frame(shf)
            shfrow.pack(fill="x", padx=6, pady=2)
            ttk.Checkbutton(shfrow, text="Fade shadows under cloud cover",
                            variable=self.shadowfade_var).pack(side="left")
            ttk.Button(shfrow, text="Apply",
                       command=self.apply_shadowfade).pack(side="left", padx=8)
            ttk.Label(shf, justify="left", text=(
                "On = shadows fade to half as dark during overcast and storm weather\n"
                "(MGE XE-like behaviour).\n"
                "Off = regular shadows in every weather (base OpenMW behaviour)."
            )).pack(anchor="w", padx=6, pady=2)
            ttk.Label(shf, textvariable=self.shadowfade_status_var,
                      justify="left").pack(anchor="w", padx=6, pady=2)
            self._shadowfade_read_current()

        # --- the rest of the Shadows section: sharpness, distance and the
        # detail split. Stock OpenMW keys, so both tiers get them. Size and
        # distance cost performance; the distribution only moves detail around.
        sdf = shf                      # same section: these are all shadows
        self.shadow_detail_vars = {}
        for key, label, hint, values in (
                ("shadow map resolution", "Shadow map size",
                 "The resolution shadows are drawn at: higher keeps their edges\n"
                 "clean instead of stair-stepped, and costs four times as much\n"
                 "each step up.",
                 ("1024", "2048", "4096")),
                ("maximum shadow map distance", "Shadow distance",
                 "How far from you shadows are drawn, in game units (a cell is\n"
                 "8192); past it the land is lit but unshadowed. Applies to every\n"
                 "shadow - terrain, objects, actors alike.",
                 ("2048", "4096", "8192")),
                ("split point uniform logarithmic ratio", "Detail distribution",
                 "Determines how shadow sharpness is distributed across distance:\n"
                 "low makes distribution even, high makes close shadows sharper and\n"
                 "distant shadows rough.",
                 ("0.0", "0.25", "0.5", "0.75", "1.0"))):
            var = tk.StringVar(value=SHADOW_DEFAULTS[key])
            self.shadow_detail_vars[key] = var
            line = ttk.Frame(sdf)
            line.pack(fill="x", padx=6, pady=(6, 0))
            ttk.Label(line, text=label, width=20,
                      style="FieldLabel.TLabel").pack(side="left")
            ttk.Combobox(line, textvariable=var, values=values, width=10).pack(side="left")
            ttk.Button(line, text="Default", width=7,
                       command=lambda k=key: self.shadow_detail_vars[k].set(
                           SHADOW_DEFAULTS[k])).pack(side="left", padx=4)
            ttk.Label(sdf, justify="left", text=hint).pack(anchor="w", padx=(28, 6))
        sdbtns = ttk.Frame(sdf)
        sdbtns.pack(fill="x", pady=4)
        ttk.Button(sdbtns, text="Update OpenMW settings.cfg",
                   command=lambda: self.apply_shadow_detail("default")).pack(side="left", padx=4)
        ttk.Button(sdbtns, text="Update MO2 settings.cfg",
                   command=lambda: self.apply_shadow_detail("mo2")).pack(side="left", padx=4)
        self.shadow_detail_status_var = tk.StringVar(value="")
        ttk.Label(sdf, textvariable=self.shadow_detail_status_var,
                  justify="left").pack(anchor="w", padx=6, pady=2)
        self._shadow_detail_read_current()

        # --- water tab: the install-level water options - waves and
        # caustics. The underwater murk belongs to the underwater-effects
        # mod and is configured in its in-game script menu.
        # Same mechanism as the cloud-shadow fade: these rewrite option lines
        # in the installed water shader (resources/shaders/compatibility/
        # mge_water_data.glsl) because a stock (Redux Plus) engine cannot
        # read new settings.cfg keys from scene shaders. The displaced-
        # geometry choice additionally writes the settings.cfg key the
        # patched engine reads.
        wowf = self._section(tab_water, "Waves")
        ttk.Label(wowf, justify="left", text=(
            "Weather-dependent waves: calm on a clear day, heavy seas in storms.\nOff = the plain MGE XE water surface."
        )).pack(anchor="w", padx=6, pady=2)
        self.water_waves_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(wowf, text="Weather-dependent waves",
                        variable=self.water_waves_var).pack(anchor="w", padx=6, pady=2)
        self.water_foam_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(wowf, text="Foam (whitecaps and shore foam)",
                        variable=self.water_foam_var).pack(anchor="w", padx=6, pady=2)
        self.water_disp_var = tk.BooleanVar(value=False)
        if TIER != "redux-plus":
            self._water_disp_ui(wowf)

        wowbtns = ttk.Frame(wowf)
        wowbtns.pack(fill="x", pady=4)
        ttk.Button(wowbtns, text="Apply",
                   command=self.apply_water_waves).pack(side="left", padx=4)
        self.water_status_var = tk.StringVar(value="")
        ttk.Label(wowf, textvariable=self.water_status_var,
                  justify="left").pack(anchor="w", padx=6, pady=2)

        caustf = self._section(tab_water, "Caustics")
        ttk.Label(caustf, justify="left", text=(
            "Moving bands of focused sunlight on the seabed and on anything submerged."
        )).pack(anchor="w", padx=6, pady=2)
        self.caustics_on_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(caustf, text="Underwater light caustics",
                        variable=self.caustics_on_var).pack(anchor="w", padx=6, pady=2)
        cvals = ttk.Frame(caustf)
        cvals.pack(fill="x", padx=4, pady=4)
        self.caustic_vars = {}
        for row, col, key, label, default in (
                (0, 0, "INTENSITY", "Intensity", "0.40"),
                (0, 1, "SCALE", "Pattern scale", "0.025"),
                (0, 2, "SPEED", "Speed", "3.0"),
                (1, 0, "SOFTNESS", "Softness", "0.25"),
                (1, 1, "MAX_DIST", "Max distance", "12288.0")):
            ttk.Label(cvals, text=label).grid(row=row, column=3 * col, sticky="e", padx=(8, 2))
            var = tk.StringVar(value=default)
            self.caustic_vars[key] = var
            ttk.Spinbox(cvals, textvariable=var, width=8, from_=0, to=100000,
                        increment=0.01).grid(row=row, column=3 * col + 1, padx=2)
            ttk.Button(cvals, text="Default", width=7,
                       command=lambda k=key, d=default: self.caustic_vars[k].set(d)).grid(
                row=row, column=3 * col + 2, padx=(2, 8))
        caustbtns = ttk.Frame(caustf)
        caustbtns.pack(fill="x", pady=4)
        ttk.Button(caustbtns, text="Apply",
                   command=self.apply_caustics).pack(side="left", padx=4)
        self.caustics_status_var = tk.StringVar(value="")
        ttk.Label(caustf, textvariable=self.caustics_status_var,
                  justify="left").pack(anchor="w", padx=6, pady=2)
        ttk.Label(tab_water, justify="left", text=(
            "The underwater murk has its own options in the game: Options > Scripts."
        )).pack(anchor="w", padx=12, pady=4)
        self._water_read_current()

        self.logbox = tk.Text(root, height=8, state="disabled", font=("Consolas", 8))
        self.logbox.pack(fill="x", padx=8, pady=(0, 8))

        if os.path.isfile(self.profile_var.get()):
            self.load_plugins()
        self._update_cache_size()
        self._midrange_read_current()
        self._oego_read_current()
        self._show_baked_info()
        # Content-fit window: exactly what the laid-out widgets request,
        # clamped to the screen; user can still resize/maximize freely.
        # Each tab's canvas asks for its content's size, so the measurement
        # below still sees the real content; past the screen clamp the tab
        # scrolls instead of being cut off.
        root.update_idletasks()
        for canvas, content in self._scroll_pages:
            canvas.configure(width=content.winfo_reqwidth(),
                             height=content.winfo_reqheight())
        root.update_idletasks()
        fit_w = min(root.winfo_reqwidth() + int(8 * self.ui_scale),
                    int(root.winfo_screenwidth() * 0.92))
        fit_h = min(root.winfo_reqheight() + int(8 * self.ui_scale),
                    int(root.winfo_screenheight() * 0.90))
        root.geometry(f"{fit_w}x{fit_h}")
        root.minsize(min(fit_w, int(760 * self.ui_scale)), min(fit_h, int(520 * self.ui_scale)))

        if self.misplaced:
            self.status_var.set("openmw.exe not found - place the 'Distant Land Generator' folder "
                                "inside your OpenMW folder (next to openmw.exe).")

    RULE_COLOUR = "#8a8a8a"

    def _wheel_target(self, canvas, content):
        """Register a scrollable area for the wheel dispatcher."""
        self._wheel_areas[canvas] = content

    def _on_wheel(self, event):
        """Give the wheel to the innermost scrollable area under the pointer
        that actually has something to scroll. One binding for the whole app:
        bind_all is a single global slot, and two of them (the plugin list's
        and the tabs') silently replaced each other."""
        widget = event.widget
        while widget is not None:
            content = self._wheel_areas.get(widget)
            if content is not None and content.winfo_reqheight() > widget.winfo_height():
                widget.yview_scroll(-1 if event.delta > 0 else 1, "units")
                return "break"
            widget = getattr(widget, "master", None)
        return None

    def _scrollable_tab(self, nb, title):
        """Add a notebook tab whose content scrolls vertically when it does not
        fit. Returns (page, content): `page` is what the notebook holds (so
        hide/select take it), `content` is what everything packs into.

        The scrollbar appears only while it is needed, and the wheel is bound
        while the pointer is over this tab so it scrolls the tab being read
        rather than whichever was last touched."""
        page = ttk.Frame(nb)
        nb.add(page, text=title)
        style = ttk.Style(nb)
        canvas = tk.Canvas(page, highlightthickness=0, borderwidth=0,
                           background=style.lookup("TFrame", "background") or None)
        bar = ttk.Scrollbar(page, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=bar.set)
        canvas.pack(side="left", fill="both", expand=True)
        content = ttk.Frame(canvas)
        window = canvas.create_window((0, 0), window=content, anchor="nw")

        def refit(_event=None):
            canvas.itemconfigure(window, width=canvas.winfo_width())
            canvas.configure(scrollregion=canvas.bbox("all"))
            needed = content.winfo_reqheight() > canvas.winfo_height()
            # winfo_manager(), not winfo_ismapped(): mapping lags the packing
            # by a frame, and on a freshly raised tab that lag left the bar
            # packed on content that already fitted
            packed = bar.winfo_manager() == "pack"
            if needed and not packed:
                bar.pack(side="right", fill="y")
            elif not needed and packed:
                bar.pack_forget()
                canvas.yview_moveto(0)

        content.bind("<Configure>", refit)
        canvas.bind("<Configure>", refit)

        self._wheel_target(canvas, content)
        self._scroll_pages.append((canvas, content))
        return page, content

    def _section(self, parent, title, expand=False):
        """A titled group: bold heading, a rule, then the content frame.
        Returns the content frame, so a caller uses it exactly as it used the
        LabelFrame it replaces. The space ABOVE a heading is much larger than
        the space below it, so each heading reads as belonging to the box that
        follows it rather than to the section above."""
        fill = "both" if expand else "x"
        wrap = ttk.Frame(parent)
        wrap.pack(fill=fill, expand=expand, padx=8,
                  pady=(int(14 * self.ui_scale), 0))
        ttk.Label(wrap, text=title, style="Heading.TLabel").pack(anchor="w")
        tk.Frame(wrap, height=max(2, int(2 * self.ui_scale)),
                 bg=self.RULE_COLOUR).pack(fill="x", pady=(3, 7))
        body = ttk.Frame(wrap)
        body.pack(fill=fill, expand=expand, pady=(0, int(8 * self.ui_scale)))
        return body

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

    # ---------- fog tab
    FOG_AW_START_RE = re.compile(rb"^(const float mgeAWFogStart\s*=\s*)([0-9.]+)(\s*;)", re.M)
    FOG_AW_END_RE = re.compile(rb"^(const float mgeAWFogEnd\s*=\s*)([0-9.]+)(\s*;)", re.M)

    def _fog_shader_path(self):
        return os.path.join(os.path.dirname(self.engine_exe), "resources",
                            "shaders", "compatibility", "mge_fog.glsl")

    def _fog_read_shader(self):
        # Redux Plus startup: the installed shader is the truth, not state
        try:
            with open(self._fog_shader_path(), "rb") as f:
                data = f.read()
        except OSError:
            return
        m1 = self.FOG_AW_START_RE.search(data)
        m2 = self.FOG_AW_END_RE.search(data)
        if m1 and m2:
            self.fog_start_var.set(m1.group(2).decode().rstrip("0").rstrip(".") or "0")
            self.fog_end_var.set(m2.group(2).decode().rstrip("0").rstrip(".") or "0")

    def _fog_hint(self):
        # show the viewing distance in the same unit so the numbers relate
        try:
            for sp in self._settings_paths():
                with open(sp, "r", encoding="utf-8", errors="replace") as f:
                    m = re.search(r"viewing distance\s*=\s*([0-9.]+)", f.read())
                if m:
                    cells = float(m.group(1)) / 8192.0
                    return (f"Your current viewing distance is {float(m.group(1)):.0f} units "
                            f"= {cells:.1f} cells. 'Fully fogged at' beyond that is invisible; "
                            "raise the viewing distance in the game's options to match.")
        except OSError:
            pass
        return ""

    def apply_fog(self, target):
        try:
            start = float(self.fog_start_var.get())
            end = float(self.fog_end_var.get())
        except ValueError:
            messagebox.showerror("Error", "Fog distances must be numbers (in cells).")
            return
        if end <= start:
            messagebox.showerror("Error", "'Fully fogged at' must be farther than 'Clear air up to'.")
            return
        if self._game_running():
            messagebox.showwarning("Game running",
                                   "Close OpenMW first - the running game would overwrite the setting on exit.")
            return
        if target == "shader":
            # Redux Plus: rewrite the two constants in the installed
            # mge_fog.glsl (exact-once, byte-preserving - the water-tab
            # pattern). Stock scene shaders cannot read new settings keys.
            path = self._fog_shader_path()
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                messagebox.showerror("Error", "Installed fog shader not found:" + chr(10) + path)
                return
            new = data
            for rx, val in ((self.FOG_AW_START_RE, self.fog_start_var.get().strip()),
                            (self.FOG_AW_END_RE, self.fog_end_var.get().strip())):
                txt = val if "." in val else val + ".0"
                new, n = rx.subn(rb"\g<1>" + txt.encode() + rb"\g<3>", new)
                if n != 1:
                    messagebox.showerror(
                        "Error",
                        "A fog constant was not found exactly once in" + chr(10) + path
                        + chr(10) + "The shader pack is older than this app; update the pack first.")
                    return
            if new != data:
                with open(path, "wb") as f:
                    f.write(new)
            self.state["mge fog start cells"] = self.fog_start_var.get().strip()
            self.state["mge fog end cells"] = self.fog_end_var.get().strip()
            save_state(self.state)
            # the fog model the constants depend on is stock settings keys:
            # written to every settings.cfg the app knows
            self._write_settings_pairs(b"[Fog]", list(self.FOG_MODEL_PAIRS))
            self.fog_hint_var.set(self._fog_hint())
            self._log(f"fog constants written to the installed mge_fog.glsl: clear to {start} "
                      f"cells, fully fogged at {end} cells; fog model keys set (takes effect next game start)")
            return
        if target == "mo2":
            where = "MO2 profile"
            pdir = self._mo2_profiles_dir()
            if not self.state.get("mo2_dir") or not pdir or not self.mo2_profile_var.get():
                messagebox.showerror("Error", "Set the Mod Organizer 2 path (and pick a profile) "
                                              "on the Paths tab first.")
                return
            cfg = os.path.join(pdir, self.mo2_profile_var.get(), "settings.cfg")
        else:
            where = "OpenMW default"
            cfg = os.path.join(os.path.expanduser("~"), "Documents", "My Games", "OpenMW", "settings.cfg")
        if not os.path.isfile(cfg):
            messagebox.showerror("Error", f"No settings.cfg found for the {where} location.")
            return
        pairs = [(b"mge fog start cells", self.fog_start_var.get().strip()),
                 (b"mge fog end cells", self.fog_end_var.get().strip())]
        if hasattr(self, "uwfog_start_var"):
            try:
                uws, uwe = float(self.uwfog_start_var.get()), float(self.uwfog_end_var.get())
            except ValueError:
                messagebox.showerror("Error", "Underwater fog distances must be numbers (in cells).")
                return
            if uwe <= uws:
                messagebox.showerror("Error", "Underwater 'fully fogged at' must be farther than 'clear water up to'.")
                return
            pairs += [(b"mge underwater fog start cells", self.uwfog_start_var.get().strip()),
                      (b"mge underwater fog end cells", self.uwfog_end_var.get().strip())]
        pairs += list(self.FOG_MODEL_PAIRS)
        self._write_settings_pairs(b"[Fog]", pairs, paths=[cfg])
        self.state["mge fog start cells"] = self.fog_start_var.get().strip()
        self.state["mge fog end cells"] = self.fog_end_var.get().strip()
        if hasattr(self, "uwfog_start_var"):
            self.state["mge underwater fog start cells"] = self.uwfog_start_var.get().strip()
            self.state["mge underwater fog end cells"] = self.uwfog_end_var.get().strip()
        save_state(self.state)
        self.fog_hint_var.set(self._fog_hint())
        self._log(f"fog updated in {where} settings.cfg: clear to {start} cells, "
                  f"fully fogged at {end} cells (takes effect next game start)")

    # The fog model the envelope depends on: the MGE fog path is exponential
    # + radial with sky blending, and distant fog would replace the fog range
    # the shaders read. Stock keys, both tiers.
    FOG_MODEL_PAIRS = ((b"exponential fog", "true"), (b"radial fog", "true"),
                       (b"sky blending", "true"), (b"use distant fog", "false"))

    # The [Shaders] keys with no in-game control (quality + map auto-use):
    # the reference values every acceptance sitting ran on.
    GENERAL_LIGHTING_PAIRS = ((b"antialias alpha test", "true"), (b"soft particles", "true"),
                              (b"weather particle occlusion", "true"),
                              (b"apply lighting to environment maps", "true"))
    # The [Shadows] constants with no in-game control.
    GENERAL_SHADOWS_PAIRS = ((b"number of shadow maps", "3"), (b"shadow fade start", "0.9"),
                             (b"normal offset distance", "8.0"), (b"polygon offset factor", "2"),
                             (b"compute scene bounds", "bounds"))

    def apply_general_lighting(self):
        if self._game_running():
            messagebox.showwarning("Game running",
                                   "Close OpenMW first - the running game would overwrite the settings on exit.")
            return
        self._write_settings_pairs(b"[Shaders]", list(self.GENERAL_LIGHTING_PAIRS))
        self.general_lighting_status_var.set("General lighting settings written - take effect next game start.")
        self._log("general lighting settings written: "
                  + ", ".join(k.decode() + " = " + v for k, v in self.GENERAL_LIGHTING_PAIRS))

    def apply_general_shadows(self):
        if self._game_running():
            messagebox.showwarning("Game running",
                                   "Close OpenMW first - the running game would overwrite the settings on exit.")
            return
        self._write_settings_pairs(b"[Shadows]", list(self.GENERAL_SHADOWS_PAIRS))
        self.general_shadows_status_var.set("General shadows settings written - take effect next game start.")
        self._log("general shadows settings written: "
                  + ", ".join(k.decode() + " = " + v for k, v in self.GENERAL_SHADOWS_PAIRS))

    # ---------- lighting tab
    LIGHT_PRESETS = {
        # constant, linear, quadratic (Use* flags follow from non-zero values)
        "linear": ("0.33", "3.0", "0"),
        "quadratic": ("0.382", "0", "2.619"),
    }

    def _light_cfg_paths(self):
        docs = os.path.join(os.path.expanduser("~"), "Documents", "My Games", "OpenMW", "openmw.cfg")
        return [p for p in (self.profile_var.get(), docs) if os.path.isfile(p)]

    def _light_match_preset(self):
        cur = tuple(self.light_vars[k].get().strip() for k in ("constant", "linear", "quadratic"))
        for name, preset in self.LIGHT_PRESETS.items():
            try:
                if all(abs(float(c or 0) - float(p)) < 1e-6 for c, p in zip(cur, preset)):
                    return name
            except ValueError:
                pass
        return ""

    def _light_preset(self):
        preset = self.LIGHT_PRESETS.get(self.light_model_var.get())
        if not preset:
            return
        for key, val in zip(("constant", "linear", "quadratic"), preset):
            self.light_vars[key].set(val)

    def _light_read_current(self):
        paths = self._light_cfg_paths()
        if not paths:
            return
        try:
            with open(paths[0], "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            return
        def grab(key, default):
            m = re.search(r"^fallback=LightAttenuation_" + key + r",([0-9.]+)", text, re.M)
            return m.group(1) if m else default
        use_lin = grab("UseLinear", "1") != "0"
        use_quad = grab("UseQuadratic", "0") != "0"
        self.light_vars["constant"].set(grab("ConstantValue", "0.33"))
        self.light_vars["linear"].set(grab("LinearValue", "3.0") if use_lin else "0")
        self.light_vars["quadratic"].set(grab("QuadraticValue", "0") if use_quad else "0")
        self.light_model_var.set(self._light_match_preset())

    def _light_field_default(self, key):
        preset = self.LIGHT_PRESETS.get(self.light_model_var.get()) or self.LIGHT_PRESETS["quadratic"]
        self.light_vars[key].set(dict(zip(("constant", "linear", "quadratic"), preset))[key])

    def _pick_openmw(self):
        path = filedialog.askopenfilename(title="Locate openmw.exe",
                                          filetypes=[("openmw.exe", "openmw.exe")])
        if not path:
            return
        if os.path.basename(path).lower() != "openmw.exe":
            messagebox.showerror("Error", "Select openmw.exe itself - that is how the install is identified.")
            return
        self.engine_exe = path
        self.engine_var.set(path)
        self.misplaced = False
        self.state["engine_exe"] = path
        save_state(self.state)

    def _pick_mo2(self):
        path = filedialog.askopenfilename(title="Locate ModOrganizer.exe",
                                          filetypes=[("ModOrganizer.exe", "ModOrganizer.exe")])
        if not path:
            return
        if os.path.basename(path).lower() != "modorganizer.exe":
            messagebox.showerror("Error", "Select ModOrganizer.exe itself - that is how the MO2 "
                                          "install is identified.")
            return
        self.state["mo2_dir"] = os.path.dirname(path)
        self.mo2_var.set(self.state["mo2_dir"])
        save_state(self.state)
        self._mo2_refresh_profiles()

    def _resolve_profile_cfg(self):
        # Single rule, no manual override: MO2 profile's openmw.cfg when MO2
        # is configured, else the OpenMW default location. The resolved path
        # is shown read-only on the Paths tab.
        pdir = self._mo2_profiles_dir()
        cfg = None
        if self.state.get("mo2_dir") and pdir and self.mo2_profile_var.get():
            cand = os.path.join(pdir, self.mo2_profile_var.get(), "openmw.cfg")
            if os.path.isfile(cand):
                cfg = cand
        if not cfg:
            cfg = os.path.join(os.path.expanduser("~"), "Documents", "My Games", "OpenMW", "openmw.cfg")
        self.profile_var.set(cfg)
        self.state["profile_cfg"] = cfg
        save_state(self.state)
        if hasattr(self, "resolved_var"):
            self.resolved_var.set(cfg)
        if hasattr(self, "log_path_vars"):
            self._refresh_log_paths(cfg)
        return cfg

    def _refresh_log_paths(self, cfg):
        docs = os.path.join(os.path.expanduser("~"), "Documents", "My Games", "OpenMW")
        userdir = os.path.expanduser("~")
        mo2dir = os.path.dirname(cfg) if self.state.get("mo2_dir") else ""
        for var, val in zip(self.log_path_vars, (docs, userdir, mo2dir, mo2dir)):
            var.set(val)

    def _open_folder(self, path):
        if path and os.path.isdir(path):
            os.startfile(path)

    def _read_hdr_chain(self):
        # engine default is false (stock OpenMW behaviour); on only when set
        paths = self._settings_paths()
        if not paths:
            return False
        with open(paths[0], "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                if ln.split("=")[0].strip() == "hdr chain":
                    return ln.split("=", 1)[1].strip().lower() == "true"
        return False

    def _apply_hdr_chain(self):
        val = "true" if self.hdr_chain_var.get() else "false"
        self._write_settings_pairs(b"[Post Processing]", [(b"hdr chain", val)])
        self._log(f"hdr chain = {val} written - takes effect next game start.")

    # ---------- shadows (cloud fade): rewrites one define in the installed
    # shader, preserving the rest of the file byte-for-byte (the fog tab's
    # old constant-rewrite pattern). A settings.cfg key cannot carry this:
    # scene shaders cannot read new settings on a stock (Redux Plus) engine,
    # and the fade itself runs on both tiers.
    SHADOWFADE_RE = re.compile(
        rb"^(#define MGE_CLOUD_SHADOW_FADE_FLOOR )([0-9.]+)", re.M)

    def _shadowfade_shader_path(self):
        return os.path.join(os.path.dirname(self.engine_exe), "resources",
                            "shaders", "lib", "light", "lighting_util.glsl")

    def _shadowfade_read_current(self):
        try:
            with open(self._shadowfade_shader_path(), "rb") as f:
                m = self.SHADOWFADE_RE.search(f.read())
        except OSError:
            m = None
        if not m:
            self.shadowfade_status_var.set(
                "Option line not found in the installed shaders - the shader pack is\n"
                "older than this app; update the shader pack first.")
            return False
        val = float(m.group(2))
        self.shadowfade_var.set(val < 0.995)
        self.shadowfade_status_var.set("")     # the checkbox already says this
        return True

    def apply_shadowfade(self):
        if self._game_running():
            messagebox.showwarning("Game running",
                                   "Close OpenMW first - shaders are read at startup only.")
            return
        path = self._shadowfade_shader_path()
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            messagebox.showerror("Error", "Installed shader not found:" + chr(10) + path)
            return
        val = b"0.25" if self.shadowfade_var.get() else b"1.0"
        new, n = self.SHADOWFADE_RE.subn(rb"\g<1>" + val, data)
        if n != 1:
            messagebox.showerror(
                "Error",
                "The option line was not found exactly once in" + chr(10) + path
                + chr(10) + "The shader pack is older than this app; update the pack first.")
            return
        if new != data:
            with open(path, "wb") as f:
                f.write(new)
        self._shadowfade_read_current()
        self._log("cloud shadow fade "
                  + ("ON (MGE XE)" if val == b"0.25" else "OFF (vanilla-strength)")
                  + " written to the installed lighting_util.glsl "
                  + "(takes effect next game start)")

    # ---------- water tab: water-shader switches and caustics constants.
    # Rewrites option lines in the installed water shader, byte-preserving
    # everything else (the cloud-shadow-fade pattern). Regexes anchor on the
    # exact names; a pack older than this app fails loudly, never silently.
    WATER_SWITCH_RES = {
        "SHAPES": re.compile(rb"^(#define MGE_WATER_WAVE_SHAPES\s+)([01])", re.M),
        "RAYMARCH": re.compile(rb"^(#define MGE_WATER_WAVE_RAYMARCH\s+)([01])", re.M),
        "DISPLACE": re.compile(rb"^(#define MGE_WATER_DISPLACE\s+)([01])", re.M),
        "FOAM": re.compile(rb"^(#define MGE_WATER_FOAM\s+)([01])", re.M),
        "CAUSTICS": re.compile(rb"^(#define MGE_WATER_CAUSTICS\s+)([01])", re.M),
    }
    CAUSTIC_KEYS = ("INTENSITY", "SCALE", "SPEED", "SOFTNESS", "MAX_DIST")

    @staticmethod
    def _caustic_re(key):
        return re.compile(rb"^(const float MGE_CAUSTIC_" + key.encode()
                          + rb"\s*=\s*)([0-9.]+)(\s*;)", re.M)

    def _water_shader_path(self):
        return os.path.join(os.path.dirname(self.engine_exe), "resources",
                            "shaders", "compatibility", "mge_water_data.glsl")

    def _water_disp_ui(self, parent):
        # Full build only: the RP app has no patched engine to serve
            ttk.Checkbutton(parent,
                            text="Displaced wave geometry",
                            variable=self.water_disp_var).pack(anchor="w", padx=6, pady=2)
            ttk.Label(parent, justify="left", text=(
                "On = real 3D waves (OpenMGE XE Full exclusive),\nOff = waves imitation by shading of a flat surface"
            )).pack(anchor="w", padx=6, pady=2)

    def _water_read_current(self):
        try:
            with open(self._water_shader_path(), "rb") as f:
                data = f.read()
        except OSError:
            data = b""
        vals = {}
        for name, rx in self.WATER_SWITCH_RES.items():
            m = rx.search(data)
            if not m:
                self.water_status_var.set(
                    "Option lines not found in the installed water shader - the\n"
                    "shader pack is older than this app; update the pack first.")
                self.caustics_status_var.set("")
                return False
            vals[name] = m.group(2) == b"1"
        self.water_waves_var.set(vals["SHAPES"] and vals["RAYMARCH"])
        self.water_foam_var.set(vals["FOAM"])
        self.water_disp_var.set(vals["DISPLACE"])
        self.caustics_on_var.set(vals["CAUSTICS"])
        for key in self.CAUSTIC_KEYS:
            m = self._caustic_re(key).search(data)
            if m:
                self.caustic_vars[key].set(m.group(2).decode())
        # no "current install" line: the checkboxes above already hold these
        self.water_status_var.set("")
        self.caustics_status_var.set("")
        return True

    def _water_rewrite(self, subs):
        # Apply (regex, value-bytes) pairs to the installed water shader.
        # Every regex must match exactly once or nothing is written.
        path = self._water_shader_path()
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            messagebox.showerror("Error", "Installed water shader not found:\n" + path)
            return False
        new = data
        for rx, val in subs:
            repl = rb"\g<1>" + val + (rb"\g<3>" if rx.groups >= 3 else b"")
            new, n = rx.subn(repl, new)
            if n != 1:
                messagebox.showerror(
                    "Error",
                    "An option line was not found exactly once in\n" + path
                    + "\nThe shader pack is older than this app; update the pack first.")
                return False
        if new != data:
            with open(path, "wb") as f:
                f.write(new)
        return True

    def apply_water_waves(self):
        if self._game_running():
            messagebox.showwarning("Game running",
                                   "Close OpenMW first - shaders are read at startup only.")
            return
        waves = self.water_waves_var.get()
        disp = self.water_disp_var.get() if TIER != "redux-plus" else False
        if disp and not waves:
            messagebox.showerror("Error",
                                 "Displaced wave geometry needs the wave shapes on -\n"
                                 "tick the wave shapes box as well.")
            return
        def onoff(b):
            return b"1" if b else b"0"
        subs = [
            (self.WATER_SWITCH_RES["SHAPES"], onoff(waves)),
            (self.WATER_SWITCH_RES["RAYMARCH"], onoff(waves)),
            (self.WATER_SWITCH_RES["FOAM"], onoff(self.water_foam_var.get())),
        ]
        if TIER != "redux-plus":
            subs.append((self.WATER_SWITCH_RES["DISPLACE"], onoff(disp)))
        if not self._water_rewrite(subs):
            return
        if TIER != "redux-plus":
            # the engine half of displaced geometry: the settings.cfg key the
            # patched exe reads at load (a stock exe has no reader for it)
            self._write_settings_pairs(b"[Water]",
                                       [(b"displaced wave geometry",
                                         "true" if disp else "false")])
        self._water_read_current()
        msg = ("water: waves " + ("ON" if waves else "OFF")
               + ", foam " + ("ON" if self.water_foam_var.get() else "OFF"))
        if TIER != "redux-plus":
            msg += (", displaced geometry " + ("ON" if disp else "OFF")
                    + " written to the installed mge_water_data.glsl + settings.cfg")
        else:
            msg += " written to the installed mge_water_data.glsl"
        self._log(msg + " (takes effect next game start)")

    def apply_caustics(self):
        if self._game_running():
            messagebox.showwarning("Game running",
                                   "Close OpenMW first - shaders are read at startup only.")
            return
        subs = [(self.WATER_SWITCH_RES["CAUSTICS"],
                 b"1" if self.caustics_on_var.get() else b"0")]
        for key in self.CAUSTIC_KEYS:
            raw = self.caustic_vars[key].get().strip()
            try:
                val = float(raw)
            except ValueError:
                messagebox.showerror("Error", "Caustic values must be numbers "
                                     + "(check " + key.lower() + ").")
                return
            if val < 0:
                messagebox.showerror("Error", "Caustic values cannot be negative.")
                return
            txt = "%g" % val
            if "." not in txt and "e" not in txt:
                txt += ".0"   # keep the shader literal a float
            subs.append((self._caustic_re(key), txt.encode()))
        if not self._water_rewrite(subs):
            return
        self._water_read_current()
        self._log("caustics " + ("ON" if self.caustics_on_var.get() else "OFF")
                  + " with " + ", ".join(k.lower() + "=" + self.caustic_vars[k].get()
                                         for k in self.CAUSTIC_KEYS)
                  + " written to the installed mge_water_data.glsl "
                  + "(takes effect next game start)")

    def _migrate_legacy_profile_cfg(self):
        # Pre-Paths-tab states carried only profile_cfg; if it points inside
        # an MO2 profiles tree, adopt that MO2 install + profile so the
        # derived-only model reproduces the old behavior exactly.
        if self.state.get("mo2_dir"):
            return
        legacy = self.state.get("profile_cfg") or ""
        parts = os.path.normpath(legacy).split(os.sep)
        if "profiles" in parts[:-2]:
            i = parts.index("profiles")
            mo2root = os.sep.join(parts[:i])
            if os.path.isfile(os.path.join(mo2root, "ModOrganizer.exe")):
                self.state["mo2_dir"] = mo2root
                self.state["mo2_profile"] = parts[i + 1]
                save_state(self.state)

    # ------------------------------------------------------------------ Redux: the water depth atlas
    # The Redux tier's [Fog] block: the stock engine's distant fog ON with a fixed range. The fog pass reads the frame
    # the engine already fogged, undoes that fog per pixel from the live range and re-fogs with MGE XE's law; the
    # water's reflected land carries the engine's fog at its true mirrored distance, which the pass undoes there. A
    # range that swings with the weather (distant fog off) breaks that, and a weather with fog depth 0 gives an
    # infinite range that switches the reflection correction off. The package's settings fragment carries the same
    # ten keys; build_packages holds this tuple equal to it.
    REDUX_FOG_PAIRS = ((b"exponential fog", "true"), (b"radial fog", "true"),
                       (b"sky blending", "false"), (b"use distant fog", "true"),
                       (b"distant land fog start", "12288"), (b"distant land fog end", "36864"),
                       (b"distant interior fog start", "0"), (b"distant interior fog end", "81920"),
                       (b"distant underwater fog start", "-4096"), (b"distant underwater fog end", "2457.6"))

    def _build_redux_fog_tab(self, tab):
        f = self._section(tab, "Engine fog for the Redux fog pass")
        ttk.Label(f, justify="left", text=(
            "The fog pass works on the frame the engine has already fogged: it removes the engine's distant fog from\n"
            "every pixel and re-fogs it with MGE XE's law, on the water's reflections too. For that the engine's fog\n"
            "range must be fixed and known. These ten [Fog] keys set it (the same block the package's settings\n"
            "fragment carries); the fog's density and colours themselves are the pass's own, dialled in F2."
        )).pack(anchor="w", padx=6, pady=2)
        ttk.Label(f, justify="left", foreground="#555", text="\n".join(
            "    " + k.decode() + " = " + v for k, v in self.REDUX_FOG_PAIRS)).pack(anchor="w", padx=6, pady=2)
        self.rfog_status_var = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.rfog_status_var, justify="left").pack(anchor="w", padx=6, pady=2)
        row = ttk.Frame(f)
        row.pack(fill="x", padx=4, pady=4)
        ttk.Button(row, text="Update OpenMW settings.cfg",
                   command=lambda: self.apply_redux_fog("default")).pack(side="left", padx=4)
        ttk.Button(row, text="Update MO2 settings.cfg",
                   command=lambda: self.apply_redux_fog("mo2")).pack(side="left", padx=4)
        ttk.Button(row, text="Check", command=self._redux_fog_read_current).pack(side="left", padx=4)
        ttk.Label(tab, justify="left", text=(
            "Takes effect next game start. Close OpenMW before updating - the running game writes its own settings on exit."
        )).pack(anchor="w", padx=12, pady=4)
        # the Paths tab (profile_var) is built after this tab; read once the window is up, like the depth tab
        self.root.after(400, self._redux_fog_read_current)

    def _redux_fog_target(self, target):
        """The settings.cfg a button aims at: (label, path) or (label, None) with the error already shown."""
        if target == "mo2":
            where = "MO2 profile"
            pdir = self._mo2_profiles_dir()
            if not self.state.get("mo2_dir") or not pdir or not self.mo2_profile_var.get():
                messagebox.showerror("Error", "Set the Mod Organizer 2 path (and pick a profile) "
                                              "on the Paths tab first.")
                return where, None
            cfg = os.path.join(pdir, self.mo2_profile_var.get(), "settings.cfg")
        else:
            where = "OpenMW default"
            cfg = os.path.join(os.path.expanduser("~"), "Documents", "My Games", "OpenMW", "settings.cfg")
        if not os.path.isfile(cfg):
            messagebox.showerror("Error", f"No settings.cfg found for the {where} location.")
            return where, None
        return where, cfg

    def _redux_fog_read_current(self):
        """Every settings.cfg the Paths tab implies (the profile's, then Documents): which of the ten keys differ."""
        paths = self._settings_paths()
        if not paths:
            self.rfog_status_var.set("No settings.cfg found - set the openmw.cfg location on the Paths tab.")
            return
        want = {k.decode(): v for k, v in self.REDUX_FOG_PAIRS}
        lines = []
        for sp in paths:
            have = {}
            section = ""
            with open(sp, "r", encoding="utf-8", errors="replace") as fh:
                for ln in fh:
                    s = ln.strip()
                    if s.startswith("[") and s.endswith("]"):
                        section = s
                    elif section == "[Fog]" and "=" in s:
                        k, v = s.split("=", 1)
                        have[k.strip()] = v.strip()
            diff = [k for k, v in want.items() if have.get(k) != v]
            if not diff:
                lines.append(f"{sp}: all ten keys at the Redux values.")
            else:
                shown = ", ".join(f"{k} = {have.get(k, '(absent)')}" for k in diff[:4])
                more = f" and {len(diff) - 4} more" if len(diff) > 4 else ""
                lines.append(f"{sp}: {len(diff)} of ten keys differ - {shown}{more}.")
        self.rfog_status_var.set("\n".join(lines))

    def apply_redux_fog(self, target):
        if self._game_running():
            messagebox.showwarning("Game running",
                                   "Close OpenMW first - the running game would overwrite the settings on exit.")
            return
        where, cfg = self._redux_fog_target(target)
        if not cfg:
            return
        self._write_settings_pairs(b"[Fog]", list(self.REDUX_FOG_PAIRS), paths=[cfg])
        self._log(f"Redux [Fog] block written to the {where} settings.cfg ({cfg}) - takes effect next game start.")
        self._redux_fog_read_current()

    def _build_depth_tab(self, tab):
        f = self._section(tab, "Distant land reflections")
        ttk.Label(f, justify="left", text=(
            "Distant land reflections can either rely on real-time depth calculations or the pre-baked atlas of the\n"
            "terrain under the water (toggleable in the F2 menu in the \"MGE_fog_volumetric\" pass). The latter is less\n"
            "prone to artefacts but requires rebaking if any landmass mods are added."
        )).pack(anchor="w", padx=6, pady=2)
        self.depth_status_var = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.depth_status_var, justify="left").pack(anchor="w", padx=6, pady=2)
        row = ttk.Frame(f)
        row.pack(fill="x", padx=4, pady=4)
        self.depth_bake_btn = ttk.Button(row, text="Bake for my load order", command=self.bake_depth_atlas)
        self.depth_bake_btn.pack(side="left", padx=4)
        ttk.Button(row, text="Check", command=self._depth_read_current).pack(side="left", padx=4)
        self.depth_auto_var = tk.BooleanVar(value=bool(self.state.get("depth_auto_bake", True)))
        ttk.Checkbutton(f, text="Bake automatically when this app starts and the load order has changed",
                        variable=self.depth_auto_var, command=self._depth_auto_changed).pack(anchor="w", padx=6, pady=2)
        self.depth_log_var = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.depth_log_var, justify="left", foreground="#555").pack(anchor="w", padx=6, pady=2)
        self.root.after(400, self._depth_startup)

    def _depth_module(self):
        try:
            import redux_atlas
            return redux_atlas
        except ImportError as e:
            self.depth_status_var.set(f"The bake module is missing from this build ({e}).")
            return None

    def _depth_folder(self):
        ra = self._depth_module()
        cfg = self.profile_var.get()
        if not ra or not os.path.isfile(cfg):
            return None, None, None
        return ra, cfg, ra.find_data_folder(cfg)

    def _depth_read_current(self):
        ra, cfg, folder = self._depth_folder()
        if not ra:
            return None
        if not folder:
            self.depth_status_var.set("No OMGE XE Redux folder in the load order of " + cfg)
            return None
        have = ra.current_fingerprint(folder)
        live = ra.fingerprint(cfg)
        n = len(ra.content_files(cfg))
        if have is None:
            state = "the SHIPPED atlas (never baked here)"
        elif have == live:
            state = "baked for THIS load order - up to date"
        else:
            state = "baked for a DIFFERENT load order - bake again"
        self.depth_status_var.set(f"Atlas in {folder}\n{state}; {n} plugins with land in the current load order.")
        return have != live

    def _depth_auto_changed(self):
        self.state["depth_auto_bake"] = bool(self.depth_auto_var.get())
        save_state(self.state)

    def _depth_startup(self):
        stale = self._depth_read_current()
        if stale and self.depth_auto_var.get():
            self.bake_depth_atlas(auto=True)

    def bake_depth_atlas(self, auto=False):
        ra, cfg, folder = self._depth_folder()
        if not ra or not folder:
            self._depth_read_current()
            return
        if self._game_running():
            messagebox.showwarning("Game running", "Close OpenMW first - the atlas is read at game start only.")
            return
        self.depth_bake_btn.state(["disabled"])
        self.depth_log_var.set("baking..." + (" (the load order changed since the last bake)" if auto else ""))
        lines = []

        def log(s):
            lines.append(s)
            self.root.after(0, lambda: self.depth_log_var.set("\n".join(lines[-4:])))

        def work():
            try:
                meta = ra.bake_atlas(cfg, folder, log=log)
                msg = f"done in {meta['seconds']} s: {meta['tiles']} coastal cells, atlas {meta['atlas_size']} px"
            except Exception as e:  # shown, never swallowed
                msg = f"bake FAILED: {e}"
            self.root.after(0, lambda: (self.depth_log_var.set(msg), self.depth_bake_btn.state(["!disabled"]),
                                        self._depth_read_current()))
        threading.Thread(target=work, daemon=True).start()

    def _mo2_profiles_dir(self):
        # Portable MO2 keeps profiles beside the exe; non-portable instances
        # keep them under %localappdata%/ModOrganizer/<instance>/profiles.
        d = self.state.get("mo2_dir")
        if d:
            p = os.path.join(d, "profiles")
            if os.path.isdir(p):
                return p
        base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "ModOrganizer")
        if os.path.isdir(base):
            for inst in sorted(os.listdir(base)):
                p = os.path.join(base, inst, "profiles")
                if os.path.isdir(p):
                    return p
        return None

    def _mo2_refresh_profiles(self, initial=False):
        pdir = self._mo2_profiles_dir()
        names = sorted(n for n in os.listdir(pdir) if os.path.isdir(os.path.join(pdir, n))) if pdir else []
        self.mo2_profile_box["values"] = names
        if not names:
            return
        current = self.mo2_profile_var.get()
        if current not in names:
            # keep whatever profile the current cfg path points into, else first
            for n in names:
                if os.path.normpath(os.path.join(pdir, n)) in os.path.normpath(self.profile_var.get()):
                    current = n
                    break
            else:
                current = names[0]
            self.mo2_profile_var.set(current)
        if not initial:
            self._mo2_profile_chosen()

    def _mo2_profile_chosen(self):
        pdir = self._mo2_profiles_dir()
        name = self.mo2_profile_var.get()
        if not pdir or not name:
            return
        cfg = os.path.join(pdir, name, "openmw.cfg")
        if not os.path.isfile(cfg):
            messagebox.showwarning("No openmw.cfg", f"Profile '{name}' has no openmw.cfg "
                                   "(is it an OpenMW-player profile?)")
            return
        self.state["mo2_profile"] = name
        save_state(self.state)
        self._resolve_profile_cfg()
        self.load_plugins()

    def apply_light(self, target):
        try:
            con = float(self.light_vars["constant"].get())
            lin = float(self.light_vars["linear"].get())
            quad = float(self.light_vars["quadratic"].get())
        except ValueError:
            messagebox.showerror("Error", "Lighting coefficients must be numbers.")
            return
        if con <= 0 and lin <= 0 and quad <= 0:
            messagebox.showerror("Error", "At least one coefficient must be positive, or every "
                                          "light becomes infinitely bright.")
            return
        if self._game_running():
            messagebox.showwarning("Game running",
                                   "Close OpenMW first - these are read at startup only.")
            return
        if target == "mo2":
            where = "MO2 profile"
            pdir = self._mo2_profiles_dir()
            if not self.state.get("mo2_dir") or not pdir or not self.mo2_profile_var.get():
                messagebox.showerror("Error", "Set the Mod Organizer 2 path (and pick a profile) "
                                              "on the Paths tab first.")
                return
            cfg = os.path.join(pdir, self.mo2_profile_var.get(), "openmw.cfg")
            cfgs = [cfg] if os.path.isfile(cfg) else []
        else:
            docs = os.path.join(os.path.expanduser("~"), "Documents", "My Games", "OpenMW", "openmw.cfg")
            cfgs = [docs] if os.path.isfile(docs) else []
            where = "OpenMW default location"
        if not cfgs:
            messagebox.showerror("Error", f"No openmw.cfg found for the {where}.")
            return
        pairs = [
            ("LightAttenuation_UseConstant", "1"),
            ("LightAttenuation_ConstantValue", self.light_vars["constant"].get().strip()),
            ("LightAttenuation_UseLinear", "1" if lin > 0 else "0"),
            ("LightAttenuation_LinearValue", self.light_vars["linear"].get().strip()),
            ("LightAttenuation_UseQuadratic", "1" if quad > 0 else "0"),
            ("LightAttenuation_QuadraticValue", self.light_vars["quadratic"].get().strip()),
        ]
        self._write_fallback_pairs(cfgs, b"LightAttenuation_", pairs)
        model = self.light_model_var.get() or "custom"
        self.light_status_var.set(f"Updated {where} openmw.cfg ({model}): constant {con}, "
                                  f"linear {lin}, quadratic {quad} - takes effect next game start.")
        self._log(f"lighting applied to {where} ({model}): constant={con} linear={lin} quadratic={quad}")

    # ---------- shared openmw.cfg fallback plumbing (light falloff + palette)

    @staticmethod
    def _fallback_pending(path, pairs):
        """How many of `pairs` - (full fallback key, value) - are not already
        present verbatim in `path`. Line-exact, so a value that is a prefix of
        another cannot match."""
        try:
            with open(path, "rb") as f:
                have = {ln.strip() for ln in f.read().splitlines()}
        except OSError:
            return len(pairs)
        return sum(1 for key, value in pairs
                   if (b"fallback=" + key.encode() + b"," + value.encode()) not in have)

    def _write_fallback_pairs(self, cfgs, group, pairs):
        """Exact-key writer for `fallback=<key>,<value>` lines, `pairs` holding
        FULL keys: rewrite in place when the key is there, else insert beside
        the first line of the same `group` (a key prefix, used only to keep
        related lines together), else append. The file's own line endings are
        kept, and a file that already matches is not rewritten."""
        for path in cfgs:
            with open(path, "rb") as f:
                raw = f.read()
            eol = b"\r\n" if raw.count(b"\r\n") > raw.count(b"\n") // 2 else b"\n"
            lines = raw.split(eol)
            before = list(lines)
            for key, value in pairs:
                target = b"fallback=" + key.encode() + b","
                val = target + value.encode()
                for i, ln in enumerate(lines):
                    if ln.startswith(target):
                        lines[i] = val
                        break
                else:
                    for i, ln in enumerate(lines):
                        if ln.startswith(b"fallback=" + group):
                            lines.insert(i, val)
                            break
                    else:
                        lines.append(val)
            if lines != before:
                self._backup_config(path)
                with open(path, "wb") as f:
                    f.write(eol.join(lines))

    # ---------- weather palette

    # The MGE XE / MGG weather palette. not taste: the stock-exe sky
    # classifier in mge_fog.glsl hardcodes four of these as anchors
    # (Clear fog/sky day, Cloudy fog/sky day) and reports zero
    # confidence for a palette that does not land on its segments, so
    # a user on the vanilla palette silently runs the estimator's
    # fallback table. Ashstorm and Blight have no engine default at
    # all - absent keys read as 0.0. Written verbatim from the
    # reference profile; 190 lines, 10 weathers x 19 keys.
    WEATHER_PALETTE = (
        ("Weather_Ashstorm_Sky_Day_Color", "124,073,058"),
        ("Weather_Ashstorm_Sky_Night_Color", "020,021,022"),
        ("Weather_Ashstorm_Sky_Sunrise_Color", "091,056,051"),
        ("Weather_Ashstorm_Sky_Sunset_Color", "106,055,040"),
        ("Weather_Ashstorm_Fog_Day_Color", "124,073,058"),
        ("Weather_Ashstorm_Fog_Night_Color", "020,021,022"),
        ("Weather_Ashstorm_Fog_Sunrise_Color", "091,056,051"),
        ("Weather_Ashstorm_Fog_Sunset_Color", "106,055,040"),
        ("Weather_Ashstorm_Ambient_Day_Color", "075,049,041"),
        ("Weather_Ashstorm_Ambient_Night_Color", "036,042,049"),
        ("Weather_Ashstorm_Ambient_Sunrise_Color", "054,042,037"),
        ("Weather_Ashstorm_Ambient_Sunset_Color", "048,039,035"),
        ("Weather_Ashstorm_Sun_Day_Color", "228,139,114"),
        ("Weather_Ashstorm_Sun_Night_Color", "054,066,074"),
        ("Weather_Ashstorm_Sun_Sunrise_Color", "184,091,071"),
        ("Weather_Ashstorm_Sun_Sunset_Color", "185,086,057"),
        ("Weather_Ashstorm_Sun_Disc_Sunset_Color", "128,128,128"),
        ("Weather_Blight_Sky_Day_Color", "087,037,037"),
        ("Weather_Blight_Sky_Night_Color", "044,014,014"),
        ("Weather_Blight_Sky_Sunrise_Color", "090,035,035"),
        ("Weather_Blight_Sky_Sunset_Color", "092,033,033"),
        ("Weather_Blight_Fog_Day_Color", "110,042,034"),
        ("Weather_Blight_Fog_Night_Color", "044,014,014"),
        ("Weather_Blight_Fog_Sunrise_Color", "090,035,035"),
        ("Weather_Blight_Fog_Sunset_Color", "092,033,033"),
        ("Weather_Blight_Ambient_Day_Color", "072,057,056"),
        ("Weather_Blight_Ambient_Night_Color", "056,058,062"),
        ("Weather_Blight_Ambient_Sunrise_Color", "061,040,040"),
        ("Weather_Blight_Ambient_Sunset_Color", "061,040,040"),
        ("Weather_Blight_Sun_Day_Color", "185,112,106"),
        ("Weather_Blight_Sun_Night_Color", "061,091,143"),
        ("Weather_Blight_Sun_Sunrise_Color", "180,078,078"),
        ("Weather_Blight_Sun_Sunset_Color", "180,078,078"),
        ("Weather_Blight_Sun_Disc_Sunset_Color", "128,128,128"),
        ("Weather_Blizzard_Sky_Day_Color", "126,132,139"),
        ("Weather_Blizzard_Sky_Night_Color", "027,029,031"),
        ("Weather_Blizzard_Sky_Sunrise_Color", "091,099,106"),
        ("Weather_Blizzard_Sky_Sunset_Color", "108,115,121"),
        ("Weather_Blizzard_Fog_Day_Color", "127,132,137"),
        ("Weather_Blizzard_Fog_Night_Color", "021,024,028"),
        ("Weather_Blizzard_Fog_Sunrise_Color", "091,099,106"),
        ("Weather_Blizzard_Fog_Sunset_Color", "108,115,121"),
        ("Weather_Blizzard_Ambient_Day_Color", "093,096,105"),
        ("Weather_Blizzard_Ambient_Night_Color", "053,062,070"),
        ("Weather_Blizzard_Ambient_Sunrise_Color", "084,088,092"),
        ("Weather_Blizzard_Ambient_Sunset_Color", "083,077,075"),
        ("Weather_Blizzard_Sun_Day_Color", "163,169,183"),
        ("Weather_Blizzard_Sun_Night_Color", "057,066,074"),
        ("Weather_Blizzard_Sun_Sunrise_Color", "114,128,146"),
        ("Weather_Blizzard_Sun_Sunset_Color", "106,114,136"),
        ("Weather_Blizzard_Sun_Disc_Sunset_Color", "128,128,128"),
        ("Weather_Clear_Sky_Day_Color", "134,135,137"),
        ("Weather_Clear_Sky_Night_Color", "009,010,011"),
        ("Weather_Clear_Sky_Sunrise_Color", "132,139,147"),
        ("Weather_Clear_Sky_Sunset_Color", "084,087,094"),
        ("Weather_Clear_Fog_Day_Color", "048,097,141"),
        ("Weather_Clear_Fog_Night_Color", "009,010,011"),
        ("Weather_Clear_Fog_Sunrise_Color", "255,189,157"),
        ("Weather_Clear_Fog_Sunset_Color", "255,189,157"),
        ("Weather_Clear_Ambient_Day_Color", "141,139,159"),
        ("Weather_Clear_Ambient_Night_Color", "027,030,037"),
        ("Weather_Clear_Ambient_Sunrise_Color", "047,066,096"),
        ("Weather_Clear_Ambient_Sunset_Color", "068,075,096"),
        ("Weather_Clear_Sun_Day_Color", "255,244,216"),
        ("Weather_Clear_Sun_Night_Color", "057,064,093"),
        ("Weather_Clear_Sun_Sunrise_Color", "242,159,119"),
        ("Weather_Clear_Sun_Sunset_Color", "255,114,079"),
        ("Weather_Clear_Sun_Disc_Sunset_Color", "255,189,157"),
        ("Weather_Cloudy_Sky_Day_Color", "148,158,175"),
        ("Weather_Cloudy_Sky_Night_Color", "009,010,011"),
        ("Weather_Cloudy_Sky_Sunrise_Color", "145,155,160"),
        ("Weather_Cloudy_Sky_Sunset_Color", "111,114,159"),
        ("Weather_Cloudy_Fog_Day_Color", "200,196,187"),
        ("Weather_Cloudy_Fog_Night_Color", "009,010,011"),
        ("Weather_Cloudy_Fog_Sunrise_Color", "255,207,149"),
        ("Weather_Cloudy_Fog_Sunset_Color", "255,155,106"),
        ("Weather_Cloudy_Ambient_Day_Color", "146,143,158"),
        ("Weather_Cloudy_Ambient_Night_Color", "012,015,021"),
        ("Weather_Cloudy_Ambient_Sunrise_Color", "066,074,087"),
        ("Weather_Cloudy_Ambient_Sunset_Color", "071,080,092"),
        ("Weather_Cloudy_Sun_Day_Color", "255,236,221"),
        ("Weather_Cloudy_Sun_Night_Color", "026,029,037"),
        ("Weather_Cloudy_Sun_Sunrise_Color", "241,177,099"),
        ("Weather_Cloudy_Sun_Sunset_Color", "255,089,000"),
        ("Weather_Cloudy_Sun_Disc_Sunset_Color", "255,202,179"),
        ("Weather_Clear_Land_Fog_Day_Depth", "0.69"),
        ("Weather_Clear_Land_Fog_Night_Depth", "0.69"),
        ("Weather_Cloudy_Land_Fog_Day_Depth", "0.72"),
        ("Weather_Cloudy_Land_Fog_Night_Depth", "0.72"),
        ("Weather_Foggy_Land_Fog_Day_Depth", "1.0"),
        ("Weather_Foggy_Land_Fog_Night_Depth", "1.9"),
        ("Weather_Overcast_Land_Fog_Day_Depth", "0.70"),
        ("Weather_Overcast_Land_Fog_Night_Depth", "0.70"),
        ("Weather_Rain_Land_Fog_Day_Depth", "0.8"),
        ("Weather_Rain_Land_Fog_Night_Depth", "0.8"),
        ("Weather_Thunderstorm_Land_Fog_Day_Depth", "1.0"),
        ("Weather_Thunderstorm_Land_Fog_Night_Depth", "1.15"),
        ("Weather_Ashstorm_Land_Fog_Day_Depth", "1.1"),
        ("Weather_Ashstorm_Land_Fog_Night_Depth", "1.2"),
        ("Weather_Blight_Land_Fog_Day_Depth", "1.1"),
        ("Weather_Blight_Land_Fog_Night_Depth", "1.2"),
        ("Weather_Snow_Land_Fog_Day_Depth", "1.0"),
        ("Weather_Snow_Land_Fog_Night_Depth", "1.2"),
        ("Weather_Blizzard_Land_Fog_Day_Depth", "2.8"),
        ("Weather_Blizzard_Land_Fog_Night_Depth", "3.0"),
        ("Weather_Foggy_Sky_Day_Color", "231,241,247"),
        ("Weather_Foggy_Sky_Night_Color", "018,023,028"),
        ("Weather_Foggy_Sky_Sunrise_Color", "197,190,180"),
        ("Weather_Foggy_Sky_Sunset_Color", "142,159,176"),
        ("Weather_Foggy_Fog_Day_Color", "165,185,197"),
        ("Weather_Foggy_Fog_Night_Color", "022,024,025"),
        ("Weather_Foggy_Fog_Sunrise_Color", "173,164,148"),
        ("Weather_Foggy_Fog_Sunset_Color", "113,135,157"),
        ("Weather_Foggy_Ambient_Day_Color", "092,109,120"),
        ("Weather_Foggy_Ambient_Night_Color", "021,022,024"),
        ("Weather_Foggy_Ambient_Sunrise_Color", "048,043,037"),
        ("Weather_Foggy_Ambient_Sunset_Color", "029,053,076"),
        ("Weather_Foggy_Sun_Day_Color", "111,131,151"),
        ("Weather_Foggy_Sun_Night_Color", "030,033,036"),
        ("Weather_Foggy_Sun_Sunrise_Color", "177,162,137"),
        ("Weather_Foggy_Sun_Sunset_Color", "125,157,189"),
        ("Weather_Foggy_Sun_Disc_Sunset_Color", "223,223,223"),
        ("Weather_Overcast_Sky_Day_Color", "143,146,149"),
        ("Weather_Overcast_Sky_Night_Color", "019,022,025"),
        ("Weather_Overcast_Sky_Sunrise_Color", "097,098,099"),
        ("Weather_Overcast_Sky_Sunset_Color", "108,115,121"),
        ("Weather_Overcast_Fog_Day_Color", "155,167,179"),
        ("Weather_Overcast_Fog_Night_Color", "019,022,025"),
        ("Weather_Overcast_Fog_Sunrise_Color", "095,098,101"),
        ("Weather_Overcast_Fog_Sunset_Color", "108,115,121"),
        ("Weather_Overcast_Ambient_Day_Color", "093,096,105"),
        ("Weather_Overcast_Ambient_Night_Color", "018,019,021"),
        ("Weather_Overcast_Ambient_Sunrise_Color", "084,088,092"),
        ("Weather_Overcast_Ambient_Sunset_Color", "083,077,075"),
        ("Weather_Overcast_Sun_Day_Color", "163,169,183"),
        ("Weather_Overcast_Sun_Night_Color", "001,003,011"),
        ("Weather_Overcast_Sun_Sunrise_Color", "087,125,163"),
        ("Weather_Overcast_Sun_Sunset_Color", "085,103,157"),
        ("Weather_Overcast_Sun_Disc_Sunset_Color", "128,128,128"),
        ("Weather_Rain_Sky_Day_Color", "116,120,122"),
        ("Weather_Rain_Sky_Night_Color", "018,019,020"),
        ("Weather_Rain_Sky_Sunrise_Color", "071,074,075"),
        ("Weather_Rain_Sky_Sunset_Color", "073,073,073"),
        ("Weather_Rain_Fog_Day_Color", "104,122,131"),
        ("Weather_Rain_Fog_Night_Color", "024,025,026"),
        ("Weather_Rain_Fog_Sunrise_Color", "071,074,075"),
        ("Weather_Rain_Fog_Sunset_Color", "073,073,073"),
        ("Weather_Rain_Ambient_Day_Color", "105,110,113"),
        ("Weather_Rain_Ambient_Night_Color", "015,015,017"),
        ("Weather_Rain_Ambient_Sunrise_Color", "097,090,088"),
        ("Weather_Rain_Ambient_Sunset_Color", "088,097,097"),
        ("Weather_Rain_Sun_Day_Color", "149,157,170"),
        ("Weather_Rain_Sun_Night_Color", "009,009,010"),
        ("Weather_Rain_Sun_Sunrise_Color", "131,122,120"),
        ("Weather_Rain_Sun_Sunset_Color", "120,126,131"),
        ("Weather_Rain_Sun_Disc_Sunset_Color", "128,128,128"),
        ("Weather_Snow_Sky_Day_Color", "153,158,166"),
        ("Weather_Snow_Sky_Night_Color", "031,035,039"),
        ("Weather_Snow_Sky_Sunrise_Color", "106,091,091"),
        ("Weather_Snow_Sky_Sunset_Color", "096,115,134"),
        ("Weather_Snow_Fog_Day_Color", "153,158,166"),
        ("Weather_Snow_Fog_Night_Color", "031,035,039"),
        ("Weather_Snow_Fog_Sunrise_Color", "106,091,091"),
        ("Weather_Snow_Fog_Sunset_Color", "096,115,134"),
        ("Weather_Snow_Ambient_Day_Color", "093,096,105"),
        ("Weather_Snow_Ambient_Night_Color", "049,058,068"),
        ("Weather_Snow_Ambient_Sunrise_Color", "092,084,084"),
        ("Weather_Snow_Ambient_Sunset_Color", "070,079,087"),
        ("Weather_Snow_Sun_Day_Color", "163,169,183"),
        ("Weather_Snow_Sun_Night_Color", "055,066,077"),
        ("Weather_Snow_Sun_Sunrise_Color", "141,109,109"),
        ("Weather_Snow_Sun_Sunset_Color", "101,121,141"),
        ("Weather_Snow_Sun_Disc_Sunset_Color", "128,128,128"),
        ("Weather_Thunderstorm_Sky_Day_Color", "100,104,109"),
        ("Weather_Thunderstorm_Sky_Night_Color", "019,020,022"),
        ("Weather_Thunderstorm_Sky_Sunrise_Color", "036,036,037"),
        ("Weather_Thunderstorm_Sky_Sunset_Color", "035,036,039"),
        ("Weather_Thunderstorm_Fog_Day_Color", "096,103,106"),
        ("Weather_Thunderstorm_Fog_Night_Color", "019,020,022"),
        ("Weather_Thunderstorm_Fog_Sunrise_Color", "072,074,081"),
        ("Weather_Thunderstorm_Fog_Sunset_Color", "070,074,085"),
        ("Weather_Thunderstorm_Ambient_Day_Color", "076,076,076"),
        ("Weather_Thunderstorm_Ambient_Night_Color", "018,019,021"),
        ("Weather_Thunderstorm_Ambient_Sunrise_Color", "054,054,054"),
        ("Weather_Thunderstorm_Ambient_Sunset_Color", "054,054,054"),
        ("Weather_Thunderstorm_Sun_Day_Color", "138,144,155"),
        ("Weather_Thunderstorm_Sun_Night_Color", "015,019,026"),
        ("Weather_Thunderstorm_Sun_Sunrise_Color", "098,099,105"),
        ("Weather_Thunderstorm_Sun_Sunset_Color", "096,101,117"),
        ("Weather_Thunderstorm_Sun_Disc_Sunset_Color", "128,128,128"),
    )

    def _palette_read_current(self):
        cfg = self.profile_var.get()
        if not os.path.isfile(cfg):
            self.palette_status_var.set("")
            return
        pending = self._fallback_pending(cfg, self.WEATHER_PALETTE)
        self.palette_status_var.set(
            "MGG weather palette already applied." if pending == 0 else
            "MGG weather palette not applied yet.")

    def apply_palette(self):
        if self._game_running():
            messagebox.showwarning("Game running",
                                   "Close OpenMW first - these are read at startup only.")
            return
        cfgs = self._light_cfg_paths()
        if not cfgs:
            messagebox.showerror("Error", "No openmw.cfg found. Set the profile on the "
                                          "Paths tab first.")
            return
        pending = self._fallback_pending(cfgs[0], self.WEATHER_PALETTE)
        self._write_fallback_pairs(cfgs, b"Weather_", self.WEATHER_PALETTE)
        self.palette_status_var.set(
            "MGG weather palette already applied." if pending == 0 else
            "MGG weather palette applied - takes effect next game start.")
        self._log("weather palette applied to " + ", ".join(cfgs)
                  + f": {pending} of {len(self.WEATHER_PALETTE)} lines written")
        self._palette_read_current()

    # ---------- shadow detail and distance (stock keys - both tiers)

    def _shadow_detail_read_current(self):
        paths = self._settings_paths()
        text = ""
        if paths:
            try:
                with open(paths[0], "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                pass
        for key, var in self.shadow_detail_vars.items():
            m = re.search("^" + re.escape(key) + r"\s*=\s*(\S+)", text, re.M)
            var.set(m.group(1) if m else SHADOW_DEFAULTS[key])

    def apply_shadow_detail(self, target):
        # (key, parser, low, high, message) - one loop, so a new control does
        # not add another exit from this method
        checks = (
            ("shadow map resolution", int, 256, 8192,
             "Shadow map size must be a whole number between 256 and 8192."),
            ("maximum shadow map distance", float, 0, 1e6,
             "Shadow distance must be 0 (no limit) or a positive number."),
            ("split point uniform logarithmic ratio", float, 0.0, 1.0,
             "Detail distribution must be between 0 and 1."),
        )
        values = {}
        for key, parse, low, high, msg in checks:
            try:
                values[key] = parse(self.shadow_detail_vars[key].get())
            except ValueError:
                messagebox.showerror("Error", msg)
                return
            if not low <= values[key] <= high:
                messagebox.showerror("Error", msg)
                return
        res = values["shadow map resolution"]
        dist = values["maximum shadow map distance"]
        split = values["split point uniform logarithmic ratio"]
        if self._game_running():
            messagebox.showwarning("Game running",
                                   "Close OpenMW first - these are read at startup only.")
            return
        if target == "mo2":
            where = "MO2 profile"
            pdir = self._mo2_profiles_dir()
            if not self.state.get("mo2_dir") or not pdir or not self.mo2_profile_var.get():
                messagebox.showerror("Error", "Set the Mod Organizer 2 path (and pick a profile) "
                                              "on the Paths tab first.")
                return
            cfg = os.path.join(pdir, self.mo2_profile_var.get(), "settings.cfg")
        else:
            where = "OpenMW default location"
            cfg = os.path.join(os.path.expanduser("~"), "Documents", "My Games",
                               "OpenMW", "settings.cfg")
        if not os.path.isfile(cfg):
            messagebox.showerror("Error", f"No settings.cfg found for the {where}.")
            return
        pairs = [(k.encode(), v.get().strip()) for k, v in self.shadow_detail_vars.items()]
        self._write_settings_pairs(b"[Shadows]", pairs, paths=[cfg])
        self.shadow_detail_status_var.set(
            f"Updated {where} settings.cfg - takes effect next game start.")
        self._log(f"shadow detail applied to {where}: size {res}, distance {dist}, "
                  f"distribution {split}")

    # ---------- distant chunk read threads (patched engine only)

    def _threads_read_current(self):
        paths = self._settings_paths()
        if not paths:
            return
        try:
            with open(paths[0], "r", encoding="utf-8", errors="replace") as f:
                m = re.search(r"^object paging read threads\s*=\s*(\d+)", f.read(), re.M)
            if m:
                self.threads_var.set(m.group(1))
        except OSError:
            pass

    def apply_threads(self):
        try:
            n = int(self.threads_var.get())
            if not 1 <= n <= 8:
                raise ValueError
        except ValueError:
            messagebox.showerror("Error", "Read threads must be a whole number from 1 to 8 "
                                          "(default 4).")
            return
        if self._game_running():
            messagebox.showwarning("Game running", "Close OpenMW first - read at startup only.")
            return
        # both settings files, like the other distant-land keys: generation and
        # gameplay read the same distant-land config
        self._write_settings_pairs(b"[Terrain]", [(b"object paging read threads", str(n))])
        self._log(f"distant chunk read threads applied to all settings files: {n} "
                  "(takes effect next game start)")

    OEGO_BOOL_KEYS = ("occlusion culling", "occlusion culling terrain",
                      "occlusion culling statics", "occlusion debug overlay", "soft shadows")
    OEGO_DEFAULTS = {"occlusion culling": True, "occlusion culling terrain": True,
                     "occlusion culling statics": True, "occlusion debug overlay": False,
                     "soft shadows": False, "shadow update interval": "1"}

    def _oego_read_current(self):
        # current values from the resolved settings.cfg (engine defaults
        # where the key is absent)
        paths = self._settings_paths()
        text = ""
        if paths:
            try:
                with open(paths[0], "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                pass
        for key in self.OEGO_BOOL_KEYS:
            m = re.search("^" + re.escape(key) + "\\s*=\\s*(\\S+)", text, re.M)
            val = (m.group(1).lower() == "true") if m else self.OEGO_DEFAULTS[key]
            self.oego_vars[key].set(val)
        m = re.search("^occlusion test margin\\s*=\\s*([0-9.]+)", text, re.M)
        self.oego_vars["occlusion test margin"].set(m.group(1) if m else "2.0")
        m = re.search("^shadow update interval\\s*=\\s*(\\d+)", text, re.M)
        self.oego_vars["shadow update interval"].set(m.group(1) if m else "1")

    def apply_oego(self, target):
        try:
            interval = int(self.oego_vars["shadow update interval"].get())
            if interval < 1:
                raise ValueError
        except ValueError:
            messagebox.showerror("Error", "Shadow update interval must be a whole number >= 1.")
            return
        try:
            margin = float(self.oego_vars["occlusion test margin"].get())
            if not 0.0 <= margin <= 16.0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Error", "Occlusion safety margin must be a number from 0 to 16.")
            return
        if self._game_running():
            messagebox.showwarning("Game running", "Close OpenMW first - these are read at startup only.")
            return
        if target == "mo2":
            where = "MO2 profile"
            pdir = self._mo2_profiles_dir()
            if not self.state.get("mo2_dir") or not pdir or not self.mo2_profile_var.get():
                messagebox.showerror("Error", "Set the Mod Organizer 2 path (and pick a profile) "
                                              "on the Paths tab first.")
                return
            cfg = os.path.join(pdir, self.mo2_profile_var.get(), "settings.cfg")
        else:
            where = "OpenMW default"
            cfg = os.path.join(os.path.expanduser("~"), "Documents", "My Games", "OpenMW", "settings.cfg")
        if not os.path.isfile(cfg):
            messagebox.showerror("Error", f"No settings.cfg found for the {where} location.")
            return
        cam_pairs = [(k.encode(), "true" if self.oego_vars[k].get() else "false")
                     for k in self.OEGO_BOOL_KEYS if not k.startswith("soft")]
        cam_pairs.append((b"occlusion test margin", self.oego_vars["occlusion test margin"].get().strip()))
        sh_pairs = [(b"soft shadows", "true" if self.oego_vars["soft shadows"].get() else "false"),
                    (b"shadow update interval", str(interval))]
        self._write_settings_pairs(b"[Camera]", cam_pairs, paths=[cfg])
        self._write_settings_pairs(b"[Shadows]", sh_pairs, paths=[cfg])
        self.oego_status_var.set(f"Updated {where} settings.cfg - takes effect next game start.")
        self._log(f"OEGO updated in {where} settings.cfg: "
                  + ", ".join(f"{k}={self.oego_vars[k].get()}" for k in self.OEGO_BOOL_KEYS)
                  + f", occlusion test margin={margin}, shadow update interval={interval}")

    def _midrange_read_current(self):
        paths = self._settings_paths()
        if not paths:
            return
        try:
            with open(paths[0], "r", encoding="utf-8", errors="replace") as f:
                m = re.search("^object paging min size" + chr(92) + "s*=" + chr(92) + "s*([0-9.]+)",
                              f.read(), re.M)
            if m:
                self.midrange_var.set(m.group(1))
        except OSError:
            pass

    def apply_midrange(self):
        try:
            v = float(self.midrange_var.get())
            if not 0.0 < v <= 1.0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Error", "Mid-range cutoff must be a number between 0 and 1 "
                                          "(OpenMW default 0.01).")
            return
        if self._game_running():
            messagebox.showwarning("Game running", "Close OpenMW first - read at startup only.")
            return
        # written to both settings files like the class settings: the mid
        # band must look the same however the game is launched
        self._write_settings_pairs(b"[Terrain]", [(b"object paging min size",
                                                   self.midrange_var.get().strip())])
        self._log(f"mid-range cutoff applied to all settings files: {v} "
                  "(takes effect next game start)")

    def _update_cache_size(self):
        cache = os.path.join(TOOL_DIR, "distant-land-cache")
        total = 0
        for dirpath, _, files in os.walk(cache):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(dirpath, f))
                except OSError:
                    pass
        if total >= 1024**3:
            self.cache_size_var.set(f"cache on disk: {total / 1024**3:.1f} GB")
        elif total > 0:
            self.cache_size_var.set(f"cache on disk: {total / 1024**2:.0f} MB")
        else:
            self.cache_size_var.set("cache on disk: empty")

    def flush_cache(self):
        cache = os.path.join(TOOL_DIR, "distant-land-cache")
        if not os.path.isdir(cache) or not os.listdir(cache):
            messagebox.showinfo("Flush cache", "The distant land cache is already empty.")
            return
        if self._game_running():
            messagebox.showwarning("Game running", "Close OpenMW first - it holds cache files open.")
            return
        n = sum(len(files) for _, _, files in os.walk(cache))
        if not messagebox.askyesno("Flush cache",
                                   f"Delete the entire distant land cache ({n} files)?\n"
                                   "The game will have no distant land until you regenerate."):
            return
        for entry in os.listdir(cache):
            path = os.path.join(cache, entry)
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                try:
                    os.remove(path)
                except OSError:
                    pass
        left = sum(len(files) for _, _, files in os.walk(cache))
        self._log(f"cache flushed ({n - left} files deleted"
                  + (f", {left} could not be removed" if left else "") + ")")
        self._update_cache_size()
        self._show_baked_info()

    def _game_running(self):
        try:
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq openmw.exe", "/NH"],
                                 capture_output=True, text=True, timeout=10).stdout
        except OSError:
            out = ""
        return "openmw.exe" in out

    def _backup_config(self, path):
        """Copy `path` into the backup folder the first time this launch
        changes it. Keeps the newest BACKUP_KEEP files across all configs;
        a failure here is reported but never blocks the user's change."""
        target = os.path.abspath(path)
        if target in self._backed_up or not os.path.isfile(target):
            return
        self._backed_up.add(target)
        try:
            os.makedirs(BACKUP_DIR, exist_ok=True)
            # the parent folder disambiguates the MO2 profile copy from the
            # Documents one, which share a file name
            label = os.path.basename(os.path.dirname(target)) or "root"
            name = "%s__%s__%s" % (time.strftime("%Y-%m-%d_%H%M%S"),
                                   re.sub(r"[^A-Za-z0-9._-]+", "-", label),
                                   os.path.basename(target))
            shutil.copy2(target, os.path.join(BACKUP_DIR, name))
            kept = sorted((os.path.join(BACKUP_DIR, f) for f in os.listdir(BACKUP_DIR)),
                          key=os.path.getmtime)
            for old in kept[:-BACKUP_KEEP]:
                os.remove(old)
            self._log("backed up %s to %s (keeping the newest %d)"
                      % (os.path.basename(target), BACKUP_DIR, BACKUP_KEEP))
        except OSError as exc:
            self._log("could not write a config backup for %s: %s" % (target, exc))

    def _write_settings_pairs(self, section, pairs, paths=None):
        # exact-key writer under the given [Section]; default: both real
        # settings files (distant-land sync needs generation and gameplay to
        # agree), or an explicit target list (fog tab's per-target buttons)
        for sp in (paths if paths is not None else self._settings_paths()):
            self._backup_config(sp)
            with open(sp, "rb") as f:
                raw = f.read()
            eol = b"\r\n" if raw.count(b"\r\n") > raw.count(b"\n") // 2 else b"\n"
            lines = raw.split(eol)
            for key, value in pairs:
                val = key + b" = " + value.encode()
                for i, ln in enumerate(lines):
                    if ln.split(b"=")[0].strip() == key:
                        lines[i] = val
                        break
                else:
                    for i, ln in enumerate(lines):
                        if ln.strip() == section:
                            lines.insert(i + 1, val)
                            break
                    else:
                        lines += [section, val]
            with open(sp, "wb") as f:
                f.write(eol.join(lines))

    # ---------- in-game distant land toggle
    CACHE_KEY = "object paging disk cache dir"
    DISTANT_TERRAIN_PAIRS = ((b"distant terrain", "true"), (b"object paging min size", "0.01"),
                             (b"object paging active grid", "false"),
                             (b"object paging landmark size", "300"),
                             (b"object paging cache compression", "true"))
    PRELOAD_PAIRS = ((b"preload num threads", "4"), (b"preload distance", "3000"),
                     (b"cache expiry delay", "600"), (b"preload cell cache min", "24"),
                     (b"preload cell cache max", "48"))

    def _settings_paths(self):
        profile = os.path.join(os.path.dirname(self.profile_var.get()), "settings.cfg")
        docs = os.path.join(os.path.expanduser("~"), "Documents", "My Games", "OpenMW", "settings.cfg")
        paths = []
        for p in (profile, docs):
            if os.path.isfile(p) and p not in paths:
                paths.append(p)
        return paths

    def _read_ingame_toggle(self):
        paths = self._settings_paths()
        if not paths:
            return False
        with open(paths[0], "r", encoding="utf-8", errors="replace") as f:
            return self.CACHE_KEY in f.read()

    # Engine defaults (settings-default.cfg / defaults.bin), MGE XE-like:
    # near = small statics to fog range, far = medium statics twice that,
    # very far = landmarks to the horizon.
    # the reference rings: 3 and 6 cells, landmarks to 60000
    CLASS_DEFAULTS = {
        "min size near": "150", "end near": "24576",
        "min size far": "400", "end far": "49152",
        "min size very far": "1000", "end very far": "60000",
    }

    def _save_class(self, key, var):
        v = var.get().strip()
        if v:
            self.state[key] = v
            save_state(self.state)

    def _sync_settings_to_game(self):
        # Write the chosen class settings into the real game settings.cfg
        # files. The engine's save-load refresh recomputes state hashes from
        # these same keys, so generation and gameplay must agree or every
        # supercell looks stale on every load.
        pairs = [(("distant statics " + key).encode(), var.get().strip())
                 for key, var in self.class_vars.items() if var.get().strip()]
        # Generation does not force-enable distant land in-game; the
        # cache-dir key (the enable switch) is only written when the user
        # has ticked the toggle. Fresh installs stay stock until they opt in.
        if self.toggle_var.get():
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
        # the cache lives inside the app's folder: everything the app produces
        # travels with it, and each engine's app instance owns its own cache
        cache_dir = os.path.join(TOOL_DIR, "distant-land-cache")
        if enable:
            # distant statics only exist under the engine's own distant
            # terrain (the quad-tree world that owns object paging), so
            # enabling in-game also switches that on, with the paging and
            # cell-preload values the reference setup runs. Disabling leaves
            # them: distant terrain is stock OpenMW's own feature.
            self._write_settings_pairs(b"[Terrain]", list(self.DISTANT_TERRAIN_PAIRS))
            self._write_settings_pairs(b"[Cells]", list(self.PRELOAD_PAIRS))
        changed = []
        for p in self._settings_paths():
            self._backup_config(p)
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
        # the cache dir must match gameplay), override only the window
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

        # The cache always lives in the folder of the app instance that runs
        # the generation. Generate forces the scratch config to this app's
        # cache and syncs the game settings to match; whichever engine's app
        # you bake from owns the result.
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
        # Generation runs through the standalone tool, which has no game
        # boot, window or frame clock. It must sit beside the engine exe
        # (it shares the engine's DLLs); the app ships a bundled copy and
        # installs or updates it there automatically.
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
        # Liveness is judged by the log advancing over time (size delta),
        # never by the process merely existing: a deadlocked engine holds
        # its RAM and its log forever. If the log freezes for 90s the GUI
        # reports it plainly instead of sitting on "Engine starting...".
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
            # No size projection: per-point cost falls roughly 3x over the
            # run, so linear extrapolation from early points overestimates
            # badly. Report only facts: bytes written, and a warning when
            # the drive is low.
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
        self._update_cache_size()
        # Plain-language verdict from the log content; the numeric exit code
        # (0 = ended normally) goes to the log pane only.
        completed = False
        disk_failed = False
        try:
            logpath = os.path.join(self.scratch, "config", "openmw-distantlandtool.log")
            with open(logpath, "r", encoding="utf-8", errors="replace") as f:
                logtext = f.read()
            completed = "Distant land generation complete" in logtext
            disk_failed = "Distant land generation FAILED" in logtext
            # A pre-mge-exact tool silently ignores --distant-statics and
            # runs the retired streaming bake instead, filling the cache
            # with the wrong format. The supercell mode always logs its
            # kickoff line; its absence means the tool is stale.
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
            if self.toggle_var.get():
                self.status_var.set("Generation COMPLETE - the whole world is baked. "
                                    "You can close this tool and play.")
            else:
                self.status_var.set("Generation COMPLETE - but distant land is currently OFF "
                                    "in-game. Tick 'Distant land enabled in-game' to activate it.")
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


def _enable_dpi_awareness():
    # Opt out of Windows dpi virtualization (which just blurs the whole
    # window at >100% scaling); with this, Tk sees the true dpi and the
    # sizing code above scales the layout crisply instead.
    try:
        import ctypes
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "OpenMW.GraphicsExtender")
        except (AttributeError, OSError):
            pass
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def main():
    _enable_dpi_awareness()
    if "--bake-atlas" in sys.argv:
        # headless: python openmw_graphics_extender.pyw --bake-atlas <openmw.cfg> <data folder>
        # (the gate simulations/check_ogx_atlas_bake.py compares this to the repo's bake byte for byte)
        i = sys.argv.index("--bake-atlas")
        cfg, out = sys.argv[i + 1], sys.argv[i + 2]
        import redux_atlas
        meta = redux_atlas.bake_atlas(cfg, out, log=print, keep_backup="--no-backup" not in sys.argv)
        print(json.dumps({k: meta[k] for k in ("tiles", "atlas_size", "fingerprint", "seconds")}))
        return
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
