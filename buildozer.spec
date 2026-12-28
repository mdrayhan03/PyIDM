[app]
title = PyIDM Manager
package.name = pyidm
package.domain = org.pyidm

source.dir = .
source.include_exts = py,png,jpg,kv,atlas,db
source.exclude_dirs = tests, bin, .venv, __pycache__, downloads

icon.filename = %(source.dir)s/assets/android_icon.png
presplash.filename = %(source.dir)s/assets/android_icon.png
android.presplash_color = #13161D
android.add_src = android_src
icon.adaptive_foreground.filename = %(source.dir)s/assets/android_fg.png
icon.adaptive_background.color = #1976D2

version = 0.1.0

# Keep exact KivyMD version pinned to match pyproject.toml
requirements = python3,kivy==2.3.0,kivymd==1.2.0,plyer,requests,urllib3,certifi,charset-normalizer,idna,sqlite3,yt-dlp,yt-dlp-ejs,pyjnius

# Permissions for networking + Android 13/14/15 foreground dataSync service
android.permissions = INTERNET,ACCESS_NETWORK_STATE,WAKE_LOCK,POST_NOTIFICATIONS,FOREGROUND_SERVICE,FOREGROUND_SERVICE_DATA_SYNC,WRITE_EXTERNAL_STORAGE,READ_EXTERNAL_STORAGE

# Declare the Python script as a foreground dataSync service
services = Downloader:./services/android_service.py:foreground:sticky:foregroundServiceType=dataSync

android.api = 34
android.minapi = 24
android.build_tools = 34.0.0
android.accept_sdk_license = True
p4a.branch = v2024.01.21
android.archs = arm64-v8a,armeabi-v7a
android.allow_backup = True
orientation = portrait
fullscreen = 0

[buildozer]
log_level = 2
warn_on_root = 1