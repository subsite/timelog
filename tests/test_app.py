import csv
import io
import json
import sqlite3
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent))

import app as timelog

HELSINKI = ZoneInfo("Europe/Helsinki")


def ts(year, month, day, hour=0, minute=0, tz=HELSINKI):
    return int(datetime(year, month, day, hour, minute, tzinfo=tz).timestamp())


class Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


@pytest.fixture
def clock(monkeypatch):
    fake = Clock(ts(2026, 10, 15, 9))
    monkeypatch.setattr(timelog, "now_ts", fake)
    return fake


class FakeGitHub:
    """Stands in for timelog.github_request: one GitHub account with some email addresses."""

    def __init__(self):
        self.account_id = 1001
        self.emails = [("me@example.com", True)]
        self.down = False

    def __call__(self, url, token=None, data=None):
        if self.down:
            raise OSError("GitHub is down")
        if url == timelog.GITHUB_TOKEN_URL:
            assert data["client_id"] == "client-id" and data["client_secret"] == "client-secret"
            assert data["redirect_uri"] == "http://testserver/auth/github/callback"
            return {"access_token": "token"} if data["code"] == "good" else {"error": "bad_verification_code"}
        assert token == "token"
        if url == f"{timelog.GITHUB_API}/user":
            return {"id": self.account_id, "login": "someone"}
        if url == f"{timelog.GITHUB_API}/user/emails":
            return [{"email": email, "verified": verified, "primary": False} for email, verified in self.emails]
        raise AssertionError(url)


@pytest.fixture
def github(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(timelog, "github_request", fake)
    return fake


def make_client(path, monkeypatch, users=("me@example.com",), configured=True):
    monkeypatch.setenv("TIMELOG_INSECURE_COOKIES", "1")
    monkeypatch.setenv("TIMELOG_BASE_URL", "http://testserver")
    if configured:
        monkeypatch.setenv("TIMELOG_GITHUB_CLIENT_ID", "client-id")
        monkeypatch.setenv("TIMELOG_GITHUB_CLIENT_SECRET", "client-secret")
    else:
        monkeypatch.delenv("TIMELOG_GITHUB_CLIENT_ID", raising=False)
        monkeypatch.delenv("TIMELOG_GITHUB_CLIENT_SECRET", raising=False)
    application = timelog.create_app(str(path))
    conn = timelog.connect(str(path))
    for email in users:
        timelog.add_user(conn, email)
    conn.close()
    return TestClient(application, follow_redirects=False)


def sign_in(client, code="good"):
    """Goes through GitHub sign-in; returns the callback's response."""
    start = client.get("/auth/github")
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    return client.get("/auth/github/callback", params={"code": code, "state": state})


@pytest.fixture
def anon(tmp_path, monkeypatch, github):
    return make_client(tmp_path / "test.db", monkeypatch)


@pytest.fixture
def client(anon, clock):
    response = sign_in(anon)
    assert response.status_code == 303 and response.headers["location"] == "/"
    return anon


@pytest.fixture
def other(client, github, tmp_path):
    """A second user, other@example.com, signed in on their own client."""
    conn = timelog.connect(str(tmp_path / "test.db"))
    timelog.add_user(conn, "other@example.com")
    conn.close()
    second = TestClient(client.app, follow_redirects=False)
    github.account_id, github.emails = 2002, [("other@example.com", True)]
    assert sign_in(second).headers["location"] == "/"
    github.account_id, github.emails = 1001, [("me@example.com", True)]
    return second


def add_project(client, customer="Acme", project="Website"):
    tree = client.get("/api/tree").json()
    found = [c for c in tree["customers"] if c["name"] == customer]
    customer_id = found[0]["id"] if found else client.post("/api/customers", json={"name": customer}).json()["id"]
    response = client.post("/api/projects", json={"name": project, "customer_id": customer_id})
    assert response.status_code == 201, response.json()
    return response.json()["id"]


def add_entry(client, project_id, *segments, description="", billable=True):
    response = client.post(
        "/api/entries",
        json={
            "project_id": project_id,
            "description": description,
            "billable": billable,
            "segments": [{"start": s, "end": e} for s, e in segments],
        },
    )
    assert response.status_code == 201, response.json()
    return response.json()


# --- Auth ---


def test_requires_login(anon):
    assert anon.get("/api/tree").status_code == 401
    assert anon.post("/api/customers", json={"name": "X"}).status_code == 401
    response = anon.get("/")
    assert response.status_code == 303 and response.headers["location"] == "/login"


def test_docs_and_schema_require_login(anon):
    assert anon.get("/docs").headers["location"] == "/login"
    assert anon.get("/openapi.json").headers["location"] == "/login"


def test_static_assets_and_login_page_are_public(anon):
    assert anon.get("/static/app.js").status_code == 200
    page = anon.get("/login")
    assert page.status_code == 200 and 'href="/auth/github"' in page.text
    assert "Content-Security-Policy" in page.headers


def test_sign_in_needs_github_settings(tmp_path, monkeypatch, github):
    client = make_client(tmp_path / "bare.db", monkeypatch, configured=False)
    assert "not set up" in client.get("/login").text
    assert client.get("/auth/github").headers["location"] == "/login"


def test_sign_in_sends_user_to_github_with_state(anon):
    location = anon.get("/auth/github").headers["location"]
    url = urlparse(location)
    query = parse_qs(url.query)
    assert f"{url.scheme}://{url.netloc}{url.path}" == timelog.GITHUB_AUTHORIZE_URL
    assert query["client_id"] == ["client-id"]
    assert query["redirect_uri"] == ["http://testserver/auth/github/callback"]
    assert query["scope"] == ["user:email"]
    assert len(query["state"][0]) >= 32


def test_sign_in_and_out(anon, github):
    assert sign_in(anon).headers["location"] == "/"
    assert anon.get("/api/me").json() == {"email": "me@example.com"}
    anon.post("/logout")
    assert anon.get("/api/me").status_code == 401


def test_callback_needs_the_state_from_this_browser(anon, github):
    def callback(**params):
        return anon.get("/auth/github/callback", params={"code": "good", **params}).headers["location"]

    assert callback(state="made-up") == "/login?error=expired"
    anon.get("/auth/github")
    assert callback(state="wrong") == "/login?error=expired"
    # A state works once.
    start = anon.get("/auth/github").headers["location"]
    state = parse_qs(urlparse(start).query)["state"][0]
    assert callback(state=state) == "/"
    anon.post("/logout")
    assert callback(state=state) == "/login?error=expired"
    assert anon.get("/api/me").status_code == 401


def test_cancelled_failed_and_bad_code_sign_ins(anon, github):
    anon.get("/auth/github")
    response = anon.get("/auth/github/callback", params={"error": "access_denied", "state": "x"})
    assert response.headers["location"] == "/login?error=denied"
    assert sign_in(anon, code="bad").headers["location"] == "/login?error=failed"
    github.down = True
    assert sign_in(anon).headers["location"] == "/login?error=failed"
    assert anon.get("/api/me").status_code == 401


def test_only_invited_verified_emails_get_in(anon, github):
    github.emails = [("me@example.com", False), ("stranger@example.com", True)]
    assert sign_in(anon).headers["location"] == "/login?error=noaccess"
    github.emails = [("stranger@example.com", True), ("ME@example.com", True)]
    assert sign_in(anon).headers["location"] == "/"


def test_open_signup_creates_users(tmp_path, monkeypatch, github):
    monkeypatch.setenv("TIMELOG_OPEN_SIGNUP", "1")
    client = make_client(tmp_path / "open.db", monkeypatch)
    query = parse_qs(urlparse(client.get("/auth/github").headers["location"]).query)
    assert query["allow_signup"] == ["true"]
    # Unverified addresses and ones another user has are skipped.
    github.account_id = 2002
    github.emails = [("unverified@example.com", False), ("me@example.com", True), ("new@example.com", True)]
    # me@example.com is unlinked, so this account is linked to it rather than made a new user.
    assert sign_in(client).headers["location"] == "/"
    assert client.get("/api/me").json() == {"email": "me@example.com"}
    client.post("/logout")
    github.account_id = 2003
    assert sign_in(client).headers["location"] == "/"
    assert client.get("/api/me").json() == {"email": "new@example.com"}
    assert not client.get("/api/tree").json()["customers"]
    client.post("/logout")
    # No verified address left that is free: no access.
    github.account_id = 2004
    github.emails = [("new@example.com", True)]
    assert sign_in(client).headers["location"] == "/login?error=noaccess"
    # Disabled users stay out.
    monkeypatch.setenv("TIMELOG_DB", str(tmp_path / "open.db"))
    timelog.cli(["disable-user", "new@example.com"])
    github.account_id = 2003
    assert sign_in(client).headers["location"] == "/login?error=noaccess"


def test_github_account_stays_linked(anon, github, tmp_path):
    assert sign_in(anon).headers["location"] == "/"
    # The email changes on GitHub: the linked account still signs in.
    github.emails = [("new@example.com", True)]
    assert sign_in(anon).headers["location"] == "/"
    # Another GitHub account with the same email cannot take over the user.
    github.account_id, github.emails = 3003, [("me@example.com", True)]
    assert sign_in(anon).headers["location"] == "/login?error=noaccess"
    conn = timelog.connect(str(tmp_path / "test.db"))
    assert conn.execute("SELECT github_id FROM users").fetchone()[0] == 1001
    conn.close()


def test_disabling_or_logging_out_a_user_ends_sessions(client, github, tmp_path, monkeypatch):
    monkeypatch.setenv("TIMELOG_DB", str(tmp_path / "test.db"))
    timelog.cli(["logout-user", "me@example.com"])
    assert client.get("/api/tree").status_code == 401
    assert sign_in(client).headers["location"] == "/"
    timelog.cli(["disable-user", "me@example.com"])
    assert client.get("/api/tree").status_code == 401
    assert sign_in(client).headers["location"] == "/login?error=noaccess"
    timelog.cli(["enable-user", "me@example.com"])
    assert sign_in(client).headers["location"] == "/"


def test_session_cookie_is_secure_by_default(tmp_path, monkeypatch, github):
    make_client(tmp_path / "secure.db", monkeypatch)
    monkeypatch.delenv("TIMELOG_INSECURE_COOKIES")
    client = TestClient(timelog.create_app(str(tmp_path / "secure.db")), follow_redirects=False)
    cookie = client.get("/auth/github").headers["set-cookie"].lower()
    assert "secure" in cookie and "httponly" in cookie and "samesite=lax" in cookie


# --- Users are isolated ---


def test_users_see_only_their_own_data(client, other, clock):
    project_id = add_project(client)
    customer_id = client.get("/api/tree").json()["customers"][0]["id"]
    t = clock.value
    entry = add_entry(client, project_id, (t - 3600, t - 1800), description="Mine")
    client.post("/api/timer/start", json={"project_id": project_id})
    client.put("/api/preferences", json={"currency": "SEK"})

    assert other.get("/api/tree").json() == {"customers": [], "projects": []}
    assert other.get("/api/entries").json()["entries"] == []
    assert other.get("/api/recent").json() == []
    assert other.get("/api/timer").json()["active"] is None
    assert other.get("/api/report", params={"customer_id": customer_id}).json()["total"]["seconds"] == 0
    assert other.get("/api/preferences").json()["currency"] == "EUR"
    assert other.get("/api/me").json() == {"email": "other@example.com"}
    assert "Mine" not in other.get("/api/report.csv").text


def test_users_cannot_touch_each_others_data(client, other, clock):
    project_id = add_project(client)
    customer_id = client.get("/api/tree").json()["customers"][0]["id"]
    t = clock.value
    entry = add_entry(client, project_id, (t - 3600, t - 1800))
    body = {"project_id": project_id, "segments": [{"start": t - 600, "end": t - 300}]}

    assert other.put(f"/api/entries/{entry['id']}", json=body).status_code == 404
    assert other.delete(f"/api/entries/{entry['id']}").status_code == 404
    assert other.post("/api/entries", json=body).status_code == 400
    assert other.post("/api/timer/start", json={"project_id": project_id}).status_code == 400
    assert other.post("/api/projects", json={"name": "Sneaky", "customer_id": customer_id}).status_code == 400
    for kind, item_id in (("customers", customer_id), ("projects", project_id)):
        assert other.patch(f"/api/{kind}/{item_id}", json={"name": "Taken"}).status_code == 400
        assert other.delete(f"/api/{kind}/{item_id}").status_code == 400
    # Moving one's own entry onto someone else's project is refused too.
    own = add_project(other, "Own", "Work")
    own_entry = add_entry(other, own, (t - 3600, t - 1800))
    assert other.put(f"/api/entries/{own_entry['id']}", json=body).status_code == 400
    assert client.get(f"/api/tree").json()["projects"][0]["name"] == "Website"
    assert len(client.get("/api/entries").json()["entries"]) == 1


def test_users_have_their_own_names_and_timers(client, other, clock):
    mine = add_project(client, "Acme", "Website")
    theirs = add_project(other, "Acme", "Website")
    client.post("/api/timer/start", json={"project_id": mine})
    other.post("/api/timer/start", json={"project_id": theirs})
    assert client.get("/api/timer").json()["active"]["project_id"] == mine
    assert other.get("/api/timer").json()["active"]["project_id"] == theirs



def test_export_holds_only_the_users_data(client, other, clock, tmp_path, monkeypatch, github):
    mine = add_project(client, "Acme", "Website")
    client.patch(f"/api/projects/{mine}", json={"color": "#00897b"})
    t = clock.value
    add_entry(client, mine, (t - 7200, t - 3600), description="Mine")
    client.post("/api/timer/start", json={"project_id": mine, "description": "Running"})
    client.put("/api/preferences", json={"currency": "SEK", "round_minutes": 15})
    theirs = add_project(other, "Globex", "Secret project")
    add_entry(other, theirs, (t - 600, t - 300), description="Theirs")

    response = client.get("/api/export.sqlite")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/vnd.sqlite3"
    assert response.headers["content-disposition"].startswith('attachment; filename="timelog-')
    exported = tmp_path / "exported.db"
    exported.write_bytes(response.content)

    conn = sqlite3.connect(exported)
    assert [r[0] for r in conn.execute("SELECT email FROM users")] == ["me@example.com"]
    assert [r[0] for r in conn.execute("SELECT name FROM customers")] == ["Acme"]
    assert [r[0] for r in conn.execute("SELECT name FROM projects")] == ["Website"]
    assert conn.execute("SELECT color FROM projects").fetchone()[0] == "#00897b"
    assert sorted(r[0] for r in conn.execute("SELECT description FROM entries")) == ["Mine", "Running"]
    assert conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0] == 2
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    secret = conn.execute("SELECT value FROM settings WHERE key = 'secret_key'").fetchone()[0]
    conn.close()
    server = timelog.connect(str(tmp_path / "test.db"))
    assert secret != timelog.get_setting(server, "secret_key")
    server.close()
    assert b"Theirs" not in response.content and b"other@example.com" not in response.content

    # The file runs as another server's database, and the same GitHub account signs in.
    elsewhere = make_client(exported, monkeypatch, users=())
    assert sign_in(elsewhere).headers["location"] == "/"
    assert elsewhere.get("/api/timer").json()["active"]["description"] == "Running"
    assert elsewhere.get("/api/preferences").json()["currency"] == "SEK"
    assert [e["description"] for e in elsewhere.get("/api/entries").json()["entries"]] == ["Mine"]


