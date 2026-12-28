import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, Optional
from urllib.parse import urlparse

from kivy.clock import Clock
from kivy.core.clipboard import Clipboard
from kivy.core.window import Window
from kivy.lang import Builder
from kivy.properties import (
    BooleanProperty,
    ListProperty,
    NumericProperty,
    StringProperty,
)
from kivy.utils import platform
from kivymd.app import MDApp
from kivymd.uix.behaviors import HoverBehavior
from kivymd.uix.boxlayout import MDBoxLayout
from kivymd.uix.button import MDFlatButton, MDIconButton, MDRaisedButton
from kivymd.uix.card import MDCard
from kivymd.uix.dialog import MDDialog
from kivymd.uix.label import MDLabel
from kivymd.uix.menu import MDDropdownMenu

try:
    from kivymd.uix.pickers.datepicker import MDDatePicker
except ImportError:
    MDDatePicker = None
from kivymd.uix.scrollview import MDScrollView
from kivymd.uix.snackbar import Snackbar
from plyer import notification

from core.config_db import ConfigDB, get_config_db, get_default_db_path
from core.debug_log import get_log_dir, log_exception, log_stream_health, setup_logging
from core.router import DownloadRouter
from core.ytdlp_engine import get_available_resolutions

log = logging.getLogger("pyidm.ui")

log_path = setup_logging(level=logging.DEBUG)
log_stream_health("startup")

MB = 1024 * 1024
HISTORY_PAGE_SIZE = 7

STATUS_META = {
    "probing": ([0.95, 0.78, 0.25, 1], "magnify"),
    "downloading": ([0.25, 0.68, 0.98, 1], "download"),
    "merging": ([0.75, 0.50, 0.98, 1], "call-merge"),
    "paused": ([0.95, 0.60, 0.20, 1], "pause-circle-outline"),
    "pending": ([0.95, 0.78, 0.25, 1], "clock-outline"),
    "finished": ([0.22, 0.82, 0.48, 1], "check-circle-outline"),
    "completed": ([0.22, 0.82, 0.48, 1], "check-circle-outline"),
    "done": ([0.22, 0.82, 0.48, 1], "check-circle-outline"),
    "cancelled": ([0.65, 0.68, 0.74, 1], "cancel"),
    "error": ([0.95, 0.30, 0.34, 1], "alert-circle-outline"),
    "failed": ([0.95, 0.30, 0.34, 1], "alert-circle-outline"),
    "queued": ([0.95, 0.78, 0.25, 1], "clock-outline"),
}


