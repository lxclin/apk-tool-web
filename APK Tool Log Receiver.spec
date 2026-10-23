# -*- mode: python ; coding: utf-8 -*-
a = Analysis(
    ['log_receiver_app.py'], pathex=[], binaries=[], datas=[], hiddenimports=[],
    hookspath=[], hooksconfig={}, runtime_hooks=[], excludes=[], noarchive=False, optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='APK Tool Log Receiver',
          debug=False, bootloader_ignore_signals=False, strip=False, upx=True,
          console=False, disable_windowed_traceback=False, argv_emulation=False,
          target_arch=None, codesign_identity=None, entitlements_file=None)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=True, upx_exclude=[], name='APK Tool Log Receiver')
app = BUNDLE(coll, name='APK Tool Log Receiver.app', icon=None,
             bundle_identifier='com.apktool.logreceiver')
