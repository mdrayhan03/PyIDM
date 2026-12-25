import logging
import os
import threading
import uuid
from collections import deque
from typing import Callable, Deque, Dict, Optional
from urllib.parse import urlparse

from core.config_db import ConfigDB, get_config_db
from core.downloader import IDMDownloader
from core.ytdlp_engine import download_with_ytdlp

log = logging.getLogger("pyidm.router")

YTDLP_KINDS = {"HLS_PLAYLIST", "DASH_MANIFEST", "PAGE_VIDEO"}
YTDLP_EXTENSIONS = (".m3u8", ".mpd")
QUEUE_WINDOW = 5


class DownloadRouter:
    """
    Thread-safe queued router backed by SQLite (ConfigDB) that limits
    concurrent downloads (max_concurrent_downloads) and keeps only a small
    window of pending items in memory.
    """

    def __init__(
        self,
        config_db: Optional[ConfigDB] = None,
        on_progress: Optional[Callable[[dict], None]] = None,
    ):
        self.config_db = config_db or get_config_db()
        self.on_progress = on_progress or (lambda data: None)
        self._active_idm_tasks: Dict[str, IDMDownloader] = {}
        self._active_ids = set()
        self._active_count = 0
        self._queue: Deque[dict] = deque()
        self._lock = threading.Lock()

    @staticmethod
    def choose_engine(item: dict) -> str:
        kind = (item.get("kind") or "").upper()
        if kind in YTDLP_KINDS:
            return "yt-dlp"
        path = urlparse(item.get("url", "")).path.lower()
        if path.endswith(YTDLP_EXTENSIONS):
            return "yt-dlp"
        return "idm"

    def _build_task_from_db(self, row: dict) -> dict:
        meta = row.get("meta") or {}
        item = {
            "url": row["url"],
            "title": row.get("title") or "",
            "filename": meta.get("filename") or row.get("title") or "",
            "kind": meta.get("kind", "DIRECT_URL"),
            "headers": meta.get("headers") or {},
            "format_selector": meta.get("format_selector"),
        }
        return {
            "task_id": row["task_id"],
            "item": item,
            "output_dir": meta.get("output_dir"),
            "engine": meta.get("engine") or self.choose_engine(item),
            "filename": item["filename"] or f"video_{row['task_id']}",
        }

    def _refill_queue_from_db(self):
        """Caller must hold self._lock."""
        needed = QUEUE_WINDOW - len(self._queue)
        if needed <= 0:
            return

        queued_ids = {t["task_id"] for t in self._queue}
        rows = self.config_db.get_pending_downloads(
            limit=needed + len(self._active_ids) + len(queued_ids)
        )
        for row in rows:
            tid = row["task_id"]
            if tid in self._active_ids or tid in queued_ids:
                continue
            self._queue.append(self._build_task_from_db(row))
            queued_ids.add(tid)
            if len(self._queue) >= QUEUE_WINDOW:
                break

    def _handle_progress(self, data: dict):
        tid = data.get("task_id")
        status = (data.get("status") or "").lower()
        already_exists = bool(data.get("already_exists"))

        if tid:
            meta_updates = {}
            if data.get("filename"):
                meta_updates["filename"] = data["filename"]
            if data.get("total_bytes"):
                meta_updates["total_bytes"] = data["total_bytes"]
            if data.get("downloaded_bytes"):
                meta_updates["downloaded_bytes"] = data["downloaded_bytes"]
            if status in ("finished", "completed"):
                meta_updates["already_exists"] = already_exists
                if not already_exists:
                    if data.get("total_time") is not None:
                        meta_updates["total_time"] = data["total_time"]
                    if data.get("merge_time") is not None:
                        meta_updates["merge_time"] = data["merge_time"]
                    if data.get("speed_bps") is not None:
                        meta_updates["avg_speed"] = data["speed_bps"]
            else:
                if data.get("total_time") is not None:
                    meta_updates["total_time"] = data["total_time"]
                if data.get("merge_time") is not None:
                    meta_updates["merge_time"] = data["merge_time"]
            if data.get("error"):
                meta_updates["error"] = data["error"]

            thread_count = None
            if data.get("thread_stats"):
                thread_count = len(data["thread_stats"])

            # Persist only state transitions & final stats to avoid hammering SQLite
            db_status = None
            if status in ("finished", "completed"):
                db_status = "done"
            elif status == "error":
                db_status = "failed"
            elif status == "cancelled":
                db_status = "cancelled"
            elif status == "paused":
                db_status = "pending"
            elif status == "downloading":
                db_status = "downloading"

            if db_status in ("done", "failed", "cancelled", "pending") or (
                db_status == "downloading" and data.get("filename")
            ):
                self.config_db.update_download(
                    task_id=tid,
                    status=db_status,
                    title=data.get("filename"),
                    thread_count=thread_count,
                    meta_updates=meta_updates if meta_updates else None,
                )

            if status == "error":
                log.error("Task %s failed: %s", tid, data.get("error"))
            elif status in ("finished", "completed"):
                log.info(
                    "Task %s completed (%s, already_exists=%s)",
                    tid,
                    data.get("filename"),
                    already_exists,
                )

        try:
            self.on_progress(data)
        except Exception:
            log.exception("Progress callback failed for task_id=%s", tid)

    def start_download(
        self,
        item: dict,
        output_dir: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> str:
        tid = task_id or uuid.uuid4().hex[:8]
        engine = self.choose_engine(item)
        filename = item.get("filename") or item.get("title") or f"video_{tid}"
        settings = self.config_db.get_all()
        target_dir = output_dir or settings.get("output_dir", "")

        # Save / update initial pending record in SQLite
        self.config_db.add_download(
            task_id=tid,
            url=item["url"],
            title=filename,
            status="pending",
            thread_count=1 if engine == "yt-dlp" else int(settings.get("max_threads", 8)),
            meta={
                "engine": engine,
                "kind": item.get("kind", "DIRECT_URL"),
                "filename": filename,
                "output_dir": target_dir,
                "headers": {k: v for k, v in (item.get("headers") or {}).items() if v},
                "format_selector": item.get("format_selector"),
            },
        )

        task = {
            "task_id": tid,
            "item": item,
            "output_dir": target_dir,
            "engine": engine,
            "filename": filename,
        }

        with self._lock:
            max_conc = max(1, int(self.config_db.get("max_concurrent_downloads", 3)))
            if self._active_count < max_conc:
                self._active_count += 1
                self._active_ids.add(tid)
                log.info("Launching task=%s engine=%s", tid, engine)
                self._launch_task(task)
            else:
                if len(self._queue) < QUEUE_WINDOW:
                    self._queue.append(task)
                pos = len(self._queue)
                log.info("Queued task=%s engine=%s at pos=%d", tid, engine, pos)
                self.on_progress({
                    "task_id": tid,
                    "engine": engine,
                    "status": "queued",
                    "percent": 0,
                    "filename": filename,
                    "queue_pos": pos,
                })

        return tid

    def _on_task_done(self, task_id: str):
        with self._lock:
            self._active_idm_tasks.pop(task_id, None)
            self._active_ids.discard(task_id)
            self._active_count = max(0, self._active_count - 1)
            self._refill_queue_from_db()

            max_conc = max(1, int(self.config_db.get("max_concurrent_downloads", 3)))
            while self._queue and self._active_count < max_conc:
                next_task = self._queue.popleft()
                self._active_count += 1
                self._active_ids.add(next_task["task_id"])
                log.info("Dequeuing task=%s engine=%s", next_task["task_id"], next_task["engine"])
                self._launch_task(next_task)

    def _launch_task(self, task: dict):
        tid = task["task_id"]
        item = task["item"]
        engine = task["engine"]
        settings = self.config_db.get_all()
        target_dir = task["output_dir"] or settings.get("output_dir", "")
        if not target_dir:
            log.warning("Task %s has no output directory configured", tid)
            self._handle_progress({
                "task_id": tid,
                "engine": engine,
                "status": "error",
                "filename": task["filename"],
                "error": "No output directory configured.",
            })
            self._on_task_done(tid)
            return

        os.makedirs(target_dir, exist_ok=True)
        self.config_db.update_download(task_id=tid, status="downloading")

        url = item["url"]
        headers = {k: v for k, v in (item.get("headers") or {}).items() if v}

        if engine == "yt-dlp":
            raw_title = item.get("filename") or item.get("title") or f"video_{tid}"
            safe_name = IDMDownloader.sanitize_filename(raw_title)
            if not safe_name.lower().endswith((".mp4", ".mkv", ".webm", ".mp3")):
                safe_name = f"{os.path.splitext(safe_name)[0]}.mp4"
            output_path = os.path.join(target_dir, safe_name)

            ffmpeg_loc = settings.get("ffmpeg_location") or None
            concurrent_frags = int(settings.get("concurrent_fragments", 8))
            fmt = item.get("format_selector")

            def _run_ytdlp():
                try:
                    download_with_ytdlp(
                        task_id=tid,
                        url=url,
                        output_path=output_path,
                        headers=headers,
                        on_progress=self._handle_progress,
                        concurrent_fragments=concurrent_frags,
                        ffmpeg_location=ffmpeg_loc,
                        format_selector=fmt,
                    )
                except Exception as exc:
                    log.exception("Unhandled yt-dlp worker crash for task=%s", tid)
                    self._handle_progress({
                        "task_id": tid,
                        "engine": "yt-dlp",
                        "status": "error",
                        "filename": os.path.basename(output_path),
                        "error": str(exc),
                    })
                finally:
                    self._on_task_done(tid)

            threading.Thread(target=_run_ytdlp, name=f"ytdlp-{tid}", daemon=True).start()
            return

        # Direct HTTP download via IDMDownloader
        downloader = IDMDownloader(
            url=url,
            config_db=self.config_db,
            extra_headers=headers,
            output_dir=target_dir,
            task_id=tid,
            on_unified_progress=self._handle_progress,
        )
        self._active_idm_tasks[tid] = downloader

        def _run_idm():
            try:
                downloader.start()
            except Exception as exc:
                log.exception("Unhandled IDM worker crash for task=%s", tid)
                self._handle_progress({
                    "task_id": tid,
                    "engine": "idm",
                    "status": "error",
                    "filename": task["filename"],
                    "error": str(exc),
                })
            finally:
                self._on_task_done(tid)

        threading.Thread(target=_run_idm, name=f"idm-{tid}", daemon=True).start()

    def pause(self, task_id: str) -> bool:
        with self._lock:
            dl = self._active_idm_tasks.get(task_id)
        if dl:
            dl.pause()
            self.config_db.update_download(task_id=task_id, status="pending")
            log.info("Paused task=%s", task_id)
            return True
        return False

    def cancel(self, task_id: str) -> bool:
        with self._lock:
            for t in list(self._queue):
                if t["task_id"] == task_id:
                    self._queue.remove(t)
                    log.info("Cancelled queued task=%s", task_id)
                    self._handle_progress({
                        "task_id": task_id,
                        "engine": t["engine"],
                        "status": "cancelled",
                        "filename": t["filename"],
                    })
                    return True
            dl = self._active_idm_tasks.get(task_id)
        if dl:
            dl.cancel()
            log.info("Cancelled active task=%s", task_id)
            return True
        self.config_db.update_download(task_id=task_id, status="cancelled")
        log.info("Marked task=%s as cancelled in DB", task_id)
        return False
