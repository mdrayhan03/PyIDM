import logging
import os
import shutil
import sys
import time
from typing import Callable, Dict, Optional

import yt_dlp

from core.config_db import get_temp_download_dir

MB = 1024 * 1024
_yt_log = logging.getLogger("pyidm.ytdlp")
_engine_log = logging.getLogger("pyidm.ytdlp.engine")


class _YtDlpLogger:
    def debug(self, msg: str) -> None:
        if msg and not msg.startswith("[debug] "):
            _yt_log.debug(msg)

    def warning(self, msg: str) -> None:
        if msg:
            _yt_log.warning(msg)

    def error(self, msg: str) -> None:
        if msg:
            _yt_log.error(msg)


def _bundled_bin_dir() -> str:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = sys._MEIPASS
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "bin")


def resolve_ffmpeg_location(configured_path: str = "") -> Optional[str]:
    """Return a valid FFmpeg directory/binary path, or None to let yt-dlp use system PATH."""
    custom = (configured_path or "").strip()
    if custom and os.path.exists(custom):
        return custom

    bin_dir = _bundled_bin_dir()
    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    if os.path.isfile(os.path.join(bin_dir, exe_name)):
        return bin_dir

    return None


def resolve_deno_location() -> Optional[str]:
    """Return a valid Deno binary path from bin/ or system PATH, or None."""
    bin_dir = _bundled_bin_dir()
    exe_name = "deno.exe" if sys.platform == "win32" else "deno"
    bundled = os.path.join(bin_dir, exe_name)
    if os.path.isfile(bundled):
        return bundled

    return shutil.which("deno")


def _build_js_runtimes(deno_path: Optional[str]) -> Dict[str, dict]:
    if not deno_path:
        return {}
    return {"deno": {"path": deno_path}}


def _apply_js_opts(opts: dict, deno_path: Optional[str], allow_remote_ejs: bool = False) -> None:
    js_runtimes = _build_js_runtimes(deno_path)
    if js_runtimes:
        opts["js_runtimes"] = js_runtimes
        if allow_remote_ejs:
            opts["remote_components"] = ["ejs:github"]


def get_available_resolutions(url: str, headers: Optional[dict] = None) -> list[dict]:
    """
    Returns a sorted list of selectable quality options for any yt-dlp URL.
    Example: [{"label": "Best Available", "format": "bestvideo+bestaudio/best"},
              {"label": "1080p", "format": "bestvideo[height<=1080]+bestaudio/best[height<=1080]"}, ...]
    """
    clean_headers = {k: v for k, v in (headers or {}).items() if v}
    deno_path = resolve_deno_location()
    opts = {
        "quiet": True,
        "noprogress": True,
        "no_warnings": True,
        "noplaylist": True,
        "logger": _YtDlpLogger(),
        "http_headers": clean_headers,
    }
    _apply_js_opts(opts, deno_path, allow_remote_ejs=False)

    options = [{"label": "Best Available", "format": "bestvideo+bestaudio/best"}]
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        heights = sorted(
            {
                f["height"]
                for f in (info.get("formats") or [])
                if f.get("height") and f.get("vcodec") != "none"
            },
            reverse=True,
        )
        for h in heights:
            options.append({
                "label": f"{h}p",
                "format": f"bestvideo[height<={h}]+bestaudio/best[height<={h}]",
            })
    except Exception as exc:
        _engine_log.warning("Resolution probe fallback for url=%s: %s", url, exc)
        # Fallback presets if probing fails
        for h in (1080, 720, 480, 360):
            options.append({
                "label": f"{h}p",
                "format": f"bestvideo[height<={h}]+bestaudio/best[height<={h}]",
            })

    options.append({"label": "Audio Only (MP3/M4A)", "format": "bestaudio/best"})
    return options


