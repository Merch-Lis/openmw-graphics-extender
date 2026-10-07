# OpenMW Graphics Extender - building the two variants

One source (openmw_graphics_extender.pyw), two builds. The only difference
between them is the ogx_tier.txt marker the RP spec bakes into _internal;
the app reads it at startup (_detect_tier) and trims itself: Distant Land
and OEGO tabs hidden, "(Redux Plus)" title, no displaced-wave-geometry
option, and the Fog tab rewrites the mgeAWFogStart/mgeAWFogEnd constants
in the installed mge_fog.glsl instead of writing the fork's settings.cfg
keys (a stock engine cannot read those).

Build both (from _build_work; PyInstaller onedir):

    python -m PyInstaller "OpenMW Graphics Extender.spec" --distpath ../_build_dist --noconfirm
    python -m PyInstaller "OpenMW Graphics Extender RP.spec" --distpath ../_build_dist_rp --noconfirm
    python -m PyInstaller "OpenMW Graphics Extender Redux.spec" --distpath ../_build_dist_redux --noconfirm

The third variant: the marker "redux" (ogx_tier_redux/). Paths + Lighting + a Water depth
tab that bakes the Redux fog pass's depth atlas from the profile's load order through redux_atlas.py (beside the
.pyw; numpy + Pillow enter this bundle only, via the spec's hiddenimports and pathex). Headless form:
`OpenMW Graphics Extender.exe --bake-atlas <openmw.cfg> <data folder> [--no-backup]`; the knowledge repo's
simulations/check_ogx_atlas_bake.py holds it byte-identical to scripts/bake_water_depth_atlas.py.

All three are rebuilt from the one source on every change, including a change
that only the Full variant shows. The Distant Land tab must stay hidden on
Redux Plus and Redux; check it in the smoke test.

The distant land tool (openmw-distantlandtool.exe) is not part of these builds.
The app keeps a copy in its own folder and installs it beside openmw.exe on
every Generate; that copy must come from the same engine build as the
openmw.exe it sits beside (the tool refuses another build's list of settings,
and the app then reports "different versions"). The packages and the test
installs get it from the knowledge repo's build and deploy scripts.

The engine's list of settings is OGXdefaults.bin; the install's defaults.bin
is stock OpenMW's, read by OpenMW's own launcher and tools. The app asks the
engine what it can do by reading that list: it reads OGXdefaults.bin where
there is one, and defaults.bin only beside an older engine, which kept its
list there.

Ship - do not hand-copy. One command does all five locations as whole
onedir folders, with per-destination marker and hash verification:

    python scripts/deploy_ogx.py --deploy      # from the knowledge repo (scripts/)

It covers this folder (canonical Full), the Full install's copy, the
Full release package, the Redux Plus install's copy and the Redux Plus
package, and preserves each location's distant_land_generator.json.
Hand-copying is what once shipped an exe without its _internal: the
exe and _internal are one artifact set.

Smoke test after building: launch each exe; the RP window title must end
with "(Redux Plus)". History: the trimmed RP variant once existed only as
its built exe, with no source anywhere, and was lost to an exe refresh.
This repo and the marker-spec split exist so that this
cannot happen again.
