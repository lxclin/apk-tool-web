#!/bin/zsh
set -euo pipefail
cd "${0:A:h}"
python3 release_check.py
release_version=$(python3 -c 'from app_version import APP_VERSION; print(APP_VERSION)')
release_arch=$(uname -m)
python3 -m PyInstaller 'APK Tool Internal.spec' --clean --noconfirm \
  --distpath dist/log-sharing --workpath build/log-sharing/client
python3 -m PyInstaller 'APK Tool Log Receiver.spec' --clean --noconfirm \
  --distpath dist/log-sharing --workpath build/log-sharing/receiver
cp LOG_SHARING.md dist/log-sharing/使用说明.md
ditto -c -k --sequesterRsrc --keepParent \
  'dist/log-sharing/APK Tool Internal.app' \
  "dist/log-sharing/APK-Tool-Client-macOS-${release_arch}-v${release_version}.zip"
ditto -c -k --sequesterRsrc --keepParent \
  'dist/log-sharing/APK Tool Log Receiver.app' \
  "dist/log-sharing/APK-Tool-Receiver-macOS-${release_arch}-v${release_version}.zip"
shasum -a 256 dist/log-sharing/*.zip > dist/log-sharing/SHA256SUMS.txt
echo '客户端、接收端和使用说明已保存到 dist/log-sharing'
