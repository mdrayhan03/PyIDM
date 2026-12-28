import logging
import sys
import threading
import time
from datetime import datetime
from typing import Callable, Optional
from urllib.parse import urlparse

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

log = logging.getLogger("pyidm.sniffer")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

IGNORED_RESOURCE_TYPES = ("font", "script", "stylesheet", "image", "ping")

AD_DOMAIN_BLOCKLIST = (
    "doubleclick.net",
    "googleads",
    "greentrafsa.com",
    "exoclick",
    "googlesyndication.com",
    "adservice.google.",
)


def classify_url(url: str, content_type: str, content_disp: str) -> str:
    path = urlparse(url).path.lower()
    ct = content_type.lower()

    if "attachment" in content_disp.lower() and not any(
        t in ct for t in ("text/javascript", "application/javascript", "text/html")
    ):
        return "EXPLICIT_DOWNLOAD"
    if path.endswith(".m3u8") or "mpegurl" in ct:
        return "HLS_PLAYLIST"
    if path.endswith(".mpd") or "dash+xml" in ct:
        return "DASH_MANIFEST"
    if ct.startswith("video/") or path.endswith((".mp4", ".mkv", ".webm", ".mov", ".avi")):
        return "VIDEO_FILE"
    if ct.startswith("audio/") or path.endswith((".mp3", ".m4a", ".flac", ".wav")):
        return "AUDIO_FILE"
    if path.endswith((".zip", ".rar", ".7z", ".iso", ".exe", ".apk", ".pdf")) or "zip" in ct or "octet-stream" in ct:
        return "ARCHIVE_OR_BINARY"
    return "OTHER"


def launch_browser(p):
    """Tries system Edge/Chrome first, then Playwright's bundled Chromium."""
    channels = ("msedge", "chrome", None) if sys.platform == "win32" else ("chrome", "msedge", None)
    for channel in channels:
        try:
            if channel:
                log.debug("Launching Playwright browser with channel=%s", channel)
                return p.chromium.launch(headless=False, channel=channel)
            log.debug("Launching Playwright bundled Chromium")
            return p.chromium.launch(headless=False)
        except Exception as exc:
            log.warning("Browser launch failed for channel=%s: %s", channel, exc)
            continue
    raise RuntimeError(
        "No compatible browser found. Please install Google Chrome or Microsoft Edge."
    )


def snapshot_video_frames(context) -> dict[str, dict]:
    frame_video_info: dict[str, dict] = {}
    js = """() => {
        const clean = (s) => (s || "").replace(/\\s+/g, " ").trim();
        const isGeneric = (t) => {
            const low = clean(t).toLowerCase();
            return !low || low === "youtube" || low === "home" || low === "video";
        };

        // Prefer real visible title elements over stale SPA og:title tags
        const h1Title = clean(
            document.querySelector('h1.ytd-watch-metadata, ytd-watch-metadata h1, h1')?.innerText
        );
        const docTitle = clean(document.title).replace(/\\s*-\\s*YouTube$/i, "");
        const ogTitle = clean(document.querySelector('meta[property="og:title"]')?.content);

        const bestPageTitle =
            (!isGeneric(h1Title) && h1Title) ||
            (!isGeneric(docTitle) && docTitle) ||
            (!isGeneric(ogTitle) && ogTitle) ||
            "";

        // Build YouTube thumbnail fallback if on a watch/shorts page
        let ytThumb = "";
        try {
            const u = new URL(location.href);
            const vId = u.searchParams.get("v");
            if (u.hostname.includes("youtube.com") && vId) {
                ytThumb = `https://i.ytimg.com/vi/${vId}/hqdefault.jpg`;
            }
        } catch (e) {}

        const ogPoster = document.querySelector('meta[property="og:image"]')?.content || "";
        const bestPagePoster = ytThumb || (ogPoster.includes("youtube_logo") ? "" : ogPoster);

        return Array.from(document.querySelectorAll('video')).map((v, idx) => {
            const r = v.getBoundingClientRect();
            const container = v.closest('article, section, div') || document.body;
            const nearbyTitle = clean(container.querySelector('h1, h2, h3, h4')?.innerText);
            const nearbyImg = container.querySelector('img')?.src || "";
            const ariaOrTitle = clean(v.getAttribute('aria-label') || v.title);

            const title =
                (!isGeneric(bestPageTitle) && bestPageTitle) ||
                (!isGeneric(ariaOrTitle) && ariaOrTitle) ||
                (!isGeneric(nearbyTitle) && nearbyTitle) ||
                "";

            return {
                index: idx,
                title: title,
                poster: v.poster || bestPagePoster || nearbyImg || "",
                width: Math.round(r.width),
                height: Math.round(r.height),
                area: Math.round(r.width * r.height),
                duration: Number.isFinite(v.duration) ? Math.round(v.duration) : 0,
                muted: v.muted,
                paused: v.paused,
                src: v.currentSrc || v.src || ""
            };
        });
    }"""

    for pg in context.pages:
        if pg.is_closed():
            continue
        for frame in pg.frames:
            try:
                f_url = frame.url
                if not f_url or f_url == "about:blank":
                    continue
                if any(ad in f_url.lower() for ad in AD_DOMAIN_BLOCKLIST):
                    continue
                vids = frame.evaluate(js)
                if not vids:
                    continue
                playing = [v for v in vids if not v["paused"]]
                best = max(playing or vids, key=lambda v: v["area"])
                prev = frame_video_info.get(f_url)
                if not prev or (not best["paused"] and prev["paused"]) or best["area"] > prev["area"]:
                    frame_video_info[f_url] = best
            except Exception:
                continue

    return frame_video_info