def test_export_requires_login(anon):
    assert anon.get("/api/export.sqlite").status_code == 401


# --- Import from Clockify ---


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeClockify:
    """Stands in for timelog.clockify_request: one user's workspace with some time entries."""

    def __init__(self):
        self.key = "clockify-key"
        self.region_url = timelog.CLOCKIFY_REGIONS["global"]
        self.clients = {"c1": ("Acme", False), "c2": ("Old Client", True)}
        self.entries = []
        self.calls = []
        self.down = False

    def entry(self, entry_id, start, end, description="", project=None, client=None, task=None, billable=True):
        project_obj = None
        if project:
            project_obj = {"id": f"p-{project}", "name": project, "clientId": client}
        self.entries.append({
            "id": entry_id,
            "description": description,
            "billable": billable,
            "project": project_obj,
            "task": {"id": "t", "name": task} if task else None,
            "timeInterval": {"start": iso(start), "end": iso(end) if end else None, "duration": None},
        })

    def __call__(self, base_url, path, api_key, params=None):
        self.calls.append(path)
        if self.down:
            raise timelog.ClockifyError("Could not reach Clockify. Try again in a moment.")
        if api_key != self.key or base_url != self.region_url:
            raise timelog.ClockifyError("Clockify did not accept the API key.")
        if path == "/user":
            return {"id": "u1", "activeWorkspace": "w1", "defaultWorkspace": "w1"}
        if path == "/workspaces":
            return [{"id": "w0", "name": "Other"}, {"id": "w1", "name": "My workspace"}]
        if path == "/workspaces/w1/clients":
            archived = params["archived"] == "true"
            return [{"id": cid, "name": name} for cid, (name, arch) in self.clients.items() if arch == archived]
        if path == "/workspaces/w1/user/u1/time-entries":
            assert params["hydrated"] == "true"
            size, page = params["page-size"], params["page"]
            return self.entries[(page - 1) * size: page * size]
        raise AssertionError(path)


@pytest.fixture
def clockify(monkeypatch):
    fake = FakeClockify()
    monkeypatch.setattr(timelog, "clockify_request", fake)
    return fake


def clockify_import(client, dry_run, key="clockify-key", region="global"):
    return client.post("/api/import/clockify", json={"api_key": key, "region": region, "dry_run": dry_run})


def test_clockify_preview_then_import(client, clockify, clock):
    t = ts(2026, 3, 2, 9)
    clockify.entry("e1", t, t + 3600, "Fix login", project="Website", client="c1", task="Bugs")
    clockify.entry("e2", t + 7200, t + 9000, "", project="Website", client="c1", task="Bugs")
    clockify.entry("e3", t + 86400, t + 90000, "Call", project="Legacy", client="c2", billable=False)
    clockify.entry("e4", t + 172800, t + 174600, "Admin", project="Internal")
    clockify.entry("e5", t + 259200, t + 261000, "Unsorted")
    clockify.entry("e6", t + 300000, None, "Still running", project="Website", client="c1")
    clockify.entry("e7", t + 400000, t + 400000, "Zero length", project="Website", client="c1")

    preview = clockify_import(client, True).json()
    assert preview == {
        "workspace": "My workspace", "found": 7, "running": 1, "invalid": 1,
        "first": t, "last": t + 259200, "dry_run": True,
        "entries": 5, "already_imported": 0,
        "new_customers": ["(no client)", "Acme", "Old Client"],
        "new_projects": ["(no client) / (no project)", "(no client) / Internal", "Acme / Website", "Old Client / Legacy"],
    }
    assert client.get("/api/tree").json()["customers"] == []

    result = clockify_import(client, False).json()
    assert result["entries"] == 5 and not result["dry_run"]
    tree = client.get("/api/tree").json()
    assert sorted(c["name"] for c in tree["customers"]) == ["(no client)", "Acme", "Old Client"]
    entries = client.get("/api/entries").json()["entries"]
    by_text = {e["description"]: e for e in entries}
    assert set(by_text) == {"Bugs: Fix login", "Bugs", "Call", "Admin", "Unsorted"}
    assert by_text["Bugs: Fix login"]["segments"] == [{"start": t, "end": t + 3600}]
    assert by_text["Call"]["billable"] is False and by_text["Bugs"]["state"] == "stopped"
    report = client.get("/api/report", params={"tz": "Europe/Helsinki"}).json()
    assert report["total"]["seconds"] == 3600 + 1800 + 3600 + 1800 + 1800

    # Importing again adds nothing; a new Clockify entry is picked up.
    clockify.entry("e8", t + 500000, t + 503600, "New work", project="Website", client="c1")
    again = clockify_import(client, False).json()
    assert again["entries"] == 1 and again["already_imported"] == 5
    assert again["new_customers"] == [] and again["new_projects"] == []
    assert len(client.get("/api/entries").json()["entries"]) == 6


def test_clockify_import_reuses_existing_names(client, clockify):
    existing = add_project(client, "ACME", "website")
    client.patch(f"/api/projects/{existing}", json={"archived": True})
    t = ts(2026, 3, 2, 9)
    clockify.entry("e1", t, t + 600, "Fix", project="Website", client="c1")
    result = clockify_import(client, False).json()
    assert result["new_customers"] == [] and result["new_projects"] == []
    assert client.get("/api/entries").json()["entries"][0]["project_id"] == existing


def test_clockify_import_pages_through_entries(client, clockify, monkeypatch):
    monkeypatch.setattr(timelog, "CLOCKIFY_PAGE_SIZE", 2)
    t = ts(2026, 3, 2, 9)
    for n in range(5):
        clockify.entry(f"e{n}", t + n * 3600, t + n * 3600 + 600, f"Work {n}", project="Website", client="c1")
    assert clockify_import(client, False).json()["entries"] == 5
    assert clockify.calls.count("/workspaces/w1/user/u1/time-entries") == 3


def test_clockify_import_errors(client, clockify):
    response = clockify_import(client, True, key="wrong")
    assert response.status_code == 502 and "API key" in response.json()["error"]
    clockify.region_url = timelog.CLOCKIFY_REGIONS["euc1"]
    assert clockify_import(client, True).status_code == 502
    assert clockify_import(client, True, region="euc1").status_code == 200
    clockify.down = True
    assert "reach Clockify" in clockify_import(client, True, region="euc1").json()["error"]
    for bad in ({"api_key": ""}, {"api_key": "k", "region": "mars"}, {"api_key": "k", "dry_run": "no"}):
        assert client.post("/api/import/clockify", json=bad).status_code == 400


def test_clockify_import_is_per_user(client, other, clockify):
    t = ts(2026, 3, 2, 9)
    clockify.entry("e1", t, t + 600, "Fix", project="Website", client="c1")
    assert clockify_import(client, False).json()["entries"] == 1
    # The same Clockify entries can go into another user's account; neither sees the other's.
    assert clockify_import(other, False).json()["entries"] == 1
    assert len(client.get("/api/entries").json()["entries"]) == 1
    assert len(other.get("/api/entries").json()["entries"]) == 1