def resource_path(*parts: str) -> str:
    """Resolve asset paths for both dev mode and PyInstaller bundles."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = sys._MEIPASS
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, *parts)


def format_size(num_bytes: int) -> str:
    if not num_bytes or num_bytes <= 0:
        return "Unknown"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def start_android_download_service(url: str, db_path: str, output_dir: str):
    """Starts the Android Foreground Service via PyJNIus on Android devices."""
    if platform != "android":
        return False

    from android.permissions import Permission, request_permissions
    from jnius import autoclass

    request_permissions([
        Permission.POST_NOTIFICATIONS,
        Permission.WRITE_EXTERNAL_STORAGE,
        Permission.READ_EXTERNAL_STORAGE,
    ])

    service = autoclass("org.pyidm.pyidm.ServiceDownloader")
    mActivity = autoclass("org.kivy.android.PythonActivity").mActivity

    argument = json.dumps({
        "url": url,
        "db_path": db_path,
        "output_dir": output_dir,
    })

    service.start(
        mActivity,
        "icon",
        "PyIDM Manager",
        "Downloading in background...",
        argument,
    )
    return True


def format_user_error(raw_error: str) -> str:
    """Convert raw network/library exceptions into concise, user-friendly UI text."""
    if not raw_error:
        return "Download failed. Please try again."
    low = raw_error.lower()
    if "429" in low or "too many requests" in low:
        return "Server rate limit reached (429). Please try again later."
    if "timeout" in low or "timed out" in low:
        return "Connection timed out. Check your internet and retry."
    if "403" in low or "forbidden" in low:
        return "Access denied (403). The link may have expired."
    if "404" in low or "not found" in low:
        return "File not found on server (404)."
    if "permission" in low or "winerror 5" in low:
        return "Permission denied writing to the download folder."
    if "no space" in low or "enospc" in low:
        return "Not enough disk space in the download folder."
    if "connection" in low or "max retries" in low or "nameresolutionerror" in low:
        return "Network connection failed. Check your internet."
    if "cancelled" in low:
        return "Download cancelled."
    return "Download failed. Check logs for details."


class HoverIconButton(MDIconButton, HoverBehavior):
    def on_enter(self, *args):
        if not self.disabled:
            Window.set_system_cursor("hand")

    def on_leave(self, *args):
        Window.set_system_cursor("arrow")


class HoverRaisedButton(MDRaisedButton, HoverBehavior):
    def on_enter(self, *args):
        if not self.disabled:
            Window.set_system_cursor("hand")

    def on_leave(self, *args):
        Window.set_system_cursor("arrow")


class ThreadRow(MDBoxLayout):
    thread_label = StringProperty("T0")
    bytes_text = StringProperty("0.00 / 0.00 MB")
    time_text = StringProperty("0.0s")
    speed_text = StringProperty("0.00 MB/s")
    retry_text = StringProperty("0")
    has_retries = BooleanProperty(False)
    status_text = StringProperty("pending")
    status_color = ListProperty([0.65, 0.70, 0.78, 1])


class SniffedItemRow(MDCard):
    title_text = StringProperty("")
    meta_text = StringProperty("")
    poster_url = StringProperty("")
    is_picked = BooleanProperty(False)

    def __init__(self, item: dict, engine: str, pick_callback, remove_callback, **kwargs):
        super().__init__(**kwargs)
        panel = self.ids.get("thread_panel")
        self._thread_panel = panel.__self__ if hasattr(panel, "__self__") else panel
        rows_box = self.ids.get("thread_rows_box")
        self._thread_rows_box = rows_box.__self__ if hasattr(rows_box, "__self__") else rows_box
        if self._thread_panel is not None and not self.expanded and self._thread_panel.parent is self:
            self.remove_widget(self._thread_panel)
        self.item = item
        self.engine = engine
        self.pick_callback = pick_callback
        self.remove_callback = remove_callback
        self.title_text = item.get("title") or "Untitled"
        self.poster_url = item.get("poster") or ""
        size = item.get("size", 0)
        size_str = (
            f"{size / 1024:.1f} KB"
            if 0 < size < 1024 * 1024
            else (f"{size / (1024 * 1024):.1f} MB" if size else "Unknown")
        )
        self.meta_text = (
            f"[{engine.upper()}]  •  {item.get('kind', '')}  •  "
            f"{size_str}  •  score {item.get('score', 0)}"
        )

    def on_pick(self):
        if self.is_picked:
            return
        self.is_picked = True
        self.pick_callback(self.item)

    def on_remove(self):
        self.remove_callback(self)


class SnifferContent(MDBoxLayout):
    pass


class HistoryRow(MDCard):
    title_text = StringProperty("")
    meta_text = StringProperty("")
    detail_summary = StringProperty("")
    status_badge = StringProperty("DONE")
    status_color = ListProperty([0.22, 0.82, 0.48, 1])
    status_icon = StringProperty("check-circle-outline")
    expanded = BooleanProperty(False)

    def __init__(self, record: dict, retry_callback, delete_callback, **kwargs):
        super().__init__(**kwargs)
        self._detail_panel = self.ids.get("detail_panel")
        if self._detail_panel is not None and not self.expanded and self._detail_panel.parent is self:
            self.remove_widget(self._detail_panel)
        self.record = record
        self.retry_callback = retry_callback
        self.delete_callback = delete_callback

        status = (record.get("status") or "pending").lower()
        color, icon = STATUS_META.get(status, ([0.85, 0.85, 0.85, 1], "file-outline"))
        self.status_badge = status.upper()
        self.status_color = color
        self.status_icon = icon
        self.title_text = record.get("title") or record.get("url") or "Untitled"

        meta = record.get("meta") or {}
        ts = record.get("created_at")
        date_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""
        parts = [date_str, f"{record.get('thread_count', 1)}T"]
        already_exists = bool(
            meta.get("already_exists") or meta.get("already_exist")
        )
        if already_exists:
            parts.append("ALREADY EXISTS")
        else:
            if meta.get("total_time"):
                parts.append(f"{meta['total_time']:.1f}s")
            if meta.get("avg_speed"):
                parts.append(f"{meta['avg_speed'] / MB:.2f} MB/s")
        if meta.get("error"):
            parts.append(format_user_error(str(meta["error"])))
        self.meta_text = "  •  ".join(p for p in parts if p)

        detail_lines = [
            f"[b]Threads:[/b] {record.get('thread_count', 1)}",
            f"[b]Total Time:[/b] {meta['total_time']:.2f}s" if meta.get("total_time") else "[b]Total Time:[/b] —",
            f"[b]Avg Speed:[/b] {meta['avg_speed'] / MB:.2f} MB/s" if meta.get("avg_speed") else "[b]Avg Speed:[/b] —",
        ]
        if meta.get("merge_time"):
            detail_lines.append(f"[b]Merge Time:[/b] {meta['merge_time']:.2f}s")
        if meta.get("output_dir"):
            detail_lines.append(f"[b]Saved To:[/b] {meta['output_dir']}")
        if record.get("url"):
            detail_lines.append(f"[b]URL:[/b] {record['url']}")
        if meta.get("error"):
            detail_lines.append(f"[b]Error:[/b] {format_user_error(str(meta['error']))}")
        self.detail_summary = "\n".join(detail_lines)

    def toggle_expand(self):
        new_state = not self.expanded
        if new_state and self.parent is not None:
            for sibling in list(self.parent.children):
                if sibling is not self and isinstance(sibling, HistoryRow) and sibling.expanded:
                    sibling.set_expanded(False)
        self.set_expanded(new_state)

    def set_expanded(self, value: bool):
        self.expanded = value
        panel = self.ids.get("detail_panel")
        if panel is not None:
            if self.expanded and panel.parent is None:
                self.add_widget(panel)
            elif not self.expanded and panel.parent is self:
                self.remove_widget(panel)
        Clock.schedule_once(self._refresh_layout, 0)


class HistoryRowDesktop(HistoryRow):
    pass


class HistoryRowPhone(HistoryRow):
    pass

    def _refresh_layout(self, _dt):
        self.do_layout()
        if self.parent:
            self.parent.do_layout()

    def on_retry(self):
        self.retry_callback(self.record)

    def on_delete(self):
        self.delete_callback(self)


class DownloadCard(MDCard):
    filename = StringProperty("Preparing...")
    engine_name = StringProperty("idm")
    engine_badge = StringProperty("[IDM]")
    status_badge = StringProperty("PROBING")
    status_color = ListProperty([0.95, 0.78, 0.25, 1])
    status_icon = StringProperty("magnify")
    progress = NumericProperty(0)
    detail_text = StringProperty("Waiting to connect...")
    is_paused = BooleanProperty(False)
    is_finished = BooleanProperty(False)
    expanded = BooleanProperty(False)

    def __init__(
        self,
        item: dict,
        router: DownloadRouter,
        config_db: ConfigDB,
        remove_callback,
        **kwargs,
    ):
        super().__init__(**kwargs)
        panel = self.ids.get("thread_panel")
        self._thread_panel = panel.__self__ if hasattr(panel, "__self__") else panel
        rows_box = self.ids.get("thread_rows_box")
        self._thread_rows_box = rows_box.__self__ if hasattr(rows_box, "__self__") else rows_box
        if self._thread_panel is not None and not self.expanded and self._thread_panel.parent is self:
            self.remove_widget(self._thread_panel)
        self.item = item
        self.router = router
        self.config_db = config_db
        self.remove_callback = remove_callback
        self.task_id: Optional[str] = None
        self._thread_rows: Dict[int, ThreadRow] = {}
        self._refresh_scheduled = False
        self._last_ui_update = 0.0

        self.engine_name = router.choose_engine(item)
        self.engine_badge = f"[{self.engine_name.upper()}]"
        self.filename = (
            item.get("filename")
            or item.get("title")
            or os.path.basename(urlparse(item["url"]).path)
            or "Preparing..."
        )

    def toggle_expand(self):
        self.expanded = not self.expanded
        panel = self.ids.get("thread_panel")
        if panel is not None:
            if self.expanded:
                if panel.parent is None:
                    self.add_widget(panel)
            else:
                if panel.parent is self:
                    self.remove_widget(panel)
        self._schedule_refresh_layout()

    def _schedule_refresh_layout(self):
        if self._refresh_scheduled:
            return
        self._refresh_scheduled = True
        Clock.schedule_once(self._run_refresh_layout, 0)

    def _run_refresh_layout(self, _dt):
        self._refresh_scheduled = False
        self._refresh_layout()

    def _refresh_layout(self):
        # KV bindings on thread_panel (height/opacity/disabled) own its state;
        # only trigger layout passes so DownloadCard and download_list settle.
        self.do_layout()
        if self.parent:
            self.parent.do_layout()

    def _apply_thread_stats(self, snapshot: dict):
        box = self._thread_rows_box
        if box is None:
            return
        changed = False
        for tid in sorted(snapshot.keys()):
            info = snapshot[tid]
            label = info.get("label") or f"Thread {tid}"
            row = self._thread_rows.get(tid)
            if row is None:
                row = ThreadRow(thread_label=label)
                self._thread_rows[tid] = row
                box.add_widget(row)
                changed = True
            elif row.thread_label != label:
                row.thread_label = label

            dl_mb = info.get("downloaded", 0) / MB
            tot_mb = info.get("total", 0) / MB if info.get("total") else 0.0
            row.bytes_text = f"{dl_mb:.2f} / {tot_mb:.2f} MB"
            row.time_text = f"{info.get('elapsed', 0.0):.1f}s"
            row.speed_text = f"{info.get('speed', 0.0):.2f} MB/s"
            row.retry_text = str(info.get("retries", 0))
            row.has_retries = info.get("retries", 0) > 0
            row.status_text = str(info.get("status", ""))

            st = row.status_text.lower()
            if st == "done" or st.endswith("s"):
                row.status_color = [0.22, 0.82, 0.48, 1]
            elif st == "error":
                row.status_color = [0.95, 0.30, 0.34, 1]
            elif "merging" in st:
                row.status_color = [0.75, 0.50, 0.98, 1]
            elif "429" in st or "retry" in st:
                row.status_color = [0.95, 0.65, 0.25, 1]
            else:
                row.status_color = [0.35, 0.72, 0.98, 1]

        if changed and self.expanded:
            self._schedule_refresh_layout()

    def apply_unified_progress(self, data: dict):
        status = data.get("status", "downloading")
        is_terminal = status in ("merging", "finished", "completed", "cancelled", "error")
        now = time.monotonic()

        # Throttle high-frequency downloading ticks so KV layouts stay responsive
        if not is_terminal and (now - self._last_ui_update) < 0.12:
            return
        self._last_ui_update = now

        if data.get("filename"):
            self.filename = data["filename"]

        if data.get("thread_stats"):
            self._apply_thread_stats(data["thread_stats"])

        color, icon = STATUS_META.get(status, ([0.9, 0.9, 0.9, 1], "file-outline"))
        self.status_badge = status.upper()
        self.status_color = color
        self.status_icon = icon

        pct = float(data.get("percent") or 0.0)
        dl_mb = (data.get("downloaded_bytes") or 0) / MB
        tot_mb = (data.get("total_bytes") or 0) / MB
        speed_mb_s = (data.get("speed_bps") or 0) / MB

        if status == "downloading":
            self.is_paused = False
            self.is_finished = False
            # Cap active downloading progress at 99% so multi-stream/partial totals don't spike to 100% early
            self.progress = max(0.0, min(pct, 99.0))
            frag = data.get("fragment")
            tot_frags = data.get("total_fragments")
            if frag and tot_frags:
                self.detail_text = (
                    f"{pct:.1f}%  •  {speed_mb_s:.2f} MB/s  •  Frag {frag}/{tot_frags}"
                )
            elif tot_mb > 0:
                self.detail_text = (
                    f"{dl_mb:.2f} / {tot_mb:.2f} MB  •  {pct:.1f}%  •  {speed_mb_s:.2f} MB/s"
                )
            else:
                self.detail_text = f"{dl_mb:.2f} MB  •  {speed_mb_s:.2f} MB/s"
        elif status == "merging":
            self.progress = 100
            self.detail_text = "Merging audio & video..."
        elif status == "paused":
            self.is_paused = True
            self.detail_text = "Paused"
        elif status in ("finished", "completed"):
            self.is_finished = True
            self.is_paused = False
            self.progress = 100
            if data.get("already_exists"):
                self.detail_text = f"Already exists  •  {self.filename}"
                return
            total_time = data.get("total_time")
            merge_time = data.get("merge_time", 0.0)
            parts = [f"Completed  •  {self.filename}"]
            if total_time:
                parts.append(f"Total: {total_time:.1f}s")
            if speed_mb_s > 0:
                parts.append(f"Avg: {speed_mb_s:.2f} MB/s")
            if merge_time and merge_time > 0:
                parts.append(f"Merge: {merge_time:.1f}s")
            self.detail_text = "  •  ".join(parts)
        elif status == "cancelled":
            self.is_finished = True
            self.is_paused = False
            self.detail_text = "Cancelled"
        elif status == "error":
            self.is_finished = True
            self.is_paused = False
            self.detail_text = format_user_error(data.get("error") or "")
        elif status == "queued":
            self.is_paused = False
            self.is_finished = False
            self.progress = 0
            pos = data.get("queue_pos")
            self.detail_text = (
                f"Queued (position #{pos}) - waiting for free slot..."
                if pos
                else "Queued - waiting..."
            )

    def on_toggle_pause(self):
        if not self.task_id or self.is_finished:
            return
        if self.engine_name == "yt-dlp":
            app = MDApp.get_running_app()
            if app and hasattr(app, "_notify"):
                app._notify("Pause/resume is not supported for yt-dlp streams.")
            return
        if self.is_paused:
            self.task_id = self.router.start_download(self.item, task_id=self.task_id)
            self.is_paused = False
        else:
            self.router.pause(self.task_id)

    def on_cancel_or_remove(self):
        if self.is_finished or platform == "android":
            self.remove_callback(self)
            return
        if self.task_id:
            cancelled = self.router.cancel(self.task_id)
            if cancelled or self.engine_name == "yt-dlp":
                self.is_finished = True
                self.remove_callback(self)
        else:
            self.remove_callback(self)


class SettingsContent(MDBoxLayout):
    pass


class PyIDMApp(MDApp):
    settings_dialog: Optional[MDDialog] = None
    sniffer_dialog: Optional[MDDialog] = None

    def copy_log_path(self):
        log_file = get_log_dir() / "pyidm.log"
        Clipboard.copy(str(log_file))
        self._notify("Log path copied to clipboard.")

    def build(self):
        from kivy.base import ExceptionHandler, ExceptionManager

        app_ref = self

        class _PyIDMExceptionHandler(ExceptionHandler):
            def handle_exception(self, inst):
                log_exception("Unhandled UI exception", inst)
                try:
                    app_ref._notify("An unexpected UI error occurred. Check logs for details.")
                except Exception:
                    pass
                return ExceptionManager.PASS

        ExceptionManager.add_handler(_PyIDMExceptionHandler())
        self.title = "PyIDM Manager"

        if platform != "android":
            icon_path = resource_path("assets", "icon_512.png")
            if os.path.exists(icon_path):
                self.icon = icon_path
                Window.set_icon(icon_path)

        self._window_minimized = False
        self._window_focused = True
        self._notified_tasks = set()

        Window.bind(
            on_minimize=lambda *a: setattr(self, "_window_minimized", True),
            on_restore=lambda *a: setattr(self, "_window_minimized", False),
            focus=lambda inst, val: setattr(self, "_window_focused", bool(val)),
        )

        self.theme_cls.theme_style = "Dark"
        self.theme_cls.primary_palette = "Blue"
        self.theme_cls.accent_palette = "Teal"

        db_path = get_default_db_path()
        self.config_db = get_config_db(db_path)
        log.info("App using ConfigDB at %s", self.config_db.db_path)

        self.cards: Dict[str, DownloadCard] = {}
        self._pending_progress: Dict[str, dict] = {}
        self._progress_lock = threading.Lock()
        self._drain_event = None

        self.router = DownloadRouter(
            config_db=self.config_db,
            on_progress=self._on_router_progress_bg,
        )
        self._sniffer = None
        self._sniffer_content: Optional[SnifferContent] = None
        self._seen_sniffed_urls = set()
        self._sniffed_by_title = {}
        self._history_offset = 0
        self._filter_status = None
        self._filter_engine = None
        self._filter_start_ts = None
        self._filter_end_ts = None
        self._filter_oldest_first = False
        self._active_menu = None

        for page in ("home.kv", "history.kv", "settings.kv", "about.kv"):
            Builder.load_file(resource_path("ui", "pages", page))
        return Builder.load_file(resource_path("ui", "main.kv"))

    def on_start(self):
        self._ensure_output_dir()
        self._ensure_ffmpeg()
        self._ensure_deno()
        self._drain_event = Clock.schedule_interval(self._drain_progress, 0.12)

    def _detect_ffmpeg_dir(self) -> str:
        from core.ffmpeg_manager import find_ffmpeg_dir

        return find_ffmpeg_dir(self.config_db, self.user_data_dir, resource_path("bin"))

    def _ensure_ffmpeg(self):
        if self._detect_ffmpeg_dir():
            return

        from core.ffmpeg_manager import download_ffmpeg_async

        self._notify("Downloading required component: FFmpeg...")

        def _on_done(ok: bool, info: str):
            msg = (
                "FFmpeg installed successfully."
                if ok
                else "FFmpeg auto-download failed. You can set it in Settings."
            )
            Clock.schedule_once(lambda _dt: self._notify(msg), 0)

        download_ffmpeg_async(platform, self.user_data_dir, self.config_db, on_done=_on_done)

    def _ensure_deno(self):
        if platform == "android":
            return

        from core.ffmpeg_manager import download_deno_async, find_deno_dir

        if find_deno_dir(self.user_data_dir, resource_path("bin")):
            return

        download_deno_async(platform, self.user_data_dir)

    def _ensure_output_dir(self) -> bool:
        out_dir = (self.config_db.get("output_dir") or "").strip()
        if not out_dir or not os.path.isdir(out_dir):
            self.switch_screen("settings")
            content = self._screen_ids("settings").get("settings_page_content")
            if content is not None:
                content.ids.settings_error_label.text = (
                    "Please select a valid download folder to continue."
                )
            return False
        return True

    def _notify(self, text: str):
        Snackbar(
            MDLabel(
                text=text,
                theme_text_color="Custom",
                text_color=(1, 1, 1, 1),
            ),
            snackbar_x="10dp",
            snackbar_y="10dp",
            size_hint_x=0.95,
        ).open()

    def _send_os_notification(self, title: str, message: str):
        """Send a native OS notification in a background thread."""
        icon = (
            resource_path("assets", "icon.ico")
            if sys.platform == "win32"
            else resource_path("assets", "icon_512.png")
        )
        icon_arg = icon if os.path.exists(icon) else ""

        def _dispatch():
            try:
                notification.notify(
                    title=title,
                    message=message[:250],
                    app_name="PyIDM Manager",
                    app_icon=icon_arg,
                    timeout=6,
                )
            except Exception as exc:
                log_exception("OS notification failed", exc)

        threading.Thread(target=_dispatch, name="notify", daemon=True).start()

    def _show_download_popup(self, title: str, message: str):
        """Show an in-app popup dialog."""
        dialog = MDDialog(
            title=title,
            text=message,
            buttons=[
                MDRaisedButton(
                    text="OK",
                    on_release=lambda x: dialog.dismiss(),
                )
            ],
        )
        dialog.open()

    # ------------------------------------------------------------------
    # Screen Navigation & History Pagination
    # ------------------------------------------------------------------
    def switch_screen(self, name: str):
        sm = self.root.ids.screen_manager
        bar = self.root.ids.top_bar
        sm.current = name
        titles = {
            "active": "PyIDM Manager",
            "history": "Download History",
            "settings": "Downloader Settings",
            "about": "About & Diagnostics",
        }
        bar.title = titles.get(name, "PyIDM Manager")
        if name == "history":
            Clock.schedule_once(lambda _dt: self.load_history(reset=True), 0.5)
        elif name == "settings":
            content = self._screen_ids("settings").get("settings_page_content")
            if content is not None:
                s = self.config_db.get_all()
                content.ids.settings_error_label.text = ""
                content.ids.auto_threads_switch.active = bool(s.get("auto_threads", True))
                content.ids.max_threads_input.text = str(s.get("max_threads", 8))
                content.ids.timeout_input.text = str(s.get("timeout", 30))
                content.ids.max_retries_input.text = str(s.get("max_retries", 5))
                content.ids.max_concurrent_input.text = str(s.get("max_concurrent_downloads", 3))
                content.ids.concurrent_fragments_input.text = str(s.get("concurrent_fragments", 8))
                ffmpeg_dir = (s.get("ffmpeg_location") or "").strip()
                if not ffmpeg_dir:
                    ffmpeg_dir = self._detect_ffmpeg_dir()
                    if ffmpeg_dir:
                        self.config_db.set("ffmpeg_location", ffmpeg_dir)
                content.ids.ffmpeg_location_input.text = ffmpeg_dir
                content.ids.output_dir_input.text = (s.get("output_dir") or "").strip()
        elif name == "about":
            content = self._screen_ids("about").get("about_page_content")
            if content is not None and not hasattr(content, "_bug_report_box"):
                box = content.ids.get("bug_report_box")
                if box is not None and box.parent is not None:
                    content._bug_report_parent = box.parent
                    box.parent.remove_widget(box)
                    content._bug_report_box = box

    def _screen_ids(self, screen_name: str):
        return self.root.ids.screen_manager.get_screen(screen_name).ids

    def save_settings_from_page(self):
        content = self._screen_ids("settings").get("settings_page_content")
        if content is None:
            return
        try:
            max_threads = max(1, min(16, int(content.ids.max_threads_input.text.strip())))
            timeout = max(5, int(content.ids.timeout_input.text.strip()))
            max_retries = max(0, int(content.ids.max_retries_input.text.strip()))
            max_conc = max(1, min(10, int(content.ids.max_concurrent_input.text.strip())))
            conc_frags = max(1, min(16, int(content.ids.concurrent_fragments_input.text.strip())))
        except ValueError:
            content.ids.settings_error_label.text = "Please enter valid numeric values."
            return

        ffmpeg_loc = content.ids.ffmpeg_location_input.text.strip()
        if ffmpeg_loc == "Empty":
            ffmpeg_loc = ""
        out_dir = content.ids.output_dir_input.text.strip()
        if out_dir == "Empty":
            out_dir = ""

        self.config_db.set("auto_threads", bool(content.ids.auto_threads_switch.active))
        self.config_db.set("max_threads", max_threads)
        self.config_db.set("timeout", timeout)
        self.config_db.set("max_retries", max_retries)
        self.config_db.set("max_concurrent_downloads", max_conc)
        self.config_db.set("concurrent_fragments", conc_frags)
        self.config_db.set("ffmpeg_location", ffmpeg_loc)
        self.config_db.set("output_dir", out_dir)
        self._notify("Settings saved.")
        self.switch_screen("active")

    def toggle_screen(self):
        sm = self.root.ids.screen_manager
        bar = self.root.ids.top_bar
        if sm.current == "active":
            sm.current = "history"
            bar.title = "Download History"
            bar.right_action_items = [
                ["arrow-left", lambda x: self.toggle_screen()],
                ["cog", lambda x: self.open_settings_dialog()],
            ]
            self.load_history(reset=True)
        else:
            sm.current = "active"
            bar.title = "PyIDM Manager"
            bar.right_action_items = [
                ["history", lambda x: self.toggle_screen()],
                ["cog", lambda x: self.open_settings_dialog()],
            ]

    def _show_dropdown(self, caller, items):
        if self._active_menu:
            self._active_menu.dismiss()
        self._active_menu = MDDropdownMenu(
            caller=caller,
            items=items,
            width_mult=3,
        )
        self._active_menu.open()

    def open_history_status_menu(self, caller):
        options = [
            ("All", None),
            ("Done", "done"),
            ("Downloading", "downloading"),
            ("Pending", "pending"),
            ("Failed", "failed"),
            ("Cancelled", "cancelled"),
        ]

        def _pick(label, val):
            self._filter_status = val
            caller.text = f"Status: {label}"
            self._active_menu.dismiss()
            self.load_history(reset=True)

        items = [
            {
                "text": lbl,
                "viewclass": "OneLineListItem",
                "on_release": lambda label=lbl, value=val: _pick(label, value),
            }
            for lbl, val in options
        ]
        self._show_dropdown(caller, items)

    def open_history_engine_menu(self, caller):
        options = [("All", None), ("IDM", "idm"), ("yt-dlp", "yt-dlp")]

        def _pick(label, val):
            self._filter_engine = val
            caller.text = f"Engine: {label}"
            self._active_menu.dismiss()
            self.load_history(reset=True)

        items = [
            {
                "text": lbl,
                "viewclass": "OneLineListItem",
                "on_release": lambda label=lbl, value=val: _pick(label, value),
            }
            for lbl, val in options
        ]
        self._show_dropdown(caller, items)

    def open_history_sort_menu(self, caller):
        options = [("Newest", False), ("Oldest", True)]

        def _pick(label, oldest):
            self._filter_oldest_first = oldest
            caller.text = f"Sort: {label}"
            self._active_menu.dismiss()
            self.load_history(reset=True)

        items = [
            {
                "text": lbl,
                "viewclass": "OneLineListItem",
                "on_release": lambda label=lbl, old=oldest: _pick(label, old),
            }
            for lbl, oldest in options
        ]
        self._show_dropdown(caller, items)

    def open_history_date_menu(self, caller):
        def _set_preset(label, days):
            self._active_menu.dismiss()
            if days is None:
                self._filter_start_ts = None
                self._filter_end_ts = None
            else:
                now = datetime.now()
                start = (now - timedelta(days=days)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                self._filter_start_ts = start.timestamp()
                self._filter_end_ts = now.timestamp()
            caller.text = f"Date: {label}"
            self.load_history(reset=True)

        def _open_picker():
            self._active_menu.dismiss()
            picker = MDDatePicker(mode="range")
            picker.bind(
                on_save=lambda inst, value, date_range: self._on_date_range_picked(
                    caller, date_range
                )
            )
            picker.open()

        items = [
            {
                "text": "All time",
                "viewclass": "OneLineListItem",
                "on_release": lambda: _set_preset("All", None),
            },
            {
                "text": "Today",
                "viewclass": "OneLineListItem",
                "on_release": lambda: _set_preset("Today", 0),
            },
            {
                "text": "Last 7 days",
                "viewclass": "OneLineListItem",
                "on_release": lambda: _set_preset("7d", 7),
            },
            {
                "text": "Last 30 days",
                "viewclass": "OneLineListItem",
                "on_release": lambda: _set_preset("30d", 30),
            },
        ]
        if MDDatePicker is not None:
            items.append(
                {
                    "text": "Custom range...",
                    "viewclass": "OneLineListItem",
                    "on_release": _open_picker,
                }
            )
        self._show_dropdown(caller, items)

    def _on_date_range_picked(self, caller, date_range):
        if not date_range:
            return
        start_date = date_range[0]
        end_date = date_range[-1]
        start_dt = datetime(start_date.year, start_date.month, start_date.day, 0, 0, 0)
        end_dt = datetime(end_date.year, end_date.month, end_date.day, 23, 59, 59)
        self._filter_start_ts = start_dt.timestamp()
        self._filter_end_ts = end_dt.timestamp()
        caller.text = f"{start_date.strftime('%b %d')} – {end_date.strftime('%b %d')}"
        self.load_history(reset=True)

    def reset_history_filters(self):
        self._filter_status = None
        self._filter_engine = None
        self._filter_start_ts = None
        self._filter_end_ts = None
        self._filter_oldest_first = False
        h_ids = self._screen_ids("history")
        h_ids.history_search.text = ""
        h_ids.history_threads.text = ""
        h_ids.history_status_btn.text = "Status: All"
        h_ids.history_engine_btn.text = "Engine: All"
        h_ids.history_date_btn.text = "Date: All"
        h_ids.history_sort_btn.text = "Sort: Newest"
        self.load_history(reset=True)

    def schedule_load_history(self, *_args):
        ev = getattr(self, "_history_debounce_ev", None)
        if ev is not None:
            ev.cancel()
        self._history_debounce_ev = Clock.schedule_once(lambda _dt: self.load_history(reset=True), 0.25)

    def _make_history_loading_widget(self):
        from kivymd.uix.spinner import MDSpinner

        container = MDBoxLayout(
            orientation="vertical",
            spacing="12dp",
            padding=["0dp", "32dp", "0dp", "32dp"],
            size_hint_y=None,
            height="120dp",
        )
        spinner = MDSpinner(
            size_hint=(None, None),
            size=("36dp", "36dp"),
            pos_hint={"center_x": 0.5},
            active=True,
        )
        label = MDLabel(
            text="Loading history...",
            halign="center",
            theme_text_color="Secondary",
            font_style="Body2",
            size_hint_y=None,
            height="24dp",
        )
        container.add_widget(spinner)
        container.add_widget(label)
        return container

    def load_history(self, reset: bool = True):
        h_ids = self._screen_ids("history")
        box = h_ids.history_list
        load_more_btn = h_ids.load_more_btn

        req_id = getattr(self, "_history_req_id", 0) + 1
        self._history_req_id = req_id

        chunk_ev = getattr(self, "_history_chunk_ev", None)
        if chunk_ev is not None:
            chunk_ev.cancel()
            self._history_chunk_ev = None

        if reset:
            self._history_offset = 0
            box.clear_widgets()
            load_more_btn.opacity = 0
            load_more_btn.disabled = True
            box.add_widget(self._make_history_loading_widget())

        search = h_ids.history_search.text.strip() or None
        raw_threads = h_ids.history_threads.text.strip()
        thread_count = int(raw_threads) if raw_threads.isdigit() else None
        offset = self._history_offset
        status = self._filter_status
        engine = self._filter_engine
        start_ts = self._filter_start_ts
        end_ts = self._filter_end_ts
        oldest_first = self._filter_oldest_first

        has_filters = any([
            search,
            status,
            engine,
            start_ts is not None,
            end_ts is not None,
            thread_count is not None,
        ])

        def _worker():
            rows = self.config_db.get_downloads(
                status=status,
                thread_count=thread_count,
                engine=engine,
                start_ts=start_ts,
                end_ts=end_ts,
                search=search,
                limit=HISTORY_PAGE_SIZE,
                offset=offset,
                oldest_first=oldest_first,
            )
            Clock.schedule_once(
                lambda _dt: self._apply_history_rows(req_id, reset, rows, has_filters),
                0,
            )

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_history_rows(self, req_id: int, reset: bool, rows: list, has_filters: bool):
        if req_id != getattr(self, "_history_req_id", 0):
            return

        h_ids = self._screen_ids("history")
        box = h_ids.history_list
        load_more_btn = h_ids.load_more_btn

        if reset:
            box.clear_widgets()

        if reset and not rows:
            empty_msg = (
                "No downloads match your filters."
                if has_filters
                else "No download history yet."
            )
            box.add_widget(
                MDLabel(
                    text=empty_msg,
                    halign="center",
                    theme_text_color="Secondary",
                    font_style="Body2",
                    size_hint_y=None,
                    height="64dp",
                )
            )
            load_more_btn.opacity = 0
            load_more_btn.disabled = True
            return

        self._render_history_chunk(req_id, rows, 0)

    def _render_history_chunk(self, req_id: int, rows: list, index: int):
        if req_id != getattr(self, "_history_req_id", 0):
            return

        h_ids = self._screen_ids("history")
        box = h_ids.history_list
        load_more_btn = h_ids.load_more_btn

        from kivy.metrics import dp

        batch_size = 2
        row_cls = HistoryRowPhone if Window.width < dp(600) else HistoryRowDesktop
        end = min(index + batch_size, len(rows))
        for rec in rows[index:end]:
            box.add_widget(
                row_cls(
                    record=rec,
                    retry_callback=self._on_retry_history,
                    delete_callback=self._on_delete_history,
                )
            )

        if end < len(rows):
            self._history_chunk_ev = Clock.schedule_once(
                lambda _dt: self._render_history_chunk(req_id, rows, end),
                0,
            )
            return

        self._history_chunk_ev = None
        self._history_offset += len(rows)
        has_more = len(rows) == HISTORY_PAGE_SIZE
        load_more_btn.opacity = 1 if has_more else 0
        load_more_btn.disabled = not has_more

    def _on_retry_history(self, record: dict):
        if not self._ensure_output_dir():
            return
        meta = record.get("meta") or {}
        item = {
            "url": record["url"],
            "title": record.get("title") or "",
            "filename": meta.get("filename") or record.get("title") or "",
            "kind": meta.get("kind", "DIRECT_URL"),
            "headers": meta.get("headers") or {},
            "format_selector": meta.get("format_selector"),
        }
        self.start_item_download(item)

    def _on_delete_history(self, row: HistoryRow):
        self.config_db.delete_download(row.record["task_id"])
        self._screen_ids("history").history_list.remove_widget(row)

    # ------------------------------------------------------------------
    # Unified Progress Handler (Background Thread -> Coalesced UI Drain)
    # ------------------------------------------------------------------
    def _on_router_progress_bg(self, data: dict):
        tid = data.get("task_id")
        if not tid:
            return
        status = data.get("status")
        is_terminal = status in ("merging", "finished", "completed", "cancelled", "error")
        with self._progress_lock:
            prev = self._pending_progress.get(tid)
            if prev and prev.get("status") in ("finished", "completed", "cancelled", "error") and not is_terminal:
                return
            self._pending_progress[tid] = data

    def _drain_progress(self, _dt):
        with self._progress_lock:
            if not self._pending_progress:
                return
            batch = list(self._pending_progress.values())
            self._pending_progress.clear()

        for data in batch:
            try:
                self._apply_router_progress(data)
            except Exception as exc:
                log_exception(f"Progress drain error for task_id={data.get('task_id')}", exc)

    def _apply_router_progress(self, data: dict):
        tid = data.get("task_id")
        card = self.cards.get(tid)
        if card:
            card.apply_unified_progress(data)

        status = data.get("status")
        if tid and status in ("finished", "completed", "error") and tid not in self._notified_tasks:
            self._notified_tasks.add(tid)
            fname = data.get("filename") or (card.filename if card else "Download")

            if status == "error":
                title = "Download Failed"
                err_text = data.get("error") or "An error occurred."
                msg = f"{fname}\n{format_user_error(err_text)}"
                log.error("Download failed for task_id=%s file=%s: %s", tid, fname, err_text)
            else:
                title = "Download Complete"
                msg = f"{fname} finished downloading."
                log.info("Download completed for task_id=%s file=%s", tid, fname)

            try:
                self._show_download_popup(title, msg)
            except Exception as exc:
                log_exception(f"Popup failed for {tid}", exc)

            if self._window_minimized or not self._window_focused:
                try:
                    self._send_os_notification(title, msg)
                except Exception as exc:
                    log_exception(f"OS notification failed for {tid}", exc)

    # ------------------------------------------------------------------
    # Adding & Removing Downloads
    # ------------------------------------------------------------------
    def add_download(self, raw_url: str):
        if not self._ensure_output_dir():
            return

        url = (raw_url or "").strip()
        if not url.startswith(("http://", "https://")):
            self._notify("Please enter a valid http:// or https:// URL.")
            return

        item = {
            "url": url,
            "kind": "DIRECT_URL",
            "title": os.path.basename(urlparse(url).path) or "",
            "headers": {},
        }
        self.start_item_download(item)
        self._screen_ids("active").url_input.text = ""

    def start_item_download(self, item: dict):
        if not self._ensure_output_dir():
            return

        if self.root and "screen_manager" in self.root.ids:
            sm = self.root.ids.screen_manager
            if sm.current != "active":
                sm.current = "active"
                bar = self.root.ids.top_bar
                bar.title = "PyIDM Manager"
                bar.right_action_items = [
                    ["history", lambda x: self.toggle_screen()],
                    ["cog", lambda x: self.open_settings_dialog()],
                ]

        card = DownloadCard(
            item=item,
            router=self.router,
            config_db=self.config_db,
            remove_callback=self.remove_card,
        )
        download_list = self._screen_ids("active").download_list
        download_list.add_widget(card, index=0)

        scroll = download_list.parent
        if scroll is not None and (
            isinstance(scroll, MDScrollView) or hasattr(scroll, "scroll_y")
        ):
            Clock.schedule_once(lambda dt: setattr(scroll, "scroll_y", 1.0), 0)

        if platform == "android":
            output_dir = (self.config_db.get("output_dir") or "").strip()
            start_android_download_service(
                url=item["url"],
                db_path=self.config_db.db_path,
                output_dir=output_dir,
            )
            card.apply_unified_progress({
                "status": "downloading",
                "filename": card.filename,
                "percent": 0,
            })
            return

        tid = self.router.start_download(item)
        card.task_id = tid
        self.cards[tid] = card
        log.info("Started download card task_id=%s engine=%s", tid, card.engine_name)

    def remove_card(self, card: DownloadCard):
        if card.task_id and card.task_id in self.cards:
            self.cards.pop(card.task_id, None)
        with self._progress_lock:
            if card.task_id:
                self._pending_progress.pop(card.task_id, None)
        self._screen_ids("active").download_list.remove_widget(card)

    # ------------------------------------------------------------------
    # Live Playwright Sniffer Dialog (Desktop)
    # ------------------------------------------------------------------
    def open_sniffer_dialog(self, raw_url: str):
        url = (raw_url or "").strip()
        if not url.startswith(("http://", "https://")):
            self._notify("Enter a webpage URL to sniff.")
            return

        self._stop_sniffer()
        self._seen_sniffed_urls = set()
        self._sniffed_by_title = {}
        self._sniffer_content = SnifferContent()

        dialog_kwargs = dict(
            title="Live Sniffer",
            type="custom",
            content_cls=self._sniffer_content,
            buttons=[
                MDFlatButton(
                    text="CLOSE",
                    on_release=lambda x: self._close_sniffer_dialog(),
                ),
            ],
        )
        if platform == "android":
            dialog_kwargs["size_hint"] = (0.98, 0.96)

        self.sniffer_dialog = MDDialog(**dialog_kwargs)
        self.sniffer_dialog.open()

        from core.sniffer import LiveSniffer

        self._sniffer = LiveSniffer(
            on_item_found=self._on_sniffed_item_bg,
            on_status=self._on_sniffer_status_bg,
        )
        self._sniffer.start(url)

    def _on_sniffer_status_bg(self, msg: str):
        Clock.schedule_once(lambda dt, m=msg: self._update_sniffer_status(m))

    def _update_sniffer_status(self, msg: str):
        if self._sniffer_content:
            self._sniffer_content.ids.sniffer_status.text = msg

    def _on_sniffed_item_bg(self, item: dict):
        Clock.schedule_once(lambda dt, it=item: self._add_sniffed_item(it))

    def _add_sniffed_item(self, item: dict):
        if not self._sniffer_content:
            return
        url = (item.get("url") or "").strip()
        if not url or url in self._seen_sniffed_urls:
            return
        self._seen_sniffed_urls.add(url)

        norm_title = (item.get("title") or "").strip().lower()
        new_score = item.get("score", 0)
        box = self._sniffer_content.ids.sniffed_list

        if norm_title:
            existing_row = self._sniffed_by_title.get(norm_title)
            if existing_row:
                if new_score <= existing_row.item.get("score", 0):
                    return
                box.remove_widget(existing_row)

        engine = self.router.choose_engine(item)
        row = SniffedItemRow(
            item=item,
            engine=engine,
            pick_callback=self._on_pick_sniffed_item,
            remove_callback=self._on_remove_sniffed_item,
        )
        if norm_title:
            self._sniffed_by_title[norm_title] = row
        box.add_widget(row, index=0)

    def _on_pick_sniffed_item(self, item: dict):
        engine = self.router.choose_engine(item)
        if engine == "yt-dlp":
            self._open_resolution_dialog(item)
        else:
            self.start_item_download(item)
            self._notify(f"Added: {item.get('title', 'download')}")

    def _on_remove_sniffed_item(self, row: SniffedItemRow):
        if not self._sniffer_content:
            return
        box = self._sniffer_content.ids.sniffed_list
        if row in box.children:
            box.remove_widget(row)

        url = (row.item.get("url") or "").strip()
        if url:
            self._seen_sniffed_urls.discard(url)

        norm_title = (row.item.get("title") or "").strip().lower()
        if norm_title and self._sniffed_by_title.get(norm_title) is row:
            self._sniffed_by_title.pop(norm_title, None)

    def _open_resolution_dialog(self, item: dict):
        content = MDBoxLayout(
            orientation="vertical",
            spacing="10dp",
            padding=("4dp", "8dp", "4dp", "4dp"),
            size_hint_y=None,
            height="300dp",
        )
        status_lbl = MDLabel(
            text="Fetching available qualities...",
            font_style="Caption",
            theme_text_color="Secondary",
            size_hint_y=None,
            height="22dp",
        )
        content.add_widget(status_lbl)

        scroll = MDScrollView(do_scroll_x=False)
        btn_box = MDBoxLayout(
            orientation="vertical",
            spacing="8dp",
            padding=("2dp", "2dp", "6dp", "4dp"),
            adaptive_height=True,
        )
        scroll.add_widget(btn_box)
        content.add_widget(scroll)

        dialog = MDDialog(
            title=f"Select Quality - {item.get('title', 'Video')[:36]}",
            type="custom",
            content_cls=content,
            buttons=[
                MDFlatButton(
                    text="CANCEL",
                    on_release=lambda x: dialog.dismiss(),
                ),
            ],
        )
        dialog.open()

        def _fetch():
            options = get_available_resolutions(
                url=item["url"],
                headers=item.get("headers"),
            )
            Clock.schedule_once(lambda dt: _populate(options))

        def _populate(options):
            status_lbl.text = "Choose a resolution to queue:"
            for opt in options:

                def _choose(btn, chosen=opt):
                    dialog.dismiss()
                    item_copy = dict(item)
                    item_copy["format_selector"] = chosen["format"]
                    self.start_item_download(item_copy)
                    self._notify(
                        f"Queued ({chosen['label']}): {item.get('title', 'Video')}"
                    )

                btn = HoverRaisedButton(
                    text=opt["label"],
                    size_hint_x=1,
                    size_hint_y=None,
                    height="38dp",
                    on_release=_choose,
                )
                btn_box.add_widget(btn)

        threading.Thread(target=_fetch, name="probe-res", daemon=True).start()

    def _stop_sniffer(self):
        if self._sniffer:
            self._sniffer.stop()
            self._sniffer = None

    def _close_sniffer_dialog(self):
        self._stop_sniffer()
        if self.sniffer_dialog:
            self.sniffer_dialog.dismiss()
            self.sniffer_dialog = None
        self._sniffer_content = None

    # ------------------------------------------------------------------
    # Settings Dialog
    # ------------------------------------------------------------------
    def pick_folder(self, target_field, title: str = "Select Folder"):
        from kivymd.uix.filemanager import MDFileManager

        current = (target_field.text or "").strip()
        if current and current != "Empty" and os.path.isdir(current):
            start_path = current
        elif platform == "android":
            start_path = "/storage/emulated/0" if os.path.isdir("/storage/emulated/0") else "/"
        else:
            start_path = os.path.expanduser("~")

        def _select(path: str):
            self._close_file_manager()
            target_field.text = path

        def _exit(*_args):
            self._close_file_manager()

        self._file_manager = MDFileManager(
            exit_manager=_exit,
            select_path=_select,
            selector="folder",
        )
        self._file_manager.show(start_path)

    def _close_file_manager(self):
        fm = getattr(self, "_file_manager", None)
        if fm is not None:
            fm.close()
            self._file_manager = None

    def open_url(self, url: str):
        import webbrowser
        try:
            webbrowser.open(url)
        except Exception as exc:
            self._notify(f"Could not open link: {exc}")

    def copy_text(self, text: str, label: str = "Text"):
        from kivy.core.clipboard import Clipboard
        try:
            Clipboard.copy(text)
            self._notify(f"{label} copied.")
        except Exception:
            pass

    def prepare_bug_report(self, about_content):
        zip_path = self.export_and_share_logs(share=False)
        subject = f"[PyIDM Bug Report] {platform} - {datetime.now().strftime('%Y-%m-%d')}"
        body = (
            "Hi Developer,\n\n"
            "Describe what happened:\n"
            "- Steps to reproduce:\n"
            "- Expected behavior:\n"
            "- Actual behavior:"
        )
        zip_name = os.path.basename(zip_path) if zip_path else "pyidm_logs.zip"
        zip_dir = os.path.dirname(zip_path) if zip_path else ""
        about_content.report_subject = subject
        about_content.report_body = body
        about_content.report_attachment_note = (
            f"Attach log zip: {zip_name}\n"
            f"Location: {zip_dir}\n"
            f"Please attach this .zip file and send it to the developer to fix this issue and bring more updates."
        )
        about_content.report_ready = True
        box = getattr(about_content, "_bug_report_box", None)
        parent = getattr(about_content, "_bug_report_parent", None)
        if box is not None and parent is not None and box.parent is None:
            parent.add_widget(box)

        def _refresh(_dt):
            if parent is not None:
                parent.do_layout()
                if parent.parent:
                    parent.parent.do_layout()

        Clock.schedule_once(_refresh, 0)

    def open_about_dialog(self):
        from kivy.factory import Factory
        content = Factory.AboutContent()
        box = content.ids.get("bug_report_box")
        if box is not None and box.parent is not None:
            content._bug_report_parent = box.parent
            box.parent.remove_widget(box)
            content._bug_report_box = box
        dlg = MDDialog(
            title="About & Diagnostics",
            type="custom",
            content_cls=content,
            buttons=[
                MDFlatButton(
                    text="CLOSE",
                    on_release=lambda x: dlg.dismiss(),
                ),
            ],
        )
        dlg.open()

    def export_and_share_logs(self, share: bool = True) -> Optional[str]:
        import zipfile

        import kivy
        import kivymd

        default_export = (
            os.path.join(self.user_data_dir, "exports")
            if platform == "android"
            else os.path.expanduser("~/Downloads")
        )
        out_dir = self.config_db.get("output_dir", "") or default_export
        os.makedirs(out_dir, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        zip_path = os.path.join(out_dir, f"pyidm_logs_{ts}.zip")
        log_file = os.path.join(os.path.dirname(self.config_db.db_path), "logs", "pyidm.log")

        sys_info = (
            f"App: PyIDM Manager\n"
            f"Platform: {platform}\n"
            f"Python: {sys.version}\n"
            f"Kivy: {kivy.__version__}\n"
            f"KivyMD: {kivymd.__version__}\n"
            f"DB Path: {self.config_db.db_path}\n"
            f"Output Dir: {out_dir}\n"
        )

        try:
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("system_info.txt", sys_info)
                if os.path.isfile(log_file):
                    zf.write(log_file, arcname="pyidm.log")
            self._notify(f"Logs saved to {os.path.basename(zip_path)}")
        except Exception as exc:
            log.exception("Failed to export logs")
            self._notify(f"Log export failed: {exc}")
            return None

        if not share:
            return zip_path

        if platform == "android":
            try:
                from jnius import autoclass

                PythonActivity = autoclass("org.kivy.android.PythonActivity")
                Intent = autoclass("android.content.Intent")
                Uri = autoclass("android.net.Uri")
                File = autoclass("java.io.File")

                intent = Intent(Intent.ACTION_SEND)
                intent.setType("application/zip")
                intent.putExtra(Intent.EXTRA_SUBJECT, "PyIDM Manager Logs")
                intent.putExtra(Intent.EXTRA_TEXT, "Attached PyIDM logs and system info.")
                intent.putExtra(Intent.EXTRA_STREAM, Uri.fromFile(File(zip_path)))
                chooser = Intent.createChooser(intent, "Share PyIDM Logs")
                PythonActivity.mActivity.startActivity(chooser)
            except Exception:
                log.debug("Android share intent failed", exc_info=True)
        else:
            try:
                if sys.platform == "win32":
                    os.startfile(out_dir)
                elif sys.platform == "darwin":
                    import subprocess
                    subprocess.Popen(["open", out_dir])
            except Exception:
                pass

    def open_settings_dialog(self, error_msg: str = ""):
        content = SettingsContent()
        settings = self.config_db.get_all()

        content.ids.settings_error_label.text = error_msg
        content.ids.auto_threads_switch.active = bool(settings.get("auto_threads", True))
        content.ids.max_threads_input.text = str(settings.get("max_threads", 8))
        content.ids.timeout_input.text = str(settings.get("timeout", 30))
        content.ids.max_retries_input.text = str(settings.get("max_retries", 5))
        content.ids.max_concurrent_input.text = str(
            settings.get("max_concurrent_downloads", 3)
        )
        content.ids.concurrent_fragments_input.text = str(
            settings.get("concurrent_fragments", 8)
        )

        ffmpeg_val = str(settings.get("ffmpeg_location", "")).strip()
        output_val = str(settings.get("output_dir", "")).strip()
        content.ids.ffmpeg_location_input.text = ffmpeg_val or "Empty"
        content.ids.output_dir_input.text = output_val or "Empty"

        self.settings_dialog = MDDialog(
            title="Downloader Settings",
            type="custom",
            content_cls=content,
            buttons=[
                MDFlatButton(
                    text="CANCEL",
                    on_release=lambda x: self.settings_dialog.dismiss(),
                ),
                MDRaisedButton(
                    text="SAVE",
                    on_release=lambda x: self._save_settings(content),
                ),
            ],
        )
        self.settings_dialog.open()

    def _save_settings(self, content: SettingsContent):
        raw_output = content.ids.output_dir_input.text.strip()
        output_dir = "" if raw_output == "Empty" else raw_output
        if not output_dir or not os.path.isdir(output_dir):
            content.ids.settings_error_label.text = (
                "Please select a valid download folder before saving."
            )
            return

        auto_threads = content.ids.auto_threads_switch.active
        try:
            max_threads = max(1, min(16, int(content.ids.max_threads_input.text or 8)))
        except ValueError:
            max_threads = 8
        try:
            timeout = max(5, min(300, int(content.ids.timeout_input.text or 30)))
        except ValueError:
            timeout = 30
        try:
            max_retries = max(1, min(20, int(content.ids.max_retries_input.text or 5)))
        except ValueError:
            max_retries = 5
        try:
            max_conc = max(1, min(10, int(content.ids.max_concurrent_input.text or 3)))
        except ValueError:
            max_conc = 3
        try:
            concurrent_fragments = max(
                1, min(16, int(content.ids.concurrent_fragments_input.text or 8))
            )
        except ValueError:
            concurrent_fragments = 8

        raw_ffmpeg = content.ids.ffmpeg_location_input.text.strip()
        ffmpeg_location = "" if raw_ffmpeg == "Empty" else raw_ffmpeg

        self.config_db.set("auto_threads", auto_threads)
        self.config_db.set("max_threads", max_threads)
        self.config_db.set("timeout", timeout)
        self.config_db.set("max_retries", max_retries)
        self.config_db.set("max_concurrent_downloads", max_conc)
        self.config_db.set("concurrent_fragments", concurrent_fragments)
        self.config_db.set("ffmpeg_location", ffmpeg_location)
        self.config_db.set("output_dir", output_dir)

        log.info("Saved settings output_dir=%s max_concurrent=%d", output_dir, max_conc)
        self.settings_dialog.dismiss()
        self._notify("Settings saved.")

    def on_stop(self):
        log.info("App stopping; stopping sniffer if active")
        if self._drain_event is not None:
            self._drain_event.cancel()
            self._drain_event = None
        self._stop_sniffer()
