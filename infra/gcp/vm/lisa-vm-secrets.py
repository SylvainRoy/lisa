#!/usr/bin/env python3
import base64
import json
import os
import re
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

METADATA = "http://169.254.169.254/computeMetadata/v1"
SECRET_MANAGER = "https://secretmanager.googleapis.com/v1"
HTTP = build_opener(ProxyHandler({}))


class SecretError(Exception):
    pass


def read(url, headers):
    with HTTP.open(Request(url, headers=headers), timeout=15) as response:
        return response.read()


def metadata(path):
    return read(f"{METADATA}/{path}", {"Metadata-Flavor": "Google"})


def write(directory, name, value, mode=0o600, uid=0):
    fd = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w") as handle:
        handle.write(value)
        os.fchown(handle.fileno(), uid, uid)
        os.fchmod(handle.fileno(), mode)


def fetch(directory):
    project = metadata("project/project-id").decode()
    token = json.loads(metadata("instance/service-accounts/default/token"))["access_token"]
    if not re.fullmatch(r"[a-z][a-z0-9-]+", project):
        raise SecretError("Invalid GCP project ID in metadata")

    def secret(name, *, optional=False):
        url = f"{SECRET_MANAGER}/projects/{project}/secrets/lisa-{name}/versions/latest:access"
        try:
            body = read(url, {"Authorization": f"Bearer {token}"})
        except HTTPError as error:
            if optional and error.code == 404:
                return ""
            raise SecretError(f"Could not access lisa-{name} (HTTP {error.code})") from None
        try:
            value = base64.b64decode(json.loads(body)["payload"]["data"], validate=True)
            value = value.decode().rstrip("\r\n")
        except (KeyError, TypeError, ValueError):
            raise SecretError(f"Invalid payload for lisa-{name}") from None
        if not value and not optional:
            raise SecretError(f"Secret lisa-{name} is empty")
        return value

    security = {f"{db}_password": secret(f"{db}-password") for db in ("redis", "neo4j")}
    for key, value in security.items():
        if not re.fullmatch(r"[A-Za-z0-9_.-]{8,}", value):
            raise SecretError(f"Invalid password format for {key}")
    if security["redis_password"] == security["neo4j_password"]:
        raise SecretError("Redis and Neo4j must use distinct passwords")

    try:
        clients = json.loads(secret("mcp-clients-json"))
    except json.JSONDecodeError:
        raise SecretError("lisa-mcp-clients-json must be valid JSON") from None
    if not isinstance(clients, dict) or not clients:
        raise SecretError("lisa-mcp-clients-json must contain at least one named client")
    google = {
        "oauth_client_id": secret("google-oauth-client-id"),
        "oauth_client_secret": secret("google-oauth-client-secret"),
        "gemini_api_key": secret("gemini-api-key"),
    }
    tunnel = secret("cloudflared-token", optional=True)

    for key, password in security.items():
        # Only the corresponding DB gets this bind mount. The host directory is mode 0700.
        write(directory, key.replace("_", "-"), password, mode=0o644)
    write(directory, "runtime.json", json.dumps({
        "security": security, "google": google, "mcp_clients": clients,
    }), uid=1000)
    if tunnel:
        write(directory, "cloudflared-token", tunnel)


if __name__ == "__main__":
    try:
        fetch(Path(sys.argv[1]))
    except SecretError as error:
        sys.exit(f"Lisa runtime secret setup failed: {error}")
    except (OSError, URLError, KeyError, TypeError, ValueError):
        sys.exit("Lisa runtime secret setup failed; check metadata, IAM, and connectivity.")
