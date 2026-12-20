#!/usr/bin/env bash
set -euo pipefail

APP_DIR="build/PyIDM.AppDir"
OUT_FILE="Output/PyIDM-x86_64.AppImage"
HAS_APPIMAGETOOL=true

if ! command -v appimagetool >/dev/null 2>&1; then
    HAS_APPIMAGETOOL=false
    echo "Warning: 'appimagetool' is not installed."
    echo "Install it from: https://github.com/AppImage/appimagetool/releases"
    echo "Continuing with PyInstaller build only (will skip .AppImage packaging)..."
fi

echo "==> Building Linux binary with PyInstaller..."
poetry run pyinstaller pyidm.spec --clean --noconfirm

if [ "$HAS_APPIMAGETOOL" = true ]; then
    echo "==> Assembling AppDir..."
    rm -rf "$APP_DIR"
    mkdir -p "$APP_DIR/usr/bin" Output
    cp -r dist/PyIDM/* "$APP_DIR/usr/bin/"
    cp assets/icon_512.png "$APP_DIR/pyidm.png"

    cat > "$APP_DIR/AppRun" << 'EOF'
#!/usr/bin/env bash
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/bin/PyIDM" "$@"
EOF
    chmod +x "$APP_DIR/AppRun"

    cat > "$APP_DIR/PyIDM.desktop" << 'EOF'
[Desktop Entry]
Type=Application
Name=PyIDM Manager
Comment=Cross-platform multi-threaded download manager
Exec=PyIDM
Icon=pyidm
Categories=Network;Utility;
Terminal=false
EOF

    echo "==> Packaging $OUT_FILE..."
    ARCH=x86_64 appimagetool "$APP_DIR" "$OUT_FILE"

    echo "==> Done: $OUT_FILE"
else
    echo "==> Done: dist/PyIDM/ (skipped .AppImage because appimagetool is not installed)"
fi