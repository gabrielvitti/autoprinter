import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from logging.handlers import RotatingFileHandler


# Dated logs (YYYY-MM-DD.log) are size-capped by RotatingFileHandler already.
_DATED_LOG = re.compile(r"\d{4}-\d{2}-\d{2}\.log$")
# Continuously-appended logs (e.g. launchd stdout/stderr) never rotate and their
# mtime is always "now", so retention-by-age can't reach them — cap them by size.
_APPEND_LOG_MAX_BYTES = 5 * 1024 * 1024
_APPEND_LOG_KEEP_BYTES = 1 * 1024 * 1024


@dataclass
class LogContext:
    order: str = "-"
    file: str = "-"
    step: str = "-"


class ContextLogger(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        extra = kwargs.get("extra", {})
        merged = {
            "order": extra.get("order", getattr(self.extra, "order", "-")),
            "file": extra.get("file", getattr(self.extra, "file", "-")),
            "step": extra.get("step", getattr(self.extra, "step", "-")),
        }
        kwargs["extra"] = merged
        return msg, kwargs


@dataclass
class LoggerHandle:
    logger: ContextLogger
    context: LogContext = field(default_factory=LogContext)

    def set_context(self, order=None, file=None, step=None):
        if order is not None:
            self.context.order = order
        if file is not None:
            self.context.file = file
        if step is not None:
            self.context.step = step

    def info(self, msg):
        self.logger.info(msg, extra=self.context.__dict__)

    def warning(self, msg):
        self.logger.warning(msg, extra=self.context.__dict__)

    def error(self, msg):
        self.logger.error(msg, extra=self.context.__dict__)

    def exception(self, msg):
        self.logger.exception(msg, extra=self.context.__dict__)


def cleanup_old_logs(log_dir, retention_days: int) -> int:
    """Delete dated log files (and failure screenshots) older than retention_days.

    Daily log files and RotatingFileHandler backups accumulate forever otherwise,
    since a new dated file is only ever created, never removed.
    """
    if retention_days <= 0:
        return 0

    log_path = Path(log_dir).expanduser()
    if not log_path.is_dir():
        return 0

    cutoff = time.time() - (retention_days * 86400)
    removed = 0
    patterns = ["*.log", "*.log.*", "screenshots/*.png"]
    for pattern in patterns:
        for file_path in log_path.glob(pattern):
            try:
                if file_path.is_file() and file_path.stat().st_mtime < cutoff:
                    file_path.unlink()
                    removed += 1
            except OSError:
                continue
    return removed


def truncate_oversized_logs(log_dir) -> int:
    """Cap continuously-appended logs (launchd stdout/stderr) by keeping only
    their tail once they exceed a size limit. Dated logs are skipped — those are
    already rotated by RotatingFileHandler.
    """
    log_path = Path(log_dir).expanduser()
    if not log_path.is_dir():
        return 0

    truncated = 0
    for file_path in log_path.glob("*.log"):
        if _DATED_LOG.search(file_path.name):
            continue
        try:
            size = file_path.stat().st_size
            if size <= _APPEND_LOG_MAX_BYTES:
                continue
            with open(file_path, "rb") as f:
                f.seek(size - _APPEND_LOG_KEEP_BYTES)
                tail = f.read()
            with open(file_path, "wb") as f:
                f.write(tail)
            truncated += 1
        except OSError:
            continue
    return truncated


def setup_logging(log_dir: str, retention_days: int = 2) -> LoggerHandle:
    log_path = Path(log_dir).expanduser()
    log_path.mkdir(parents=True, exist_ok=True)
    cleanup_old_logs(log_path, retention_days)
    truncate_oversized_logs(log_path)
    date_str = datetime.now().strftime("%Y-%m-%d")
    file_path = log_path / f"{date_str}.log"

    logger = logging.getLogger("liene_bot")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] order=%(order)s file=%(file)s step=%(step)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        file_path,
        maxBytes=10 * 1024 * 1024,  # 10MB
        backupCount=3,
        encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)

    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)

    adapter = ContextLogger(logger, {})
    return LoggerHandle(adapter)
