"""The management web UI."""

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool

from lisa.common import git_utils, redis_client
from lisa.common.config import Config, ontology_dir, save_config
from lisa.common.google_auth import GoogleLoginRequired
from lisa.ingestion import runs
from lisa.ingestion.ontology import Ontology
from lisa.web import settings
from lisa.web.oauth import OAuthError, OAuthFlow, redirect_uri
from lisa.web.services import Services

HERE = Path(__file__).parent
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
MAX_LISTED = 200

logger = logging.getLogger("lisa.web")
templates = Jinja2Templates(directory=HERE / "templates")


def _elapsed(since: str) -> str:
    seconds = max(0, int((datetime.now(UTC) - datetime.fromisoformat(since)).total_seconds()))
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}m {seconds:02}s" if minutes else f"{seconds}s"


def _phase(run: dict[str, Any] | None) -> dict[str, Any] | None:
    phase = run.get("phase") if run else None
    if not phase:
        return None
    return {**phase, "elapsed": _elapsed(phase["since"]), "idle": _elapsed(phase["updated"])}


def _conversion(run: dict[str, Any] | None) -> dict[str, Any] | None:
    """The run's file conversions, with the time spent on each active one."""
    conversion = run.get("conversion") if run else None
    if not conversion or not conversion["total"]:
        return None
    active = [
        {"path": path, "elapsed": _elapsed(started)}
        for path, started in conversion["active"].items()
    ]
    return {**conversion, "active": active}


