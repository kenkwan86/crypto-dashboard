"""Write local job tracebacks without expanding the public status message."""

import logging

from cdash.paths import validate_job


def log_exception(paths, job):
    """Called inside an exception handler; close the file after each failure."""
    logger = logging.Logger(f'cdash.{validate_job(job)}')
    handler = logging.FileHandler(paths.logs / f'{job}.log', encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    logger.addHandler(handler)
    try:
        logger.exception('Job failed during write/publication')
    finally:
        logger.removeHandler(handler)
        handler.close()
