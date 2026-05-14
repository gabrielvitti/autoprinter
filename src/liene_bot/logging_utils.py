import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from logging.handlers import RotatingFileHandler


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


def setup_logging(log_dir: str) -> LoggerHandle:
    log_path = Path(log_dir).expanduser()
    log_path.mkdir(parents=True, exist_ok=True)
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
