# PyIDM Manager

A cross-platform download manager built with **Kivy** and **KivyMD**, combining a multi-threaded direct HTTP engine (`IDMDownloader`) with a `yt-dlp` stream/video engine for HLS, DASH, and page videos.

It targets Windows desktop (with PyInstaller, `.bat`, and Inno Setup `.iss` packaging), macOS/Linux (via shell scripts), and Android (via Buildozer and a background `ServiceDownloader` foreground service), backed by a SQLite state store (`ConfigDB`) and a concurrency-limited `DownloadRouter`.

## Why PyIDM?

Traditional download managers like IDM expire after a 30-day trial, cracked versions are unsafe, and they don't run on phones - forcing users to juggle separate apps on Desktop and Android. **PyIDM Manager** is built as an **all-in-one, free, open-source** download manager for both Desktop and Android, combining multi-threaded HTTP downloads, `yt-dlp` video/stream support, and live media sniffing in a single app.

## Developer

- **Name:** MD Rayhan Hossain
- **GitHub:** [github.com/mdrayhan03/PyIDM](https://github.com/mdrayhan03/PyIDM)
- **LinkedIn:** [linkedin.com/in/mdrayhan03](https://www.linkedin.com/in/mdrayhan03/)
- **Portfolio:** [rayhan-portfolio.lovable.app](https://rayhan-portfolio.lovable.app/)

## Key Features

- **Dual Download Engines**
  - **Direct HTTP (`IDMDownloader`):** Multi-threaded chunked downloads with pause/resume/cancel controls and per-thread telemetry.
  - **Streams & Video (`yt-dlp`):** Downloads HLS (`.m3u8`), DASH (`.mpd`), and page videos with resolution selection (`get_available_resolutions`), concurrent fragment downloads, and `ffmpeg` merging.

- **Queued Concurrency Control (`DownloadRouter`):** Enforces `max_concurrent_downloads` and maintains a small in-memory pending window backed by SQLite.

- **Live Sniffer (Desktop):** Integrated Playwright-based sniffer dialog (`LiveSniffer`) to discover media items and pick resolutions before queuing.

- **Searchable, Paginated History:** Filter download history by search query, thread count, status (`done`, `downloading`, `pending`, `failed`, `cancelled`), engine (`idm`, `yt-dlp`), date presets/custom ranges, and sort order, with retry and delete actions.

- **Duplicate / Skip Awareness:** Detects already-downloaded `yt-dlp` items (`already_exists` in `meta_json`) while keeping SQLite `status` as `done` so history filters stay consistent and cached skips do not report inflated network speeds.

- **Notifications & Logging:** In-app dialogs, snackbars, background OS notifications via `plyer`, and rotating logs under the app's log directory.

## Project Structure

```text
.
├── main.py                  # Application entry point
├── PyIDM.spec               # PyInstaller build specification (desktop)
├── buildozer.spec           # Buildozer configuration (Android APK/AAB)
├── installer.iss            # Inno Setup script (Windows installer)
├── build_windows.bat        # Windows build/packaging script
├── build_unix.sh            # macOS/Linux build/packaging script
├── assets/                  # App icons and visual assets
├── bin/                     # Optional bundled binaries (ffmpeg, ffprobe, deno)
├── core/
│   ├── config_db.py          # SQLite state & settings persistence (ConfigDB)
│   ├── debug_log.py          # Logging setup and log path helpers
│   ├── downloader.py         # Multi-threaded HTTP downloader (IDMDownloader)
│   ├── router.py             # Queue & concurrency router (DownloadRouter)
│   ├── sniffer.py            # Desktop Playwright live media sniffer
│   └── ytdlp_engine.py       # yt-dlp wrapper, binary resolution, progress hooks
├── services/
│   └── service.py            # Android foreground service entry point (ServiceDownloader)
├── tests/                    # pytest test suite
└── ui/
    ├── app.py                # KivyMD app, cards, history rows, dialogs
    └── main.kv               # KV layout definitions
```

## Prerequisites & Dependencies

- **Python** with **Poetry** for dependency and environment management.
- **Dev & Test Tooling:** `pytest` and `ruff` (excluded from PyInstaller bundles via `PyIDM.spec`).
- **External binaries (optional / bundled):**
  - `ffmpeg` / `ffprobe` (for merging separate audio/video tracks; can be placed in `bin/` or configured in Settings).
  - `deno` (JavaScript runtime for `yt-dlp` challenge solving; can be placed in `bin/` or discovered on `PATH`).
- **Desktop Sniffer:** Playwright browser binaries if using `LiveSniffer`.
- **Android:** Buildozer toolchain with `pyjnius` and the `org.pyidm.pyidm.ServiceDownloader` foreground service wired to `services/service.py`.

## Setup & Running (Poetry)

Install dependencies:

```bash
poetry install
```

Run the application:

```bash
poetry run python main.py
```

If you use `yt-dlp` with JavaScript challenge-solving support in your Poetry environment:

```bash
poetry add yt-dlp-ejs
poetry update yt-dlp
```

## Linting & Testing (`ruff` & `pytest`)

Run Ruff linting:

```bash
poetry run ruff check .
```

Check code formatting:

```bash
poetry run ruff format --check .
```

Run the test suite:

```bash
poetry run pytest
```

## Building & Packaging

### Desktop Bundle (PyInstaller)

`PyIDM.spec` configures a `--onedir` style `COLLECT` build for Windows, macOS, and Linux, including:

- `ui/main.kv`
- `assets/`
- Playwright data files
- `core` submodules
- Any `ffmpeg`, `ffprobe`, or `deno` binaries found in `bin/`

Build the desktop application:

```bash
poetry run pyinstaller --noconfirm --clean PyIDM.spec
```

### Windows Scripts (`.bat` & Inno Setup `.iss`)

- Run `build_windows.bat` to automate environment checks, linting/tests (if configured), and the PyInstaller build.
- Compile `installer.iss` in **Inno Setup** after generating `dist/PyIDM` to produce the Windows installer executable.

### macOS / Linux Script (`.sh`)

Make the script executable:

```bash
chmod +x build_unix.sh
```

Run the build script:

```bash
./build_unix.sh
```

### Android (Buildozer & `services/service.py`)

Android background execution uses `services/service.py` alongside `buildozer.spec`, which declares the service and required permissions.

Build a debug APK:

```bash
buildozer android debug
```

## Data & Logs Storage

- Configuration, queue state, and history are stored in SQLite (`idm_config.db` via `ConfigDB`).
- Application logs are written by `setup_logging()` and can be copied from the app's log-path helper.
- Uninstalling a desktop build generally leaves user data and downloaded files intact.
- Remove the app data directory manually only after closing the application.

## Known Limitations & Roadmap

- **Pause/resume on `yt-dlp`:** Stream downloads managed through `yt-dlp` do not currently support pause/resume in `DownloadCard`.

- **Progress bar accuracy:** Multi-track `yt-dlp` progress relies on byte totals and fragment counts reported by hooks; edge-case streams with unknown sizes can still require tuning.

- **Multilingual typography:** Rendering mixed scripts (such as Bengali, Arabic, CJK, and emoji) in Kivy/KivyMD titles benefits from a script-aware font/fallback strategy rather than a single global font.

- **Startup performance:** Keep UI startup lazy (deferring history queries until the History tab opens) and continue auditing heavy imports for cold starts.

## License

This project is licensed under the [MIT License](LICENSE).

## Commit & CI Triggers

- **CI Tests & Lint (`ruff` + `pytest`):** Runs automatically on every push and pull request to `main`.
- **All Platform Builds (Windows, Linux, macOS, Android):** Triggered when pushing a `v*` tag (e.g. `v0.0.4`) or manually via **Actions -> Run workflow**.
- **Single Platform Build on `main`:** Add a trigger keyword on the 2nd line of your commit message:
  - `ci-android` - Build Android APK
  - `ci-windows` - Build Windows Installer
  - `ci-linux` - Build Linux App
  - `ci-mac` - Build macOS App
