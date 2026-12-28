import logging
import os
import platform as py_platform
import shutil
import stat
import sys
import threading
import time
import zipfile
from typing import Callable, Optional

import requests

log = logging.getLogger("pyidm.ffmpeg")

# Static FFmpeg download URLs per OS/arch
_FFMPEG_URLS = {
    "win": "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
    "linux_x86_64": "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz",
    "macos": "https://evermeet.cx/ffmpeg/getrelease/zip",
    "android_arm64": "https://github.com/eugeneware/ffmpeg-static/releases/latest/download/ffmpeg-linux-arm64",
}


def _exe_name() -> str:
    return "ffmpeg.exe" if sys.platform.startswith("win") else "ffmpeg"


def _has_ffmpeg(folder: str) -> bool:
    if not folder or not os.path.isdir(folder):
        return False
    return os.path.isfile(os.path.join(folder, _exe_name()))


def find_ffmpeg_dir(config_db, user_data_dir: str, resource_bin_dir: str = "") -> str:
    """Check Settings -> bundled/user bin/ -> PATH, and persist to ConfigDB if found."""
    saved = (config_db.get("ffmpeg_location") or "").strip()
    if _has_ffmpeg(saved):
        return saved

    for candidate in (resource_bin_dir, os.path.join(user_data_dir, "bin")):
        if _has_ffmpeg(candidate):
            config_db.set("ffmpeg_location", candidate)
            return candidate

    which_path = shutil.which("ffmpeg")
    if which_path:
        found_dir = os.path.dirname(which_path)
        config_db.set("ffmpeg_location", found_dir)
        return found_dir

    return ""


def _pick_download_url(kivy_platform: str) -> Optional[str]:
    if kivy_platform == "android":
        return _FFMPEG_URLS["android_arm64"]
    if sys.platform.startswith("win"):
        return _FFMPEG_URLS["win"]
    if sys.platform == "darwin":
        return _FFMPEG_URLS["macos"]
    if py_platform.machine().lower() in ("x86_64", "amd64"):
        return _FFMPEG_URLS["linux_x86_64"]
    return None


def _download_with_resume(url: str, tmp_path: str, retries: int = 3) -> None:
    """Download a file with retry and HTTP Range resume support."""
    for attempt in range(1, retries + 1):
        downloaded = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
        headers = {"Range": f"bytes={downloaded}-"} if downloaded > 0 else {}
        try:
            with requests.get(url, headers=headers, stream=True, timeout=60) as resp:
                if downloaded > 0 and resp.status_code == 200:
                    downloaded = 0
                if resp.status_code == 416:
                    return
                resp.raise_for_status()
                mode = "ab" if downloaded > 0 and resp.status_code == 206 else "wb"
                with open(tmp_path, mode) as fh:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if chunk:
                            fh.write(chunk)
                return
        except Exception as exc:
            log.warning("Download attempt %s/%s failed: %s", attempt, retries, exc)
            if attempt == retries:
                raise
            time.sleep(attempt)


