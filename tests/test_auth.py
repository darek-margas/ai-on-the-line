# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Darek Margas. See NOTICE.
"""TokenAuth in front of a stand-in app (no PBX, no MCP)."""

from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from phone_agent.auth import COOKIE, TokenAuth

TOKEN = "s3cret-token"


def client() -> TestClient:
    inner = Starlette(routes=[Route("/{path:path}", lambda r: PlainTextResponse("ok"), methods=["GET", "POST"])])
    return TestClient(TokenAuth(inner, TOKEN), follow_redirects=False)


def test_rejects_missing_and_wrong_tokens():
    c = client()
    assert c.post("/mcp").status_code == 401
    assert c.post("/mcp", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert c.post("/mcp").headers["www-authenticate"] == "Bearer"


def test_accepts_bearer_token():
    r = client().post("/mcp", headers={"Authorization": f"Bearer {TOKEN}"})
    assert (r.status_code, r.text) == (200, "ok")


def test_browser_is_sent_to_login_and_back():
    c = client()
    r = c.get("/calls/abc", headers={"Accept": "text/html"})
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/calls/abc"
    assert c.get("/login?next=/calls/abc").status_code == 200

    wrong = c.post("/login?next=/calls/abc", data={"token": "nope"})
    assert wrong.status_code == 401 and COOKIE not in wrong.cookies

    r = c.post("/login?next=/calls/abc", data={"token": TOKEN})
    assert r.status_code == 303 and r.headers["location"] == "/calls/abc"
    assert "HttpOnly" in r.headers["set-cookie"]
    assert c.get("/calls/abc").text == "ok"  # the cookie now works


def test_sign_out_clears_the_cookie():
    c = client()
    c.post("/login", data={"token": TOKEN})
    assert c.get("/calls/abc").status_code == 200
    r = c.get("/logout")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert "Max-Age=0" in r.headers["set-cookie"]
    assert c.get("/calls/abc", headers={"Accept": "text/html"}).status_code == 303  # back to the sign-in


def test_login_never_redirects_off_site():
    r = client().post("/login?next=//evil.example/x", data={"token": TOKEN})
    assert r.headers["location"] == "/"


def test_login_refuses_a_body_far_larger_than_a_token():
    c = client()
    big = c.post("/login", data={"token": "x" * 20000})
    assert big.status_code == 413 and COOKIE not in big.cookies
    assert c.post("/login", data={"token": TOKEN}).status_code == 303  # an ordinary sign-in still works
