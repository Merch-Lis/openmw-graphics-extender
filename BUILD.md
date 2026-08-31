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

Ship:
- Full build  -> this folder itself (the canonical tools copy), and
                 ...\Lighting + DL\release\MGE XE lighting for OpenMW\OpenMW Graphics Extender\
- RP build    -> ...\WFR\Output\MGE XE lighting Redux Plus\OpenMW Graphics Extender\
                 (verify _internal\ogx_tier.txt says redux-plus)

Smoke test after building: launch each exe; the RP window title must end
with "(Redux Plus)". History: the trimmed RP variant once existed only as
its built exe, with no source anywhere, and was lost to an exe refresh
(WFR discovery 422). This repo and the marker-spec split exist so that
cannot happen again.
