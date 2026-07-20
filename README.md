# OpenMW Graphics Extender

Companion app for [MGE XE lighting for OpenMW](https://github.com/Merch-Lis/openmw)
(a fork of OpenMW 0.51.0 with MGE XE atmospheric scattering, fog and
pre-generated distant land). The app generates distant land from a plugin
load order and manages the fork's fog, lighting and performance settings,
for both plain OpenMW installs and Mod Organizer 2 setups.

## Running from source

The app is a single Python file using only the standard library (tkinter):

```
python openmw_graphics_extender.pyw
```

Python 3.10+ recommended. No third-party packages required.

## Building the distributed exe

The release exe is built with PyInstaller from this exact source:

```
python -m PyInstaller --noconfirm --onedir --windowed ^
    --name "OpenMW Graphics Extender" --icon ogx.ico ^
    openmw_graphics_extender.pyw
```

## Related source

- Engine fork (the patched openmw.exe, shaders, and the
  `openmw-distantlandtool` generator the app drives —
  `apps/distantlandtool`): https://github.com/Merch-Lis/openmw
- Compare view of every engine change against stock 0.51.0:
  https://github.com/Merch-Lis/openmw/compare/base-0.51.0...mge-edition