def create_app(services: Services | None = None) -> FastAPI:
    services = services or Services()
    app = FastAPI(title="Lisa", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    oauth = OAuthFlow(services.http)

    def page(request: Request, name: str, status_code: int = 200, **context: Any) -> HTMLResponse:
        return templates.TemplateResponse(request, name, context, status_code=status_code)

    def configured_hosts() -> set[str]:
        try:
            return services.load_config().network_hosts()
        except Exception:
            return set()  # an unreadable file is reported by the pages

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # The UI has no login: refuse DNS rebinding and requests forged by other sites.
        host = request.headers.get("host", "")
        try:
            name = urlsplit(f"//{host}").hostname
        except ValueError:
            name = None
        if not name or (
            name not in LOCAL_HOSTS and name not in await run_in_threadpool(configured_hosts)
        ):
            return HTMLResponse("Unknown host name", status_code=421)
        if request.method not in SAFE_METHODS:
            origin = request.headers.get("origin")
            if origin is not None:
                forged = urlsplit(origin).netloc != host
            else:
                forged = request.headers.get("sec-fetch-site") not in (None, "same-origin", "none")
            if forged:
                return HTMLResponse("Cross-site request refused", status_code=403)
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(Exception)
    def failure(request: Request, exc: Exception) -> HTMLResponse:
        logger.error("%s %s failed", request.method, request.url.path, exc_info=exc)
        return page(request, "error.html", 500, message=str(exc) or type(exc).__name__)

    def attempt(action) -> dict[str, Any]:
        try:
            return {"ok": True, "value": action()}
        except Exception as exc:
            return {"ok": False, "value": None, "error": str(exc) or type(exc).__name__}

    def google_status(config: Config) -> dict[str, Any]:
        try:
            services.google(config)
        except GoogleLoginRequired as exc:
            detail = str(exc).removesuffix(f" Connect your Google account: {exc.login_url}")
            return {"ok": False, "label": "Not connected", "detail": detail}
        except Exception as exc:
            return {"ok": False, "label": "Unknown", "detail": str(exc)}
        return {"ok": True, "label": "Connected", "detail": ""}

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    # Dashboard

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        config = services.load_config()

        def redis_state():
            client = services.redis(config)
            client.ping()
            reports = redis_client.read_logs(client, redis_client.INGESTION_LOGS_KEY, 1)
            return {
                "commit": client.get(redis_client.STATE_REDIS_LAST_COMMIT),
                "report": reports[0] if reports else None,
            }

        def graph_commit():
            with services.neo4j(config) as neo4j:
                neo4j.verify()
                return neo4j.get_last_commit()

        return page(
            request,
            "dashboard.html",
            redis=attempt(redis_state),
            neo4j=attempt(graph_commit),
            google=google_status(config),
            urls=config.urls,
        )

    # Ingestion

    def read_history() -> list[dict[str, Any]]:
        client = services.redis(services.load_config())
        return redis_client.read_logs(
            client, redis_client.INGESTION_LOGS_KEY, redis_client.INGESTION_LOGS_LIMIT
        )

    def status_context(seen: str = "") -> dict[str, Any]:
        """`seen` identifies the state the browser shows; the history follows its changes."""
        try:
            status = runs.current_status(services.redis(services.load_config()))
            run = status["run"]
            token = f"{run['run_id'] if run else ''}:{status['state']}"
            changed = bool(seen) and seen != token
            return {
                "running": status["state"] == "running",
                "run": run,
                "lines": list(reversed(run["log_lines"])) if run else [],
                "phase": _phase(run),
                "conversion": _conversion(run),
                "token": token,
                "history": read_history() if changed else None,
                "error": None,
            }
        except RedisError as exc:
            return {"running": False, "run": None, "token": seen, "error": f"Redis: {exc}"}

    @app.get("/ingestion", response_class=HTMLResponse)
    def ingestion(request: Request):
        history = attempt(read_history)
        return page(
            request,
            "ingestion.html",
            **{**status_context(), "history": history["value"] or []},
            history_error=None if history["ok"] else history["error"],
        )

    @app.get("/ingestion/status", response_class=HTMLResponse)
    def ingestion_status(request: Request, seen: str = ""):
        return page(request, "_status.html", oob=True, **status_context(seen))

    def call_worker(method: str, path: str, timeout: float, **kwargs: Any) -> requests.Response:
        url = f"{services.ingestion_url}{path}"
        return services.http.request(method, url, timeout=timeout, **kwargs)

    @app.post("/ingestion/run", response_class=HTMLResponse)
    def ingestion_run(request: Request):
        try:
            response = call_worker("POST", "/run", 30, params={"trigger": "web"})
        except requests.RequestException as exc:
            message, ok = f"The ingestion service is unreachable: {exc}", False
        else:
            ok = response.status_code < 300
            if ok:
                message = "Ingestion started."
            elif response.status_code == 409:
                message = "An ingestion run is already in progress."
            else:
                message = f"Ingestion service error {response.status_code}: {response.text[:500]}"
        result = page(request, "_run_message.html", message=message, ok=ok)
        result.headers["HX-Trigger"] = "ingestion-changed"
        return result

    @app.post("/ingestion/check", response_class=HTMLResponse)
    def ingestion_check(request: Request):
        try:
            response = call_worker("GET", "/check", 900)
            if response.status_code >= 300:
                raise ValueError(f"HTTP {response.status_code}: {response.text[:500]}")
            result = response.json()
        except (requests.RequestException, ValueError) as exc:
            return page(request, "_message.html", message=f"Check failed: {exc}", ok=False)
        return page(request, "_check.html", result=result, limit=MAX_LISTED)

    # MCP logs

    @app.get("/logs", response_class=HTMLResponse)
    def mcp_logs(request: Request):
        def read():
            client = services.redis(services.load_config())
            return redis_client.read_logs(
                client, redis_client.MCP_LOGS_KEY, redis_client.MCP_LOGS_LIMIT
            )

        return page(request, "logs.html", logs=attempt(read))

    # Configuration and authentication

    def ontology_status(config: Config) -> dict[str, Any]:
        def load():
            path = ontology_dir() / config.ingestion.ontology_file
            if not path.is_file():
                raise FileNotFoundError(f"{path} not found")
            Ontology(path)

        return {
            "path": str(ontology_dir()),
            "file": config.ingestion.ontology_file,
            "repo": attempt(lambda: git_utils.repo_status(ontology_dir())),
            "schema": attempt(load),
        }

    def config_page(
        request: Request,
        config: Config,
        *,
        status_code: int = 200,
        errors: list[str] | None = None,
        notice: str = "",
    ) -> HTMLResponse:
        current = services.load_config()
        return page(
            request,
            "config.html",
            status_code,
            sections=settings.form_fields(config),
            errors=errors or [],
            notice=notice,
            google=google_status(current),
            can_connect=bool(current.google.oauth_client_id and current.google.oauth_client_secret),
            redirect_uri=redirect_uri(current),
            ontology=ontology_status(current),
        )

    @app.get("/config", response_class=HTMLResponse)
    def show_config(request: Request, saved: bool = False, connected: bool = False):
        notice = "Configuration saved." if saved else ""
        if connected:
            notice = "Google account connected."
        return config_page(request, services.load_config(), notice=notice)

    @app.post("/config", response_class=HTMLResponse)
    async def save(request: Request):
        form = dict(await request.form())

        def apply():
            edited, errors = settings.apply_form(services.load_config(), form)
            if errors:
                return config_page(request, edited, status_code=400, errors=errors)
            save_config(edited)
            return RedirectResponse("/config?saved=true", status_code=303)

        return await run_in_threadpool(apply)

    @app.get("/auth/google")
    def google_login(request: Request):
        config = services.load_config()
        try:
            return RedirectResponse(oauth.authorization_url(config), status_code=302)
        except OAuthError as exc:
            return config_page(request, config, status_code=400, errors=[str(exc)])

    @app.get("/auth/google/callback")
    def google_callback(request: Request, state: str = "", code: str = "", error: str = ""):
        config = services.load_config()
        try:
            if error:
                raise OAuthError(f"Google login was not completed: {error}")
            oauth.finish(config, state, code)
        except OAuthError as exc:
            return config_page(request, config, status_code=400, errors=[str(exc)])
        return RedirectResponse("/config?connected=true", status_code=303)

    return app
