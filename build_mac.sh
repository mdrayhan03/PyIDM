#!/usr/bin/env bash
set -euo pipefail

APP_NAME="PyIDM"
DMG_OUT="Output/PyIDM-macOS.dmg"
HAS_CREATE_DMG=true

if ! command -v create-dmg >/dev/null 2>&1; then
    HAS_CREATE_DMG=false
    echo "Warning: 'create-dmg' is not installed."
    echo "Install it with: brew install create-dmg"
    echo "Continuing with PyInstaller build only (will skip .dmg packaging)..."
fi

echo "==> Building macOS .app bundle with PyInstaller..."
poetry run pyinstaller pyidm.spec --clean --noconfirm

if [ "$HAS_CREATE_DMG" = true ]; then
    mkdir -p Output
    rm -f "$DMG_OUT"

    echo "==> Packaging $DMG_OUT..."
    create-dmg \
      --volname "PyIDM Manager" \
      --volicon "assets/icon.icns" \
      --window-size 600 400 \
      --icon-size 100 \
      --icon "${APP_NAME}.app" 175 190 \
      --app-drop-link 425 190 \
      "$DMG_OUT" \
      "dist/${APP_NAME}.app"

    echo "==> Done: $DMG_OUT"
else
    echo "==> Done: dist/${APP_NAME}.app (skipped .dmg because create-dmg is not installed)"
fi