"""Loading and refreshing the shared Google OAuth 2.0 token."""

import json
from pathlib import Path

from google.auth.exceptions import GoogleAuthError, RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from lisa.common.config import Config, config_dir, runtime_config_path, write_private

TOKEN_FILE = "google_token.json"

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/contacts.readonly",
]


class GoogleLoginRequired(RuntimeError):
    def __init__(self, reason: str, login_url: str) -> None:
        super().__init__(f"{reason} Connect your Google account: {login_url}")
        self.login_url = login_url


def token_path() -> Path:
    return config_dir() / TOKEN_FILE


def login_url(config: Config) -> str:
    return f"{config.urls.web_ui_url.rstrip('/')}/auth/google"


def save_credentials(credentials: Credentials, path: Path | None = None) -> None:
    strip = ["client_id", "client_secret"] if runtime_config_path() else None
    write_private(path or token_path(), credentials.to_json(strip=strip))


def load_credentials(config: Config, path: Path | None = None) -> Credentials:
    """Return valid credentials, refreshing and persisting the token if it expired."""
    path = path or token_path()
    url = login_url(config)
    if not path.exists():
        raise GoogleLoginRequired("Not logged in to Google.", url)
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        if runtime_config_path() is not None:
            info.update(
                client_id=config.google.oauth_client_id,
                client_secret=config.google.oauth_client_secret,
            )
        granted = info.get("scopes") or []
        credentials = Credentials.from_authorized_user_info(info)
    except (ValueError, AttributeError) as exc:
        raise GoogleLoginRequired("The Google token file is invalid.", url) from exc
    if not set(SCOPES) <= set(granted):
        raise GoogleLoginRequired("The Google token lacks required permissions.", url)
    if credentials.valid:
        return credentials
    if not credentials.refresh_token:
        raise GoogleLoginRequired("The Google token expired.", url)
    try:
        credentials.refresh(Request())
    except RefreshError as exc:
        raise GoogleLoginRequired(f"Google refused to refresh the token ({exc}).", url) from exc
    except TransportError as exc:
        raise GoogleAuthError(f"Could not reach Google to refresh the token: {exc}") from exc
    save_credentials(credentials, path)
    return credentials
