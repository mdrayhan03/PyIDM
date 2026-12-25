import logging
import mimetypes
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

import requests
from requests.models import Response

from core.config_db import ConfigDB, get_config_db, get_temp_download_dir

log = logging.getLogger("pyidm.downloader")

MB = 1024 * 1024
GB = 1024 * MB

WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class DownloadPaused(Exception):
    """Raised internally to exit worker loops cleanly when paused."""


class DownloadCancelled(Exception):
    """Raised internally to exit worker loops cleanly when cancelled."""


class IDMDownloader:
    DEFAULT_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Connection": "keep-alive",
    }

    def __init__(
        self,
        url: str,
        config_db: Optional[ConfigDB] = None,
        extra_headers: Optional[dict] = None,
        output_dir: Optional[str] = None,
        task_id: Optional[str] = None,
        on_progress: Optional[Callable[[int, Optional[int], float], None]] = None,
        on_status: Optional[Callable[[str, str], None]] = None,
        on_thread_stats: Optional[Callable[[Dict[int, dict]], None]] = None,
        on_unified_progress: Optional[Callable[[dict], None]] = None,
    ):
        self.url = url
        self.task_id = task_id or uuid.uuid4().hex[:8]
        self.config_db = config_db or get_config_db()
        self.settings = self.config_db.get_all()

        self.extra_headers = extra_headers or {}
        self.output_dir = output_dir or self.settings.get("output_dir", "./downloads")
        self.temp_dir = get_temp_download_dir(self.config_db.db_path, self.task_id)
        self.chunk_size = int(self.settings.get("chunk_size", 64 * 1024))
        self.timeout = int(self.settings.get("timeout", 30))
        self.max_retries = int(self.settings.get("max_retries", 5))
        self.auto_threads = bool(self.settings.get("auto_threads", True))
        self.max_threads = max(1, int(self.settings.get("max_threads", 8)))

        self.on_progress = on_progress
        self.on_status = on_status
        self.on_thread_stats = on_thread_stats
        self.on_unified_progress = on_unified_progress

        self.final_url = url
        self.final_filename: Optional[str] = None
        self.total_bytes: Optional[int] = None
        self.supports_ranges = False
        self.num_threads = 1

        self._lock = threading.Lock()
        self._downloaded_bytes = 0
        self._start_time = 0.0
        self._last_ui_update = 0.0
        self._last_stats_update = 0.0
        self.thread_stats: Dict[int, dict] = {}

        self._pause_event = threading.Event()
        self._cancel_event = threading.Event()

    # ------------------------------------------------------------------
    # Control Methods (Safe to call from UI / Main thread)
    # ------------------------------------------------------------------
    def pause(self):
        self._pause_event.set()
        log.info("task=%s paused", self.task_id)
        self._emit_status("paused", "Download paused.")

    def cancel(self):
        self._cancel_event.set()
        log.info("task=%s cancelled", self.task_id)
        self._emit_status("cancelled", "Download cancelled.")

    def is_paused(self) -> bool:
        return self._pause_event.is_set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def _check_control(self):
        if self._cancel_event.is_set():
            raise DownloadCancelled()
        if self._pause_event.is_set():
            raise DownloadPaused()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _emit_unified(
        self,
        status: str,
        downloaded: Optional[int] = None,
        total: Optional[int] = None,
        speed_bps: int = 0,
        message: str = "",
    ):
        if not self.on_unified_progress:
            return
        dl = self._downloaded_bytes if downloaded is None else downloaded
        tot = self.total_bytes if total is None else total
        percent = (dl / tot * 100.0) if (tot and tot > 0) else 0.0
        eta = int((tot - dl) / speed_bps) if (tot and speed_bps > 0 and dl < tot) else 0

        with self._lock:
            thread_snapshot = {k: dict(v) for k, v in self.thread_stats.items()}

        payload = {
            "task_id": self.task_id,
            "engine": "idm",
            "status": status,
            "percent": round(percent, 1),
            "speed_bps": int(speed_bps),
            "downloaded_bytes": int(dl),
            "total_bytes": int(tot or 0),
            "eta_seconds": eta,
            "filename": self.final_filename or os.path.basename(urlparse(self.url).path) or "download.bin",
            "thread_stats": thread_snapshot,
        }
        if status == "error" and message:
            payload["error"] = message
        self.on_unified_progress(payload)

    def _emit_status(self, state: str, message: str = ""):
        if self.on_status:
            self.on_status(state, message)
        if state in ("probing", "merging", "paused", "cancelled", "completed", "error"):
            unified_state = "finished" if state == "completed" else state
            self._emit_unified(unified_state, message=message)

    def _build_headers(self, target_url: str, extra: Optional[dict] = None) -> dict:
        parsed = urlparse(target_url)
        headers = self.DEFAULT_HEADERS.copy()
        headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}/"
        headers.update(self.extra_headers)
        if extra:
            headers.update(extra)
        return headers

    @staticmethod
    def sanitize_filename(name: str) -> str:
        name = re.sub(r"[\x00-\x1f\x7f]", "", name)
        name = re.sub(r'[<>:"/\\|?*]', "_", name)
        name = re.sub(r"\s+", " ", name).strip(" .")
        if not name:
            return f"download_{uuid.uuid4().hex[:8]}.bin"
        stem, ext = os.path.splitext(name)
        if stem.upper() in WINDOWS_RESERVED_NAMES:
            stem = f"_{stem}"
        max_len = 240
        if len(stem) + len(ext) > max_len:
            stem = stem[: max_len - len(ext)].rstrip(" .")
        return f"{stem}{ext}"

    def get_final_filename(self, response: Response) -> str:
        content_disp = response.headers.get("Content-Disposition", "")
        if "filename" in content_disp:
            match = re.findall(
                r'filename\*?=(?:UTF-8\'\')?["\']?([^"\';]+)', content_disp
            )
            if match:
                filename = os.path.basename(unquote(match[0].strip()))
                if filename:
                    return self.sanitize_filename(filename)

        parsed_url = urlparse(response.url)
        url_filename = os.path.basename(unquote(parsed_url.path))
        if url_filename and "." in url_filename:
            return self.sanitize_filename(url_filename)

        content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
        ext = mimetypes.guess_extension(content_type) or ".bin"
        return f"download_{uuid.uuid4().hex[:8]}{ext}"

    def _calculate_thread_count(self) -> int:
        if not self.supports_ranges or not self.total_bytes:
            return 1
        if not self.auto_threads:
            return self.max_threads

        size = self.total_bytes
        if size < 5 * MB:
            suggested = 1
        elif size < 50 * MB:
            suggested = 2
        elif size < 500 * MB:
            suggested = 4
        elif size < 1 * GB:
            suggested = 6
        else:
            suggested = 8
        return min(suggested, self.max_threads)

    def _update_progress(self, added_bytes: int, force: bool = False):
        with self._lock:
            self._downloaded_bytes += added_bytes
            now = time.time()

            is_done = bool(self.total_bytes and self._downloaded_bytes >= self.total_bytes)
            if not force and not is_done and (now - self._last_ui_update) < 0.1:
                return
            self._last_ui_update = now

            elapsed = max(now - self._start_time, 0.001)
            speed_bps = int(self._downloaded_bytes / elapsed)
            speed_mb_s = (self._downloaded_bytes / MB) / elapsed
            downloaded = self._downloaded_bytes
            total = self.total_bytes

        if self.on_progress:
            self.on_progress(downloaded, total, speed_mb_s)
        self._emit_unified("downloading", downloaded=downloaded, total=total, speed_bps=speed_bps)

    def _update_thread_stat(self, thread_id: int, force: bool = False, **kwargs):
        with self._lock:
            stat = self.thread_stats.setdefault(
                thread_id,
                {
                    "id": thread_id,
                    "downloaded": 0,
                    "total": 0,
                    "elapsed": 0.0,
                    "speed": 0.0,
                    "retries": 0,
                    "status": "pending",
                },
            )
            stat.update(kwargs)
            now = time.time()
            if not force and (now - self._last_stats_update) < 0.15:
                return
            self._last_stats_update = now
            snapshot = {k: dict(v) for k, v in self.thread_stats.items()}

        if self.on_thread_stats:
            self.on_thread_stats(snapshot)

    def _cleanup_files(self, paths: List[str]):
        for p in paths:
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError as exc:
                    log.debug("task=%s failed to remove temp file %s: %s", self.task_id, p, exc)

    # ------------------------------------------------------------------
    # Step 1: Probe URL using GET Range: bytes=0-0
    # ------------------------------------------------------------------
    def probe_url(self):
        self._emit_status("probing", f"Probing {self.url}...")
        headers = self._build_headers(self.url, {"Range": "bytes=0-0"})

        with requests.get(
            self.url,
            headers=headers,
            stream=True,
            allow_redirects=True,
            timeout=self.timeout,
        ) as response:
            response.raise_for_status()
            self.final_url = response.url
            self.final_filename = self.get_final_filename(response)

            if response.status_code == 206:
                self.supports_ranges = True
                content_range = response.headers.get("Content-Range", "")
                self.total_bytes = (
                    int(content_range.split("/")[-1]) if "/" in content_range else None
                )
            else:
                self.supports_ranges = False
                cl = response.headers.get("Content-Length")
                self.total_bytes = int(cl) if cl else None

        self.num_threads = self._calculate_thread_count()
        log.info(
            "task=%s probed file=%s size=%s ranges=%s threads=%d",
            self.task_id,
            self.final_filename,
            self.total_bytes,
            self.supports_ranges,
            self.num_threads,
        )

    # ------------------------------------------------------------------
    # Step 2A: Parallel Chunk Worker
    # ------------------------------------------------------------------
    def download_chunk(
        self, start_byte: int, end_byte: int, part_filename: str, thread_id: int
    ) -> str:
        total_part = (end_byte - start_byte) + 1
        chunk_start_time = time.time()
        retries = 0

        self._update_thread_stat(
            thread_id,
            force=True,
            total=total_part,
            downloaded=0,
            elapsed=0.0,
            speed=0.0,
            retries=0,
            status="downloading",
        )

        time.sleep(thread_id * 0.2)

        for attempt in range(1, self.max_retries + 1):
            self._check_control()

            downloaded = (
                os.path.getsize(part_filename) if os.path.exists(part_filename) else 0
            )
            current_start = start_byte + downloaded
            if current_start > end_byte:
                elapsed = max(time.time() - chunk_start_time, 0.001)
                self._update_thread_stat(
                    thread_id,
                    force=True,
                    downloaded=total_part,
                    elapsed=elapsed,
                    speed=(total_part / MB) / elapsed,
                    retries=retries,
                    status="done",
                )
                return part_filename

            headers = self._build_headers(
                self.final_url, {"Range": f"bytes={current_start}-{end_byte}"}
            )

            try:
                with requests.get(
                    self.final_url,
                    headers=headers,
                    stream=True,
                    timeout=self.timeout,
                ) as response:
                    if response.status_code == 429:
                        retries += 1
                        retry_after = int(response.headers.get("Retry-After", attempt * 2))
                        log.warning(
                            "task=%s part=%d rate limited (429), sleeping %ds",
                            self.task_id,
                            thread_id,
                            retry_after,
                        )
                        self._update_thread_stat(
                            thread_id,
                            force=True,
                            retries=retries,
                            status=f"429 ({retry_after}s)",
                        )
                        self._emit_status(
                            "downloading",
                            f"[Part {thread_id}] Rate limited (429), waiting {retry_after}s...",
                        )
                        time.sleep(retry_after)
                        continue

                    response.raise_for_status()

                    mode = "ab" if downloaded > 0 else "wb"
                    with open(part_filename, mode) as f:
                        for data in response.iter_content(chunk_size=self.chunk_size):
                            self._check_control()
                            if data:
                                f.write(data)
                                downloaded += len(data)
                                elapsed = max(time.time() - chunk_start_time, 0.001)
                                self._update_progress(len(data))
                                self._update_thread_stat(
                                    thread_id,
                                    downloaded=downloaded,
                                    total=total_part,
                                    elapsed=elapsed,
                                    speed=(downloaded / MB) / elapsed,
                                    retries=retries,
                                    status="downloading",
                                )

                elapsed = max(time.time() - chunk_start_time, 0.001)
                self._update_thread_stat(
                    thread_id,
                    force=True,
                    downloaded=downloaded,
                    total=total_part,
                    elapsed=elapsed,
                    speed=(downloaded / MB) / elapsed,
                    retries=retries,
                    status="done",
                )
                return part_filename

            except (DownloadPaused, DownloadCancelled):
                self._update_thread_stat(thread_id, force=True, status="paused")
                raise
            except requests.RequestException as e:
                retries += 1
                if attempt == self.max_retries:
                    log.error(
                        "task=%s part=%d failed after %d attempts: %s",
                        self.task_id,
                        thread_id,
                        self.max_retries,
                        e,
                    )
                    self._update_thread_stat(
                        thread_id, force=True, retries=retries, status="error"
                    )
                    raise
                wait_time = attempt * 2
                log.warning(
                    "task=%s part=%d retry %d/%d in %ds: %s",
                    self.task_id,
                    thread_id,
                    attempt,
                    self.max_retries,
                    wait_time,
                    e,
                )
                self._update_thread_stat(
                    thread_id,
                    force=True,
                    retries=retries,
                    status=f"retry ({wait_time}s)",
                )
                self._emit_status(
                    "downloading",
                    f"[Part {thread_id}] Error ({e}), retrying in {wait_time}s...",
                )
                time.sleep(wait_time)

        return part_filename

    # ------------------------------------------------------------------
    # Step 2B: Single-Stream Fallback
    # ------------------------------------------------------------------
    def download_single_stream(self, output_path: str):
        os.makedirs(self.temp_dir, exist_ok=True)
        temp_path = os.path.join(self.temp_dir, f"{self.final_filename}.part.tmp")
        headers = self._build_headers(self.final_url)
        retries = 0

        for attempt in range(1, self.max_retries + 1):
            self._check_control()
            self._downloaded_bytes = 0
            self._start_time = time.time()
            downloaded = 0

            self._update_thread_stat(
                0,
                force=True,
                total=self.total_bytes or 0,
                downloaded=0,
                elapsed=0.0,
                speed=0.0,
                retries=retries,
                status="downloading",
            )

            try:
                with requests.get(
                    self.final_url,
                    headers=headers,
                    stream=True,
                    timeout=self.timeout,
                ) as response:
                    if response.status_code == 429:
                        retries += 1
                        retry_after = int(response.headers.get("Retry-After", attempt * 2))
                        log.warning(
                            "task=%s single-stream rate limited (429), sleeping %ds",
                            self.task_id,
                            retry_after,
                        )
                        self._update_thread_stat(
                            0,
                            force=True,
                            retries=retries,
                            status=f"429 ({retry_after}s)",
                        )
                        self._emit_status(
                            "downloading",
                            f"Rate limited (429), waiting {retry_after}s...",
                        )
                        time.sleep(retry_after)
                        continue

                    response.raise_for_status()

                    with open(temp_path, "wb") as f:
                        for chunk in response.iter_content(chunk_size=self.chunk_size):
                            self._check_control()
                            if chunk:
                                f.write(chunk)
                                downloaded += len(chunk)
                                elapsed = max(time.time() - self._start_time, 0.001)
                                self._update_progress(len(chunk))
                                self._update_thread_stat(
                                    0,
                                    downloaded=downloaded,
                                    total=self.total_bytes or 0,
                                    elapsed=elapsed,
                                    speed=(downloaded / MB) / elapsed,
                                    retries=retries,
                                    status="downloading",
                                )

                if self.total_bytes is not None:
                    actual_size = os.path.getsize(temp_path)
                    if actual_size != self.total_bytes:
                        raise IOError(
                            f"Incomplete download: expected {self.total_bytes} bytes, got {actual_size}."
                        )

                elapsed = max(time.time() - self._start_time, 0.001)
                self._update_thread_stat(
                    0,
                    force=True,
                    downloaded=downloaded,
                    total=self.total_bytes or downloaded,
                    elapsed=elapsed,
                    speed=(downloaded / MB) / elapsed,
                    retries=retries,
                    status="done",
                )

                os.replace(temp_path, output_path)
                self._update_progress(0, force=True)
                log.info("task=%s completed single-stream save=%s", self.task_id, output_path)
                self._emit_status("completed", f"Saved: {output_path}")
                return

            except DownloadCancelled:
                self._cleanup_files([temp_path])
                self._update_thread_stat(0, force=True, status="cancelled")
                return
            except DownloadPaused:
                self._cleanup_files([temp_path])
                self._update_thread_stat(0, force=True, status="paused")
                return
            except (requests.RequestException, IOError) as e:
                retries += 1
                self._cleanup_files([temp_path])
                if attempt == self.max_retries:
                    log.error(
                        "task=%s single-stream failed after %d attempts: %s",
                        self.task_id,
                        self.max_retries,
                        e,
                    )
                    self._update_thread_stat(
                        0, force=True, retries=retries, status="error"
                    )
                    self._emit_status("error", f"Download failed: {e}")
                    raise
                wait_time = attempt * 2
                log.warning(
                    "task=%s single-stream retry %d/%d in %ds: %s",
                    self.task_id,
                    attempt,
                    self.max_retries,
                    wait_time,
                    e,
                )
                self._update_thread_stat(
                    0,
                    force=True,
                    retries=retries,
                    status=f"retry ({wait_time}s)",
                )
                self._emit_status(
                    "downloading",
                    f"Error ({e}), retrying from start in {wait_time}s...",
                )
                time.sleep(wait_time)

    # ------------------------------------------------------------------
    # Step 3: Merge on the Coordinator Thread
    # ------------------------------------------------------------------
    def merge_temp_files(self, output_path: str, ranges: List[Tuple[int, int, str]]):
        self._emit_status("merging", "Merging temporary parts...")
        part_files = [p for _, _, p in ranges]

        for part_file in part_files:
            if not os.path.exists(part_file):
                raise FileNotFoundError(f"Missing temporary chunk file: {part_file}")

        temp_merged = f"{output_path}.merging.tmp"
        try:
            with open(temp_merged, "wb") as final_file:
                for part_file in part_files:
                    self._check_control()
                    with open(part_file, "rb") as f:
                        while True:
                            buf = f.read(self.chunk_size)
                            if not buf:
                                break
                            final_file.write(buf)
                    os.remove(part_file)

            if self.total_bytes is not None:
                actual_size = os.path.getsize(temp_merged)
                if actual_size != self.total_bytes:
                    raise IOError(
                        f"Size mismatch after merge: expected {self.total_bytes}, got {actual_size}."
                    )

            os.replace(temp_merged, output_path)
            self._update_progress(0, force=True)
            log.info("task=%s merged parts into %s", self.task_id, output_path)
            self._emit_status("completed", f"Saved: {output_path}")

        except Exception as e:
            self._cleanup_files([temp_merged])
            if isinstance(e, (DownloadCancelled, DownloadPaused)):
                return
            log.exception("task=%s merge failed for %s", self.task_id, output_path)
            self._emit_status("error", f"Merge failed: {e}")
            raise

    # ------------------------------------------------------------------
    # Main Entry Point
    # ------------------------------------------------------------------
    def start(self):
        self._pause_event.clear()
        self._cancel_event.clear()
        self.thread_stats.clear()

        try:
            os.makedirs(self.output_dir, exist_ok=True)
            self.probe_url()

            output_path = os.path.join(self.output_dir, self.final_filename)

            if not self.supports_ranges or not self.total_bytes or self.num_threads == 1:
                self._emit_status(
                    "downloading",
                    f"Single-stream download started ({self.final_filename})",
                )
                self.download_single_stream(output_path)
                return

            chunk_span = self.total_bytes // self.num_threads
            ranges: List[Tuple[int, int, str]] = []
            for i in range(self.num_threads):
                start = i * chunk_span
                end = (
                    (self.total_bytes - 1)
                    if (i == self.num_threads - 1)
                    else (start + chunk_span - 1)
                )
                os.makedirs(self.temp_dir, exist_ok=True)
                part_file = os.path.join(self.temp_dir, f"{self.final_filename}.part{i}.tmp")
                ranges.append((start, end, part_file))

            self._downloaded_bytes = sum(
                os.path.getsize(p) for _, _, p in ranges if os.path.exists(p)
            )
            self._start_time = time.time()

            self._emit_status(
                "downloading",
                f"Downloading {self.final_filename} with {self.num_threads} threads...",
            )

            with ThreadPoolExecutor(max_workers=self.num_threads) as executor:
                futures = [
                    executor.submit(self.download_chunk, start, end, part_file, i)
                    for i, (start, end, part_file) in enumerate(ranges)
                ]
                for future in futures:
                    future.result()

            if self._cancel_event.is_set():
                self._cleanup_files([p for _, _, p in ranges])
                return
            if self._pause_event.is_set():
                return

            self.merge_temp_files(output_path, ranges)

        except (DownloadPaused, DownloadCancelled):
            return
        except Exception as e:
            log.exception("task=%s failed in IDMDownloader.start", self.task_id)
            self._emit_status("error", str(e))
            raise