def score_stream(item: dict, video_info: Optional[dict]) -> int:
    score = 0
    kind = item["kind"]
    url_lower = item["url"].lower()

    if kind in ("EXPLICIT_DOWNLOAD", "DOWNLOAD_EVENT"):
        score += 100
    elif kind in ("HLS_PLAYLIST", "DASH_MANIFEST"):
        score += 50
        if "master.m3u8" in url_lower:
            score += 20
    elif kind == "PAGE_VIDEO":
        score += 45
    elif kind == "VIDEO_FILE":
        score += 30

    if item.get("size", 0) > 5_000_000:
        score += 25

    if video_info:
        area = video_info.get("area", 0)
        if area >= 640 * 360:
            score += 40
        elif area >= 320 * 240:
            score += 15
        if video_info.get("duration", 0) >= 60:
            score += 20
        if not video_info.get("paused"):
            score += 25
        if video_info.get("muted") and area < 400 * 300:
            score -= 25

    return score


class AndroidWebViewSniffer:
    """Android WebView-based sniffer using pyjnius WebViewClient.shouldInterceptRequest."""

    def __init__(
        self,
        on_item_found: Callable[[dict], None],
        on_status: Optional[Callable[[str], None]] = None,
    ):
        self.on_item_found = on_item_found
        self.on_status = on_status or (lambda msg: None)
        self._webview = None
        self._container = None
        self._client = None
        self._seen_urls = set()

    def start(self, start_url: str):
        try:
            from android.runnable import run_on_ui_thread
            from jnius import PythonJavaClass, autoclass, java_method
        except Exception as exc:
            log.exception("Android WebView imports failed")
            self.on_status(f"Android WebView unavailable: {exc}")
            return

        PythonActivity = autoclass("org.kivy.android.PythonActivity")
        WebView = autoclass("android.webkit.WebView")
        CookieManager = autoclass("android.webkit.CookieManager")
        FrameLayout = autoclass("android.widget.FrameLayout")
        LayoutParams = autoclass("android.widget.FrameLayout$LayoutParams")
        Gravity = autoclass("android.view.Gravity")

        sniffer_ref = self

        SniffWebViewClient = autoclass("org.pyidm.SniffWebViewClient")

        class _SniffCallback(PythonJavaClass):
            __javainterfaces__ = ["org/pyidm/SniffCallback"]
            __javacontext__ = "app"

            @java_method("(Ljava/lang/String;Ljava/lang/String;)V")
            def onRequest(self, req_url, headers_json):
                try:
                    req_url = str(req_url)
                    if req_url and req_url not in sniffer_ref._seen_urls:
                        low = req_url.lower()
                        if not any(ad in low for ad in AD_DOMAIN_BLOCKLIST):
                            kind = classify_url(req_url, "", "")
                            if kind == "OTHER" and "googlevideo.com/videoplayback" in low:
                                kind = "VIDEO"
                            if kind != "OTHER":
                                sniffer_ref._seen_urls.add(req_url)
                                req_headers = {}
                                try:
                                    import json

                                    req_headers = json.loads(str(headers_json) or "{}")
                                except Exception:
                                    pass
                                try:
                                    cookie = CookieManager.getInstance().getCookie(req_url)
                                    if cookie:
                                        req_headers["Cookie"] = str(cookie)
                                except Exception:
                                    pass
                                fname = urlparse(req_url).path.split("/")[-1] or "video"
                                sniffer_ref.on_item_found({
                                    "url": req_url,
                                    "kind": kind,
                                    "filename": fname,
                                    "headers": req_headers,
                                    "timestamp": datetime.now().strftime("%H:%M:%S"),
                                })
                except Exception:
                    log.debug("onRequest inspect error", exc_info=True)

        @run_on_ui_thread
        def _create_and_load():
            activity = PythonActivity.mActivity
            dm = activity.getResources().getDisplayMetrics()
            wv_height = int(dm.heightPixels * 0.56)
            wv_width = int(dm.widthPixels * 0.94)

            wv = WebView(activity)
            settings = wv.getSettings()
            settings.setJavaScriptEnabled(True)
            settings.setDomStorageEnabled(True)
            settings.setMediaPlaybackRequiresUserGesture(False)

            cb = _SniffCallback()
            sniffer_ref._callback = cb
            client = SniffWebViewClient(cb)
            wv.setWebViewClient(client)

            params = LayoutParams(wv_width, wv_height)
            params.gravity = Gravity.TOP | Gravity.CENTER_HORIZONTAL
            params.topMargin = int(dm.heightPixels * 0.08)

            container = FrameLayout(activity)
            Color = autoclass("android.graphics.Color")
            GradientDrawable = autoclass("android.graphics.drawable.GradientDrawable")
            border = GradientDrawable()
            border.setColor(Color.parseColor("#0F1218"))
            border.setStroke(4, Color.parseColor("#3A4458"))
            container.setBackground(border)
            container.setPadding(4, 4, 4, 4)
            container.addView(wv, params)
            activity.addContentView(container, LayoutParams(-1, -1))

            sniffer_ref._webview = wv
            sniffer_ref._container = container
            sniffer_ref._client = client
            sniffer_ref.on_status("Browse & play any video to capture its URL.")
            wv.loadUrl(start_url)

        _create_and_load()

    def stop(self):
        if self._webview is None and self._container is None:
            return
        try:
            from android.runnable import run_on_ui_thread

            wv = self._webview
            container = self._container
            self._webview = None
            self._container = None
            self._client = None

            @run_on_ui_thread
            def _destroy():
                try:
                    if wv is not None:
                        wv.stopLoading()
                        wv.destroy()
                    if container is not None and container.getParent() is not None:
                        from jnius import cast

                        parent = cast("android.view.ViewGroup", container.getParent())
                        parent.removeView(container)
                except Exception:
                    log.debug("Android WebView cleanup error", exc_info=True)

            _destroy()
        except Exception:
            log.debug("Android WebView stop error", exc_info=True)


