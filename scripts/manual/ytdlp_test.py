import shutil
import uuid

import requests
import yt_dlp


def progress_hook(d):
    if d["status"] == "downloading":
        percent = d.get("_percent_str", "").strip()
        speed = d.get("_speed_str", "").strip()
        frag = d.get("fragment_index", "?")
        total_frags = d.get("fragment_count", "?")
        print(f"\rDownloading: {percent} | {speed} | Fragment {frag}/{total_frags}", end="", flush=True)
    elif d["status"] == "finished":
        print(f"\nFinished downloading: {d['filename']}")


def check_m3u8_type(m3u8_url: str, headers: dict) -> tuple[str, str]:
    """
    Returns (stream_type, reason).
    stream_type: 'vod' | 'live' | 'master' | 'error'
    """
    try:
        resp = requests.get(m3u8_url, headers=headers, timeout=10)
        resp.raise_for_status()
    except requests.RequestException as e:
        return "error", f"Could not fetch .m3u8 manifest: {e}"

    text = resp.text

    if "#EXTM3U" not in text:
        return "error", "URL did not return a valid #EXTM3U playlist."

    # Master playlist (contains multiple resolutions/bitrates)
    if "#EXT-X-STREAM-INF" in text:
        return "master", "This is a master playlist containing multiple quality variants."

    # VOD playlist (fixed duration, finished video)
    if "#EXT-X-ENDLIST" in text or "#EXT-X-PLAYLIST-TYPE:VOD" in text:
        return "vod", "Contains #EXT-X-ENDLIST (or VOD tag) - fixed-length video."

    # No ENDLIST tag means it is an ongoing live or event stream
    return "live", "Missing #EXT-X-ENDLIST - this is a live/ongoing stream."


def test_m3u8_download(m3u8_url: str, output_file: str = "test_output.mp4", referer: str = ""):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
    if referer and referer.lower() != "none":
        headers["Referer"] = referer

    stream_type, reason = check_m3u8_type(m3u8_url, headers)
    print(f"[CHECK] Type: {stream_type.upper()} | {reason}")

    if stream_type == "error":
        print(f"[SKIP] Cannot download: {reason}")
        return

    if stream_type == "live":
        has_ffmpeg = shutil.which("ffmpeg") is not None
        if not has_ffmpeg:
            print(
                "[SKIP] Cannot download this live stream without ffmpeg.\n"
                "  Reason: yt-dlp's native HLS downloader does not support live streams.\n"
                "  Fix   : Install ffmpeg (Windows: 'winget install Gyan.FFmpeg') and restart your terminal."
            )
            return

    has_ffmpeg = shutil.which("ffmpeg") is not None

    ydl_opts = {
        "outtmpl": output_file,
        "concurrent_fragment_downloads": 8,
        "http_headers": headers,
        "hls_prefer_native": True,
        "progress_hooks": [progress_hook],
        "noplaylist": True,
        # Without ffmpeg, pick a single combined stream (no merging)
        # "format": "bestvideo+bestaudio/best" if has_ffmpeg else "best",
        # Merge best video + best audio into a single MP4
        "format": "bestvideo+bestaudio/best",
        "merge_output_format": "mp4",
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([m3u8_url])


if __name__ == "__main__":
    urls = [
        "https://usercontent-media-cdn-w6d2kuc3ehpz4wnczfyz.latencywriter-uplink.com/engine/hls2-c/01/19185/bcopghcf7l3n_,l,.urlset/master.m3u8?t=9DZYa_bODgqMO-19JJewebGFkgjbHPwOrdseJGemgzA&s=1797654369&e=14400&f=95928055&node=rpNht9IXxJxg7RJdjT2RwlAoCA/UNBthBUgfs1EqLJA=&i=203.145&sp=2500&asn=152115&q=l&rq=ec8ev5mmnJzTT9aFqIUyo8JoL7zplXaDhTKfevUp"
    ]
    ref = ""

    for idx, url in enumerate(urls, start=1):
        print(f"\n--- Testing URL {idx} ---")
        test_m3u8_download(url, output_file=f"test_output_{idx}_{uuid.uuid4().hex[:8]}.mp4", referer=ref)
