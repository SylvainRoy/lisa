"""Exponential backoff for transient Google API failures."""

import logging
import random
import time
from collections.abc import Callable

RETRIES = 6
BACKOFF_BASE = 2.0
BACKOFF_MAX = 60.0

logger = logging.getLogger(__name__)


class TransientError(RuntimeError):
    pass


def status_code(exc: BaseException) -> int | None:
    code = getattr(exc, "code", None)
    return code if isinstance(code, int) else None


def is_transient(exc: BaseException) -> bool:
    """429, 5xx and network failures."""
    if isinstance(exc, (TransientError, ConnectionError, TimeoutError)):
        return True
    code = status_code(exc)
    if code is not None:
        return code == 429 or code >= 500
    # requests and httpx transport errors
    return type(exc).__module__.split(".")[0] in {"requests", "httpx", "httpcore"}


def with_retry[T](
    call: Callable[[], T],
    *,
    retries: int = RETRIES,
    on_retry: Callable[[str], None] | None = None,
) -> T:
    for attempt in range(retries - 1):
        try:
            return call()
        except Exception as exc:
            if not is_transient(exc):
                raise
            delay = min(BACKOFF_MAX, BACKOFF_BASE * 2**attempt) + random.uniform(0, 1)
            message = f"Transient error, retrying in {delay:.0f}s: {exc}"
            logger.warning(message)
            if on_retry:
                on_retry(message)
            time.sleep(delay)
    return call()
