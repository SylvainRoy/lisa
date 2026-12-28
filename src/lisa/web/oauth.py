"""Google OAuth 2.0 authorization code flow (with PKCE)."""

import base64
import hashlib
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import requests
from google.oauth2.credentials import Credentials

from lisa.common.config import Config
from lisa.common.google_auth import SCOPES, save_credentials

AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
STATE_TTL = 600


class OAuthError(RuntimeError):
    pass


def redirect_uri(config: Config) -> str:
    return f"{config.urls.web_ui_url.rstrip('/')}/auth/google/callback"


class OAuthFlow:
    def __init__(self, http: Any) -> None:
        self.http = http
        # state -> (expiry, PKCE verifier)
        self._pending: dict[str, tuple[float, str]] = {}
        self._lock = threading.Lock()

    def authorization_url(self, config: Config) -> str:
        if not (config.google.oauth_client_id and config.google.oauth_client_secret):
            raise OAuthError("Set the OAuth client ID and client secret first.")
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        with self._lock:
            now = time.monotonic()
            self._pending = {k: v for k, v in self._pending.items() if v[0] > now}
            self._pending[state] = (now + STATE_TTL, verifier)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        query = {
            "client_id": config.google.oauth_client_id,
            "redirect_uri": redirect_uri(config),
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",
            # Without it Google omits the refresh token on a repeated consent.
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge.decode().rstrip("="),
            "code_challenge_method": "S256",
        }
        return f"{AUTH_URI}?{urlencode(query)}"

    def finish(self, config: Config, state: str, code: str) -> None:
        """Exchange the code and save the token."""
        with self._lock:
            expiry, verifier = self._pending.pop(state, (0.0, ""))
        if expiry < time.monotonic():
            raise OAuthError("This login attempt expired or is unknown. Start again.")
        try:
            response = self.http.post(
                TOKEN_URI,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": verifier,
                    "client_id": config.google.oauth_client_id,
                    "client_secret": config.google.oauth_client_secret,
                    "redirect_uri": redirect_uri(config),
                },
                timeout=30,
            )
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise OAuthError(f"Could not reach Google: {exc}") from exc
        if response.status_code != 200:
            reason = payload.get("error_description") or payload.get("error")
            raise OAuthError(f"Google refused the login: {reason}")
        granted = payload.get("scope", "").split()
        if missing := set(SCOPES) - set(granted):
            names = ", ".join(sorted(scope.rsplit("/", 1)[-1] for scope in missing))
            raise OAuthError(f"All permissions are required. Not granted: {names}")
        if not payload.get("refresh_token"):
            raise OAuthError("Google returned no refresh token. Start again.")
        lifetime = timedelta(seconds=payload.get("expires_in", 3600))
        save_credentials(
            Credentials(
                token=payload["access_token"],
                refresh_token=payload["refresh_token"],
                token_uri=TOKEN_URI,
                client_id=config.google.oauth_client_id,
                client_secret=config.google.oauth_client_secret,
                scopes=granted,
                # google-auth expects a naive UTC time.
                expiry=datetime.now(UTC).replace(tzinfo=None) + lifetime,
            )
        )
