import json
import os
import sys

from core.config_db import get_config_db
from core.downloader import IDMDownloader

# Ensure project root is importable inside the Android service process
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

try:
    from jnius import autoclass
    PythonService = autoclass("org.kivy.android.PythonService")
    mService = PythonService.mService
except Exception:
    mService = None


def main():
    # Arguments are passed as a JSON string via PYTHON_SERVICE_ARGUMENT
    raw_arg = os.environ.get("PYTHON_SERVICE_ARGUMENT", "{}")
    try:
        payload = json.loads(raw_arg) if raw_arg else {}
    except json.JSONDecodeError:
        payload = {}

    url = payload.get("url", "").strip()
    output_dir = payload.get("output_dir")
    db_path = payload.get("db_path", "idm_config.db")

    if not url:
        return

    db = get_config_db(db_path)
    dl = IDMDownloader(
        url=url,
        config_db=db,
        output_dir=output_dir,
        on_status=lambda state, msg: print(f"[SERVICE:{state.upper()}] {msg}"),
    )

    try:
        dl.start()
    except Exception as e:
        print(f"[SERVICE:ERROR] {e}")
    finally:
        # Android 15 caps dataSync foreground services at 6 hours,
        # so stop the service cleanly once the download finishes.
        if mService is not None:
            mService.stopSelf()


if __name__ == "__main__":
    main()