def test_imported_entries_stay_recognised_after_export(client, clockify, tmp_path, monkeypatch, github):
    t = ts(2026, 3, 2, 9)
    clockify.entry("e1", t, t + 600, "Fix", project="Website", client="c1")
    clockify_import(client, False)
    exported = tmp_path / "moved.db"
    exported.write_bytes(client.get("/api/export.sqlite").content)
    elsewhere = make_client(exported, monkeypatch, users=())
    sign_in(elsewhere)
    assert clockify_import(elsewhere, True).json()["already_imported"] == 1


def test_import_requires_login(anon):
    assert anon.post("/api/import/clockify", json={"api_key": "k"}).status_code == 401

# --- Hierarchy ---


def test_duplicate_names_are_rejected_within_a_parent(client):
    add_project(client)
    customer = client.get("/api/tree").json()["customers"][0]
    assert client.post("/api/customers", json={"name": "acme"}).status_code == 409
    assert client.post("/api/projects", json={"name": "WEBSITE", "customer_id": customer["id"]}).status_code == 409
    other = client.post("/api/customers", json={"name": "Other"}).json()
    assert client.post("/api/projects", json={"name": "Website", "customer_id": other["id"]}).status_code == 201


def test_child_needs_existing_parent(client):
    assert client.post("/api/projects", json={"name": "P", "customer_id": 999}).status_code == 400
    assert client.post("/api/projects", json={"name": "P"}).status_code == 400


def test_unknown_kind_is_not_found(client):
    assert client.post("/api/settings", json={"name": "x"}).status_code == 404
    assert client.delete("/api/settings/1").status_code == 404
    assert client.post("/api/tasks", json={"name": "x", "project_id": 1}).status_code == 404


def test_rename_and_archive(client):
    project_id = add_project(client)
    assert client.patch(f"/api/projects/{project_id}", json={"name": "Build"}).json()["name"] == "Build"
    assert client.patch(f"/api/projects/{project_id}", json={"archived": True}).json()["archived"] == 1


def test_delete_blocked_while_time_is_logged(client, clock):
    project_id = add_project(client)
    entry = add_entry(client, project_id, (clock.value, clock.value + 60))
    customer_id = client.get("/api/tree").json()["customers"][0]["id"]
    for path in (f"/api/projects/{project_id}", f"/api/customers/{customer_id}"):
        assert client.delete(path).status_code == 409
    tree = client.get("/api/tree").json()
    assert len(tree["customers"]) == 1 and len(tree["projects"]) == 1
    # The page uses has_time to offer archiving instead of a delete that would fail.
    empty = add_project(client, "Acme", "Empty")
    flags = {p["name"]: p["has_time"] for p in client.get("/api/tree").json()["projects"]}
    assert flags == {"Website": 1, "Empty": 0}
    assert client.get("/api/tree").json()["customers"][0]["has_time"] == 1
    assert client.delete(f"/api/projects/{empty}").status_code == 204

    assert client.delete(f"/api/entries/{entry['id']}").status_code == 204
    assert client.get("/api/tree").json()["customers"][0]["has_time"] == 0
    assert client.delete(f"/api/customers/{customer_id}").status_code == 204
    tree = client.get("/api/tree").json()
    assert tree == {"customers": [], "projects": []}


# --- Timer ---


def test_start_pause_resume_stop(client, clock):
    project_id = add_project(client)
    t0 = clock.value
    active = client.post("/api/timer/start", json={"project_id": project_id, "description": "Work"}).json()["active"]
    assert active["state"] == "running"
    assert active["segments"] == [{"start": t0, "end": None}]

    clock.value = t0 + 600
    active = client.post("/api/timer/pause").json()["active"]
    assert active["state"] == "paused"
    assert active["segments"] == [{"start": t0, "end": t0 + 600}]

    clock.value = t0 + 900
    active = client.post("/api/timer/resume").json()["active"]
    assert active["state"] == "running"
    assert active["segments"][-1] == {"start": t0 + 900, "end": None}

    clock.value = t0 + 1000
    assert client.post("/api/timer/stop").json()["active"] is None
    entries = client.get("/api/entries").json()["entries"]
    assert len(entries) == 1
    assert entries[0]["segments"] == [
        {"start": t0, "end": t0 + 600},
        {"start": t0 + 900, "end": t0 + 1000},
    ]
    assert entries[0]["description"] == "Work"


def test_wrong_timer_transitions_conflict(client, clock):
    assert client.post("/api/timer/pause").status_code == 409
    assert client.post("/api/timer/resume").status_code == 409
    assert client.post("/api/timer/stop").status_code == 409
    project_id = add_project(client)
    client.post("/api/timer/start", json={"project_id": project_id})
    assert client.post("/api/timer/resume").status_code == 409
    clock.value += 10
    client.post("/api/timer/pause")
    assert client.post("/api/timer/pause").status_code == 409


def test_stop_from_paused(client, clock):
    project_id = add_project(client)
    t0 = clock.value
    client.post("/api/timer/start", json={"project_id": project_id})
    clock.value = t0 + 60
    client.post("/api/timer/pause")
    clock.value = t0 + 9000
    assert client.post("/api/timer/stop").json()["active"] is None
    # Time spent paused is not counted.
    assert client.get("/api/entries").json()["entries"][0]["segments"] == [{"start": t0, "end": t0 + 60}]


def test_starting_stops_the_current_timer(client, clock):
    first, second = add_project(client), add_project(client, project="Shop")
    t0 = clock.value
    client.post("/api/timer/start", json={"project_id": first})
    clock.value = t0 + 120
    active = client.post("/api/timer/start", json={"project_id": second}).json()["active"]
    assert active["project_id"] == second
    entries = client.get("/api/entries").json()["entries"]
    assert [e["project_id"] for e in entries] == [first]
    assert entries[0]["segments"] == [{"start": t0, "end": t0 + 120}]


def test_stop_within_same_second_leaves_nothing(client):
    project_id = add_project(client)
    client.post("/api/timer/start", json={"project_id": project_id})
    assert client.post("/api/timer/stop").json()["active"] is None
    assert client.get("/api/entries").json()["entries"] == []


def test_pause_and_stop_within_same_second_leaves_nothing(client):
    project_id = add_project(client)
    client.post("/api/timer/start", json={"project_id": project_id})
    active = client.post("/api/timer/pause").json()["active"]
    assert active["segments"] == []
    assert client.post("/api/timer/resume").status_code == 200
    client.post("/api/timer/stop")
    assert client.get("/api/entries").json()["entries"] == []


