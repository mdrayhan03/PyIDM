import time


def test_settings_set_and_get(db):
    db.set("max_threads", 12)
    db.set("auto_threads", False)

    assert db.get("max_threads") == 12
    assert db.get("auto_threads") is False
    assert db.get("missing_key", "default_val") == "default_val"


def test_add_update_and_delete_download(db):
    db.add_download(
        task_id="t1",
        url="https://example.com/archive.zip",
        title="archive.zip",
        status="pending",
        thread_count=8,
        meta={"engine": "idm", "kind": "DIRECT_URL"},
    )

    row = db.get_download("t1")
    assert row is not None
    assert row["status"] == "pending"
    assert row["thread_count"] == 8
    assert row["meta"]["engine"] == "idm"

    # Update merges into meta_json without wiping existing keys
    db.update_download("t1", status="done", meta_updates={"total_bytes": 2048, "avg_speed": 512})
    updated = db.get_download("t1")
    assert updated["status"] == "done"
    assert updated["meta"]["engine"] == "idm"
    assert updated["meta"]["total_bytes"] == 2048

    db.delete_download("t1")
    assert db.get_download("t1") is None


def test_get_downloads_filters_and_pagination(db):
    now = time.time()
    db.add_download("t1", "https://ex.com/a.mp4", "Alpha Video", "done", 4, {"engine": "yt-dlp"})
    db.add_download("t2", "https://ex.com/b.zip", "Beta File", "failed", 8, {"engine": "idm"})
    db.add_download("t3", "https://ex.com/c.mp4", "Gamma Video", "pending", 8, {"engine": "yt-dlp"})

    assert len(db.get_downloads(engine="yt-dlp")) == 2
    assert len(db.get_downloads(status="failed")) == 1
    assert len(db.get_downloads(thread_count=8)) == 2
    assert len(db.get_downloads(search="Beta")) == 1
    assert len(db.get_downloads(start_ts=now - 60, end_ts=now + 60)) == 3

    page1 = db.get_downloads(limit=2, offset=0)
    page2 = db.get_downloads(limit=2, offset=2)
    assert len(page1) == 2
    assert len(page2) == 1


def test_get_pending_downloads_limit(db):
    for i in range(7):
        db.add_download(f"p{i}", f"https://ex.com/{i}.bin", f"file_{i}", "pending", 4, {"engine": "idm"})

    pending = db.get_pending_downloads(limit=5)
    assert len(pending) == 5
