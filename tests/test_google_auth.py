import json
from datetime import UTC, datetime, timedelta

import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials

from lisa.common import google_auth
from lisa.common.config import Config
from lisa.common.google_auth import SCOPES, GoogleLoginRequired, load_credentials


def write_token(path, *, expired=False, scopes=SCOPES, refresh_token="refresh"):
    expiry = datetime.now(UTC) + timedelta(hours=-1 if expired else 1)
    path.write_text(
        json.dumps(
            {
                "token": "access",
                "refresh_token": refresh_token,
                "client_id": "id",
                "client_secret": "secret",
                "scopes": scopes,
                "expiry": expiry.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        )
    )
    return path


def assert_login_required(path):
    with pytest.raises(GoogleLoginRequired) as excinfo:
        load_credentials(Config(), path)
    assert excinfo.value.login_url == "http://127.0.0.1:8080/auth/google"
    assert excinfo.value.login_url in str(excinfo.value)


def test_missing_invalid_or_insufficient_token(tmp_path):
    path = tmp_path / "google_token.json"
    assert_login_required(path)
    for content in ("not json", "[]", "{}"):
        path.write_text(content)
        assert_login_required(path)
    assert_login_required(write_token(path, scopes=SCOPES[:1]))
    assert_login_required(write_token(path, expired=True, refresh_token=None))


def test_valid_token_is_returned(tmp_path):
    credentials = load_credentials(Config(), write_token(tmp_path / "t.json"))

    assert credentials.token == "access"


def test_cloud_google_token_does_not_persist_runtime_client_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("LISA_RUNTIME_CONFIG", "/run/lisa-runtime.json")
    config = Config()
    config.google.oauth_client_id = "runtime-client-id"
    config.google.oauth_client_secret = "runtime-client-secret"
    path = write_token(tmp_path / "token.json")

    credentials = load_credentials(config, path)
    assert credentials.client_id == "runtime-client-id"
    assert credentials.client_secret == "runtime-client-secret"
    google_auth.save_credentials(credentials, path)

    assert not {"client_id", "client_secret"} & json.loads(path.read_text()).keys()
    assert load_credentials(config, path).token == "access"


def test_read_only_drive_scope_requires_reconnection(tmp_path):
    scopes = [
        "https://www.googleapis.com/auth/drive.readonly"
        if scope == "https://www.googleapis.com/auth/drive"
        else scope
        for scope in SCOPES
    ]
    path = write_token(tmp_path / "google_token.json", scopes=scopes)
    assert_login_required(path)


def test_expired_token_is_refreshed_and_saved(tmp_path, monkeypatch):
    def refresh(self, request):
        self.token = "new-access"
        self.expiry = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)

    monkeypatch.setattr(Credentials, "refresh", refresh)
    path = write_token(tmp_path / "t.json", expired=True)

    assert load_credentials(Config(), path).token == "new-access"
    assert json.loads(path.read_text())["token"] == "new-access"
    assert load_credentials(Config(), path).token == "new-access"


def test_revoked_refresh_token_requires_login(tmp_path, monkeypatch):
    def refresh(self, request):
        raise RefreshError("invalid_grant")

    monkeypatch.setattr(google_auth.Credentials, "refresh", refresh)

    assert_login_required(write_token(tmp_path / "t.json", expired=True))