def test_only_one_active_entry_per_user_is_possible(tmp_path, client, other):
    conn = timelog.connect(str(tmp_path / "test.db"))
    project_id = add_project(client)
    insert = "INSERT INTO entries (user_id, project_id, state) VALUES (?, ?, ?)"
    conn.execute(insert, (1, project_id, "running"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, (1, project_id, "paused"))
    conn.execute(insert, (2, add_project(other), "paused"))
    conn.close()


def test_start_requires_known_project(client):
    assert client.post("/api/timer/start", json={"project_id": 999}).status_code == 400
    assert client.post("/api/timer/start", json={}).status_code == 400
    assert client.get("/api/timer").json()["active"] is None


def test_failed_request_rolls_back(client, clock):
    project_id = add_project(client)
    t = clock.value
    entry = add_entry(client, project_id, (t - 100, t - 50))
    response = client.put(
        f"/api/entries/{entry['id']}",
        json={"project_id": project_id, "description": "x", "segments": [{"start": t, "end": t - 5}]},
    )
    assert response.status_code == 400
    assert client.get("/api/entries").json()["entries"][0]["description"] == ""

    client.post("/api/timer/start", json={"project_id": project_id})
    clock.value += 60
    assert client.post("/api/timer/start", json={"project_id": 999}).status_code == 400
    assert client.get("/api/timer").json()["active"]["state"] == "running"


def test_non_boolean_billable_is_rejected(client):
    project_id = add_project(client)
    response = client.post("/api/timer/start", json={"project_id": project_id, "billable": "yes"})
    assert response.status_code == 400
    assert "error" in response.json()


def test_writes_are_visible_before_the_response_returns(client):
    created = client.post("/api/customers", json={"name": "Acme"})
    assert created.status_code == 201
    assert [c["name"] for c in client.get("/api/tree").json()["customers"]] == ["Acme"]


# --- Entries ---


def test_manual_entry_and_edit(client, clock):
    project_id = add_project(client)
    other = add_project(client, customer="Other", project="Ops")
    t = clock.value - 7200
    entry = add_entry(client, project_id, (t, t + 600), (t + 900, t + 1200), description="First")
    assert entry["state"] == "stopped"

    response = client.put(
        f"/api/entries/{entry['id']}",
        json={
            "project_id": other,
            "description": "Changed",
            "billable": False,
            "segments": [{"start": t, "end": t + 300}],
        },
    )
    assert response.status_code == 200
    saved = client.get("/api/entries").json()["entries"][0]
    assert saved["project_id"] == other
    assert saved["description"] == "Changed"
    assert saved["billable"] is False
    assert saved["segments"] == [{"start": t, "end": t + 300}]


@pytest.mark.parametrize(
    "segments",
    [
        [],
        [{"start": 1800000000}],
        [{"start": 1800000000, "end": None}],
        [{"start": 1800000000, "end": 1800000000}],
        [{"start": 1800000000, "end": 1799999999}],
        [{"start": "1800000000", "end": 1800000100}],
        [{"start": 18, "end": 1800000100}],
        [{"start": 1800000000, "end": 1800000100}, {"start": 1800000050, "end": 1800000200}],
        "nope",
    ],
)
def test_invalid_segments_are_rejected(client, segments):
    project_id = add_project(client)
    response = client.post("/api/entries", json={"project_id": project_id, "segments": segments})
    assert response.status_code == 400
    assert client.get("/api/entries").json()["entries"] == []


def test_edit_running_entry_keeps_timer_consistent(client, clock):
    project_id = add_project(client)
    t0 = clock.value
    active = client.post("/api/timer/start", json={"project_id": project_id}).json()["active"]
    clock.value = t0 + 600
    url = f"/api/entries/{active['id']}"

    def put(segments):
        return client.put(url, json={"project_id": project_id, "segments": segments}).status_code

    assert put([{"start": t0 - 300, "end": t0 - 100}]) == 400  # No open period.
    assert put([{"start": t0 + 9000, "end": None}]) == 400  # Starts in the future.
    assert put([{"start": t0 - 300, "end": None}, {"start": t0 - 200, "end": t0 - 100}]) == 400
    assert put([{"start": t0 - 900, "end": t0 - 800}, {"start": t0 - 300, "end": None}]) == 200

    active = client.get("/api/timer").json()["active"]
    assert active["state"] == "running"
    assert active["segments"][-1] == {"start": t0 - 300, "end": None}


def test_stopped_entry_cannot_gain_open_period(client, clock):
    project_id = add_project(client)
    entry = add_entry(client, project_id, (clock.value - 100, clock.value))
    response = client.put(
        f"/api/entries/{entry['id']}",
        json={"project_id": project_id, "segments": [{"start": clock.value - 100, "end": None}]},
    )
    assert response.status_code == 400


def test_entries_paginate_newest_first_and_exclude_active(client, clock):
    project_id = add_project(client)
    starts = [clock.value - 86400 * n for n in range(1, 4)]
    for start in starts:
        add_entry(client, project_id, (start, start + 60))
    client.post("/api/timer/start", json={"project_id": project_id})

    page = client.get("/api/entries?limit=2").json()
    assert [e["segments"][0]["start"] for e in page["entries"]] == starts[:2]
    assert page["has_more"] is True
    page = client.get("/api/entries?limit=2&offset=2").json()
    assert [e["segments"][0]["start"] for e in page["entries"]] == starts[2:]
    assert page["has_more"] is False


def test_recent_lists_distinct_descriptions_newest_first(client, clock):
    website = add_project(client)
    shop = add_project(client, project="Shop")
    t = clock.value - 86400
    add_entry(client, website, (t, t + 60), description="Mockups")
    add_entry(client, shop, (t + 100, t + 160), description="Mockups", billable=False)
    add_entry(client, website, (t + 200, t + 260), description="Review")
    add_entry(client, website, (t + 300, t + 360), description="Mockups")
    add_entry(client, website, (t + 400, t + 460))
    recent = client.get("/api/recent").json()
    assert [(r["description"], r["project_id"], r["billable"]) for r in recent] == [
        ("Mockups", website, 1),
        ("Review", website, 1),
        ("Mockups", shop, 0),
    ]


# --- Reports ---


@pytest.fixture
def report_data(client):
    website = add_project(client, "Acme", "Website")
    shop = add_project(client, "Acme", "Shop")
    support = add_project(client, "Globex", "Website")
    add_entry(client, website, (ts(2026, 10, 12, 9), ts(2026, 10, 12, 10)), description="Mockups")
    add_entry(client, shop, (ts(2026, 10, 12, 10), ts(2026, 10, 12, 12)), description="100% done")
    add_entry(client, support, (ts(2026, 10, 13, 9), ts(2026, 10, 13, 9, 30)), billable=False)
    add_entry(client, website, (ts(2026, 11, 2, 9), ts(2026, 11, 2, 10)), description="November")
    return {"website": website, "shop": shop, "support": support}


def report(client, **params):
    response = client.get("/api/report", params={"tz": "Europe/Helsinki", **params})
    assert response.status_code == 200, response.json()
    return response.json()


def test_report_nested_grouping(client, report_data):
    data = report(client, group="customer,project,description", **{"from": "2026-10-01", "to": "2026-10-31"})
    assert data["total"] == {"seconds": 3.5 * 3600, "billable_seconds": 3 * 3600, "amount": 0}
    acme, globex = data["groups"]
    assert (acme["label"], acme["seconds"]) == ("Acme", 3 * 3600)
    assert (globex["label"], globex["billable_seconds"]) == ("Globex", 0)
    assert [(p["label"], p["seconds"]) for p in acme["children"]] == [("Shop", 2 * 3600), ("Website", 3600)]
    assert [d["label"] for d in acme["children"][1]["children"]] == ["Mockups"]
    assert [d["label"] for d in globex["children"][0]["children"]] == ["(no description)"]


def test_same_named_projects_are_not_merged(client, report_data):
    data = report(client, group="project")
    assert [g["label"] for g in data["groups"]] == ["Acme / Shop", "Acme / Website", "Globex / Website"]
    data = report(client, group="customer,project")
    assert [p["label"] for p in data["groups"][1]["children"]] == ["Website"]


def test_report_time_grouping(client, report_data):
    assert [g["label"] for g in report(client, group="day")["groups"]] == [
        "2026-10-12",
        "2026-10-13",
        "2026-11-02",
    ]
    assert [g["label"] for g in report(client, group="week")["groups"]] == ["2026-W42", "2026-W45"]
    assert [(g["label"], g["seconds"]) for g in report(client, group="month")["groups"]] == [
        ("2026-10", 3.5 * 3600),
        ("2026-11", 3600),
    ]


def test_report_filters(client, report_data):
    assert report(client, project_id=report_data["shop"])["total"]["seconds"] == 2 * 3600
    customers = client.get("/api/tree").json()["customers"]
    globex = next(c for c in customers if c["name"] == "Globex")
    assert report(client, customer_id=globex["id"])["total"]["seconds"] == 1800
    assert report(client, billable="0")["total"]["seconds"] == 1800
    assert report(client, q="mock")["total"]["seconds"] == 3600
    # LIKE wildcards in the search are literal.
    assert report(client, q="100%")["total"]["seconds"] == 2 * 3600
    assert report(client, q="%")["total"]["seconds"] == 2 * 3600



def test_report_can_leave_out_archived_items(client, clock):
    active = add_project(client, "Acme", "Website")
    old_project = add_project(client, "Acme", "Old site")
    old_customer = add_project(client, "Gone", "Work")
    t = clock.value
    for project_id in (active, old_project, old_customer):
        add_entry(client, project_id, (t - 3600, t - 1800))
    client.patch(f"/api/projects/{old_project}", json={"archived": True})
    gone = [c for c in client.get("/api/tree").json()["customers"] if c["name"] == "Gone"][0]
    client.patch(f"/api/customers/{gone['id']}", json={"archived": True})

    assert report(client)["total"]["seconds"] == 3 * 1800
    current = report(client, include_archived="false", group="project")
    assert current["total"]["seconds"] == 1800
    assert [g["label"] for g in current["groups"]] == ["Acme / Website"]

def test_report_date_range_uses_requested_time_zone(client):
    project_id = add_project(client)
    # 00:30 on 1 Oct in Helsinki is still 30 Sep in UTC.
    start = ts(2026, 10, 1, 0, 30)
    add_entry(client, project_id, (start, start + 600))
    window = {"from": "2026-10-01", "to": "2026-10-01"}
    assert report(client, **window)["total"]["seconds"] == 600
    assert report(client, tz="UTC", **window)["total"]["seconds"] == 0


def test_report_counts_paused_entry_per_day(client):
    project_id = add_project(client)
    add_entry(
        client,
        project_id,
        (ts(2026, 10, 12, 16), ts(2026, 10, 12, 17)),
        (ts(2026, 10, 13, 9), ts(2026, 10, 13, 11)),
    )
    groups = report(client, group="day")["groups"]
    assert [(g["label"], g["seconds"]) for g in groups] == [("2026-10-12", 3600), ("2026-10-13", 7200)]


def test_report_includes_running_timer(client, clock):
    project_id = add_project(client)
    client.post("/api/timer/start", json={"project_id": project_id})
    clock.value += 90
    assert report(client)["total"]["seconds"] == 90


@pytest.mark.parametrize(
    "params",
    [
        {"tz": "Mars/Olympus"},
        {"tz": "../../etc/passwd"},
        {"from": "yesterday"},
        {"group": "nope"},
        {"group": "day,day"},
        {"group": "customer,project,description,day,week"},
        {"group": "task"},
        {"billable": "maybe"},
        {"customer_id": "abc"},
    ],
)
def test_report_rejects_bad_params(client, params):
    assert client.get("/api/report", params=params).status_code == 400


def read_csv(response, delimiter=","):
    assert response.status_code == 200
    assert "attachment" in response.headers["Content-Disposition"]
    text = response.content.decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text), delimiter=delimiter))


def test_csv_detail(client, report_data):
    rows = read_csv(
        client.get(
            "/api/report.csv",
            params={"tz": "Europe/Helsinki", "mode": "detail", "from": "2026-10-13", "to": "2026-10-13"},
        )
    )
    assert rows[0][:3] == ["Date", "Start", "End"]
    assert rows[1] == ["2026-10-13", "09:00:00", "09:30:00", "Globex", "Website", "", "No", "0.50", "0.00", "0.00"]
    assert len(rows) == 2


def test_csv_summary_excel_dialect(client, report_data):
    rows = read_csv(
        client.get(
            "/api/report.csv",
            params={
                "tz": "Europe/Helsinki",
                "mode": "summary",
                "dialect": "excel",
                "group": "customer,project",
                "to": "2026-10-31",
            },
        ),
        delimiter=";",
    )
    assert rows[0] == ["Customer", "Project", "Hours", "Billable hours", "Amount"]
    assert ["Globex", "Website", "0,50", "0,00", "0,00"] in rows
    assert rows[-1] == ["Total", "", "3,50", "3,00", "0,00"]


def test_csv_summary_without_groups(client, report_data):
    rows = read_csv(client.get("/api/report.csv", params={"mode": "summary"}))
    assert rows == [["Hours", "Billable hours", "Amount"], ["Total", "4.50", "4.00", "0.00"]]


# --- Preferences and billing rounding ---


def set_prefs(client, **prefs):
    response = client.put("/api/preferences", json=prefs)
    assert response.status_code == 200, response.json()
    return response.json()


def test_preferences_default_save_and_validate(client):
    assert client.get("/api/preferences").json() == {
        "theme": "system", "date_format": "iso", "round_minutes": 0, "round_scope": "entry", "default_rate": 0,
        "currency": "EUR",
    }
    saved = set_prefs(client, theme="dark", date_format="locale", round_minutes=30, round_scope="day", currency="SEK")
    assert client.get("/api/preferences").json() == saved
    for bad in ({"theme": "pink"}, {"round_minutes": 7}, {"round_scope": "week"}, {"round_minutes": "30"}, {"default_rate": -1}, {"currency": "XYZ"}, {"currency": "eur"}):
        assert client.put("/api/preferences", json=bad).status_code == 400
    assert client.get("/api/preferences").json() == saved


def test_preferences_never_expose_secrets(client):
    text = client.get("/api/preferences").text
    assert "secret" not in text and "password" not in text


def test_billable_rounding_per_entry(client):
    project_id = add_project(client)
    # 10 min + 40 min in separate entries; one non-billable 5 min entry.
    add_entry(client, project_id, (ts(2026, 10, 12, 9), ts(2026, 10, 12, 9, 10)), description="Fix")
    add_entry(client, project_id, (ts(2026, 10, 12, 10), ts(2026, 10, 12, 10, 40)), description="Fix")
    add_entry(client, project_id, (ts(2026, 10, 12, 11), ts(2026, 10, 12, 11, 5)), billable=False)
    assert report(client)["total"] == {"seconds": 55 * 60, "billable_seconds": 50 * 60, "amount": 0}
    set_prefs(client, round_minutes=30)
    data = report(client, group="day")
    assert data["total"] == {"seconds": 55 * 60, "billable_seconds": 90 * 60, "amount": 0}
    assert data["groups"][0]["billable_seconds"] == 90 * 60
    set_prefs(client, round_minutes=30, round_scope="day")
    assert report(client)["total"]["billable_seconds"] == 60 * 60


def test_billable_rounding_per_project(client):
    website = add_project(client, "Acme", "Website")
    support = add_project(client, "Acme", "Support")
    # Website: 10 min on two days with different descriptions; Support: 5 min.
    add_entry(client, website, (ts(2026, 10, 12, 9), ts(2026, 10, 12, 9, 10)), description="Fix")
    add_entry(client, website, (ts(2026, 10, 13, 9), ts(2026, 10, 13, 9, 10)), description="Deploy")
    add_entry(client, support, (ts(2026, 10, 13, 10), ts(2026, 10, 13, 10, 5)))
    set_prefs(client, round_minutes=30, round_scope="day")
    assert report(client)["total"]["billable_seconds"] == 90 * 60
    set_prefs(client, round_minutes=30, round_scope="project")
    data = report(client, group="project")
    assert data["total"]["billable_seconds"] == 60 * 60
    assert sorted(g["billable_seconds"] for g in data["groups"]) == [30 * 60, 30 * 60]
    # Grouping by day rounds each day's part of a project on its own.
    days = report(client, group="day")
    assert [g["billable_seconds"] for g in days["groups"]] == [30 * 60, 60 * 60]
    assert days["total"]["billable_seconds"] == 90 * 60


