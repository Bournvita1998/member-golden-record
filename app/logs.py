"""JSON logs. Callers pass IDs of runs and requests, counts and rule names only.

Never pass a member ID, name, phone, raw payload or exception message: Postgres
error messages quote the row that failed.
"""
import json
import logging
import sys
from datetime import datetime, timezone

logger = logging.getLogger("golden")


def setup():
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.handlers, logger.propagate = [handler], False
    logger.setLevel(logging.INFO)


def event(name: str, level: int = logging.INFO, **fields):
    line = {"at": datetime.now(timezone.utc).isoformat(), "level": logging.getLevelName(level), "event": name}
    logger.log(level, json.dumps(line | fields, default=str))
