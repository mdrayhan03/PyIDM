import mimetypes
import os
import re
import uuid
from urllib.parse import unquote, urlparse

import requests

url = "https://data27.thefileslocker.net/d/lrgmz5r5gygmyaascfxeufabt5qjfi6t3gjyvli5ropmda52sozxldm2vvzcla6gyo4nw4ei/Backyard%20Football%20%E2%80%9999%20-%20(Www.ApunKaGames.Com).rar"

headers = {
    "User-Agent": "Mozilla/5.0",
    "Range": "bytes=0-0",  # Ask for just 1 byte to truly test Range support
}


def sanitize_filename(name):
  # Remove characters Windows forbids in filenames: < > : " / \ | ? *
  name = re.sub(r'[<>:"/\\|?*]', "_", name)
  # Replace curly quotes/apostrophes or weird non-ASCII characters if needed
  name = name.replace("’", "'").replace("‘", "'")
  return name.strip()


def get_final_filename(response):
  # 1. Check Content-Disposition header
  content_disp = response.headers.get("Content-Disposition", "")
  if "filename=" in content_disp:
    match = re.findall(r'filename\*?=(?:UTF-8\'\')?["\']?([^"\';]+)', content_disp)
    if match:
      filename = os.path.basename(unquote(match[0].strip()))
      if filename:
        return sanitize_filename(filename)

  # 2. Check final URL path after redirects
  parsed_url = urlparse(response.url)
  url_filename = os.path.basename(unquote(parsed_url.path))
  if url_filename and "." in url_filename:
    return sanitize_filename(url_filename)

  # 3. Last resort: guess extension from Content-Type
  content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
  ext = mimetypes.guess_extension(content_type) or ".bin"
  return f"download_{uuid.uuid4().hex[:8]}{ext}"


with requests.get(
    url, headers=headers, stream=True, allow_redirects=True, timeout=15
) as response:
  print("Status Code:", response.status_code)  # 206 = splittable, 200 = NOT
  print("Accept-Ranges:", response.headers.get("Accept-Ranges", "none"))
  print("Content-Range:", response.headers.get("Content-Range", "none"))
  print("Content-Type:", response.headers.get("Content-Type", "none"))
  print(
      "Content-Disposition:",
      response.headers.get("Content-Disposition", "none"),
  )
  print("Final URL:", response.url)

  # Get true total size depending on 206 vs 200
  if response.status_code == 206:
    content_range = response.headers.get("Content-Range", "")
    total_size = (
        int(content_range.split("/")[-1]) if "/" in content_range else None
    )
    can_split = True
  else:
    cl = response.headers.get("Content-Length")
    total_size = int(cl) if cl else None
    can_split = False

  final_filename = get_final_filename(response)

  print("\n=== Result ===")
  print("Can Split (Parallel):", can_split)
  print("Total Size (bytes):  ", total_size)
  print("Final Filename:      ", final_filename)
  print("\n=== HEADERS ===")
  print(dict(response.headers))

'''
    https://proof.ovh.net/files/100Mb.dat
    https://speed.hetzner.de/100MB.bin
    https://speed.cloudflare.com/__down?bytes=104857600
    https://cachefly.cachefly.net/100mb.test
'''