def test_rounding_unit_is_split_by_report_groups(client):
    project_id = add_project(client)
    # 10 min in October and 10 min in November.
    add_entry(client, project_id, (ts(2026, 10, 30, 9), ts(2026, 10, 30, 9, 10)), description="A")
    add_entry(client, project_id, (ts(2026, 11, 2, 9), ts(2026, 11, 2, 9, 10)), description="B")
    set_prefs(client, round_minutes=30, round_scope="project")
    assert report(client, group="")["total"]["billable_seconds"] == 30 * 60
    data = report(client, group="month")
    assert [g["billable_seconds"] for g in data["groups"]] == [30 * 60, 30 * 60]
    assert data["total"]["billable_seconds"] == 60 * 60
    # Per description, each description on the project is rounded, however the report is grouped.
    set_prefs(client, round_minutes=30, round_scope="description")
    for group in ("", "project", "project,description"):
        assert report(client, group=group)["total"]["billable_seconds"] == 60 * 60, group
    set_prefs(client, round_minutes=30, round_scope="project")
    # Listing a project's descriptions bills no more than the project: the rounding goes on the first.
    for group in ("description", "project,description"):
        data = report(client, group=group)
        rows = data["groups"] if group == "description" else data["groups"][0]["children"]
        assert [g["billable_seconds"] for g in rows] == [20 * 60, 10 * 60], group
        assert data["total"]["billable_seconds"] == 30 * 60
    months = report(client, group="project,month,day,description")["groups"][0]["children"]
    assert [m["billable_seconds"] for m in months] == [30 * 60, 30 * 60]
    rows = read_csv(client.get("/api/report.csv", params={"tz": "Europe/Helsinki", "mode": "detail", "group": "month"}))
    assert [r[-2] for r in rows[1:]] == ["0.50", "0.50"]


def test_report_allows_four_group_levels(client):
    add_entry(client, add_project(client), (ts(2026, 10, 12, 9), ts(2026, 10, 12, 10)), description="Fix")
    data = report(client, group="customer,project,month,description")
    assert data["groups"][0]["children"][0]["children"][0]["children"][0]["label"] == "Fix"


def test_billable_rounding_counts_paused_entry_once(client):
    project_id = add_project(client)
    add_entry(
        client, project_id,
        (ts(2026, 10, 12, 9), ts(2026, 10, 12, 9, 10)),
        (ts(2026, 10, 12, 9, 20), ts(2026, 10, 12, 9, 35)),
    )
    set_prefs(client, round_minutes=15)
    assert report(client)["total"]["billable_seconds"] == 30 * 60
    rows = read_csv(client.get("/api/report.csv", params={"tz": "Europe/Helsinki", "mode": "detail"}))
    assert [r[-2] for r in rows[1:]] == ["0.25", "0.25"]  # Rounding goes on the first period.
    rows = read_csv(client.get("/api/report.csv", params={"tz": "Europe/Helsinki", "mode": "summary"}))
    assert rows[-1] == ["Total", "0.42", "0.50", "0.00"]


def test_rounding_day_scope_uses_report_time_zone(client):
    project_id = add_project(client)
    # 23:50 and 00:10 Helsinki time: two days there, but the same day in UTC.
    add_entry(client, project_id, (ts(2026, 10, 12, 23, 50), ts(2026, 10, 12, 23, 55)), description="On call")
    add_entry(client, project_id, (ts(2026, 10, 13, 0, 10), ts(2026, 10, 13, 0, 15)), description="On call")
    set_prefs(client, round_minutes=30, round_scope="day")
    assert report(client)["total"]["billable_seconds"] == 60 * 60
    assert report(client, tz="UTC")["total"]["billable_seconds"] == 30 * 60


def test_customer_rate_overrides_default(client):
    acme = add_project(client, "Acme", "Website")
    globex = add_project(client, "Globex", "Support")
    add_entry(client, acme, (ts(2026, 10, 12, 9), ts(2026, 10, 12, 10, 30)))
    add_entry(client, globex, (ts(2026, 10, 12, 11), ts(2026, 10, 12, 11, 10)))
    add_entry(client, globex, (ts(2026, 10, 12, 12), ts(2026, 10, 12, 13)), billable=False)
    customers = {c["name"]: c["id"] for c in client.get("/api/tree").json()["customers"]}
    response = client.patch(f"/api/customers/{customers['Globex']}", json={"hourly_rate": 120})
    assert response.json()["hourly_rate"] == 120
    set_prefs(client, default_rate=80, round_minutes=30)

    data = report(client, group="customer")
    # Acme: 1.5 h at the default 80; Globex: 10 min rounded up to 0.5 h at 120; non-billable is free.
    assert [(g["label"], g["amount"]) for g in data["groups"]] == [("Acme", 120), ("Globex", 60)]
    assert data["total"]["amount"] == 180
    rows = read_csv(client.get("/api/report.csv", params={"mode": "summary", "group": "customer"}))
    assert rows[-1] == ["Total", "2.67", "2.00", "180.00"]

    # Clearing the customer's rate goes back to the default.
    client.patch(f"/api/customers/{customers['Globex']}", json={"hourly_rate": None})
    assert report(client)["total"]["amount"] == 160


def test_customer_rate_changes_from_a_date(client, other, tmp_path):
    project_id = add_project(client)
    customer_id = client.get("/api/tree").json()["customers"][0]["id"]
    add_entry(client, project_id, (ts(2026, 12, 30, 9), ts(2026, 12, 30, 11)))   # 2 h in December
    add_entry(client, project_id, (ts(2026, 12, 31, 23), ts(2027, 1, 1, 1)))     # counts on 31 Dec
    add_entry(client, project_id, (ts(2027, 1, 1, 9), ts(2027, 1, 1, 10)))       # 1 h on 1 Jan
    add_entry(client, project_id, (ts(2027, 2, 1, 9), ts(2027, 2, 1, 10)))       # 1 h in February
    client.patch(f"/api/customers/{customer_id}", json={"hourly_rate": 100})

    def amount(**params):
        query = {"from": "2026-12-01", "to": "2027-02-28", "tz": "Europe/Helsinki", **params}
        return client.get("/api/report", params=query).json()["total"]["amount"]

    assert amount() == 600
    changed = client.patch(f"/api/customers/{customer_id}", json={"rates": [
        {"valid_from": "2027-02-01", "hourly_rate": 150}, {"valid_from": "2027-01-01", "hourly_rate": 120},
    ]}).json()
    assert changed["hourly_rate"] == 100
    assert changed["rates"] == [
        {"valid_from": "2027-01-01", "hourly_rate": 120}, {"valid_from": "2027-02-01", "hourly_rate": 150},
    ]
    assert client.get("/api/tree").json()["customers"][0]["rates"] == changed["rates"]
    # 4 h at 100, 1 h at 120, 1 h at 150; December alone is never repriced.
    assert amount() == 670
    assert amount(to="2026-12-31") == 400
    rows = read_csv(client.get("/api/report.csv", params={
        "mode": "summary", "group": "customer", "from": "2026-12-01", "to": "2027-02-28", "tz": "Europe/Helsinki",
    }))
    assert rows[-1][-1] == "670.00"

    # Rounding per project over the report: each rate's part is rounded on its own.
    add_entry(client, project_id, (ts(2027, 1, 2, 9), ts(2027, 1, 2, 9, 10)))    # 10 min at 120
    set_prefs(client, round_minutes=60, round_scope="project")
    # December 4 h; January 1 h 10 min -> 2 h at 120; February 1 h at 150.
    assert amount() == 400 + 240 + 150
    set_prefs(client, round_minutes=0)

    bad = [
        [{"valid_from": "2027-13-01", "hourly_rate": 1}], [{"valid_from": "1 Jan", "hourly_rate": 1}],
        [{"valid_from": "2027-01-01", "hourly_rate": -1}],
        [{"valid_from": "2027-01-01", "hourly_rate": 1}, {"valid_from": "2027-01-01", "hourly_rate": 2}],
    ]
    for rates in bad:
        assert client.patch(f"/api/customers/{customer_id}", json={"rates": rates}).status_code == 400
    assert client.patch(f"/api/projects/{project_id}", json={"rates": []}).status_code == 400
    assert other.patch(f"/api/customers/{customer_id}", json={"rates": []}).status_code == 400
    assert len(client.get("/api/tree").json()["customers"][0]["rates"]) == 2

    path = tmp_path / "export.db"
    path.write_bytes(client.get("/api/export.sqlite").content)
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT valid_from, hourly_rate FROM customer_rates ORDER BY 1").fetchall() == [
        ("2027-01-01", 120.0), ("2027-02-01", 150.0),
    ]
    conn.close()

    # An empty list removes the changes.
    client.patch(f"/api/customers/{customer_id}", json={"rates": []})
    assert amount() == 616.67


def test_hourly_rate_is_validated_and_customers_only(client):
    project_id = add_project(client)
    customer_id = client.get("/api/tree").json()["customers"][0]["id"]
    assert client.patch(f"/api/customers/{customer_id}", json={"hourly_rate": -5}).status_code == 400
    assert client.patch(f"/api/customers/{customer_id}", json={"hourly_rate": "90"}).status_code == 400
    assert client.patch(f"/api/projects/{project_id}", json={"hourly_rate": 90}).status_code == 400
    # Renaming leaves the rate alone.
    client.patch(f"/api/customers/{customer_id}", json={"hourly_rate": 95.5})
    renamed = client.patch(f"/api/customers/{customer_id}", json={"name": "Acme Oy"}).json()
    assert renamed["hourly_rate"] == 95.5


def test_customers_and_projects_have_colors(client, other):
    project_id = add_project(client)
    customer_id = client.get("/api/tree").json()["customers"][0]["id"]
    tree = client.get("/api/tree").json()
    assert tree["customers"][0]["color"] is None and tree["projects"][0]["color"] is None

    assert client.patch(f"/api/customers/{customer_id}", json={"color": "#1E88E5"}).json()["color"] == "#1e88e5"
    assert client.patch(f"/api/projects/{project_id}", json={"color": "#e53935"}).json()["color"] == "#e53935"
    tree = client.get("/api/tree").json()
    assert tree["customers"][0]["color"] == "#1e88e5" and tree["projects"][0]["color"] == "#e53935"
    # Other changes leave the color alone; null removes it.
    assert client.patch(f"/api/projects/{project_id}", json={"name": "Site"}).json()["color"] == "#e53935"
    assert client.patch(f"/api/projects/{project_id}", json={"color": None}).json()["color"] is None

    for bad in ("red", "#12345", "#1234567", "#ggg000", "1e88e5", 123):
        assert client.patch(f"/api/customers/{customer_id}", json={"color": bad}).status_code == 400
    assert other.patch(f"/api/customers/{customer_id}", json={"color": "#000000"}).status_code == 400


