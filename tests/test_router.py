from unittest.mock import MagicMock

from core.router import DownloadRouter


def test_choose_engine(db):
    router = DownloadRouter(config_db=db, on_progress=MagicMock())

    assert router.choose_engine({"url": "https://example.com/file.zip", "kind": "DIRECT_URL"}) == "idm"
    assert router.choose_engine({"url": "https://example.com/stream.m3u8", "kind": "HLS"}) == "yt-dlp"


def test_pause_and_cancel_update_db(db):
    router = DownloadRouter(config_db=db, on_progress=MagicMock())
    db.add_download("task_1", "https://example.com/a.bin", "a.bin", "downloading", 4, {"engine": "idm"})

    mock_dl = MagicMock()
    router._active_idm_tasks["task_1"] = mock_dl

    assert router.pause("task_1") is True
    mock_dl.pause.assert_called_once()
    assert db.get_download("task_1")["status"] == "pending"

    assert router.cancel("task_1") is True
    mock_dl.cancel.assert_called_once()

    # Cancelling a task not in active/queue still marks it cancelled in DB
    router._active_idm_tasks.pop("task_1")
    assert router.cancel("task_1") is False
    assert db.get_download("task_1")["status"] == "cancelled"


def test_handle_progress_persists_completion(db):
    progress_cb = MagicMock()
    router = DownloadRouter(config_db=db, on_progress=progress_cb)

    db.add_download("task_2", "https://example.com/b.bin", "b.bin", "downloading", 4, {"engine": "idm"})
    router._handle_progress({
        "task_id": "task_2",
        "status": "completed",
        "total_bytes": 1000,
        "downloaded_bytes": 1000,
        "total_time": 2.5,
    })

    progress_cb.assert_called_once()
    row = db.get_download("task_2")
    assert row["status"] == "done"
