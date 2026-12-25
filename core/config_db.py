import json
import logging
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("pyidm.db")


def get_default_download_dir() -> str:
    downloads = Path.home() / "Downloads"
    return str(downloads) if downloads.is_dir() else ""


def get_default_db_path(filename: str = "idm_config.db") -> str:
    """Return a writable DB path: project root in dev, OS app-data when frozen."""
    if not getattr(sys, "frozen", False):
        app_dir = Path(__file__).resolve().parent.parent
    elif sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
        app_dir = base / "PyIDM"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
        app_dir = base / "PyIDM"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
        app_dir = base / "PyIDM"

    app_dir.mkdir(parents=True, exist_ok=True)
    return str(app_dir / filename)


def get_temp_download_dir(db_path: Optional[str] = None, task_id: str = "") -> str:
    """Return a per-task temp directory next to the SQLite DB for .part files."""
    base = Path(db_path).resolve().parent if db_path else Path(get_default_db_path()).parent
    temp_dir = base / "temp_downloads"
    if task_id:
        temp_dir = temp_dir / task_id
    temp_dir.mkdir(parents=True, exist_ok=True)
    return str(temp_dir)


DEFAULT_SETTINGS: Dict[str, Any] = {
    "auto_threads": True,          # Scale threads dynamically by file size
    "max_threads": 8,              # Ceiling when auto_threads=True, or exact count when False
    "max_concurrent_downloads": 3, # Max simultaneous downloads in queue
    "chunk_size": 64 * 1024,       # 64 KiB read/write buffer
    "timeout": 30,                 # Request timeout in seconds
    "max_retries": 5,              # Retries per chunk or single stream
    "output_dir": get_default_download_dir(),
    "ffmpeg_location": "",         # Optional path to folder containing ffmpeg.exe
    "concurrent_fragments": 8,     # Parallel fragments for yt-dlp HLS/DASH
}


