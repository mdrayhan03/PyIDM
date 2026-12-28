from pathlib import Path

from core.config_db import get_temp_download_dir


def test_get_temp_download_dir(tmp_path):
    temp_dir = get_temp_download_dir(str(tmp_path), "task123")
    assert temp_dir.endswith("task123")
    assert Path(temp_dir).is_dir()


def test_kv_page_files_exist_and_included():
    root = Path(__file__).resolve().parent.parent
    assert (root / "ui" / "main.kv").is_file()
    for page in ("home.kv", "history.kv", "settings.kv", "about.kv"):
        assert (root / "ui" / "pages" / page).is_file()
