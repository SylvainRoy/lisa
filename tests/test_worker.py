import asyncio
import signal
import threading

import uvicorn
from starlette.testclient import TestClient

from lisa.ingestion import pipeline, runs, worker


def test_worker_sigterm_rejects_new_jobs_and_drains_the_active_run(world, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def execute(run, config, services, *, update):
        started.set()
        if release.wait(timeout=5):
            run.finish("success")

    monkeypatch.setattr(pipeline, "execute_run", execute)
    jobs = worker.Jobs()
    app = worker.create_app(world.services, jobs=jobs)
    server = worker.IngestionServer(uvicorn.Config(app), jobs)

    async def finish_active():
        drained = asyncio.create_task(jobs.drain())
        await asyncio.sleep(0)
        assert not drained.done()
        release.set()
        await drained

    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        run = client.post("/run")
        assert run.status_code == 202
        assert started.wait(timeout=2)
        server.handle_exit(signal.SIGTERM, None)
        assert server.should_exit
        assert client.get("/health").status_code == 503
        assert client.post("/run").status_code == 503
        assert client.post("/update-document", json={
            "doc_path": "a.md", "expected_sha": "0" * 64, "content": "updated",
        }).status_code == 503
        asyncio.run(finish_active())

    assert not world.redis.exists(runs.LOCK_KEY)
    report = runs.current_status(world.redis)["run"]
    assert report["run_id"] == run.json()["run_id"]
    assert report["status"] == "success"


def test_worker_drain_timeout_is_bounded(world, monkeypatch, caplog):
    release = threading.Event()
    jobs = worker.Jobs()
    monkeypatch.setattr(worker, "DRAIN_TIMEOUT", 0.01)
    jobs.start(release.wait)
    try:
        with TestClient(worker.create_app(world.services, jobs=jobs)):
            pass
        assert jobs.draining
        assert "Timed out waiting for active ingestion runs" in caplog.text
    finally:
        release.set()
        asyncio.run(jobs.drain())
