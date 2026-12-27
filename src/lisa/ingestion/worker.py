"""Internal HTTP API of the ingestion container."""

import hmac
import logging
import threading
from typing import Any

from fastapi import FastAPI, Header, HTTPException

from lisa.ingestion import pipeline, runs
from lisa.ingestion.document_update import DocumentUpdate

logger = logging.getLogger("lisa.ingestion")


def create_app(services: pipeline.Services | None = None) -> FastAPI:
    services = services or pipeline.Services()
    app = FastAPI(title="Lisa ingestion")

    def launch(trigger: str, update: DocumentUpdate | None = None) -> str:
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

        threading.Thread(target=work, daemon=True).start()
        return run.id

    @app.post("/run", status_code=202)
    def start(trigger: str = "api") -> dict[str, str]:
        return {"run_id": launch(trigger)}

    @app.post("/update-document", status_code=202)
    def update_document(
        update: DocumentUpdate, authorization: str = Header(default="")
    ) -> dict[str, str]:
        token = services.load_config().security.mcp_bearer_token
        if not token or not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "Document updates require the configured MCP bearer token")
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

    return app
