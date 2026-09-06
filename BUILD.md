# OpenMW Graphics Extender - building the two variants

One source (openmw_graphics_extender.pyw), two builds. The ONLY difference
between them is the ogx_tier.txt marker the RP spec bakes into _internal;
the app reads it at startup (_detect_tier) and trims itself: Distant Land
and OEGO tabs hidden, "(Redux Plus)" title, no displaced-wave-geometry
option, and the Fog tab rewrites the mgeAWFogStart/mgeAWFogEnd constants
in the installed mge_fog.glsl instead of writing the fork's settings.cfg
keys (a stock engine cannot read those).

Build both (from _build_work; PyInstaller onedir):

    python -m PyInstaller "OpenMW Graphics Extender.spec" --distpath ../_build_dist --noconfirm
    python -m PyInstaller "OpenMW Graphics Extender RP.spec" --distpath ../_build_dist_rp --noconfirm

Ship - do NOT hand-copy. One command does all five locations as whole
onedir folders, with per-destination marker and hash verification:

    python scripts/deploy_ogx.py --deploy      # from the knowledge repo (scripts/)

It covers this folder (canonical Full), the Full install's copy, the
Full release package, the Redux Plus install's copy and the Redux Plus
package, and preserves each location's distant_land_generator.json.
Hand-copying is what shipped an exe without its _internal on
2026-09-05 (WFR discovery 489) - the exe and _internal are one
artifact set.

Smoke test after building: launch each exe; the RP window title must end
with "(Redux Plus)". History: the trimmed RP variant once existed only as
its built exe, with no source anywhere, and was lost to an exe refresh
(WFR discovery 422). This repo and the marker-spec split exist so that
cannot happen again.