def download_ffmpeg_async(
    kivy_platform: str,
    user_data_dir: str,
    config_db,
    on_done: Optional[Callable[[bool, str], None]] = None,
):
    """Download FFmpeg in a background thread into user_data_dir/bin and save to ConfigDB."""

    def _worker():
        url = _pick_download_url(kivy_platform)
        if not url:
            if on_done:
                on_done(False, "No prebuilt FFmpeg URL for this architecture.")
            return

        bin_dir = os.path.join(user_data_dir, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        target_exe = os.path.join(bin_dir, _exe_name())
        tmp_path = os.path.join(bin_dir, "ffmpeg_download.tmp")

        try:
            log.info("Downloading FFmpeg from %s", url)
            _download_with_resume(url, tmp_path, retries=3)

            if url.endswith(".zip"):
                with zipfile.ZipFile(tmp_path, "r") as zf:
                    for member in zf.namelist():
                        if member.endswith(f"/{_exe_name()}") or member == _exe_name():
                            with zf.open(member) as src, open(target_exe, "wb") as dst:
                                shutil.copyfileobj(src, dst)
                            break
            elif url.endswith(".tar.xz"):
                import tarfile

                with tarfile.open(tmp_path, "r:xz") as tf:
                    for member in tf.getmembers():
                        if member.name.endswith(f"/{_exe_name()}") and member.isfile():
                            src = tf.extractfile(member)
                            if src is not None:
                                with src, open(target_exe, "wb") as dst:
                                    shutil.copyfileobj(src, dst)
                            break
            else:
                shutil.move(tmp_path, target_exe)

            if os.path.exists(tmp_path):
                os.remove(tmp_path)

            if not os.path.isfile(target_exe):
                raise FileNotFoundError("FFmpeg binary not found in downloaded archive")

            if not sys.platform.startswith("win"):
                os.chmod(target_exe, os.stat(target_exe).st_mode | stat.S_IEXEC)

            config_db.set("ffmpeg_location", bin_dir)
            log.info("FFmpeg installed to %s", bin_dir)
            if on_done:
                on_done(True, bin_dir)
        except Exception as exc:
            log.warning("FFmpeg auto-download failed: %s", exc)
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            if on_done:
                on_done(False, str(exc))

    threading.Thread(target=_worker, name="ffmpeg-downloader", daemon=True).start()


_DENO_URLS = {
    "win": "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip",
    "linux_x86_64": "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip",
    "macos": "https://github.com/denoland/deno/releases/latest/download/deno-aarch64-apple-darwin.zip",
}


def _deno_exe_name() -> str:
    return "deno.exe" if sys.platform.startswith("win") else "deno"


def _has_deno(folder: str) -> bool:
    if not folder or not os.path.isdir(folder):
        return False
    return os.path.isfile(os.path.join(folder, _deno_exe_name()))


def find_deno_dir(user_data_dir: str, resource_bin_dir: str = "") -> str:
    """Check bundled/user bin/ -> PATH for Deno."""
    for candidate in (resource_bin_dir, os.path.join(user_data_dir, "bin")):
        if _has_deno(candidate):
            return candidate
    which_path = shutil.which("deno")
    return os.path.dirname(which_path) if which_path else ""


def download_deno_async(
    kivy_platform: str,
    user_data_dir: str,
    on_done: Optional[Callable[[bool, str], None]] = None,
):
    """Download Deno in a background thread on Desktop (skips Android)."""
    if kivy_platform == "android":
        return

    def _worker():
        if sys.platform.startswith("win"):
            url = _DENO_URLS["win"]
        elif sys.platform == "darwin":
            url = _DENO_URLS["macos"]
        elif py_platform.machine().lower() in ("x86_64", "amd64"):
            url = _DENO_URLS["linux_x86_64"]
        else:
            url = None

        if not url:
            if on_done:
                on_done(False, "No prebuilt Deno URL for this architecture.")
            return

        bin_dir = os.path.join(user_data_dir, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        target_exe = os.path.join(bin_dir, _deno_exe_name())
        tmp_path = os.path.join(bin_dir, "deno_download.tmp")

        try:
            log.info("Downloading Deno from %s", url)
            _download_with_resume(url, tmp_path, retries=3)

            with zipfile.ZipFile(tmp_path, "r") as zf:
                for member in zf.namelist():
                    if member.endswith(f"/{_deno_exe_name()}") or member == _deno_exe_name():
                        with zf.open(member) as src, open(target_exe, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        break

            if os.path.exists(tmp_path):
                os.remove(tmp_path)

            if not os.path.isfile(target_exe):
                raise FileNotFoundError("Deno binary not found in downloaded archive")

            if not sys.platform.startswith("win"):
                os.chmod(target_exe, os.stat(target_exe).st_mode | stat.S_IEXEC)

            if bin_dir not in os.environ.get("PATH", ""):
                os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")

            log.info("Deno installed to %s", bin_dir)
            if on_done:
                on_done(True, bin_dir)
        except Exception as exc:
            log.warning("Deno auto-download failed: %s", exc)
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            if on_done:
                on_done(False, str(exc))

    threading.Thread(target=_worker, name="deno-downloader", daemon=True).start()
