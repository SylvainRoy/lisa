import logging
import os
from datetime import UTC, datetime

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def setup_logging(level: str | None = None) -> None:
    level = level or os.environ.get("LISA_LOG_LEVEL") or "INFO"
    logging.basicConfig(level=level.upper(), format=LOG_FORMAT, force=True)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
