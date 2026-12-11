#!/bin/zsh
set -euo pipefail
cd "${0:A:h}"

python3 release_check.py
release_version=$(python3 -c 'from app_version import APP_VERSION; print(APP_VERSION)')
release_rules=$(python3 -c 'from recognition_rules import RULESET_VERSION; print(RULESET_VERSION)')
release_arch=$(python3 -c 'import platform; print(platform.machine())')
release_dir="dist/releases/${release_rules}"
build_dir="build/releases/${release_rules}"
mkdir -p "$release_dir" "$build_dir"
export PYINSTALLER_CONFIG_DIR="${PWD}/${build_dir}/cache"
python3 -m PyInstaller 'APK Tool Distribution.spec' --clean --noconfirm \
  --distpath "$release_dir" --workpath "$build_dir"

ditto -c -k --sequesterRsrc --keepParent "$release_dir/APK Tool.app" \
  "$release_dir/APK-Tool-v${release_version}-${release_rules##*-}-macOS-${release_arch}.zip"
(
  cd "$release_dir"
  shasum -a 256 *.zip > SHA256SUMS.txt
)
echo "已生成分发包：$release_dir"
