"""Logging to stderr and a rotating file inside the library."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOGGER_NAME = "design_kb"


def setup_logging(home: Path, level: str = "INFO", *, quiet: bool = False) -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    if not quiet:
        # No explicit stream: the handler looks up sys.stderr each time it emits,
        # so a redirected or replaced stderr (as in tests) is picked up.
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        logger.addHandler(stream)
    log_dir = Path(home) / "logs"
    # Only a library that already exists gets a log file: an informational
    # command run against the yet-uncreated default home must not leave a
    # logs/ folder behind (the demo promises to own exactly its two folders).
    if log_dir.parent.is_dir():
        try:
            log_dir.mkdir(exist_ok=True)
            file_handler = RotatingFileHandler(
                log_dir / "dkb.log", maxBytes=5_000_000, backupCount=3,
                encoding="utf-8", delay=True,
            )
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
        except OSError:
            pass  # a read-only library location still works, just without a log file
    logger.propagate = False
    return logger
