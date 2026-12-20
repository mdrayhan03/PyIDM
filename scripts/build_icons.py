from pathlib import Path

from PIL import Image

ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
SOURCE_PATH = ASSETS_DIR / "icon_source.png"


def build_all():
    if not SOURCE_PATH.exists():
        raise FileNotFoundError(f"Source icon not found: {SOURCE_PATH}")

    base = Image.open(SOURCE_PATH).convert("RGBA")

    # Windows (.ico with all standard sizes)
    base.save(
        ASSETS_DIR / "icon.ico",
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )

    # macOS (.icns)
    base.save(ASSETS_DIR / "icon.icns", format="ICNS")

    # Linux & Kivy runtime PNG + Android standard icon (512x512)
    icon_512 = base.resize((512, 512), Image.Resampling.LANCZOS)
    icon_512.save(ASSETS_DIR / "icon_512.png")
    icon_512.save(ASSETS_DIR / "android_icon.png")

    # Android adaptive foreground (432x432 with safe-zone padding)
    fg = Image.new("RGBA", (432, 432), (0, 0, 0, 0))
    inner = base.resize((288, 288), Image.Resampling.LANCZOS)
    fg.paste(inner, (72, 72), inner)
    fg.save(ASSETS_DIR / "android_fg.png")

    print(f"Icons generated in {ASSETS_DIR}")


if __name__ == "__main__":
    build_all()
