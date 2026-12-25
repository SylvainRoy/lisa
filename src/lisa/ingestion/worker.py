"""Internal HTTP API of the ingestion container."""

import logging
import threading
from typing import Any

from fastapi import FastAPI, HTTPException

from lisa.ingestion import pipeline, runs

logger = logging.getLogger("lisa.ingestion")


def create_app(services: pipeline.Services | None = None) -> FastAPI:
    services = services or pipeline.Services()
    app = FastAPI(title="Lisa ingestion")

    @app.post("/run", status_code=202)
    def start(trigger: str = "api") -> dict[str, str]:
        config = services.load_config()
        try:
            run = runs.Run(services.redis(config), trigger)
        except runs.AlreadyRunning as exc:
            raise HTTPException(409, str(exc)) from exc

        def work() -> None:
            try:
                pipeline.execute_run(run, config, services)
            except Exception:
                logger.exception("Ingestion run %s failed", run.id)

        threading.Thread(target=work, daemon=True).start()
        return {"run_id": run.id}

    @app.get("/status")
    def status() -> dict[str, Any]:
        return runs.current_status(services.redis(services.load_config()))

    @app.get("/check")
    def check() -> dict[str, Any]:
        return pipeline.check(services)

    return app
