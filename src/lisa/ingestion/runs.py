"""Step 4: the single-run lock, live state and the history of the last runs."""

import json
import logging
import threading
import time
import uuid
from typing import Any

import redis

from lisa.common import redis_client
from lisa.common.logging_utils import utc_now_iso

LOCK_KEY = "lisa:ingestion:lock"
CURRENT_KEY = "lisa:ingestion:current"
EVENTS_CHANNEL = "lisa:ingestion:events"
LOCK_TTL = 120
MAX_LOG_LINES = 500
STEPS = ("pre-flight", "markdown", "redis", "neo4j")

RELEASE_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"
)
REFRESH_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('expire', KEYS[1], ARGV[2]) end return 0"
)

logger = logging.getLogger("lisa.ingestion")


class AlreadyRunning(RuntimeError):
    pass


class Run:
    """One ingestion run. Holds the lock until `finish` is called."""

    def __init__(self, client: redis.Redis, trigger: str) -> None:
        self.client = client
        self.id = uuid.uuid4().hex
        if not client.set(LOCK_KEY, self.id, nx=True, ex=LOCK_TTL):
            raise AlreadyRunning("An ingestion run is already in progress")
        self.report: dict[str, Any] = {
            "run_id": self.id,
            "started_at": utc_now_iso(),
            "finished_at": None,
            "status": "running",
            "step": "starting",
            "progress": "",
            "trigger": trigger,
            "git_commit": None,
            "counts": {},
            "phase": None,
            "conversion": None,
            "steps": [
                {
                    "name": name,
                    "status": "pending",
                    "summary": "",
                    "counts": {},
                    "duration_s": None,
                    "errors": [],
                    "warnings": [],
                }
                for name in STEPS
            ],
            "errors": [],
            "log_lines": [],
        }
        self._current: dict[str, Any] | None = None
        self._step_started = 0.0
        self._mutex = threading.Lock()
        self._done = threading.Event()
        self._heartbeat = threading.Thread(target=self._keep_lock, daemon=True)
        self._heartbeat.start()
        self._publish()

    def _keep_lock(self) -> None:
        while not self._done.wait(LOCK_TTL / 4):
            try:
                self.client.eval(REFRESH_SCRIPT, 1, LOCK_KEY, self.id, LOCK_TTL)
            except redis.RedisError as exc:
                logger.warning("Could not refresh the ingestion lock: %s", exc)

    def require_lock(self) -> None:
        if not self.client.eval(REFRESH_SCRIPT, 1, LOCK_KEY, self.id, LOCK_TTL):
            raise RuntimeError("Ingestion lock was lost")

    def _publish(self) -> None:
        payload = json.dumps(self.report)
        try:
            self.client.set(CURRENT_KEY, payload)
            self.client.publish(EVENTS_CHANNEL, payload)
        except redis.RedisError as exc:
            logger.warning("Could not publish the ingestion status: %s", exc)

    def log(self, message: str) -> None:
        logger.info(message)
        with self._mutex:
            lines = self.report["log_lines"]
            lines.append(f"{utc_now_iso()} {message}")
            del lines[:-MAX_LOG_LINES]
            self.report["progress"] = message
            self._publish()

    def phase(self, name: str, detail: str = "") -> None:
        """What the current step is busy with, when it is not converting files."""
        with self._mutex:
            now = utc_now_iso()
            previous = self.report["phase"]
            since = previous["since"] if previous and previous["name"] == name else now
            self.report["phase"] = {"name": name, "detail": detail, "since": since, "updated": now}
            self._publish()

    def start_conversions(self, total: int) -> None:
        with self._mutex:
            self.report["phase"] = None
            self.report["conversion"] = {"total": total, "done": 0, "active": {}}
            self._publish()

    def file_started(self, path: str) -> None:
        with self._mutex:
            self.report["conversion"]["active"][path] = utc_now_iso()
            self._publish()

    def file_finished(self, path: str) -> None:
        with self._mutex:
            conversion = self.report["conversion"]
            del conversion["active"][path]
            conversion["done"] += 1
            self._publish()

    def _find(self, name: str) -> dict[str, Any]:
        return next(step for step in self.report["steps"] if step["name"] == name)

    def step(self, name: str) -> None:
        self._current = self._find(name)
        self._current["status"] = "running"
        self._step_started = time.monotonic()
        self.report["step"] = name
        self.log(f"Step: {name}")

    def end_step(self, summary: str, *, failed: bool = False) -> None:
        step, self._current = self._current, None
        self.report["phase"] = self.report["conversion"] = None
        if step is None:
            return
        status = "warning" if step["errors"] or step["warnings"] else "ok"
        step.update(
            status="error" if failed else status,
            summary=summary,
            duration_s=round(time.monotonic() - self._step_started, 1),
        )
        self.log(f"{step['name']}: {step['status']} - {summary}")

    def skip(self, name: str, reason: str) -> None:
        self._find(name).update(status="skipped", summary=reason)
        self.log(f"{name}: skipped - {reason}")

    def count(self, **counts: int) -> None:
        self.report["counts"].update(counts)
        if self._current is not None:
            self._current["counts"].update(counts)

    def warning(self, message: str) -> None:
        if self._current is not None:
            self._current["warnings"].append(message)
        self.log(f"WARNING {message}")

    def error(self, message: str) -> None:
        self.report["errors"].append(message)
        if self._current is not None:
            self._current["errors"].append(message)
        self.log(f"ERROR {message}")

    def finish(self, status: str) -> dict[str, Any]:
        self._done.set()
        self.end_step("aborted", failed=True)
        for step in self.report["steps"]:
            if step["status"] == "pending":
                step.update(status="skipped", summary="not reached")
        self.report.update(status=status, step="done", finished_at=utc_now_iso())
        try:
            self._publish()
            redis_client.push_log(
                self.client,
                redis_client.INGESTION_LOGS_KEY,
                self.report,
                redis_client.INGESTION_LOGS_LIMIT,
            )
        finally:
            self.client.eval(RELEASE_SCRIPT, 1, LOCK_KEY, self.id)
        return self.report


def current_status(client: redis.Redis) -> dict[str, Any]:
    raw = client.get(CURRENT_KEY)
    run = json.loads(raw) if raw else None
    running = bool(client.exists(LOCK_KEY))
    if run and run["status"] == "running" and not running:
        run["status"] = "interrupted"
        for step in run.get("steps", []):
            if step["status"] == "running":
                step.update(status="error", summary="interrupted")
            elif step["status"] == "pending":
                step.update(status="skipped", summary="not reached")
    return {"state": "running" if running else "idle", "run": run}
