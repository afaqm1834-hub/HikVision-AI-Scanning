from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from pathlib import Path


class DailyLogFileHandler(logging.FileHandler):
    """Switch files at midnight without renaming a file another process may have open."""

    def __init__(self, directory: Path, name: str) -> None:
        self.directory = directory.resolve()
        self.log_name = name
        self.log_date = date.today()
        super().__init__(self._path(self.log_date), encoding="utf-8", delay=True)
        self._prune(self.log_date)

    def _path(self, day: date) -> Path:
        return self.directory / f"{self.log_name}.{day.isoformat()}.log"

    def _prune(self, day: date) -> None:
        cutoff = day - timedelta(days=14)
        for path in self.directory.glob(f"{self.log_name}.????-??-??.log"):
            try:
                if date.fromisoformat(path.stem.rsplit(".", 1)[-1]) < cutoff:
                    path.unlink(missing_ok=True)
            except (OSError, ValueError):
                # An older file may still be open in another process on Windows.
                continue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            day = datetime.fromtimestamp(record.created).date()
            if day != self.log_date:
                if self.stream is not None:
                    self.stream.close()
                    self.stream = None
                self.baseFilename = str(self._path(day))
                self.log_date = day
                self._prune(day)
            super().emit(record)
        except OSError:
            self.handleError(record)


def setup_logger(name: str, log_dir: str, level: str) -> logging.Logger:
    directory = Path(log_dir)
    directory.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(name)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False

    if logger.handlers:
        return logger

    formatter = logging.Formatter(
        "%(asctime)s | %(processName)s | %(levelname)s | %(name)s | %(message)s"
    )

    file_handler = DailyLogFileHandler(directory, name)
    file_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    return logger
