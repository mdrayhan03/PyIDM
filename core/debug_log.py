import atexit
import faulthandler
import logging
import os
import sys
import threading
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional, TextIO

_FAULTHANDLER_STREAM: Optional[TextIO] = None


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def get_project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def get_log_dir() -> Path:
    if not is_frozen():
        log_dir = get_project_root() / "logs"
    elif sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
        log_dir = base / "PyIDM" / "logs"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
        log_dir = base / "PyIDM" / "logs"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
        log_dir = base / "PyIDM" / "logs"

    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


def get_logger(name: str = "pyidm") -> logging.Logger:
    if name == "pyidm" or name.startswith("pyidm."):
        return logging.getLogger(name)
    return logging.getLogger(f"pyidm.{name}")


def setup_logging(filename: str = "pyidm.log", level: int = logging.INFO) -> Path:
    global _FAULTHANDLER_STREAM

    log_dir = get_log_dir()
    log_path = log_dir / filename
    root_logger = logging.getLogger("pyidm")
    root_logger.setLevel(level)
    root_logger.propagate = False

    if not any(isinstance(h, RotatingFileHandler) for h in root_logger.handlers):
        handler = RotatingFileHandler(
            log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
            delay=True,
        )
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s [%(levelname)s] %(name)s (%(threadName)s): %(message)s"
            )
        )
        root_logger.addHandler(handler)

    if _FAULTHANDLER_STREAM is None:
        fh_path = log_dir / "faulthandler.log"
        if fh_path.exists() and fh_path.stat().st_size > 2 * 1024 * 1024:
            fh_path.write_text("", encoding="utf-8")
        try:
            fh = open(fh_path, "a", encoding="utf-8")
            faulthandler.enable(file=fh, all_threads=True)
            _FAULTHANDLER_STREAM = fh
            atexit.register(_close_faulthandler)
        except Exception:
            _FAULTHANDLER_STREAM = None

    def _sys_excepthook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        root_logger.critical(
            "Uncaught main-thread exception:\n%s",
            "".join(traceback.format_exception(exc_type, exc_value, exc_tb)),
        )

    def _thread_excepthook(args: threading.ExceptHookArgs):
        if issubclass(args.exc_type, SystemExit):
            return
        thread_name = args.thread.name if args.thread else "unknown"
        root_logger.critical(
            "Uncaught exception in thread %s:\n%s",
            thread_name,
            "".join(
                traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)
            ),
        )

    sys.excepthook = _sys_excepthook
    threading.excepthook = _thread_excepthook
    return log_path


def _close_faulthandler() -> None:
    global _FAULTHANDLER_STREAM
    try:
        if faulthandler.is_enabled():
            faulthandler.disable()
    except Exception:
        pass
    if _FAULTHANDLER_STREAM is not None:
        try:
            _FAULTHANDLER_STREAM.close()
        except Exception:
            pass
        _FAULTHANDLER_STREAM = None


def log_stream_health(tag: str = "check") -> None:
    logger = get_logger("pyidm.streams")
    for name in ("stdout", "stderr"):
        obj = getattr(sys, name, None)
        logger.debug(
            "%s sys.%s -> type=%s callable_write=%s",
            tag,
            name,
            type(obj).__name__,
            callable(getattr(obj, "write", None)),
        )


def log_exception(context: str, exc: Optional[BaseException] = None) -> None:
    logger = get_logger("pyidm.error")
    if exc is not None:
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    else:
        tb = traceback.format_exc()
    logger.error("%s\n%s", context, tb)
