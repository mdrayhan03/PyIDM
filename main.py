import logging
import os
import sys

if sys.platform == "win32":
    import ctypes

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("org.pyidm.pyidm")
    except Exception:
        pass

if sys.platform in ("win32", "linux") and "ANDROID_ARGUMENT" not in os.environ:
    os.environ.setdefault("KIVY_METRICS_DENSITY", "1.5")

if "ANDROID_ARGUMENT" in os.environ:
    os.environ.setdefault("KIVY_METRICS_FONTSCALE", "1.15")

from core.debug_log import is_frozen, log_stream_health, setup_logging
from ui.app import PyIDMApp

log_path = setup_logging(level=logging.DEBUG if not is_frozen() else logging.INFO)
log_stream_health("startup")
logging.getLogger("pyidm.main").info("Logging initialized at %s", log_path)

if __name__ == "__main__":
    PyIDMApp().run()