class LiveSniffer:
    """
    2-Layer global Playwright sniffer:
    - Layer 1: Direct files & HLS/DASH manifests via network responses/downloads.
    - Layer 2: Global PAGE_VIDEO fallback for any page with an active <video> tag
              (handled natively by yt-dlp for YouTube, TikTok, Reddit, X, etc.).
    """

    def __init__(
        self,
        on_item_found: Callable[[dict], None],
        on_status: Optional[Callable[[str], None]] = None,
    ):
        self.on_item_found = on_item_found
        self.on_status = on_status or (lambda msg: None)
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._android_sniffer: Optional[AndroidWebViewSniffer] = None

    def start(self, start_url: str):
        if sync_playwright is None:
            self._android_sniffer = AndroidWebViewSniffer(
                on_item_found=self.on_item_found,
                on_status=self.on_status,
            )
            self._android_sniffer.start(start_url)
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, args=(start_url,), name="sniffer", daemon=True)
        self._thread.start()
        log.info("Sniffer thread started for %s", start_url)

    def stop(self):
        self._stop_event.set()
        if self._android_sniffer is not None:
            self._android_sniffer.stop()
            self._android_sniffer = None
        log.debug("Sniffer stop requested")

    def _run(self, start_url: str):
            from playwright.sync_api import Error as PlaywrightError

            seen_urls = set()
            seen_page_videos = set()
            last_emitted_title = ""
            frame_video_stats: dict[str, dict] = {}
            master_frames = set()

            self.on_status(f"Launching browser for {start_url}...")
            try:
                with sync_playwright() as p:
                    browser = launch_browser(p)
                    context = browser.new_context(ignore_https_errors=True)
                    page = context.new_page()

                    def emit_item(item: dict):
                        self.on_item_found(item)

                    # ----------------------------------------------------------
                    # Layer 1: Universal Network & Download Listener
                    # ----------------------------------------------------------
                    def on_response(response):
                        url = response.url
                        if url in seen_urls:
                            return

                        req = response.request
                        if req.resource_type in IGNORED_RESOURCE_TYPES:
                            return

                        path = urlparse(url).path.lower()
                        if "sw.js" in path or path.endswith(".js"):
                            return

                        try:
                            frame_url = response.frame.url if response.frame else ""
                        except Exception:
                            frame_url = ""

                        if any(ad in url.lower() or ad in frame_url.lower() for ad in AD_DOMAIN_BLOCKLIST):
                            return

                        headers = response.headers
                        req_headers = req.headers
                        content_type = headers.get("content-type", "")
                        ct_lower = content_type.lower()
                        content_disp = headers.get("content-disposition", "")

                        if "text/html" in ct_lower:
                            return

                        try:
                            content_len = int(headers.get("content-length", "0"))
                        except ValueError:
                            content_len = 0

                        if path.endswith((".ts", ".m4s")) or "_init_" in path:
                            return
                        if ct_lower.startswith("video/") and 0 < content_len < 500_000:
                            return

                        if ct_lower.startswith("audio/") and 0 < content_len < 150_000:
                            return

                        is_attachment = "attachment" in content_disp.lower() and not any(
                            t in ct_lower for t in ("text/javascript", "application/javascript")
                        )
                        is_media = any(
                            t in ct_lower
                            for t in ("video/", "audio/", "mpegurl", "dash+xml", "application/zip", "octet-stream")
                        )
                        is_ext = path.endswith(
                            (".mp4", ".mkv", ".webm", ".mp3", ".zip", ".rar", ".7z", ".m3u8", ".mpd", ".iso")
                        )
                        if not (is_media or is_ext or is_attachment):
                            return

                        seen_urls.add(url)
                        kind = classify_url(url, content_type, content_disp)

                        if kind == "HLS_PLAYLIST":
                            if "master.m3u8" in url.lower():
                                master_frames.add(frame_url)
                            elif frame_url in master_frames:
                                return

                        latest_videos = snapshot_video_frames(context)
                        for f_u, info in latest_videos.items():
                            prev = frame_video_stats.get(f_u)
                            if not prev or (not info["paused"] and prev["paused"]) or info["area"] > prev["area"]:
                                frame_video_stats[f_u] = info

                        vid_info = frame_video_stats.get(frame_url)
                        title = (
                            vid_info["title"]
                            if vid_info and vid_info["title"]
                            else (urlparse(url).path.split("/")[-1] or "Unknown")
                        )
                        poster = vid_info["poster"] if vid_info and vid_info["poster"] else ""

                        item = {
                            "timestamp": datetime.now().strftime("%H:%M:%S"),
                            "kind": kind,
                            "title": title,
                            "poster": poster,
                            "url": url,
                            "size": content_len,
                            "frame_url": frame_url or "unknown_frame",
                            "video_info": vid_info,
                            "headers": {
                                "Referer": req_headers.get("referer", ""),
                                "Origin": req_headers.get("origin", ""),
                                "User-Agent": req_headers.get("user-agent", ""),
                            },
                        }
                        item["score"] = score_stream(item, vid_info)
                        log.debug("Sniffed %s: %s", kind, title)
                        emit_item(item)

                    def on_download(download):
                        direct_url = download.url
                        filename = download.suggested_filename
                        cookies = context.cookies(direct_url)
                        cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
                        try:
                            user_agent = download.page.evaluate("() => navigator.userAgent")
                        except Exception:
                            user_agent = ""

                        item = {
                            "timestamp": datetime.now().strftime("%H:%M:%S"),
                            "kind": "DOWNLOAD_EVENT",
                            "title": filename,
                            "poster": "",
                            "url": direct_url,
                            "filename": filename,
                            "size": 0,
                            "score": 150,
                            "frame_url": download.page.url,
                            "headers": {
                                "User-Agent": user_agent,
                                "Cookie": cookie_header,
                                "Referer": download.page.url,
                            },
                        }
                        download.cancel()
                        log.info("Captured download event: %s", filename)
                        emit_item(item)

                    # ----------------------------------------------------------
                    # Layer 2: Global PAGE_VIDEO Fallback (Any site with <video>)
                    # ----------------------------------------------------------
                    def _scan_page_videos():
                        nonlocal last_emitted_title
                        latest = snapshot_video_frames(context)
                        for pg in context.pages:
                            if pg.is_closed():
                                continue
                            try:
                                pg_url = pg.url
                                if not pg_url or not pg_url.startswith(("http://", "https://")):
                                    continue
                                if pg_url in seen_page_videos:
                                    continue
                                if any(ad in pg_url.lower() for ad in AD_DOMAIN_BLOCKLIST):
                                    continue

                                # Skip search / feed / channel pages that aren't video pages
                                parsed_pg = urlparse(pg_url)
                                if any(seg in parsed_pg.path.lower() for seg in ("/results", "/feed", "/channel/", "/@")):
                                    continue

                                vid_info = latest.get(pg_url)
                                if not vid_info:
                                    continue

                                if vid_info.get("area", 0) < 280 * 160:
                                    continue

                                raw_title = (vid_info.get("title") or "").strip()
                                if not raw_title or raw_title.lower() in ("youtube", "home"):
                                    continue

                                # SPA race fix: wait for the next 1.2s poll if title hasn't updated yet
                                if last_emitted_title and raw_title.lower() == last_emitted_title.lower():
                                    continue

                                last_emitted_title = raw_title
                                seen_page_videos.add(pg_url)
                                item = {
                                    "timestamp": datetime.now().strftime("%H:%M:%S"),
                                    "kind": "PAGE_VIDEO",
                                    "title": raw_title,
                                    "poster": vid_info.get("poster") or "",
                                    "url": pg_url,
                                    "size": 0,
                                    "frame_url": pg_url,
                                    "video_info": vid_info,
                                    "headers": {},
                                }
                                item["score"] = score_stream(item, vid_info)
                                log.debug("Sniffed PAGE_VIDEO: %s", raw_title)
                                emit_item(item)
                            except Exception:
                                continue

                    context.on("response", on_response)
                    context.on("page", lambda new_page: new_page.on("download", on_download))
                    page.on("download", on_download)

                    nav_failed = False
                    try:
                        page.goto(start_url, wait_until="domcontentloaded", timeout=25000)
                    except PlaywrightError as exc:
                        nav_failed = True
                        err_text = str(exc)
                        host = urlparse(start_url).netloc or start_url
                        if "ERR_NAME_NOT_RESOLVED" in err_text:
                            msg = f"Site not found (DNS error): '{host}' does not exist or couldn't be resolved."
                        elif "ERR_CONNECTION_REFUSED" in err_text:
                            msg = f"Connection refused by '{host}'."
                        elif "ERR_CONNECTION_TIMED_OUT" in err_text or "Timeout" in err_text:
                            msg = f"Connection timed out while loading '{host}'."
                        elif "ERR_INTERNET_DISCONNECTED" in err_text:
                            msg = "No internet connection. Check your network and try again."
                        elif "ERR_CERT_" in err_text or "SSL" in err_text:
                            msg = f"SSL/certificate error while connecting to '{host}'."
                        else:
                            msg = f"Could not load '{host}': {err_text.splitlines()[0]}"

                        log.warning("Sniffer navigation failed for %s: %s", start_url, msg)
                        self.on_status(msg)

                    if not nav_failed:
                        self.on_status("Sniffing live (Layer 1 + Layer 2). Play any video or click download.")

                        last_scan = 0.0
                        while not self._stop_event.is_set():
                            try:
                                if page.is_closed():
                                    break
                                now = time.time()
                                if now - last_scan >= 1.2:
                                    last_scan = now
                                    _scan_page_videos()
                                page.wait_for_timeout(300)
                            except Exception:
                                break

                    try:
                        browser.close()
                    except Exception:
                        pass
                    if not nav_failed:
                        self.on_status("Sniffer stopped.")
                        log.info("Sniffer stopped for %s", start_url)
            except Exception as exc:
                log.exception("Sniffer crashed for %s", start_url)
                msg = f"Sniffer error: {exc}"
                self.on_status(msg)