def test_project_entries_can_all_be_made_billable_or_not(client, other):
    project_id = add_project(client)
    other_project = add_project(client, project="Other project")
    add_entry(client, project_id, (ts(2026, 3, 2, 9), ts(2026, 3, 2, 10)))
    add_entry(client, project_id, (ts(2026, 3, 3, 9), ts(2026, 3, 3, 10)), billable=False)
    untouched = add_entry(client, other_project, (ts(2026, 3, 2, 9), ts(2026, 3, 2, 10)))

    def counts():
        project = next(p for p in client.get("/api/tree").json()["projects"] if p["id"] == project_id)
        return project["billable_entries"], project["non_billable_entries"]

    assert counts() == (1, 1)
    assert client.patch(f"/api/projects/{project_id}", json={"all_billable": False}).status_code == 200
    assert counts() == (0, 2)
    assert client.patch(f"/api/projects/{project_id}", json={"all_billable": True}).status_code == 200
    assert counts() == (2, 0)
    client.patch(f"/api/projects/{project_id}", json={"all_billable": False})
    entries = client.get("/api/entries").json()["entries"]
    assert next(e for e in entries if e["id"] == untouched["id"])["billable"] is True

    customer_id = client.get("/api/tree").json()["customers"][0]["id"]
    assert client.patch(f"/api/customers/{customer_id}", json={"all_billable": True}).status_code == 400
    assert other.patch(f"/api/projects/{project_id}", json={"all_billable": True}).status_code == 400
    assert counts() == (0, 2)


class FakeGitHubBoards:
    """Stands in for timelog.github_graphql: boards by (owner, number), read with token "ghp_good"."""

    def __init__(self):
        self.boards = {}
        self.calls = 0

    def item(self, board, item_id, number, title, state="OPEN", archived=False, repo="acme/site", status=None):
        self.boards.setdefault(board, []).append({
            "id": item_id,
            "isArchived": archived,
            "status": {"name": status} if status else None,
            "content": {"__typename": "Issue", "number": number, "title": title, "state": state,
                        "repository": {"nameWithOwner": repo}},
        })

    def __call__(self, token, query, variables=None):
        self.calls += 1
        if token != "ghp_good":
            raise timelog.GitHubError("GitHub did not accept the token.")
        # Read-only: Timelog never changes anything on GitHub.
        assert "mutation" not in query
        if "viewer" in query:
            return {"viewer": {"login": "someone"}}
        assert "organization(login" in query
        nodes = self.boards.get((variables["login"], variables["number"]))
        if nodes is None:
            return {"owner": {"projectV2": None}}
        # Two items per page, to go through paging.
        start = int(variables["after"] or 0)
        page = nodes[start:start + 2]
        more = start + 2 < len(nodes)
        options = [{"name": "Todo", "color": "GREEN"}, {"name": "In progress", "color": "YELLOW"}, {"name": "Done", "color": "PURPLE"}]
        return {"owner": {"projectV2": {"title": "Board", "statusField": {"options": options}, "items": {
            "pageInfo": {"hasNextPage": more, "endCursor": str(start + 2) if more else None},
            "nodes": page,
        }}}}


@pytest.fixture
def boards(monkeypatch):
    fake = FakeGitHubBoards()
    monkeypatch.setattr(timelog, "github_graphql", fake)
    return fake


def test_github_board_issues_become_projects(client, other, boards, clock):
    clock.value = ts(2026, 3, 2, 12)
    board = "https://github.com/orgs/acme/projects/3"
    boards.item(("acme", 3), "I1", 1, "Fix login")
    boards.item(("acme", 3), "I2", 2, "Old bug", state="CLOSED")
    boards.item(("acme", 3), "I3", 3, "Add export")
    boards.boards[("acme", 3)].append({"id": "D1", "isArchived": False, "content": {"__typename": "DraftIssue", "title": "Idea"}})
    boards.boards[("acme", 3)].append({"id": "P1", "isArchived": False, "content": {"__typename": "PullRequest"}})

    assert client.get("/api/github").json() == {"connected": False}
    assert client.put("/api/github/token", json={"token": "nope"}).status_code == 400
    assert client.put("/api/github/token", json={"token": "ghp_good"}).json() == {"connected": True, "login": "someone"}
    assert client.get("/api/github").json() == {"connected": True}

    add_project(client)  # Acme / Website, made by hand
    customer_id = client.get("/api/tree").json()["customers"][0]["id"]
    bad = client.patch(f"/api/customers/{customer_id}", json={"github_project": "https://github.com/acme/site"})
    assert bad.status_code == 400
    linked = client.patch(f"/api/customers/{customer_id}", json={"github_project": board + "/views/2?layout=table"})
    assert linked.json()["github_project"] == board
    assert other.post("/api/github/sync", json={"customer_id": customer_id}).status_code == 400

    result = client.post("/api/github/sync", json={}).json()
    assert result["errors"] == [] and result["changed"]
    assert result["synced"][0]["added"] == 3

    def projects():
        tree = client.get("/api/tree").json()
        return {p["name"]: (p["github_closed"], p["github_item"]) for p in tree["projects"]}

    assert projects() == {"Website": (0, None), "#1 Fix login": (0, "I1"), "#3 Add export": (0, "I3"), "Idea": (0, "D1")}

    # Within the interval nothing is read again, unless forced.
    calls = boards.calls
    assert client.post("/api/github/sync", json={}).json()["synced"] == []
    assert boards.calls == calls

    project_id = next(p["id"] for p in client.get("/api/tree").json()["projects"] if p["github_item"] == "I1")
    add_entry(client, project_id, (ts(2026, 3, 2, 9), ts(2026, 3, 2, 10)))
    nodes = boards.boards[("acme", 3)]
    nodes[0]["content"]["title"] = "Fix the login"
    nodes[0]["content"]["state"] = "CLOSED"
    nodes[1]["content"]["state"] = "OPEN"
    del nodes[2]  # Add export left the board
    clock.value += timelog.GITHUB_SYNC_INTERVAL
    result = client.post("/api/github/sync", json={}).json()
    assert result["synced"][0] == {"customer_id": customer_id, "customer": "Acme", "added": 1, "renamed": 1, "closed": 2, "reopened": 0, "moved": 0}
    assert projects() == {
        "Website": (0, None), "#1 Fix the login": (1, "I1"), "#2 Old bug": (0, "I2"),
        "#3 Add export": (1, "I3"), "Idea": (0, "D1"),
    }
    # The renamed, closed project keeps its logged time, is never archived, and stays in reports
    # without "Show archived"; it is only left out of what clients offer to start.
    assert client.get("/api/entries").json()["entries"][0]["project_id"] == project_id
    assert not any(p["archived"] for p in client.get("/api/tree").json()["projects"])
    report = client.get("/api/report", params={
        "start": "2026-03-01", "end": "2026-03-31", "tz": "Europe/Helsinki", "include_archived": "false",
        "group1": "project",
    }).json()
    assert report["total"]["seconds"] == 3600

    nodes[0]["content"]["state"] = "OPEN"
    result = client.post("/api/github/sync", json={"force": True}).json()
    assert result["synced"][0]["reopened"] == 1

    # Unlinking keeps the projects as ordinary, open ones.
    client.patch(f"/api/customers/{customer_id}", json={"github_project": None})
    assert set(projects().values()) == {(0, None)}
    assert client.post("/api/github/sync", json={"force": True}).json()["synced"] == []


def test_github_status_filter(client, boards):
    add_project(client)
    customer_id = client.get("/api/tree").json()["customers"][0]["id"]
    boards.item(("acme", 1), "I1", 1, "Planned", status="Todo")
    boards.item(("acme", 1), "I2", 2, "Doing", status="In progress")
    boards.item(("acme", 1), "I3", 3, "Unsorted")
    client.put("/api/github/token", json={"token": "ghp_good"})
    client.patch(f"/api/customers/{customer_id}", json={"github_project": "https://github.com/orgs/acme/projects/1"})
    client.post("/api/github/sync", json={})

    def state():
        tree = client.get("/api/tree").json()
        names = {p["name"]: p["github_closed"] for p in tree["projects"] if p["github_item"]}
        return tree["customers"][0], names

    customer, names = state()
    assert customer["github_status_options"] == ["Todo", "In progress", "Done"]
    assert customer["github_status_colors"] == {"Todo": "GREEN", "In progress": "YELLOW", "Done": "PURPLE"}
    assert customer["github_statuses"] is None
    assert names == {"#1 Planned": 0, "#2 Doing": 0, "#3 Unsorted": 0}

    # Only "In progress": the others count as closed, on the next sync.
    changed = client.patch(f"/api/customers/{customer_id}", json={"github_statuses": ["In progress"]}).json()
    assert changed["github_statuses"] == ["In progress"]
    client.post("/api/github/sync", json={})
    assert state()[1] == {"#1 Planned": 1, "#2 Doing": 0, "#3 Unsorted": 1}

    # Each project shows its item's status, and follows it when the item moves on the board.
    statuses = lambda: {p["name"]: p["github_status"] for p in client.get("/api/tree").json()["projects"] if p["github_item"]}
    assert statuses() == {"#1 Planned": "Todo", "#2 Doing": "In progress", "#3 Unsorted": None}
    boards.boards[("acme", 1)][0]["status"] = {"name": "In progress"}
    moved = client.post("/api/github/sync", json={"force": True}).json()
    assert moved["synced"][0]["moved"] == 1 and moved["synced"][0]["reopened"] == 1 and moved["changed"]
    assert statuses()["#1 Planned"] == "In progress"
    boards.boards[("acme", 1)][0]["status"] = {"name": "Todo"}
    client.post("/api/github/sync", json={"force": True})

    # "" stands for items without a status.
    client.patch(f"/api/customers/{customer_id}", json={"github_statuses": ["In progress", ""]})
    client.post("/api/github/sync", json={})
    assert state()[1] == {"#1 Planned": 1, "#2 Doing": 0, "#3 Unsorted": 0}

    # An empty list goes back to every item.
    client.patch(f"/api/customers/{customer_id}", json={"github_statuses": []})
    assert state()[0]["github_statuses"] is None
    client.post("/api/github/sync", json={})
    assert set(state()[1].values()) == {0}

    project_id = client.get("/api/tree").json()["projects"][0]["id"]
    assert client.patch(f"/api/projects/{project_id}", json={"github_statuses": ["Todo"]}).status_code == 400


def test_github_sync_reports_problems(client, boards):
    add_project(client)
    customer_id = client.get("/api/tree").json()["customers"][0]["id"]
    client.patch(f"/api/customers/{customer_id}", json={"github_project": "https://github.com/orgs/acme/projects/9"})
    # No token yet.
    assert client.post("/api/github/sync", json={}).status_code == 400
    client.put("/api/github/token", json={"token": "ghp_good"})
    result = client.post("/api/github/sync", json={}).json()
    assert result["synced"] == [] and "did not find the board" in result["errors"][0]["error"]
    project_id = add_project(client, project="Other")
    assert client.patch(f"/api/projects/{project_id}", json={"github_project": None}).status_code == 400


def test_github_names_never_clash(client, boards):
    add_project(client, project="#1 Fix login")
    customer_id = client.get("/api/tree").json()["customers"][0]["id"]
    boards.item(("acme", 1), "I1", 1, "Fix login")
    boards.item(("acme", 1), "I2", 1, "Fix login", repo="acme/app")
    client.put("/api/github/token", json={"token": "ghp_good"})
    client.patch(f"/api/customers/{customer_id}", json={"github_project": "https://github.com/orgs/acme/projects/1"})
    client.post("/api/github/sync", json={})
    names = sorted(p["name"] for p in client.get("/api/tree").json()["projects"])
    assert names == ["#1 Fix login", "#1 Fix login (acme/app)", "#1 Fix login (acme/site)"]