def download_with_ytdlp(
    task_id: str,
    url: str,
    output_path: str,
    headers: Optional[dict] = None,
    on_progress: Optional[Callable[[dict], None]] = None,
    concurrent_fragments: int = 8,
    ffmpeg_location: Optional[str] = None,
    format_selector: Optional[str] = None,
) -> dict:
    """
    Downloads an HLS/DASH/video stream via yt-dlp and reports unified progress,
    per-track dropdown stats, merge duration, and final total time / avg speed.
    """
    notify = on_progress or (lambda data: None)
    clean_headers = {k: v for k, v in (headers or {}).items() if v}

    resolved_ffmpeg = resolve_ffmpeg_location(ffmpeg_location or "")
    has_ffmpeg = bool(resolved_ffmpeg or shutil.which("ffmpeg"))
    resolved_deno = resolve_deno_location()

    _engine_log.info(
        "task=%s starting yt-dlp ffmpeg=%s deno=%s",
        task_id,
        resolved_ffmpeg or ("PATH" if has_ffmpeg else "none"),
        resolved_deno or "none",
    )

    overall_start = time.time()
    merge_start: Optional[float] = None
    merge_duration: float = 0.0
    total_downloaded_all_tracks: Dict[str, int] = {}
    track_stats: Dict[int, dict] = {}
    track_id_map: Dict[str, int] = {}

    track_totals: Dict[str, int] = {}
    track_done: Dict[str, int] = {}
    track_fractions: Dict[str, float] = {}
    completed_tracks = set()
    max_percent_emitted = 0.0

    def _overall_percent(
        fname: str,
        downloaded: int,
        total: int,
        is_done: bool,
        frag_index: Optional[int] = None,
        frag_count: Optional[int] = None,
    ) -> float:
        nonlocal max_percent_emitted
        if total > 0:
            track_totals[fname] = max(track_totals.get(fname, 0), total)
        prev_done = track_done.get(fname, 0)
        cur_done = max(prev_done, downloaded, track_totals.get(fname, 0) if is_done else 0)
        track_done[fname] = cur_done
        if is_done:
            completed_tracks.add(fname)
            track_fractions[fname] = 1.0
        elif total > 0:
            track_fractions[fname] = max(
                track_fractions.get(fname, 0.0),
                min(downloaded / total, 1.0),
            )
        elif frag_index and frag_count and frag_count > 0:
            track_fractions[fname] = max(
                track_fractions.get(fname, 0.0),
                min(frag_index / frag_count, 1.0),
            )
        else:
            track_fractions.setdefault(fname, 0.0)

        expected_tracks = max(
            len(track_fractions),
            len(track_totals),
            1,
        )

        # Byte-weighted progress when every expected track has a known byte total
        if (
            track_totals
            and len(track_totals) >= expected_tracks
            and sum(track_totals.values()) > 0
        ):
            pct = (sum(track_done.values()) / sum(track_totals.values())) * 100.0
        else:
            pct = (sum(track_fractions.values()) / expected_tracks) * 100.0

        pct = max(0.0, min(99.9, pct))
        if pct < max_percent_emitted:
            pct = max_percent_emitted
        else:
            max_percent_emitted = pct
        return round(pct, 1)

    def _get_track_id(name: str) -> int:
        if name not in track_id_map:
            track_id_map[name] = len(track_id_map)
        return track_id_map[name]

    def _snapshot_tracks() -> Dict[int, dict]:
        return {k: dict(v) for k, v in track_stats.items()}

    def _progress_hook(d: dict):
        status = d.get("status")
        fname = os.path.basename(d.get("filename") or output_path)
        tid = _get_track_id(fname)
        now = time.time()

        total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
        downloaded = int(d.get("downloaded_bytes") or 0)
        speed_bps = int(d.get("speed") or 0)

        total_downloaded_all_tracks[fname] = max(
            total_downloaded_all_tracks.get(fname, 0), downloaded
        )

        stat = track_stats.setdefault(
            tid,
            {
                "id": tid,
                "label": f"Track {tid}",
                "downloaded": 0,
                "total": 0,
                "elapsed": 0.0,
                "speed": 0.0,
                "retries": 0,
                "status": "downloading",
                "_start": now,
            },
        )
        elapsed = max(now - stat["_start"], 0.001)
        stat["downloaded"] = downloaded
        stat["total"] = total or downloaded
        stat["elapsed"] = elapsed
        stat["speed"] = (speed_bps / MB) if speed_bps > 0 else ((downloaded / MB) / elapsed)

        if status == "downloading":
            stat["status"] = "downloading"
            pct = _overall_percent(
                fname,
                downloaded,
                total,
                is_done=False,
                frag_index=d.get("fragment_index"),
                frag_count=d.get("fragment_count"),
            )
            notify({
                "task_id": task_id,
                "engine": "yt-dlp",
                "status": "downloading",
                "percent": pct,
                "speed_bps": speed_bps,
                "downloaded_bytes": downloaded,
                "total_bytes": total,
                "eta_seconds": d.get("eta"),
                "fragment": d.get("fragment_index"),
                "total_fragments": d.get("fragment_count"),
                "filename": os.path.basename(output_path),
                "thread_stats": _snapshot_tracks(),
            })
        elif status == "finished":
            stat["status"] = "done"
            stat["downloaded"] = total or downloaded
            stat["total"] = total or downloaded
            pct = _overall_percent(fname, downloaded, total, is_done=True)
            notify({
                "task_id": task_id,
                "engine": "yt-dlp",
                "status": "downloading",
                "percent": pct,
                "speed_bps": 0,
                "downloaded_bytes": downloaded,
                "total_bytes": total,
                "eta_seconds": 0,
                "filename": os.path.basename(output_path),
                "thread_stats": _snapshot_tracks(),
            })

    def _postprocessor_hook(d: dict):
        nonlocal merge_start, merge_duration, max_percent_emitted
        pp_status = d.get("status")
        pp_name = (d.get("postprocessor") or "").lower()

        # Only time the actual ffmpeg merge step, ignore MoveFiles/Fixup hooks
        if "merger" not in pp_name and "merge" not in pp_name:
            return

        merge_tid = _get_track_id("__merge__")

        if pp_status == "started":
            merge_start = time.time()
            max_percent_emitted = max(max_percent_emitted, 99.9)
            track_stats[merge_tid] = {
                "id": merge_tid,
                "label": "Merge",
                "downloaded": sum(total_downloaded_all_tracks.values()),
                "total": sum(total_downloaded_all_tracks.values()),
                "elapsed": 0.0,
                "speed": 0.0,
                "retries": 0,
                "status": "merging",
                "_start": merge_start,
            }
            notify({
                "task_id": task_id,
                "engine": "yt-dlp",
                "status": "merging",
                "percent": 100.0,
                "speed_bps": 0,
                "filename": os.path.basename(output_path),
                "thread_stats": _snapshot_tracks(),
            })
        elif pp_status == "finished" and merge_start is not None:
            merge_duration = max(time.time() - merge_start, 0.01)
            if merge_tid in track_stats:
                track_stats[merge_tid]["elapsed"] = merge_duration
                track_stats[merge_tid]["status"] = "done"
            merge_start = None  # prevent subsequent hooks from overwriting

    state = {"already_existed": False}

    class _TaskYtDlpLogger(_YtDlpLogger):
        def debug(self, msg: str) -> None:
            if msg and "has already been downloaded" in msg:
                state["already_existed"] = True
            super().debug(msg)

    ydl_opts = {
        "outtmpl": os.path.basename(output_path),
        "paths": {"home": os.path.dirname(output_path), "temp": get_temp_download_dir(None, task_id)},
        "concurrent_fragment_downloads": concurrent_fragments,
        "http_headers": clean_headers,
        "hls_prefer_native": True,
        "noplaylist": True,
        "quiet": True,
        "noprogress": True,
        "no_warnings": True,
        "logger": _TaskYtDlpLogger(),
        "progress_hooks": [_progress_hook],
        "postprocessor_hooks": [_postprocessor_hook],
    }

    _apply_js_opts(ydl_opts, resolved_deno, allow_remote_ejs=False)

    if has_ffmpeg:
        ydl_opts["format"] = format_selector or "bestvideo+bestaudio/best"
        ydl_opts["merge_output_format"] = "mp4"
        if resolved_ffmpeg:
            ydl_opts["ffmpeg_location"] = resolved_ffmpeg
    else:
        base, _ = os.path.splitext(output_path)
        ydl_opts["outtmpl"] = f"{base}_%(format_id)s.%(ext)s"
        ydl_opts["format"] = "bestvideo,bestaudio/best"

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])

        # Emit true final completion event AFTER download + ffmpeg merge finish
        total_elapsed = max(time.time() - overall_start, 0.001)
        final_bytes = (
            os.path.getsize(output_path)
            if os.path.exists(output_path)
            else sum(total_downloaded_all_tracks.values())
        )
        already_existed = bool(state["already_existed"])
        avg_speed_bps = 0 if already_existed else int(final_bytes / total_elapsed)

        _engine_log.info(
            "task=%s finished yt-dlp in %.2fs merge=%.2fs bytes=%d tracks=%d already_exists=%s",
            task_id,
            total_elapsed,
            merge_duration,
            final_bytes,
            len(track_stats),
            already_existed,
        )

        notify({
            "task_id": task_id,
            "engine": "yt-dlp",
            "status": "finished",
            "percent": 100.0,
            "speed_bps": avg_speed_bps,
            "downloaded_bytes": int(final_bytes),
            "total_bytes": int(final_bytes),
            "eta_seconds": 0,
            "total_time": total_elapsed,
            "merge_time": merge_duration,
            "already_exists": already_existed,
            "filename": os.path.basename(output_path),
            "thread_stats": _snapshot_tracks(),
        })
        return {
            "ok": True,
            "task_id": task_id,
            "output_path": output_path,
            "already_exists": already_existed,
        }

    except Exception as e:
        _engine_log.exception(
            "yt-dlp failed for task_id=%s url=%s output_path=%s",
            task_id,
            url,
            output_path,
        )
        notify({
            "task_id": task_id,
            "engine": "yt-dlp",
            "status": "error",
            "error": str(e),
            "filename": os.path.basename(output_path),
            "thread_stats": _snapshot_tracks(),
        })
        return {"ok": False, "task_id": task_id, "error": str(e)}
