"""Internal HTTP API of the ingestion container."""

import asyncio
import logging
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from types import FrameType
from typing import Any

import uvicorn
from fastapi import FastAPI, Header, HTTPException

from lisa.ingestion import pipeline, runs
from lisa.ingestion.document_update import DocumentUpdate

logger = logging.getLogger("lisa.ingestion")
DRAIN_TIMEOUT = 25


class Jobs:
    def __init__(self) -> None:
        self.draining = False
        self._lock = threading.Lock()
        self._idle = threading.Event()
        self._idle.set()
        self._active = 0

    def require_ready(self) -> None:
        if self.draining:
            raise HTTPException(503, "Ingestion is shutting down")

    def start(self, work: Callable[[], None]) -> None:
        def run() -> None:
            try:
                work()
            finally:
                with self._lock:
                    self._active -= 1
                    if not self._active:
                        self._idle.set()

        with self._lock:
            self.require_ready()
            thread = threading.Thread(target=run, daemon=True)
            self._idle.clear()
            self._active += 1
            try:
                thread.start()
            except RuntimeError:
                self._active -= 1
                if not self._active:
                    self._idle.set()
                raise

    async def drain(self) -> None:
        self.draining = True
        with self._lock:
            if not self._active:
                return
        if not await asyncio.to_thread(self._idle.wait, DRAIN_TIMEOUT):
            logger.warning("Timed out waiting for active ingestion runs to finish")


class IngestionServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, jobs: Jobs) -> None:
        super().__init__(config)
        self.jobs = jobs

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self.jobs.draining = True
        super().handle_exit(sig, frame)


def serve(port: int) -> None:
    jobs = Jobs()
    config = uvicorn.Config(
        create_app(jobs=jobs), host="0.0.0.0", port=port, timeout_graceful_shutdown=5
    )
    IngestionServer(config, jobs).run()


def create_app(services: pipeline.Services | None = None, *, jobs: Jobs | None = None) -> FastAPI:
    services = services or pipeline.Services()
    jobs = jobs or Jobs()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        await jobs.drain()

    app = FastAPI(title="Lisa ingestion", lifespan=lifespan)

    def launch(trigger: str, update: DocumentUpdate | None = None) -> str:
        jobs.require_ready()
        config = services.load_config()
        try:
            run = runs.Run(services.redis(config), trigger)
        except runs.AlreadyRunning as exc:
            raise HTTPException(409, str(exc)) from exc

        def work() -> None:
            try:
                pipeline.execute_run(run, config, services, update=update)
            except Exception:
                logger.exception("Ingestion run %s failed", run.id)

        try:
            jobs.start(work)
        except (HTTPException, RuntimeError):
            run.finish("failed")
            raise
        return run.id

    @app.post("/run", status_code=202)
    def start(trigger: str = "api") -> dict[str, str]:
        return {"run_id": launch(trigger)}

    @app.post("/update-document", status_code=202)
    def update_document(
        update: DocumentUpdate, authorization: str = Header(default="")
    ) -> dict[str, str]:
        jobs.require_ready()
        config = services.load_config()
        scheme, _, token = authorization.partition(" ")
        client_id = config.mcp_client_id(token) if scheme.lower() == "bearer" else None
        if client_id is None:
            raise HTTPException(401, "Document updates require the configured MCP bearer token")
        if not config.allows_mcp_tool(client_id, "update_document"):
            raise HTTPException(403, "Document updates are not allowed for this MCP client")
        return {
            "status": "accepted",
            "doc_path": update.doc_path,
            "run_id": launch("update_document", update),
        }

    @app.get("/status")
    def status() -> dict[str, Any]:
        return runs.current_status(services.redis(services.load_config()))

    @app.get("/check")
    def check() -> dict[str, Any]:
        return pipeline.check(services)

    @app.get("/health")
    def health() -> dict[str, str]:
        jobs.require_ready()
        return {"status": "ok"}

    return app