def test_github_token_is_not_exported(client, boards, tmp_path):
    client.put("/api/github/token", json={"token": "ghp_good"})
    content = client.get("/api/export.sqlite").content
    path = tmp_path / "export.db"
    path.write_bytes(content)
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT github_token FROM users").fetchone()[0] is None
    conn.close()


def test_old_tables_get_color_columns(tmp_path):
    path = str(tmp_path / "old.db")
    conn = timelog.init_db(path)
    conn.execute("ALTER TABLE customers DROP COLUMN color")
    conn.execute("ALTER TABLE projects DROP COLUMN color")
    user_id = timelog.add_user(conn, "me@example.com")
    conn.execute("INSERT INTO customers (user_id, name) VALUES (?, 'Acme')", (user_id,))
    conn.commit()
    conn.close()
    conn = timelog.init_db(path)
    assert "color" in timelog.table_columns(conn, "customers") and "color" in timelog.table_columns(conn, "projects")
    assert tuple(conn.execute("SELECT name, color FROM customers").fetchone()) == ("Acme", None)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE customers SET color = 'blue'")
    conn.close()


# --- Migration ---


def test_tasks_are_migrated_into_descriptions(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            archived INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE projects (id INTEGER PRIMARY KEY,
            customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
            name TEXT NOT NULL COLLATE NOCASE, archived INTEGER NOT NULL DEFAULT 0, UNIQUE (customer_id, name));
        CREATE TABLE tasks (id INTEGER PRIMARY KEY,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            name TEXT NOT NULL COLLATE NOCASE, archived INTEGER NOT NULL DEFAULT 0, UNIQUE (project_id, name));
        CREATE TABLE entries (id INTEGER PRIMARY KEY,
            task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
            description TEXT NOT NULL DEFAULT '', billable INTEGER NOT NULL DEFAULT 1,
            state TEXT NOT NULL DEFAULT 'stopped' CHECK (state IN ('running', 'paused', 'stopped')));
        CREATE UNIQUE INDEX one_active_entry ON entries (state != 'stopped') WHERE state != 'stopped';
        CREATE TABLE segments (id INTEGER PRIMARY KEY,
            entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
            start_ts INTEGER NOT NULL, end_ts INTEGER, CHECK (end_ts IS NULL OR end_ts > start_ts));
        INSERT INTO customers VALUES (1, 'Acme', 0);
        INSERT INTO projects VALUES (2, 1, 'Website', 0);
        INSERT INTO tasks VALUES (3, 2, 'Design', 0);
        INSERT INTO entries VALUES (4, 3, '', 1, 'stopped'), (5, 3, 'Logo', 0, 'running');
        INSERT INTO segments VALUES (6, 4, 1800000000, 1800000600), (7, 5, 1800001000, NULL);
        """
    )
    conn.close()

    conn = timelog.init_db(str(path))
    assert [tuple(r) for r in conn.execute("SELECT * FROM entries ORDER BY id")] == [
        (4, 1, 2, "Design", 1, "stopped", None),
        (5, 1, 2, "Design: Logo", 0, "running", None),
    ]
    assert conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0] == 2
    assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'tasks'").fetchone() is None
    assert conn.execute("SELECT hourly_rate FROM customers").fetchone()[0] is None
    # Constraints still hold on the rebuilt table.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO entries (user_id, project_id, state) VALUES (1, 2, 'paused')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM projects WHERE id = 2")
    conn.execute("DELETE FROM entries WHERE id = 4")
    assert conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0] == 1
    conn.close()
    # Running it again is harmless.
    timelog.init_db(str(path)).close()


# --- Command line ---


def test_backup_command(tmp_path, monkeypatch, capsys):
    source = tmp_path / "source.db"
    monkeypatch.setenv("TIMELOG_DB", str(source))
    conn = timelog.init_db(str(source))
    user_id = timelog.add_user(conn, "me@example.com")
    conn.execute("INSERT INTO customers (user_id, name) VALUES (?, 'Acme')", (user_id,))
    conn.close()
    destination = tmp_path / "backup.db"
    timelog.cli(["backup", str(destination)])
    copy = sqlite3.connect(destination)
    assert copy.execute("SELECT name FROM customers").fetchall() == [("Acme",)]
    copy.close()


def test_user_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TIMELOG_DB", str(tmp_path / "users.db"))
    timelog.cli(["add-user", " me@example.com "])
    timelog.cli(["add-user", "you@example.com"])
    timelog.cli(["disable-user", "you@example.com"])
    timelog.cli(["set-email", "ME@example.com", "fredrik@example.com"])
    capsys.readouterr()
    timelog.cli(["list-users"])
    assert capsys.readouterr().out.splitlines() == ["fredrik@example.com", "you@example.com (disabled)"]
    for bad in (["add-user", "you@example.com"], ["add-user", "not an email"], ["disable-user", "nobody@example.com"],
                ["set-email", "you@example.com", "fredrik@example.com"], ["set-password"], []):
        with pytest.raises(SystemExit):
            timelog.cli(bad)


def test_single_user_database_moves_to_first_user(tmp_path, monkeypatch, github):
    """The shape before users: global customers, entries without an owner, one password."""
    path = tmp_path / "single.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            archived INTEGER NOT NULL DEFAULT 0,
            hourly_rate REAL CHECK (hourly_rate IS NULL OR hourly_rate >= 0));
        CREATE TABLE projects (id INTEGER PRIMARY KEY,
            customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
            name TEXT NOT NULL COLLATE NOCASE, archived INTEGER NOT NULL DEFAULT 0, UNIQUE (customer_id, name));
        CREATE TABLE entries (id INTEGER PRIMARY KEY,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
            description TEXT NOT NULL DEFAULT '', billable INTEGER NOT NULL DEFAULT 1,
            state TEXT NOT NULL DEFAULT 'stopped' CHECK (state IN ('running', 'paused', 'stopped')));
        CREATE UNIQUE INDEX one_active_entry ON entries (state != 'stopped') WHERE state != 'stopped';
        CREATE TABLE segments (id INTEGER PRIMARY KEY,
            entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
            start_ts INTEGER NOT NULL, end_ts INTEGER, CHECK (end_ts IS NULL OR end_ts > start_ts));
        INSERT INTO settings VALUES ('secret_key', 'abc'), ('password_hash', 'salt$digest'),
            ('preferences', '{"currency": "SEK", "round_minutes": 30}');
        INSERT INTO customers VALUES (1, 'Acme', 0, 120.0);
        INSERT INTO projects VALUES (2, 1, 'Website', 0);
        INSERT INTO entries VALUES (4, 2, 'Fix', 1, 'stopped'), (5, 2, 'Logo', 0, 'running');
        INSERT INTO segments VALUES (6, 4, 1800000000, 1800000600), (7, 5, 1800001000, NULL);
        """
    )
    conn.close()

    conn = timelog.init_db(str(path))
    assert [tuple(r) for r in conn.execute("SELECT id, email, github_id FROM users")] == [(1, timelog.FIRST_USER_EMAIL, None)]
    assert timelog.read_preferences(conn, 1).currency == "SEK"
    assert [tuple(r) for r in conn.execute("SELECT * FROM customers")] == [(1, 1, "Acme", 0, 120.0, None, None, None, None, None, None)]
    assert [tuple(r) for r in conn.execute("SELECT id, user_id, state FROM entries ORDER BY id")] == [
        (4, 1, "stopped"), (5, 1, "running"),
    ]
    assert conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0] == 2
    assert timelog.get_setting(conn, "password_hash") is None and timelog.get_setting(conn, "secret_key") == "abc"
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO entries (user_id, project_id, state) VALUES (1, 2, 'paused')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM projects WHERE id = 2")
    conn.close()
    timelog.init_db(str(path)).close()  # Running it again is harmless.

    # The owner gets their real email and signs in to their old data.
    monkeypatch.setenv("TIMELOG_DB", str(path))
    timelog.cli(["set-email", timelog.FIRST_USER_EMAIL, "me@example.com"])
    client = make_client(path, monkeypatch, users=())
    assert sign_in(client).headers["location"] == "/"
    assert client.get("/api/tree").json()["customers"][0]["name"] == "Acme"
    assert client.get("/api/timer").json()["active"]["description"] == "Logo"
    assert client.get("/api/preferences").json()["round_minutes"] == 30


def test_api_key_shows_running_timer(client, other, clock):
    assert client.get("/api/api-key").json() == {"exists": False}
    key = client.post("/api/api-key").json()["key"]
    assert key.startswith("tl_") and client.get("/api/api-key").json() == {"exists": True}

    outsider = TestClient(client.app)  # No session cookie: only the key counts.

    def public(token=key, header=None):
        headers = {"Authorization": header or f"Bearer {token}"}
        return outsider.get("/api/v1/timer", headers=headers)

    t = clock.value
    assert public().json() == {"running": False, "entry": None, "now": timelog.iso_utc(t)}
    project_id = add_project(client, "Acme", "Website")
    client.post("/api/timer/start", json={"project_id": project_id, "description": "Fix bug"})
    clock.value = t + 3725
    entry = public().json()["entry"]
    assert public().json()["running"] is True
    assert entry == {
        "state": "running",
        "description": "Fix bug",
        "project": "Website",
        "customer": "Acme",
        "billable": True,
        "started_at": timelog.iso_utc(t),
        "running_since": timelog.iso_utc(t),
        "elapsed_seconds": 3725,
        "elapsed": "1:02:05",
    }
    client.post("/api/timer/pause")
    clock.value = t + 5000
    paused = public().json()
    assert paused["running"] is False
    assert paused["entry"]["state"] == "paused" and paused["entry"]["running_since"] is None
    assert paused["entry"]["elapsed_seconds"] == 3725

    # Other users' keys see their own timer; wrong or missing keys get 401.
    other_key = other.post("/api/api-key").json()["key"]
    assert public(other_key).json()["entry"] is None
    for header in ("Bearer tl_wrong", "Bearer ", f"Basic {key}", "nothing"):
        response = public(header=header)
        assert response.status_code == 401 and response.headers["www-authenticate"] == "Bearer"
    # The key is stored only as a hash.
    assert key not in str(client.get("/api/export.sqlite").content)

    # A new key replaces the old one; removing it ends access.
    new_key = client.post("/api/api-key").json()["key"]
    assert public().status_code == 401 and public(new_key).status_code == 200
    client.delete("/api/api-key")
    assert public(new_key).status_code == 401
    assert client.get("/api/api-key").json() == {"exists": False}


def test_api_key_stops_working_for_disabled_users(client, tmp_path, monkeypatch):
    key = client.post("/api/api-key").json()["key"]
    monkeypatch.setenv("TIMELOG_DB", str(tmp_path / "test.db"))
    timelog.cli(["disable-user", "me@example.com"])
    anon = TestClient(client.app)
    assert anon.get("/api/v1/timer", headers={"Authorization": f"Bearer {key}"}).status_code == 401


def test_api_key_routes_need_sign_in(anon):
    assert anon.get("/api/api-key").status_code == 401
    assert anon.post("/api/api-key").status_code == 401


