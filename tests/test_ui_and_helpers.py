from pathlib import Path

from core.config_db import get_temp_download_dir
from ui.app import format_user_error


def test_format_user_error_friendly_messages():
    assert "403" in format_user_error("HTTP Error 403: Forbidden")
    assert "429" in format_user_error("Too Many Requests 429")
    assert "404" in format_user_error("404 Not Found")
    assert "timed out" in format_user_error("Read timed out").lower()
    assert format_user_error("Custom error") == "Download failed. Check logs for details."


def test_get_temp_download_dir(tmp_path):
    temp_dir = get_temp_download_dir(str(tmp_path), "task123")
    assert temp_dir.endswith("task123")
    assert Path(temp_dir).is_dir()


def test_kv_page_files_exist_and_included():
    root = Path(__file__).resolve().parent.parent
    main_kv = (root / "ui" / "main.kv").read_text(encoding="utf-8")
    for page in ("home.kv", "history.kv", "settings.kv", "about.kv"):
        assert f"#:include ui/pages/{page}" in main_kv
        assert (root / "ui" / "pages" / page).is_file()
