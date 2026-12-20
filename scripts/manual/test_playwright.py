import sys
from datetime import datetime
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

LOG_FILE = "captured_links.txt"

IGNORED_RESOURCE_TYPES = ("font", "script", "stylesheet", "image", "ping")

AD_DOMAIN_BLOCKLIST = (
    "doubleclick.net",
    "googleads",
    "greentrafsa.com",
    "exoclick",
    "googlesyndication.com",
    "adservice.google.",
)


def format_size(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "Unknown"
    for unit in ("B", "KB", "MB", "GB"):
        if num_bytes < 1024:
            return f"{num_bytes:.2f} {unit}"
        num_bytes /= 1024
    return f"{num_bytes:.2f} TB"


def classify_url(url: str, content_type: str, content_disp: str) -> str:
    path = urlparse(url).path.lower()
    ct = content_type.lower()

    if "attachment" in content_disp.lower() and not any(
        t in ct for t in ("text/javascript", "application/javascript", "text/html")
    ):
        return "EXPLICIT_DOWNLOAD (attachment)"
    if path.endswith(".m3u8") or "mpegurl" in ct:
        return "HLS_PLAYLIST (.m3u8)"
    if path.endswith(".mpd") or "dash+xml" in ct:
        return "DASH_MANIFEST (.mpd)"
    if path.endswith((".ts", ".m4s")):
        return "VIDEO_SEGMENT (.ts/.m4s)"
    if ct.startswith("video/") or path.endswith((".mp4", ".mkv", ".webm", ".mov", ".avi")):
        return "VIDEO_FILE"
    if ct.startswith("audio/") or path.endswith((".mp3", ".m4a", ".flac", ".wav")):
        return "AUDIO_FILE"
    if path.endswith((".zip", ".rar", ".7z", ".iso", ".exe", ".apk", ".pdf")) or "zip" in ct or "octet-stream" in ct:
        return "ARCHIVE_OR_BINARY"
    return "OTHER"


def write_log(text: str):
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(text + "\n")


def launch_browser(p):
    """Tries system Chrome -> Edge -> Playwright's bundled Chromium."""
    for channel in ("chrome", "msedge", None):
        try:
            if channel:
                browser = p.chromium.launch(headless=False, channel=channel)
                print(f"[BROWSER] Launched system {channel}")
                return browser
            browser = p.chromium.launch(headless=False)
            print("[BROWSER] Launched Playwright bundled Chromium")
            return browser
        except Exception as e:
            print(f"[BROWSER] Could not launch {channel or 'bundled Chromium'}: {e}")
    raise RuntimeError("No Chromium-based browser could be launched.")


def snapshot_video_frames(context) -> dict[str, dict]:
    """
    Scans every page and iframe for <video> elements and records title,
    poster/thumbnail, size, duration, and active state keyed by frame URL.
    """
    frame_video_info: dict[str, dict] = {}
    js = """() => {
        const pageTitle = document.querySelector('meta[property="og:title"]')?.content || document.title || "";
        const pagePoster = document.querySelector('meta[property="og:image"]')?.content || "";

        return Array.from(document.querySelectorAll('video')).map((v, idx) => {
            const r = v.getBoundingClientRect();
            const container = v.closest('article, section, div') || document.body;
            const nearbyTitle = container.querySelector('h1, h2, h3, h4')?.innerText?.trim() || "";
            const nearbyImg = container.querySelector('img')?.src || "";

            return {
                index: idx,
                title: (v.getAttribute('aria-label') || v.title || nearbyTitle || pageTitle || "").trim(),
                poster: v.poster || nearbyImg || pagePoster || "",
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

                # Prefer an actively playing video; otherwise pick the largest one
                playing = [v for v in vids if not v["paused"]]
                best = max(playing or vids, key=lambda v: v["area"])
                prev = frame_video_info.get(f_url)
                if not prev or (not best["paused"] and prev["paused"]) or best["area"] > prev["area"]:
                    frame_video_info[f_url] = best
            except Exception:
                continue

    return frame_video_info


def score_stream(item: dict, video_info: dict | None) -> int:
    """Higher score = more likely to be the main video the user wants."""
    score = 0
    kind = item["kind"]
    url_lower = item["url"].lower()

    if kind in ("EXPLICIT_DOWNLOAD (attachment)", "DOWNLOAD_EVENT"):
        score += 100
    elif kind in ("HLS_PLAYLIST (.m3u8)", "DASH_MANIFEST (.mpd)"):
        score += 50
        if "master.m3u8" in url_lower:
            score += 20  # Prefer master playlist over individual index-f1/f2 variants
    elif kind == "VIDEO_FILE":
        score += 30

    if item.get("size", 0) > 5_000_000:  # > 5 MB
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
            score += 25  # Boost actively playing video
        if video_info.get("muted") and area < 400 * 300:
            score -= 25  # Likely a small muted autoplay ad/preview

    return score


def run_sniffer(start_url: str):
    captured = []
    seen_urls = set()
    streams_by_frame: dict[str, list[dict]] = {}
    frame_video_stats: dict[str, dict] = {}

    session_header = (
        f"\n{'=' * 80}\n"
        f"SESSION STARTED : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"START URL       : {start_url}\n"
        f"{'=' * 80}\n"
    )
    write_log(session_header)

    with sync_playwright() as p:
        browser = launch_browser(p)
        context = browser.new_context(ignore_https_errors=True)
        page = context.new_page()

        def on_response(response):
            url = response.url
            if url in seen_urls:
                return

            req = response.request
            headers = response.headers
            req_headers = req.headers

            if req.resource_type in IGNORED_RESOURCE_TYPES:
                return

            try:
                frame_url = response.frame.url if response.frame else ""
            except Exception:
                frame_url = ""

            if any(ad in url.lower() or ad in frame_url.lower() for ad in AD_DOMAIN_BLOCKLIST):
                return

            content_type = headers.get("content-type", "")
            ct_lower = content_type.lower()
            content_disp = headers.get("content-disposition", "")
            content_len_raw = headers.get("content-length", "0")
            try:
                content_len = int(content_len_raw)
            except ValueError:
                content_len = 0

            path = urlparse(url).path.lower()

            # Skip fake HTML redirect pages disguised as .zip/.mp4 URLs
            if "text/html" in ct_lower:
                return

            # Skip HLS/DASH segments (.ts, .m4s, _init_) and tiny video chunks (< 500 KB)
            if path.endswith((".ts", ".m4s")) or "_init_" in path:
                return
            if ct_lower.startswith("video/") and 0 < content_len < 500_000:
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
            timestamp = datetime.now().strftime("%H:%M:%S")
            referer = req_headers.get("referer", "N/A")
            origin = req_headers.get("origin", "N/A")

            # Snapshot <video> element title, poster, size, and playing state
            latest_videos = snapshot_video_frames(context)
            for f_u, info in latest_videos.items():
                prev = frame_video_stats.get(f_u)
                if not prev or (not info["paused"] and prev["paused"]) or info["area"] > prev["area"]:
                    frame_video_stats[f_u] = info

            vid_info = frame_video_stats.get(frame_url)
            title = vid_info["title"] if vid_info and vid_info["title"] else (urlparse(url).path.split("/")[-1] or "Unknown")
            poster = vid_info["poster"] if vid_info and vid_info["poster"] else "N/A"
            vid_summary = (
                f"{vid_info['width']}x{vid_info['height']} | duration={vid_info['duration']}s | "
                f"paused={vid_info['paused']} | muted={vid_info['muted']}"
                if vid_info
                else "No <video> detected in this frame"
            )

            item = {
                "kind": kind,
                "title": title,
                "poster": poster,
                "url": url,
                "status": response.status,
                "content_type": content_type,
                "size": content_len,
                "frame_url": frame_url or "unknown_frame",
                "video_info": vid_info,
                "headers": {
                    "Referer": referer if referer != "N/A" else "",
                    "Origin": origin if origin != "N/A" else "",
                    "User-Agent": req_headers.get("user-agent", ""),
                },
            }
            item["score"] = score_stream(item, vid_info)

            entry = (
                f"[{timestamp}] {kind}  (score: {item['score']})\n"
                f"  Title          : {title}\n"
                f"  Poster/Thumb   : {poster}\n"
                f"  URL            : {url}\n"
                f"  Status         : {response.status} {response.status_text}\n"
                f"  Resource Type  : {req.resource_type} | Method: {req.method}\n"
                f"  Content-Type   : {content_type or 'N/A'}\n"
                f"  Content-Length : {format_size(content_len)} ({content_len} bytes)\n"
                f"  Video Element  : {vid_summary}\n"
                f"  Referer        : {referer}\n"
                f"  Source Frame   : {frame_url or 'N/A'}\n"
                f"{'-' * 80}"
            )

            print(entry)
            write_log(entry)

            captured.append(item)
            streams_by_frame.setdefault(item["frame_url"], []).append(item)

        def on_download(download):
            direct_url = download.url
            filename = download.suggested_filename

            cookies = context.cookies(direct_url)
            cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
            try:
                user_agent = download.page.evaluate("() => navigator.userAgent")
            except Exception:
                user_agent = ""

            timestamp = datetime.now().strftime("%H:%M:%S")
            cookie_preview = f"{cookie_header[:120]}..." if len(cookie_header) > 120 else cookie_header
            entry = (
                f"[{timestamp}] === DOWNLOAD INTERCEPTED ===\n"
                f"  Filename       : {filename}\n"
                f"  Direct URL     : {direct_url}\n"
                f"  Page URL       : {download.page.url}\n"
                f"  User-Agent     : {user_agent}\n"
                f"  Cookie         : {cookie_preview}\n"
                f"{'=' * 80}"
            )

            print(entry)
            write_log(entry)

            item = {
                "kind": "DOWNLOAD_EVENT",
                "title": filename,
                "poster": "N/A",
                "url": direct_url,
                "filename": filename,
                "frame_url": download.page.url,
                "size": 0,
                "score": 150,
                "headers": {
                    "User-Agent": user_agent,
                    "Cookie": cookie_header,
                    "Referer": download.page.url,
                },
            }
            captured.append(item)
            streams_by_frame.setdefault(item["frame_url"], []).append(item)

            download.cancel()

        context.on("response", on_response)
        context.on("page", lambda new_page: new_page.on("download", on_download))
        page.on("download", on_download)

        print(f"Opening {start_url} ...")
        print(f"Logging captured URLs to: {LOG_FILE}")
        print("Play the video in the browser, then close the tab to see the ranked summary.\n")
        page.goto(start_url)

        try:
            page.wait_for_event("close", timeout=0)
        except Exception:
            pass
        finally:
            try:
                browser.close()
            except Exception:
                pass

    # Print and log ranked summary grouped by frame
    summary_lines = ["\n" + "=" * 80, "RANKED PICKER SUMMARY (BY FRAME)", "=" * 80]
    for f_url, items in streams_by_frame.items():
        v_info = frame_video_stats.get(f_url)
        v_label = f"{v_info['width']}x{v_info['height']}, {v_info['duration']}s" if v_info else "no <video> info"
        summary_lines.append(f"\nFRAME: {f_url}  [{v_label}]")

        # Hide index-f1/f2 sub-playlists if master.m3u8 exists in the same frame
        has_master = any("master.m3u8" in it["url"].lower() for it in items)
        display_items = [
            it for it in items
            if not (has_master and it["kind"] == "HLS_PLAYLIST (.m3u8)" and "master.m3u8" not in it["url"].lower())
        ]

        for it in sorted(display_items, key=lambda x: x["score"], reverse=True):
            summary_lines.append(
                f"  - [score {it['score']:3d}] {it['title']} | {it['kind']} | {format_size(it['size'])}\n"
                f"      Poster: {it['poster']}\n"
                f"      URL   : {it['url']}"
            )

    if captured:
        best = max(captured, key=lambda x: x["score"])
        summary_lines.append(f"\n>>> TOP CANDIDATE: [score {best['score']}] {best['title']} ({best['kind']})")
        summary_lines.append(f"    Poster: {best['poster']}")
        summary_lines.append(f"    URL   : {best['url']}")

    summary_text = "\n".join(summary_lines)
    print(summary_text)
    write_log(summary_text + "\n")

    return captured


if __name__ == "__main__":
    """
    https://mlwbd.is/
    https://jav.guru
    """
    test_url = "https://jav.guru"
    results = run_sniffer(test_url)
    print(f"\nTotal captured entries: {len(results)}")
    print(f"Full log saved to: {LOG_FILE}")