def test_users_table_gets_api_key_column(tmp_path):
    path = str(tmp_path / "old.db")
    conn = timelog.init_db(path)
    conn.execute("DROP INDEX users_api_key")
    conn.execute("ALTER TABLE users DROP COLUMN api_key_hash")
    timelog.add_user(conn, "me@example.com")
    conn.commit()
    conn.close()
    conn = timelog.init_db(path)
    assert "api_key_hash" in timelog.table_columns(conn, "users")
    assert [tuple(row) for row in conn.execute("SELECT email, api_key_hash FROM users")] == [("me@example.com", None)]
    conn.close()


def test_environment_label(tmp_path, monkeypatch, github):
    monkeypatch.setenv("TIMELOG_ENVIRONMENT", "Staging")
    client = make_client(tmp_path / "staging.db", monkeypatch)
    page = client.get("/login").text
    assert 'class="env-badge">Staging<' in page and "<title>Log in · Timelog Staging</title>" in page
    sign_in(client)
    assert client.get("/api/me").json() == {"email": "me@example.com", "environment": "Staging"}


def read_events(response, count):
    """The first `count` timer events of a server-sent event stream, as parsed JSON."""
    events = []
    for line in response.iter_lines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
            if len(events) == count:
                break
    return events


def later(action, delay=0.3):
    thread = threading.Thread(target=lambda: (time.sleep(delay), action()), daemon=True)
    thread.start()
    return thread


def test_timer_stream_sends_changes(client, tmp_path, monkeypatch):
    monkeypatch.setattr(timelog, "STREAM_KEEPALIVE", 0.2)
    project_id = add_project(client)
    helper = TestClient(client.app, cookies=client.cookies)
    with client.stream("GET", "/api/timer/stream") as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        later(lambda: helper.post("/api/timer/start", json={"project_id": project_id, "description": "Live"}))
        first, second = read_events(response, 2)
    assert first["active"] is None
    assert second["active"]["description"] == "Live" and second["active"]["state"] == "running"

    # Logging the user out everywhere ends the stream.
    monkeypatch.setenv("TIMELOG_DB", str(tmp_path / "test.db"))
    with client.stream("GET", "/api/timer/stream") as response:
        later(lambda: timelog.cli(["logout-user", "me@example.com"]))
        lines = list(response.iter_lines())
    assert sum(line.startswith("data: ") for line in lines) == 1


def test_public_timer_stream(client, monkeypatch):
    monkeypatch.setattr(timelog, "STREAM_KEEPALIVE", 0.2)
    project_id = add_project(client, "Acme", "Website")
    key = client.post("/api/api-key").json()["key"]
    outsider = TestClient(client.app)
    assert outsider.get("/api/v1/timer/stream", headers={"Authorization": "Bearer tl_wrong"}).status_code == 401

    with outsider.stream("GET", "/api/v1/timer/stream", headers={"Authorization": f"Bearer {key}"}) as response:
        later(lambda: client.post("/api/timer/start", json={"project_id": project_id}))
        later(lambda: client.post("/api/timer/pause"), delay=0.6)
        later(lambda: client.delete("/api/api-key"), delay=0.9)  # Ends the stream.
        lines = list(response.iter_lines())
    events = [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
    assert [e["entry"] and e["entry"]["state"] for e in events] == [None, "running", "paused"]
    assert events[1]["entry"]["project"] == "Website" and events[1]["entry"]["customer"] == "Acme"


def test_api_key_controls_timer(client, other, clock):
    key = client.post("/api/api-key").json()["key"]
    outsider = TestClient(client.app)
    auth = {"Authorization": f"Bearer {key}"}

    def act(action, headers=auth):
        return outsider.post(f"/api/v1/timer/{action}", headers=headers)

    for action in ("pause", "resume", "stop"):
        response = act(action)
        assert response.status_code == 409 and "nothing to" in response.json()["error"]
        assert act(action, {"Authorization": "Bearer tl_wrong"}).status_code == 401

    project_id = add_project(client, "Acme", "Website")
    t = clock.value
    client.post("/api/timer/start", json={"project_id": project_id, "description": "Fix bug"})
    other_project = add_project(other, "Other", "Theirs")
    other.post("/api/timer/start", json={"project_id": other_project})

    clock.value = t + 600
    paused = act("pause").json()
    assert paused["running"] is False and paused["entry"]["state"] == "paused"
    assert paused["entry"]["elapsed_seconds"] == 600
    assert act("pause").status_code == 409
    assert client.get("/api/timer").json()["active"]["state"] == "paused"

    clock.value = t + 900
    resumed = act("resume").json()
    assert resumed["running"] is True and resumed["entry"]["running_since"] == timelog.iso_utc(t + 900)
    assert act("resume").status_code == 409

    clock.value = t + 1000
    assert act("stop").json() == {"running": False, "entry": None, "now": timelog.iso_utc(t + 1000)}
    entry = client.get("/api/entries").json()["entries"][0]
    assert entry["state"] == "stopped"
    assert entry["segments"] == [{"start": t, "end": t + 600}, {"start": t + 900, "end": t + 1000}]
    # Only the key's owner's timer changes.
    assert other.get("/api/timer").json()["active"]["state"] == "running"


def test_api_key_starts_recent_tasks(client, other, clock):
    key = client.post("/api/api-key").json()["key"]
    outsider = TestClient(client.app)
    auth = {"Authorization": f"Bearer {key}"}
    wrong = {"Authorization": "Bearer tl_wrong"}
    website = add_project(client, "Acme", "Website")
    shop = add_project(client, "Acme", "Shop")
    old = add_project(client, "Gone", "Old")
    t = clock.value - 86400
    add_entry(client, website, (t, t + 60), description="Fix bug", billable=True)
    add_entry(client, shop, (t + 100, t + 160), description="Fix bug")
    add_entry(client, website, (t + 200, t + 260), description="Fix bug", billable=False)
    add_entry(client, website, (t + 300, t + 360))
    add_entry(client, old, (t + 400, t + 460), description="Archived work")
    gone = [c for c in client.get("/api/tree").json()["customers"] if c["name"] == "Gone"][0]
    client.patch(f"/api/customers/{gone['id']}", json={"archived": True})
    other_project = add_project(other, "Other", "Theirs")
    add_entry(other, other_project, (t + 500, t + 560), description="Not mine")

    assert outsider.get("/api/v1/recent", headers=wrong).status_code == 401
    fields = ("description", "project_id", "project", "customer", "billable", "last_used")
    recent = [{k: r[k] for k in fields} for r in outsider.get("/api/v1/recent", headers=auth).json()]
    # Newest first, one row per description and project, the latest billable flag,
    # no archived customers or projects and nothing of other users.
    assert recent == [
        {"description": "", "project_id": website, "project": "Website", "customer": "Acme",
         "billable": True, "last_used": timelog.iso_utc(t + 300)},
        {"description": "Fix bug", "project_id": website, "project": "Website", "customer": "Acme",
         "billable": False, "last_used": timelog.iso_utc(t + 200)},
        {"description": "Fix bug", "project_id": shop, "project": "Shop", "customer": "Acme",
         "billable": True, "last_used": timelog.iso_utc(t + 100)},
    ]
    assert len(outsider.get("/api/v1/recent?limit=1", headers=auth).json()) == 1

    def start(body, headers=auth):
        return outsider.post("/api/v1/timer/start", headers=headers, json=body)

    assert start({"project_id": website}, wrong).status_code == 401
    assert start({"project_id": other_project}).status_code == 400
    started = start({"project_id": shop, "description": "Fix bug", "billable": False}).json()
    assert started["running"] is True
    assert started["entry"]["description"] == "Fix bug" and started["entry"]["project"] == "Shop"
    assert started["entry"]["billable"] is False

    # Starting another task stops the current one.
    clock.value += 120
    start({"project_id": website, "description": "Review"})
    assert client.get("/api/timer").json()["active"]["description"] == "Review"
    entry = client.get("/api/entries").json()["entries"][0]
    assert entry["description"] == "Fix bug" and entry["state"] == "stopped"
    assert other.get("/api/timer").json()["active"] is None


def test_recent_tasks_have_daily_and_monthly_totals(client, clock):
    # The clock is 2026-10-15 09:00 in Helsinki.
    key = client.post("/api/api-key").json()["key"]
    auth = {"Authorization": f"Bearer {key}"}
    website = add_project(client, "Acme", "Website")
    add_entry(client, website, (ts(2026, 9, 30, 10), ts(2026, 9, 30, 12)), description="Fix")
    add_entry(client, website, (ts(2026, 10, 1, 8), ts(2026, 10, 1, 9)), description="Fix")
    add_entry(client, website, (ts(2026, 10, 15, 7), ts(2026, 10, 15, 7, 30)), description="Fix")
    # Just before midnight UTC, so it is today in Helsinki but yesterday in UTC.
    add_entry(client, website, (ts(2026, 10, 15, 1), ts(2026, 10, 15, 1, 15)), description="Fix")
    client.post("/api/timer/start", json={"project_id": website, "description": "Fix"})
    clock.value += 600  # running for ten minutes

    def totals(tz):
        row = TestClient(client.app).get(f"/api/v1/recent?tz={tz}", headers=auth).json()[0]
        return row["today_seconds"], row["month_seconds"]

    today = 30 * 60 + 15 * 60 + 600
    assert totals("Europe/Helsinki") == (today, today + 3600)
    assert totals("UTC") == (30 * 60 + 600, today + 3600)
    assert TestClient(client.app).get("/api/v1/recent?tz=Nowhere", headers=auth).status_code == 400


def test_api_timer_change_reaches_app_streams(client, monkeypatch):
    monkeypatch.setattr(timelog, "STREAM_KEEPALIVE", 0.2)
    project_id = add_project(client, "Acme", "Website")
    key = client.post("/api/api-key").json()["key"]
    client.post("/api/timer/start", json={"project_id": project_id})
    outsider = TestClient(client.app)
    auth = {"Authorization": f"Bearer {key}"}

    with outsider.stream("GET", "/api/v1/timer/stream", headers=auth) as response:
        later(lambda: outsider.post("/api/v1/timer/pause", headers=auth))
        later(lambda: client.delete("/api/api-key"), delay=0.6)
        lines = list(response.iter_lines())
    events = [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
    assert [e["entry"]["state"] for e in events] == ["running", "paused"]


def test_version_and_history(client, tmp_path, monkeypatch):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "# Changelog\n\nIntro text.\n\n## 2026.11.14.2 (2026-11-14)\n\n- Fix the thing\n\n"
        "## 2026.11.14 (2026-11-14)\n\n- First thing\n- Second thing\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(timelog, "CHANGELOG_PATH", changelog)
    monkeypatch.setenv("TIMELOG_VERSION", "2026.11.14")
    assert client.get("/api/version").json() == {
        "version": "2026.11.14",
        "history": [
            {"version": "2026.11.14.2", "date": "2026-11-14", "changes": ["Fix the thing"]},
            {"version": "2026.11.14", "date": "2026-11-14", "changes": ["First thing", "Second thing"]},
        ],
    }
    changelog.unlink()
    monkeypatch.delenv("TIMELOG_VERSION")
    assert client.get("/api/version").json() == {"version": "unknown", "history": []}


def test_version_needs_sign_in(anon):
    assert anon.get("/api/version").status_code == 401
