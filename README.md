OpenMW Graphics Extender
========================

The companion app of [OpenMGE XE lighting](https://github.com/Merch-Lis/openmw), the MGE XE lighting fork of OpenMW 0.51.0. It generates the distant land and manages every setting of the port that has no in-game control.

It sits beside openmw.exe in the OpenMW install folder and finds the engine by location; the Paths tab takes the openmw.exe location and, for Mod Organizer 2 users, the profile whose configs it should write.

Tabs
----

- **Fog**: the MGE fog envelope (clear air up to, fully fogged at, in cells) above and below the water, and the fog model keys it depends on.
- **Lighting**: the MGG weather palette and the quadratic light falloff (openmw.cfg), the general lighting keys, the 16-bit post chain, cloud shadow fade, and the Shadows section (split ratio, map size and distance, the shadow constants).
- **Water**: weather-dependent waves, displaced wave geometry (Full build), caustics and their tuning.
- **Distant Land** (Full build): the three size classes with their minimum sizes and rings, generation per load order through the bundled `openmw-distantlandtool.exe`, the read-thread count, and the in-game toggle that also switches the engine's distant terrain on.
- **OEGO** (Full build): Kartoffels' occlusion culling and shadow reuse.
- **Paths**: openmw.exe, the Mod Organizer 2 profile, and where the game's logs and dumps are.

Every Apply button changes only the keys it names; a test harness in the project's knowledge repo presses each button against a sandbox and fails on any stray write. Before the first change to a config file in a session, a copy goes to `Config backups` beside the app.

Two builds
----------

One source, `openmw_graphics_extender.pyw`, two PyInstaller builds: the Full build for the patched engine, and a Redux Plus build (marker `ogx_tier.txt` in `_internal`) that hides what a stock engine cannot read and rewrites shader constants where the Full build writes settings keys. `BUILD.md` has the recipe.

`legacy/` keeps the standalone Distant Land Generator the app grew out of, for the record.

Requirements
------------

Windows, OpenMW 0.51.0. The distant-land tool must sit beside openmw.exe (it shares the engine's DLLs); the app installs its bundled copy there on the first Generate.

License
-------

MIT, see LICENSE. The bundled openmw-distantlandtool.exe is part of the OpenMGE XE lighting fork of OpenMW and carries OpenMW's GPL-3.0.
