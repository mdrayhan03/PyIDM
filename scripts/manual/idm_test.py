import mimetypes
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urlparse

import requests
from requests.models import Response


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
      num_threads: int = 4,
      parallel: bool = True,
      chunk_size: int = 64 * 1024,
      timeout: int = 30,
      max_retries: int = 5,
      output_dir: str = ".",
  ):
    self.url = url
    self.num_threads = num_threads
    self.parallel = parallel
    self.chunk_size = chunk_size
    self.timeout = timeout
    self.max_retries = max_retries
    self.output_dir = output_dir

    # Resolved during probe_url()
    self.final_url = url
    self.final_filename = None
    self.total_bytes = None
    self.supports_ranges = False

    # Thread-safe progress tracking
    self._lock = threading.Lock()
    self._downloaded_bytes = 0
    self._start_time = 0.0

  def _build_headers(self, target_url: str, extra: dict = None) -> dict:
    parsed = urlparse(target_url)
    headers = self.DEFAULT_HEADERS.copy()
    headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}/"
    if extra:
      headers.update(extra)
    return headers

  @staticmethod
  def sanitize_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*]', "_", name)
    name = name.replace("’", "'").replace("‘", "'")
    return name.strip()

  def get_final_filename(self, response: Response) -> str:
    # 1. Check Content-Disposition header
    content_disposition = response.headers.get("Content-Disposition", "")
    if "filename" in content_disposition:
      match = re.findall(
          r'filename\*?=(?:UTF-8\'\')?["\']?([^"\';]+)', content_disposition
      )
      if match:
        filename = os.path.basename(unquote(match[0].strip()))
        if filename:
          return self.sanitize_filename(filename)

    # 2. Check final URL path after redirects
    parsed_url = urlparse(response.url)
    url_filename = os.path.basename(unquote(parsed_url.path))
    if url_filename and "." in url_filename:
      return self.sanitize_filename(url_filename)

    # 3. Last resort: guess extension from Content-Type
    content_type = (
        response.headers.get("Content-Type", "").split(";")[0].strip()
    )
    ext = mimetypes.guess_extension(content_type) or ".bin"
    return f"download_{uuid.uuid4().hex[:8]}{ext}"

  def _update_progress(self, added_bytes: int):
    with self._lock:
      self._downloaded_bytes += added_bytes
      elapsed = max(time.time() - self._start_time, 0.001)
      speed_mb_s = (self._downloaded_bytes / (1024 * 1024)) / elapsed
      dl_mb = self._downloaded_bytes / (1024 * 1024)

      if self.total_bytes:
        total_mb = self.total_bytes / (1024 * 1024)
        pct = (self._downloaded_bytes / self.total_bytes) * 100
        print(
            f"\rDownloading: {dl_mb:.2f} / {total_mb:.2f} MB "
            f"({pct:.1f}%) @ {speed_mb_s:.2f} MB/s",
            end="",
            flush=True,
        )
      else:
        print(
            f"\rDownloading: {dl_mb:.2f} MB @ {speed_mb_s:.2f} MB/s",
            end="",
            flush=True,
        )

  def probe_url(self):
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

    print(f"Target File:     {self.final_filename}")
    print(f"Supports Ranges: {self.supports_ranges}")
    print(f"Total Size:      {self.total_bytes} bytes\n")

  def download_chunk(
      self, start_byte: int, end_byte: int, part_filename: str, thread_id: int
  ) -> str:
    # Stagger connection starts to reduce HTTP 429 burst errors
    time.sleep(thread_id * 0.2)

    for attempt in range(1, self.max_retries + 1):
      downloaded = (
          os.path.getsize(part_filename) if os.path.exists(part_filename) else 0
      )
      current_start = start_byte + downloaded

      if current_start > end_byte:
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
            retry_after = int(response.headers.get("Retry-After", attempt * 2))
            print(
                f"\n[Part {thread_id}] Rate limited (429). Waiting"
                f" {retry_after}s (Attempt {attempt}/{self.max_retries})..."
            )
            time.sleep(retry_after)
            continue

          response.raise_for_status()

          mode = "ab" if downloaded > 0 else "wb"
          with open(part_filename, mode) as f:
            for data in response.iter_content(chunk_size=self.chunk_size):
              if data:
                f.write(data)
                self._update_progress(len(data))

        return part_filename

      except requests.RequestException as e:
        if attempt == self.max_retries:
          raise
        wait_time = attempt * 2
        print(
            f"\n[Part {thread_id}] Error ({e}). Retrying in {wait_time}s"
            f" ({attempt}/{self.max_retries})..."
        )
        time.sleep(wait_time)

  def download_single_stream(self, output_path: str):
    print(
        "Server does not support byte-range splitting. Downloading in 1"
        " stream..."
    )
    temp_path = f"{output_path}.part.tmp"
    headers = self._build_headers(self.final_url)

    for attempt in range(1, self.max_retries + 1):
      self._downloaded_bytes = 0
      self._start_time = time.time()

      try:
        with requests.get(
            self.final_url,
            headers=headers,
            stream=True,
            timeout=self.timeout,
        ) as response:
          if response.status_code == 429:
            retry_after = int(response.headers.get("Retry-After", attempt * 2))
            print(
                f"\nRate limited (429). Waiting {retry_after}s (Attempt"
                f" {attempt}/{self.max_retries})..."
            )
            time.sleep(retry_after)
            continue

          response.raise_for_status()

          with open(temp_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=self.chunk_size):
              if chunk:
                f.write(chunk)
                self._update_progress(len(chunk))

        print()  # New line after progress bar finishes

        if self.total_bytes is not None:
          actual_size = os.path.getsize(temp_path)
          if actual_size != self.total_bytes:
            raise IOError(
                f"Incomplete download: expected {self.total_bytes} bytes, got"
                f" {actual_size} bytes."
            )

        os.replace(temp_path, output_path)
        print(f"Saved: {output_path}")
        return

      except (requests.RequestException, IOError) as e:
        if os.path.exists(temp_path):
          try:
            os.remove(temp_path)
          except OSError:
            pass

        if attempt == self.max_retries:
          print(
              f"\nSingle-stream download failed after {self.max_retries}"
              f" attempts: {e}"
          )
          raise

        wait_time = attempt * 2
        print(
            f"\nError ({e}). Retrying from start in {wait_time}s"
            f" ({attempt}/{self.max_retries})..."
        )
        time.sleep(wait_time)

  def merge_temp_files(self, output_path: str, files: list):
    print("\n=== Merging Temporary Files ===")

    for _, _, part_file in files:
      if not os.path.exists(part_file):
        raise FileNotFoundError(f"Missing temporary chunk file: {part_file}")

    try:
      with open(output_path, "wb") as final_file:
        for _, _, part_file in files:
          with open(part_file, "rb") as f:
            while True:
              buf = f.read(self.chunk_size)
              if not buf:
                break
              final_file.write(buf)
          os.remove(part_file)

      if self.total_bytes is not None:
        actual_size = os.path.getsize(output_path)
        if actual_size != self.total_bytes:
          raise IOError(
              f"Size mismatch after merge: expected {self.total_bytes} bytes,"
              f" got {actual_size} bytes."
          )

      print(f"Done! File saved as: {output_path}")

    except Exception as e:
      if os.path.exists(output_path):
        try:
          os.remove(output_path)
        except OSError:
          pass
      print(f"Merge failed: {e}")
      raise

  def start(self):
    os.makedirs(self.output_dir, exist_ok=True)
    self.probe_url()

    output_path = os.path.join(self.output_dir, self.final_filename)

    if not self.supports_ranges or not self.total_bytes or not self.parallel:
      self.download_single_stream(output_path)
      return

    chunk_size = self.total_bytes // self.num_threads
    ranges = []

    for i in range(self.num_threads):
      start = i * chunk_size
      end = (
          (self.total_bytes - 1)
          if (i == self.num_threads - 1)
          else (start + chunk_size - 1)
      )
      part_file = f"{output_path}.part{i}.tmp"
      ranges.append((start, end, part_file))

    # Initialize progress counter with any already-downloaded .tmp bytes
    self._downloaded_bytes = sum(
        os.path.getsize(p) for _, _, p in ranges if os.path.exists(p)
    )
    self._start_time = time.time()

    print(f"Starting {self.num_threads} parallel download threads...")
    with ThreadPoolExecutor(max_workers=self.num_threads) as executor:
      futures = [
          executor.submit(self.download_chunk, start, end, part_file, i)
          for i, (start, end, part_file) in enumerate(ranges)
      ]
      for future in futures:
        future.result()

    print()  # New line after progress bar finishes
    self.merge_temp_files(output_path, ranges)


if __name__ == "__main__":
  URL = "https://proof.ovh.net/files/100Mb.dat"
  downloader = IDMDownloader(URL, num_threads=4, parallel=True)
  downloader.start()
