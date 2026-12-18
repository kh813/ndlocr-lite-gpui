#!/usr/bin/env bash
set -euo pipefail

# Build release GPUI binary and create a macOS .app bundle (or Linux binary)
# alongside `venv/` in the target output directory.
#
# Usage:
#   ./scripts/build_bundle.sh [OUTPUT_DIR]
# Default OUTPUT_DIR is the repository root (so `ndlocr-lite-alt.app` sits next to `venv/`).

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
OUT_DIR="${1:-${REPO_ROOT}}"

echo "==> Building gpui-frontend (release)"
cargo build --release --manifest-path "${REPO_ROOT}/gpui-frontend/Cargo.toml"

BIN_SRC="${REPO_ROOT}/gpui-frontend/target/release/ndlocr-lite-alt"
mkdir -p "${OUT_DIR}"

if [ "$(uname -s)" = "Darwin" ]; then
  APP_BUNDLE="${OUT_DIR}/ndlocr-lite-alt.app"
  MACOS_DIR="${APP_BUNDLE}/Contents/MacOS"
  RES_DIR="${APP_BUNDLE}/Contents/Resources"

  rm -rf "${APP_BUNDLE}"
  mkdir -p "${MACOS_DIR}" "${RES_DIR}"

  cp "${BIN_SRC}" "${MACOS_DIR}/ndlocr-lite-alt"
  chmod +x "${MACOS_DIR}/ndlocr-lite-alt"

  if [ -f "${REPO_ROOT}/assets/icon.icns" ]; then
    cp "${REPO_ROOT}/assets/icon.icns" "${RES_DIR}/icon.icns"
  fi
  if [ -f "${REPO_ROOT}/LICENSE" ]; then
    cp "${REPO_ROOT}/LICENSE" "${RES_DIR}/LICENSE"
  fi
  if [ -f "${REPO_ROOT}/THIRD_PARTY_LICENSES.md" ]; then
    cp "${REPO_ROOT}/THIRD_PARTY_LICENSES.md" "${RES_DIR}/THIRD_PARTY_LICENSES.md"
  fi

  # Bundle py-bridge inside Resources so double-clicking .app can self-bootstrap venv without CLI.
  cp -R "${REPO_ROOT}/py-bridge" "${RES_DIR}/py-bridge"
  rm -rf \
    "${RES_DIR}/py-bridge/tests" \
    "${RES_DIR}/py-bridge/ndlocr_gpui_bridge/__pycache__" \
    "${RES_DIR}/py-bridge/"*.egg-info

  cat > "${APP_BUNDLE}/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>ja</string>
    <key>CFBundleDisplayName</key>
    <string>NDLOCR-Lite Alt</string>
    <key>CFBundleExecutable</key>
    <string>ndlocr-lite-alt</string>
    <key>CFBundleIconFile</key>
    <string>icon.icns</string>
    <key>CFBundleIdentifier</key>
    <string>io.github.kh813.ndlocr-lite-alt</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>NDLOCR-Lite Alt</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>0.3.11</string>
    <key>CFBundleVersion</key>
    <string>31</string>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>NSScreenCaptureUsageDescription</key>
    <string>NDLOCR-Lite Alt uses screen capture to run OCR on a selected region of your screen.</string>
</dict>
</plist>
PLIST

  # Ad-hoc sign so macOS Gatekeeper/TCC handles the local bundle cleanly
  if command -v codesign >/dev/null 2>&1; then
    codesign --force --deep --sign - "${APP_BUNDLE}" >/dev/null 2>&1 || true
  fi

  echo "==> Built macOS app bundle: ${APP_BUNDLE}"
else
  cp "${BIN_SRC}" "${OUT_DIR}/ndlocr-lite-alt"
  chmod +x "${OUT_DIR}/ndlocr-lite-alt"
  echo "==> Built Linux binary: ${OUT_DIR}/ndlocr-lite-alt"
fi
