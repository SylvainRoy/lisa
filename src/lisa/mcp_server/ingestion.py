"""Control of the ingestion worker."""

from typing import Annotated, Any

import requests
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from lisa.common import redis_client
from lisa.common.google_auth import GoogleLoginRequired, login_url
from lisa.mcp_server.services import Services


def call_worker(
    services: Services, method: str, path: str, timeout: float = 30, **kwargs: Any
) -> dict[str, Any]:
    url = f"{services.ingestion_url}{path}"
    try:
        response = services.http.request(method, url, timeout=timeout, **kwargs)
    except requests.RequestException as exc:
        raise ToolError(f"The ingestion service is unreachable: {exc}") from exc
    if response.status_code == 409:
        raise ToolError("An ingestion run is already in progress")
    if response.status_code >= 300:
        raise ToolError(f"Ingestion service {response.status_code}: {response.text[:500]}")
    return response.json()


def register(mcp: FastMCP, services: Services) -> None:
    @mcp.tool
    def get_google_auth_url() -> dict[str, Any]:
        """Link to connect the Google account in the Web UI, and whether it is connected."""
        config = services.load_config()
        status = {"url": login_url(config), "authenticated": True, "detail": "Connected"}
        try:
            services.google(config)
        except Exception as exc:
            status.update(authenticated=False, detail=str(exc))
        return status

    @mcp.tool
    def ingestion_check_new() -> dict[str, Any]:
        """Dry run: the documents an ingestion would convert, index and extract."""
        return call_worker(services, "GET", "/check", timeout=900)

    @mcp.tool
    def ingestion_trigger() -> dict[str, Any]:
        """Start an ingestion run in the background; follow it with ingestion_status."""
        result = call_worker(services, "POST", "/run", params={"trigger": "mcp"})
        try:
            services.google(services.load_config())
        except GoogleLoginRequired as exc:
            result["warning"] = f"Google Drive will not be synchronised. {exc}"
        except Exception:
            pass  # reported by the run itself
        return result

    @mcp.tool
    def ingestion_status() -> dict[str, Any]:
        """Whether a run is in progress, with its step and progress, or the last run."""
        return call_worker(services, "GET", "/status")

    @mcp.tool
    def ingestion_logs(limit: Annotated[int, Field(ge=1, le=10)] = 10) -> list[dict[str, Any]]:
        """Reports of the last ingestion runs, newest first."""
        client = services.redis(services.load_config())
        return redis_client.read_logs(client, redis_client.INGESTION_LOGS_KEY, limit)
