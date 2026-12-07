"""Standard logging to stderr and one file per job, with secret redaction."""

import logging
import os
import sys

from cdash.paths import DataPaths, data_paths, validate_job
from cdash.settings import KEY_VARIABLES


class RedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        values = sorted({os.environ[key] for key in KEY_VARIABLES if os.environ.get(key)},
                        key=len, reverse=True)

        def redact(text: str) -> str:
            for value in values:
                text = text.replace(value, "[REDACTED]")
            return text

        record.msg = redact(record.getMessage())
        record.args = ()
        if record.exc_info:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


def setup_logging(job: str, *, paths: DataPaths | None = None,
                  level: str = "INFO") -> logging.Logger:
    """Configure the cdash logger tree; repeated calls replace and close handlers."""
    validate_job(job)
    paths = paths or data_paths()
    paths.logs.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("cdash")
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    logger.setLevel(level)
    logger.propagate = False
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s | %(message)s")
    for handler in (logging.StreamHandler(sys.stderr),
                    logging.FileHandler(paths.logs / f"{job}.log", encoding="utf-8")):
        handler.setFormatter(formatter)
        handler.addFilter(RedactionFilter())
        logger.addHandler(handler)
    return logger
