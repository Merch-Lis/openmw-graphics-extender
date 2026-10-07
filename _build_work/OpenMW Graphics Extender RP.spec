# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['..\\openmw_graphics_extender.pyw'],
    pathex=[],
    binaries=[],
    datas=[('ogx_tier_rp/ogx_tier.txt', '.'), ('../ogx.ico', '.'), ('../ogx.png', '.')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['redux_atlas', 'numpy', 'PIL'],  # the atlas bake is the Redux variant's; its imports stay out of this bundle
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='OpenMW Graphics Extender',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['D:\\Games\\Positive\\Mods\\Morrowind\\Mine\\Lighting + DL\\tools\\OpenMW Graphics Extender\\ogx.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='OpenMW Graphics Extender',
)
