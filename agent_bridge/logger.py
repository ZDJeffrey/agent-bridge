from __future__ import annotations

import logging
import sys


def init_logger(name: str) -> logging.Logger:
    """Create or retrieve a stderr logger for bridge diagnostics."""
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("[agent-bridge] %(levelname)s: %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger
