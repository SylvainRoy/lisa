import json
import re
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from conftest import git
from fastapi.testclient import TestClient

from lisa.common import redis_client
from lisa.common.config import Config, config_path, load_config
from lisa.common.google_auth import SCOPES, GoogleLoginRequired, load_credentials, token_path
from lisa.ingestion import runs, worker
from lisa.web.app import create_app
from lisa.web.services import Services

BASE = "http://127.0.0.1:8080"
ORIGIN = {"origin": BASE}
SECRET_VALUES = ["db-password-1", "bearer-secret", "oauth-secret", "gemini-secret"]


class Http:
    """Routes worker calls to the real worker app and records token exchanges."""

    def __init__(self, api: TestClient) -> None:
        self.api = api
        self.posts: list[dict] = []
        self.token = {
            "access_token": "access",
            "refresh_token": "refresh",
            "expires_in": 3600,
            "scope": " ".join(SCOPES),
        }
        self.status = 200

    def request(self, method, url, timeout, **kwargs):
        if url.startswith("http://down"):
            raise requests.ConnectionError("refused")
        return self.api.request(method, url, **kwargs)

    def post(self, url, data, timeout):
        self.posts.append(data)
        return SimpleNamespace(status_code=self.status, json=lambda: self.token)


@pytest.fixture
def web(world):
    """A UI on top of the real configuration file and the fake backends."""
    config = load_config()
    config_path().write_text(
        config_path()
        .read_text()
        .replace(config.security.db_password, "db-password-1")
        .replace('mcp_bearer_token = ""', 'mcp_bearer_token = "bearer-secret"')
        .replace('oauth_client_id = ""', 'oauth_client_id = "client-id"')
        .replace('oauth_client_secret = ""', 'oauth_client_secret = "oauth-secret"')
        .replace('gemini_api_key = ""', 'gemini_api_key = "gemini-secret"')
        .replace('ontology_file = "personal_life.yaml"', 'ontology_file = "ontology.yaml"')
    )
    http = Http(TestClient(worker.create_app(world.services)))
    neo4j = world.neo4j
    neo4j.verify = lambda: None
    services = Services(
        load_config=load_config,
        redis=lambda _: world.redis,
        neo4j=lambda _: neo4j,
        google=load_credentials,
        http=http,
        ingestion_url="",
    )
    client = TestClient(create_app(services), base_url=BASE, raise_server_exceptions=False)
    return SimpleNamespace(client=client, http=http, services=services, world=world)


def form(**changes) -> dict:
    """The form as a browser sends it when nothing was typed in the secret fields."""
    config = load_config()
    data = {}
    for section, values in vars(config).items():
        if section == "mcp_clients":
            continue
        for key, value in vars(values).items():
            if isinstance(value, bool):
                if value:
                    data[f"{section}.{key}"] = "on"
            elif any(word in key for word in ("password", "secret", "token", "api_key")):
                data[f"{section}.{key}"] = ""
            else:
                data[f"{section}.{key}"] = str(value)
    return {**data, **changes}


@pytest.mark.parametrize("path", ["/", "/ingestion", "/logs", "/config"])
def test_pages_render_without_secrets(web, path):
    response = web.client.get(path)
    assert response.status_code == 200
    for secret in SECRET_VALUES:
        assert secret not in response.text
    assert response.headers["x-frame-options"] == "DENY"


def test_static_files_are_served(web):
    assert web.client.get("/static/style.css").status_code == 200
    assert "htmx" in web.client.get("/static/htmx-2.0.11.min.js").text


def test_dashboard(web):
    web.world.redis.set(redis_client.STATE_REDIS_LAST_COMMIT, "a" * 40)
    web.world.neo4j.last_commit = None
    web.world.neo4j.execute = lambda *a: SimpleNamespace(records=[{"last_commit": "b" * 40}])
    web.world.neo4j.get_last_commit = lambda: "b" * 40
    text = web.client.get("/").text
    assert "a" * 10 in text and "b" * 10 in text
    assert "Not connected" in text
    assert 'href="http://127.0.0.1:7474"' in text and 'href="http://127.0.0.1:8001"' in text


@pytest.mark.parametrize("token_set", [True, False])
def test_dashboard_links_to_the_mcp_integration_guide(web, token_set):
    if not token_set:
        config_path().write_text(config_path().read_text().replace("bearer-secret", ""))

    response = web.client.get("/")
    assert response.status_code == 200
    text = response.text
    assert 'id="mcp"' in text
    guide = text.split('id="mcp"', 1)[1].split("</section>", 1)[0]
    assert 'href="https://github.com/SylvainRoy/lisa/blob/main/plugin/lisa/README.md"' in guide
    assert "Lisa integration guide" in guide
    assert "openssl" not in guide and "Manual MCP setup" not in guide
    assert "bearer-secret" not in text


def test_dashboard_with_databases_down(web):
    def down(config):
        raise ConnectionError("nobody there")

    web.services.redis = web.services.neo4j = down
    response = web.client.get("/")
    assert response.status_code == 200
    assert response.text.count("Down") == 2 and "nobody there" in response.text


def test_saving_keeps_blank_secrets(web):
    response = web.client.post(
        "/config",
        data=form(**{"ingestion.chunk_size": "1500", "google.gemini_api_key": " new-key "}),
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert response.status_code == 303
    config = load_config()
    assert config.ingestion.chunk_size == 1500
    assert config.google.gemini_api_key == "new-key"
    assert config.security.db_password == "db-password-1"
    assert config.security.mcp_bearer_token == "bearer-secret"
    assert config.google.oauth_client_secret == "oauth-secret"
    assert config.ingestion.enable_neo4j is True
    assert "Lisa configuration" in config_path().read_text()


def test_secrets_can_be_removed_and_checkboxes_unticked(web):
    data = form(**{"clear:security.mcp_bearer_token": "on", "clear:security.db_password": "on"})
    del data["ingestion.enable_neo4j"]
    web.client.post("/config", data=data, headers=ORIGIN)
    config = load_config()
    assert config.security.mcp_bearer_token == ""
    assert config.security.db_password == "db-password-1"
    assert config.ingestion.enable_neo4j is False


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ingestion.chunk_size", "many"),
        ("ingestion.chunk_overlap", "5000"),
        ("urls.redis_ui_url", "javascript:alert(1)"),
        ("security.db_password", "with space/slash"),
        ("ingestion.ontology_file", "../config/google_token.json"),
        ("models.ocr_model", ""),
        ("network.bind_ip", "example.com"),
        ("network.web_port", "0"),
        ("network.mcp_port", "65536"),
        ("network.redis_ui_port", "many"),
    ],
)
def test_invalid_values_are_not_saved(web, name, value):
    before = config_path().read_text()
    response = web.client.post("/config", data=form(**{name: value}), headers=ORIGIN)
    assert response.status_code == 400 and name in response.text
    assert config_path().read_text() == before
    for secret in SECRET_VALUES:
        assert secret not in response.text


@pytest.mark.parametrize(
    "headers",
    [{"origin": "http://evil.example"}, {"origin": "null"}, {"sec-fetch-site": "cross-site"}],
)
def test_forged_posts_are_refused(web, headers):
    before = config_path().read_text()
    for path in ("/config", "/ingestion/run"):
        assert web.client.post(path, data=form(), headers=headers).status_code == 403
    assert config_path().read_text() == before


def test_unknown_host_is_refused(web):
    assert web.client.get("/config", headers={"host": "evil.example"}).status_code == 421
    assert web.client.get("/", headers={"host": "localhost:8080"}).status_code == 200


@pytest.mark.parametrize(
    ("bind_ip", "allowed_host"),
    [("192.0.2.10", "192.0.2.10:18080"), ("2001:db8::2", "[2001:db8::2]:18080"),
     ("0.0.0.0", "lisa.example:18080"), ("::", "lisa.example:18080")],
)
def test_network_settings_and_host_guard(web, bind_ip, allowed_host):
    data = form(**{
        "network.bind_ip": bind_ip,
        "network.web_port": "18080",
        "urls.web_ui_url": "http://lisa.example:18080",
    })
    response = web.client.post("/config", data=data, headers=ORIGIN)
    assert response.status_code == 200
    assert load_config().network.bind_ip == bind_ip
    assert load_config().network.web_port == 18080
    assert "Restart Lisa" in response.text
    assert web.client.get("/", headers={"host": allowed_host}).status_code == 200
    assert web.client.get("/", headers={"host": "evil.example:18080"}).status_code == 421
    assert web.client.post(
        "/config", data=data, headers={"host": allowed_host, "origin": "http://evil.example"}
    ).status_code == 403


def test_broken_configuration_file_is_reported(web):
    config_path().write_text("[ingestion]\nchunk_size = 'x'\n")
    response = web.client.get("/config")
    assert response.status_code == 500 and "chunk_size" in response.text


def test_ontology_status(web):
    ontology = web.world.markdown.parent / "ontology"
    git(ontology, "add", "ontology.yaml")
    git(ontology, "commit", "-qm", "first ontology")
    (ontology / "new.txt").write_text("x")
    text = web.client.get("/config").text
    assert "first ontology" in text and "loads" in text and "main" in text
    (ontology / "ontology.yaml").unlink()
    assert "unusable" in web.client.get("/config").text


def test_configuration_sections_use_consistent_card_headings(web):
    response = web.client.get("/config")
    assert response.status_code == 200
    headings = re.findall(r'<section class="card"[^>]*>\s*<h2[^>]*>([^<]+)</h2>', response.text)
    assert headings == [
        "Google account",
        "Ontology repository",
        "Security",
        "Google",
        "Models",
        "Ingestion",
        "URLs",
        "Network",
    ]


def start_login(web):
    response = web.client.get("/auth/google", follow_redirects=False)
    assert response.status_code == 302
    url = urlsplit(response.headers["location"])
    assert url.netloc == "accounts.google.com"
    return {k: v[0] for k, v in parse_qs(url.query).items()}


def test_google_login(web):
    query = start_login(web)
    assert query["redirect_uri"] == f"{BASE}/auth/google/callback"
    assert query["access_type"] == "offline" and query["code_challenge_method"] == "S256"
    assert set(query["scope"].split()) == set(SCOPES)

    callback = f"/auth/google/callback?state={query['state']}&code=the-code"
    response = web.client.get(callback, follow_redirects=False)

    assert response.status_code == 303
    assert web.http.posts[0]["code"] == "the-code" and web.http.posts[0]["code_verifier"]
    assert load_credentials(Config()).token == "access"
    assert token_path().stat().st_mode & 0o777 == 0o600
    assert "Connected" in web.client.get("/config").text
    assert web.client.get(callback).status_code == 400  # a state works once


@pytest.mark.parametrize(
    ("status", "changes", "message"),
    [
        (400, {"error": "invalid_grant"}, "invalid_grant"),
        (200, {"scope": SCOPES[0]}, "Not granted"),
        (200, {"refresh_token": None}, "no refresh token"),
    ],
)
def test_google_login_failures_save_nothing(web, status, changes, message):
    web.http.status = status
    web.http.token.update(changes)
    state = start_login(web)["state"]
    response = web.client.get(f"/auth/google/callback?state={state}&code=c")
    assert response.status_code == 400 and message in response.text
    assert not token_path().exists()


def test_google_login_refused_or_forged(web):
    assert "access_denied" in web.client.get("/auth/google/callback?error=access_denied").text
    assert web.client.get("/auth/google/callback?state=x&code=c").status_code == 400
    assert web.http.posts == []


def test_google_login_needs_a_client(web):
    web.client.post("/config", data=form(**{"google.oauth_client_id": ""}), headers=ORIGIN)
    response = web.client.get("/auth/google", follow_redirects=False)
    assert response.status_code == 400 and "client ID" in response.text


def test_mcp_login_url_is_the_login_route(web):
    with pytest.raises(GoogleLoginRequired) as error:
        load_credentials(load_config())
    response = web.client.get(error.value.login_url, follow_redirects=False)
    assert response.status_code == 302


def test_check(web):
    web.world.drive.add("a", "a <b>.pdf", "alpha")
    response = web.client.post("/ingestion/check", headers=ORIGIN)
    assert "a &lt;b&gt;.pdf (new)" in response.text


def test_run_and_follow_it(web):
    web.world.drive.add("a", "a.pdf", "alpha")
    idle = web.client.get("/ingestion").text
    assert "every 10s" in idle and "No report yet" in idle
    assert '<div id="run-started-message"></div>' in idle
    assert "hx-swap-oob" not in idle

    response = web.client.post("/ingestion/run", headers=ORIGIN)
    assert "Ingestion started" in response.text
    assert '<div id="run-started-message"><p class="message ok">Ingestion started.' in response.text
    assert response.headers["hx-trigger"] == "ingestion-changed"
    for _ in range(100):
        if runs.current_status(web.world.redis)["state"] == "idle":
            break
        time.sleep(0.05)

    updated = web.client.get("/ingestion/status?seen=old:idle").text
    assert 'hx-swap-oob="true"' in updated and ">web<" in updated
    clear_banner = '<div id="run-started-message" hx-swap-oob="innerHTML"></div>'
    assert clear_banner in updated
    assert "converting a.pdf" in updated
    assert "indexing a.md" in updated
    assert "extracting graph from a.md" in updated
    run_id = runs.current_status(web.world.redis)["run"]["run_id"]
    unchanged = web.client.get(f"/ingestion/status?seen={run_id}:idle").text
    assert '<div id="history" hx-swap-oob' not in unchanged
    assert clear_banner in unchanged


def test_running_state_polls_and_shows_the_log(web):
    run = runs.Run(web.world.redis, "mcp")
    run.step("markdown")
    run.log("converting <x>")
    text = web.client.get("/ingestion/status").text
    assert "every 2s" in text and "converting &lt;x&gt;" in text and "markdown" in text
    assert 'id="run-started-message"' not in text
    rejected = web.client.post("/ingestion/run", headers=ORIGIN).text
    assert "already in progress" in rejected
    assert '<div id="run-started-message"></div>' in rejected
    assert '<p class="message error">An ingestion run is already in progress.' in rejected
    run.finish("success")


def test_unreachable_worker(web):
    web.services.ingestion_url = "http://down"
    for path in ("/ingestion/run", "/ingestion/check"):
        response = web.client.post(path, headers=ORIGIN)
        assert response.status_code == 200 and "refused" in response.text


def test_history_shows_ten_reports(web):
    for number in range(12):
        redis_client.push_log(
            web.world.redis,
            redis_client.INGESTION_LOGS_KEY,
            {
                "trigger": f"run-{number:02}",
                "status": "partial",
                "errors": ["boom"],
                "counts": {"converted": 1},
                "log_lines": [],
                "git_commit": None,
                "started_at": "s",
                "finished_at": "f",
            },
            100,
        )
    text = web.client.get("/ingestion").text
    assert "run-11" in text and "run-02" in text and "run-01" not in text
    assert text.count('<tr class="run-details">\n      <td colspan="6">') == 10


def test_mcp_log_table(web):
    for number in range(55):
        entry = {
            "timestamp": "t",
            "tool": f"tool_{number:02}",
            "args_summary": 'query="<script>"',
            "duration_ms": 7,
            "status": "error",
            "error": "it broke",
        }
        web.world.redis.lpush(redis_client.MCP_LOGS_KEY, json.dumps(entry))
    text = web.client.get("/logs").text
    assert "tool_54" in text and "tool_05" in text and "tool_04" not in text
    assert "<details>" in text and "Tool execution failed" in text and "it broke" not in text
    assert '<script>"' not in text


def test_health(web):
    assert web.client.get("/health").json() == {"status": "ok"}


def test_neo4j_extraction_can_be_disabled(web):
    assert 'name="ingestion.enable_neo4j"' in web.client.get("/config").text
    data = form()
    del data["ingestion.enable_neo4j"]

    web.client.post("/config", data=data, headers=ORIGIN)

    assert load_config().ingestion.enable_neo4j is False


def test_ingestion_page_shows_how_each_step_went(web):
    run = runs.Run(web.world.redis, "web")
    run.step("markdown")
    run.error("Conversion of a.pdf: model <gone>")
    run.end_step("0 converted, 1 failed", failed=True)
    live = web.client.get("/ingestion/status").text
    assert "0 converted, 1 failed" in live and "model &lt;gone&gt;" in live and "pending" in live
    run.finish("partial")

    page = web.client.get("/ingestion").text
    assert "markdown: error" in page and "neo4j: skipped" in page


def test_live_panel_lists_the_files_being_converted(web):
    run = runs.Run(web.world.redis, "web")
    run.step("markdown")
    run.start_conversions(3)
    run.file_started("done.pdf")
    run.file_finished("done.pdf")
    run.file_started("<big>.pdf")
    run.report["conversion"]["active"]["<big>.pdf"] = "2000-01-01T00:00:00+00:00"
    run.file_started("new.pdf")

    text = web.client.get("/ingestion/status").text

    assert "1/3</strong> done" in text and "done.pdf" not in text
    assert re.search(r'&lt;big&gt;\.pdf <span class="elapsed">\d+m \d\ds</span>', text)
    assert re.search(r'new\.pdf <span class="elapsed">\d+s</span>', text)

    run.end_step("converted")
    assert "Converting files" not in web.client.get("/ingestion/status").text
    run.finish("success")


def test_live_log_keeps_every_line_after_the_run(web):
    run = runs.Run(web.world.redis, "web")
    for number in range(150):
        run.log(f"line-{number:03}")
    run.finish("success")

    text = web.client.get("/ingestion/status").text

    assert "line-000" in text and "line-149" in text and "every 10s" in text


def test_live_panel_shows_what_a_silent_phase_is_doing(web):
    run = runs.Run(web.world.redis, "web")
    run.step("markdown")
    run.phase("Listing Google Drive", "4 folders read; reading <Taxes>/")
    run.report["phase"]["since"] = "2000-01-01T00:00:00+00:00"
    run.phase("Listing Google Drive", "5 folders read; reading <Taxes>/")

    run.log("stale listing line")

    text = web.client.get("/ingestion/status").text

    assert re.search(r'Listing Google Drive</strong> <span class="elapsed">\d+m \d\ds<', text)
    assert re.search(r'reading &lt;Taxes&gt;/ <span class="elapsed">for \d+s<', text)

    assert "<strong>markdown</strong>: stale" not in text

    run.start_conversions(1)
    assert "Listing Google Drive</strong>" not in web.client.get("/ingestion/status").text
    run.finish("success")
