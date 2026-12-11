# -*- mode: python ; coding: utf-8 -*-
from datetime import datetime, timezone
from pathlib import Path
import shutil

from app_version import APP_VERSION
from recognition_rules import RULESET_VERSION

adb = shutil.which('adb')
if not adb:
    raise RuntimeError('打包需要可用的 adb，以便随应用分发')

a = Analysis(
    ['main.py'], pathex=[],
    binaries=[(str(Path(adb).resolve()), 'adb')],
    datas=[('permission_public_key.pem', '.'), ('crash_rules.json', '.'),
           ('android/share-receiver/build/apk-tool-share-receiver.apk',
            'android/share-receiver/build')],
    hiddenimports=['cryptography', 'cryptography.hazmat.primitives.asymmetric.ed25519'],
    hookspath=[], hooksconfig={},
    runtime_hooks=['runtime_hooks/distribution_edition.py'],
    excludes=[], noarchive=False, optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name='APK Tool',
    debug=False, bootloader_ignore_signals=False, strip=False, upx=True,
    console=False, disable_windowed_traceback=False, argv_emulation=False,
    target_arch=None, codesign_identity=None, entitlements_file=None,
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=True,
               upx_exclude=[], name='APK Tool')
app = BUNDLE(
    coll, name='APK Tool.app', icon=None,
    bundle_identifier='com.apktool.desktop.distribution',
    version=APP_VERSION,
    info_plist={'CFBundleShortVersionString': APP_VERSION,
                'APKToolRuleset': RULESET_VERSION,
                'APKToolBuiltAt': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                'APKToolDisabledFeatures': ['cp_candidate_assignment']},
)
