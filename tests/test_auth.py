"""search_server.py: Google sign-in + allow-list on /api/search."""
from __future__ import annotations

import sqlite3
import time

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

import build_search  # noqa: E402
from server import search_server as srv  # noqa: E402

CLIENT_ID = "test-client-id.apps.googleusercontent.com"


def fake_verify(token: str) -> dict:
    """Tokens look like 'tok:<email>[:unverified][:expired]'."""
    parts = token.split(":")
    if parts[0] != "tok" or "expired" in parts:
        raise ValueError("bad token")
    return {
        "email": parts[1],
        "email_verified": "unverified" not in parts,
        "exp": time.time() + 3600,
        "aud": CLIENT_ID,
    }


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "search.sqlite"
    con = sqlite3.connect(str(db))
    con.executescript(build_search.SCHEMA_SQL)
    con.executescript(build_search.UPDATE_TRIGGER_SQL)
    con.execute(
        "INSERT INTO docs (drive_id, relpath, folder, filename, title, body, body_chars) "
        "VALUES ('id1', 'LibA/x.pdf', 'LibA', 'x.pdf', 'Zebrafish Studies', "
        "'the mantra of zebrafish studies', 31)")
    con.commit()
    con.close()

    allowed = tmp_path / "allowed_emails.txt"
    allowed.write_text("# 도서관 공유 대상\nMember@Example.com\n\nother@example.com  # 동료\n",
                       encoding="utf-8")

    monkeypatch.setattr(srv, "SEARCH_DB", db)
    monkeypatch.setattr(srv, "ALLOWED_EMAILS_FILE", allowed)
    monkeypatch.setattr(srv, "GOOGLE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(srv, "AUTH_MODE", "google")
    monkeypatch.setattr(srv, "verify_google_token", fake_verify)
    monkeypatch.setattr(srv, "_allowed_cache", (-1.0, frozenset()))
    srv._token_cache.clear()
    c = TestClient(srv.app)
    c.allowed_file = allowed
    return c


def bearer(email, *flags):
    return {"Authorization": "Bearer " + ":".join(["tok", email, *flags])}


def test_no_token_is_401(client):
    r = client.get("/api/search", params={"q": "zebrafish"})
    assert r.status_code == 401
    assert "hits" not in r.text


def test_garbage_and_expired_tokens_are_401(client):
    assert client.get("/api/search", params={"q": "zebrafish"},
                      headers={"Authorization": "Bearer nonsense"}).status_code == 401
    assert client.get("/api/search", params={"q": "zebrafish"},
                      headers=bearer("member@example.com", "expired")).status_code == 401
    assert client.get("/api/search", params={"q": "zebrafish"},
                      headers={"Authorization": "Basic abc"}).status_code == 401


def test_signed_in_but_not_on_the_list_is_403(client):
    r = client.get("/api/search", params={"q": "zebrafish"},
                   headers=bearer("stranger@example.com"))
    assert r.status_code == 403
    assert "hits" not in r.text


def test_unverified_email_is_rejected(client):
    r = client.get("/api/search", params={"q": "zebrafish"},
                   headers=bearer("member@example.com", "unverified"))
    assert r.status_code == 401


def test_allowed_member_gets_results_case_insensitive(client):
    r = client.get("/api/search", params={"q": "zebrafish"},
                   headers=bearer("MEMBER@example.com"))
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 1
    assert body["hits"][0]["view_url"] == "https://drive.google.com/file/d/id1/view"


def test_allow_list_changes_apply_without_restart(client):
    h = bearer("newcomer@example.com")
    assert client.get("/api/search", params={"q": "zebrafish"}, headers=h).status_code == 403
    time.sleep(0.02)
    client.allowed_file.write_text("newcomer@example.com\n", encoding="utf-8")
    assert client.get("/api/search", params={"q": "zebrafish"}, headers=h).status_code == 200
    # ...and removal locks the earlier member out even though their token is cached.
    assert client.get("/api/search", params={"q": "zebrafish"},
                      headers=bearer("member@example.com")).status_code == 403


def test_unconfigured_server_fails_closed(client, monkeypatch):
    monkeypatch.setattr(srv, "GOOGLE_CLIENT_ID", "")
    r = client.get("/api/search", params={"q": "zebrafish"},
                   headers=bearer("member@example.com"))
    assert r.status_code == 503

    monkeypatch.setattr(srv, "GOOGLE_CLIENT_ID", CLIENT_ID)
    client.allowed_file.unlink()
    r = client.get("/api/search", params={"q": "zebrafish"},
                   headers=bearer("member@example.com"))
    assert r.status_code == 503


def test_health_is_public_but_leaks_no_stats(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "auth": "google", "client_id": CLIENT_ID}
    assert client.get("/api/stats").status_code == 401
    assert client.get("/api/stats",
                      headers=bearer("member@example.com")).json()["docs"] == 1


def test_auth_off_mode_for_local_development(client, monkeypatch):
    monkeypatch.setattr(srv, "AUTH_MODE", "off")
    assert client.get("/api/search", params={"q": "zebrafish"}).status_code == 200
    assert client.get("/api/health").json()["auth"] == "off"


def test_cors_preflight_allows_authorization_from_pages(client):
    r = client.options("/api/search", headers={
        "Origin": "https://naspatterns.github.io",
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization",
    })
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "https://naspatterns.github.io"
    assert "authorization" in r.headers["access-control-allow-headers"].lower()

    r = client.options("/api/search", headers={
        "Origin": "https://evil.example",
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization",
    })
    assert "access-control-allow-origin" not in r.headers