class ConfigDB:
    """Thread-safe SQLite store for downloader settings and download history."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or get_default_db_path()
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)

        try:
            with self._lock, self._connect() as conn:
                conn.execute("PRAGMA journal_mode=WAL;")

                # Settings table
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        value_type TEXT NOT NULL
                    )
                """)
                for key, value in DEFAULT_SETTINGS.items():
                    vtype = self._detect_type(value)
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO settings (key, value, value_type)
                        VALUES (?, ?, ?)
                        """,
                        (key, self._serialize(value), vtype),
                    )

                # Downloads history & queue table
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS downloads (
                        task_id      TEXT PRIMARY KEY,
                        url          TEXT NOT NULL,
                        title        TEXT DEFAULT '',
                        status       TEXT NOT NULL,       -- pending, downloading, done, failed, cancelled
                        thread_count INTEGER DEFAULT 1,   -- dedicated column for filtering
                        created_at   REAL NOT NULL,       -- unix timestamp for date range & sorting
                        meta_json    TEXT DEFAULT '{}'    -- total_time, merge_time, avg_speed, output_dir, headers, error, etc.
                    )
                """)
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_downloads_status ON downloads(status)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_downloads_created_at ON downloads(created_at)"
                )

                # Mark any leftover active/pending downloads from previous crashed/closed sessions as failed
                stale_rows = conn.execute(
                    "SELECT task_id, meta_json FROM downloads WHERE status IN ('downloading', 'pending')"
                ).fetchall()
                for row in stale_rows:
                    try:
                        meta = json.loads(row["meta_json"] or "{}")
                    except Exception:
                        meta = {}
                    meta.setdefault("error", "Interrupted when app closed")
                    conn.execute(
                        "UPDATE downloads SET status = 'failed', meta_json = ? WHERE task_id = ?",
                        (json.dumps(meta), row["task_id"]),
                    )

                conn.commit()
            log.info("Initialized ConfigDB at %s", self.db_path)
        except Exception:
            log.exception("Failed to initialize ConfigDB at %s", self.db_path)
            raise

    # ------------------------------------------------------------------
    # Settings Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _detect_type(value: Any) -> str:
        if isinstance(value, bool):
            return "bool"
        if isinstance(value, int):
            return "int"
        if isinstance(value, float):
            return "float"
        return "str"

    @staticmethod
    def _serialize(value: Any) -> str:
        if isinstance(value, bool):
            return "1" if value else "0"
        return str(value)

    @staticmethod
    def _deserialize(value: str, value_type: str) -> Any:
        if value_type == "bool":
            return value == "1"
        if value_type == "int":
            return int(value)
        if value_type == "float":
            return float(value)
        return value

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value, value_type FROM settings WHERE key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return default
            return self._deserialize(row["value"], row["value_type"])

    def set(self, key: str, value: Any):
        vtype = self._detect_type(value)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value, value_type)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    value_type = excluded.value_type
                """,
                (key, self._serialize(value), vtype),
            )
            conn.commit()
        log.debug("Updated setting %s", key)

    def get_all(self) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT key, value, value_type FROM settings"
            ).fetchall()
            return {r["key"]: self._deserialize(r["value"], r["value_type"]) for r in rows}

    def reset_defaults(self):
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM settings")
            for key, value in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT INTO settings (key, value, value_type) VALUES (?, ?, ?)",
                    (key, self._serialize(value), self._detect_type(value)),
                )
            conn.commit()
        log.info("Reset settings to defaults")

    # ------------------------------------------------------------------
    # Download History & Queue Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_download_dict(row: sqlite3.Row) -> Dict[str, Any]:
        try:
            meta = json.loads(row["meta_json"] or "{}")
        except json.JSONDecodeError:
            log.warning("Invalid JSON in meta_json for task_id=%s", row["task_id"])
            meta = {}
        return {
            "task_id": row["task_id"],
            "url": row["url"],
            "title": row["title"],
            "status": row["status"],
            "thread_count": row["thread_count"],
            "created_at": row["created_at"],
            "meta": meta,
        }

    def add_download(
        self,
        task_id: str,
        url: str,
        title: str = "",
        status: str = "pending",
        thread_count: int = 1,
        meta: Optional[Dict[str, Any]] = None,
        created_at: Optional[float] = None,
    ):
        ts = created_at if created_at is not None else time.time()
        meta_str = json.dumps(meta or {}, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO downloads (task_id, url, title, status, thread_count, created_at, meta_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    url          = excluded.url,
                    title        = excluded.title,
                    status       = excluded.status,
                    thread_count = excluded.thread_count,
                    meta_json    = excluded.meta_json
                """,
                (task_id, url, title, status, int(thread_count), ts, meta_str),
            )
            conn.commit()
        log.debug("Upserted download task_id=%s status=%s", task_id, status)

    def update_download(
        self,
        task_id: str,
        status: Optional[str] = None,
        title: Optional[str] = None,
        thread_count: Optional[int] = None,
        meta_updates: Optional[Dict[str, Any]] = None,
    ):
        """Updates selected fields and merges meta_updates into existing meta_json."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT title, status, thread_count, meta_json FROM downloads WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                return

            new_title = title if title is not None else row["title"]
            new_status = status if status is not None else row["status"]
            new_threads = int(thread_count) if thread_count is not None else row["thread_count"]

            try:
                meta = json.loads(row["meta_json"] or "{}")
            except json.JSONDecodeError:
                log.warning("Invalid JSON in meta_json during update for task_id=%s", task_id)
                meta = {}
            if meta_updates:
                meta.update(meta_updates)

            conn.execute(
                """
                UPDATE downloads
                SET title = ?, status = ?, thread_count = ?, meta_json = ?
                WHERE task_id = ?
                """,
                (new_title, new_status, new_threads, json.dumps(meta, ensure_ascii=False), task_id),
            )
            conn.commit()
        log.debug("Updated download task_id=%s status=%s", task_id, new_status)

    def get_download(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM downloads WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            return self._row_to_download_dict(row) if row else None

    def get_downloads(
        self,
        status: Optional[str] = None,
        thread_count: Optional[int] = None,
        engine: Optional[str] = None,
        start_ts: Optional[float] = None,
        end_ts: Optional[float] = None,
        search: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
        oldest_first: bool = False,
    ) -> List[Dict[str, Any]]:
        """Paginated query for Active Queue and History filters."""
        clauses = []
        params: List[Any] = []

        if status:
            clauses.append("status = ?")
            params.append(status)
        if thread_count is not None:
            clauses.append("thread_count = ?")
            params.append(int(thread_count))
        if engine:
            clauses.append("json_extract(meta_json, '$.engine') = ?")
            params.append(engine)
        if start_ts is not None:
            clauses.append("created_at >= ?")
            params.append(start_ts)
        if end_ts is not None:
            clauses.append("created_at <= ?")
            params.append(end_ts)
        if search:
            clauses.append("(title LIKE ? OR url LIKE ?)")
            like = f"%{search.strip()}%"
            params.extend([like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "ASC" if oldest_first else "DESC"
        params.extend([limit, offset])

        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM downloads
                {where_sql}
                ORDER BY created_at {order}
                LIMIT ? OFFSET ?
                """,
                params,
            ).fetchall()
            return [self._row_to_download_dict(r) for r in rows]

    def get_pending_downloads(self, limit: int = 5) -> List[Dict[str, Any]]:
        """Fetch oldest pending downloads to fill the in-memory queue."""
        return self.get_downloads(status="pending", limit=limit, offset=0, oldest_first=True)

    def delete_download(self, task_id: str):
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM downloads WHERE task_id = ?", (task_id,))
            conn.commit()
        log.info("Deleted download task_id=%s", task_id)


_db_instance: Optional[ConfigDB] = None
_db_init_lock = threading.Lock()


def get_config_db(db_path: Optional[str] = None) -> ConfigDB:
    """Return the shared ConfigDB instance (thread-safe)."""
    global _db_instance
    if _db_instance is None:
        with _db_init_lock:
            if _db_instance is None:
                _db_instance = ConfigDB(db_path=db_path)
    return _db_instance
