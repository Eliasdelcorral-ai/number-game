import base64
import json
import time
import uuid
from dataclasses import replace
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app import auth, main


def _email() -> str:
    return f"u{uuid.uuid4().hex[:10]}@example.com"


def _client() -> TestClient:
    return TestClient(main.app, follow_redirects=False)


def _signup(c: TestClient, email: str, password: str = "correct horse", adult: str = "yes", next: str = "/"):
    return c.post("/signup", data={"email": email, "password": password, "adult": adult, "next": next, "name": "Pat"})


@pytest.fixture()
def admin_is(monkeypatch):
    def set_admin(email: str):
        monkeypatch.setattr(auth, "settings", replace(auth.settings, admin_emails=email))
    return set_admin


def test_password_hash_roundtrip():
    h = auth.hash_password("s3cret-pass")
    assert h.startswith("scrypt$") and "s3cret" not in h
    assert auth.check_password("s3cret-pass", h) and not auth.check_password("wrong", h)


def test_signed_out_people_go_to_sign_in():
    c = _client()
    assert c.get("/").headers["location"] == "/login"
    r = c.get("/record?x=1")
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Frecord%3Fx%3D1"
    assert c.get("/healthz").status_code == 200
    assert c.get("/login").status_code == 200 and c.get("/signup").status_code == 200
    assert c.get("/game/abc/live").status_code == 401


def test_sign_up_sign_out_sign_in():
    c, email = _client(), _email()
    r = _signup(c, email, next="/record")
    assert r.status_code == 303 and r.headers["location"] == "/record"
    page = c.get("/record")
    assert page.status_code == 200 and "Sign out" in page.text and "Pat" in page.text
    assert c.post("/logout").headers["location"] == "/login"
    assert c.get("/record").status_code == 303
    bad = c.post("/login", data={"email": email, "password": "nope-nope"})
    assert bad.status_code == 200 and "Wrong email or password" in bad.text
    ok = c.post("/login", data={"email": email.upper(), "password": "correct horse", "next": "/settings"})
    assert ok.headers["location"] == "/settings"


def test_sign_up_checks():
    c, email = _client(), _email()
    assert "adults 21" in _signup(c, email, adult="").text
    assert "at least 8" in _signup(c, email, password="short").text
    assert "valid email" in _signup(c, "not-an-email").text
    assert _signup(c, email).status_code == 303
    assert "already has an account" in _signup(_client(), email).text


def test_next_cannot_leave_the_site():
    for bad in ("//evil.example", "https://evil.example", "/\\evil.example", ""):
        r = _signup(_client(), _email(), next=bad)
        assert r.headers["location"] == "/"


def test_too_many_wrong_passwords_locks_out():
    c, email = _client(), _email()
    _signup(c, email)
    c2 = _client()
    for _ in range(auth.MAX_FAILURES):
        c2.post("/login", data={"email": email, "password": "wrong-pass"})
    r = c2.post("/login", data={"email": email, "password": "correct horse"})
    assert "Too many tries" in r.text
    auth.clear_failures(f"email:{email}", "ip:testclient")


def test_only_the_admin_changes_shared_things(admin_is):
    boss, other = _email(), _email()
    admin_is(boss)
    a, b = _client(), _client()
    _signup(a, boss)
    _signup(b, other)
    form = {"numerology": 34, "money": 33, "strength": 33}
    assert b.post("/settings", data=form).status_code == 403
    assert "Only the site's admin" in b.get("/settings").text
    assert a.post("/settings", data=form).status_code in (200, 303)
    assert b.post("/explore", data={"q": "73"}).status_code == 403


# ---------------------------------------------------------------------------
# Google (Google's token endpoint is faked)
# ---------------------------------------------------------------------------


def _id_token(claims: dict) -> str:
    def part(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{part({'alg': 'RS256'})}.{part(claims)}.sig"


class _Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def json(self):
        return self._data


@pytest.fixture()
def google(monkeypatch):
    s = replace(auth.settings, google_client_id="cid.apps.googleusercontent.com", google_client_secret="sec")
    monkeypatch.setattr(auth, "settings", s)
    monkeypatch.setattr(main, "settings", s)
    sent = {}

    def run(email: str, *, sub=None, adult="yes", tamper=None, verified=True):
        c = _client()
        r = c.post("/auth/google", data={"adult": adult, "next": "/record"})
        assert r.status_code == 303
        q = parse_qs(urlparse(r.headers["location"]).query)
        assert q["client_id"] == ["cid.apps.googleusercontent.com"] and q["code_challenge_method"] == ["S256"]
        assert q["redirect_uri"] == ["http://testserver/auth/google/callback"]
        claims = {"iss": "https://accounts.google.com", "aud": "cid.apps.googleusercontent.com",
                  "exp": time.time() + 600, "nonce": q["nonce"][0], "sub": sub or uuid.uuid4().hex,
                  "email": email, "email_verified": verified, "name": "Gee User"}
        if tamper:
            claims.update(tamper)

        def fake_post(url, data, timeout):
            sent.update(data)
            return _Resp({"id_token": _id_token(claims)})

        monkeypatch.setattr(auth.httpx, "post", fake_post)
        cb = c.get("/auth/google/callback", params={"code": "abc", "state": q["state"][0]})
        return c, cb, sent

    return run


def test_google_sign_up_and_sign_in(google):
    email = _email()
    c, cb, sent = google(email, sub="g-1")
    assert cb.status_code == 303 and cb.headers["location"] == "/record"
    assert sent["code_verifier"] and sent["grant_type"] == "authorization_code"
    assert "Gee User" in c.get("/record").text
    c2, cb2, _ = google(email, sub="g-1")  # returning user signs straight in
    assert cb2.headers["location"] == "/record"


def test_google_rejects_bad_tokens(google):
    for tamper in ({"aud": "someone-else"}, {"nonce": "replayed"}, {"exp": time.time() - 5}, {"iss": "https://evil"}):
        _, cb, _ = google(_email(), tamper=tamper)
        assert cb.status_code == 200 and "error" in cb.text
    _, cb, _ = google(_email(), verified=False)
    assert "isn&#39;t verified" in cb.text
    r = _client().post("/auth/google", data={"adult": ""})
    assert r.status_code == 200 and "21 or older" in r.text  # stopped before going to Google


def test_google_state_must_match(google):
    c = _client()
    c.post("/auth/google", data={"adult": "yes"})
    r = c.get("/auth/google/callback", params={"code": "abc", "state": "forged"})
    assert "expired" in r.text


def test_google_links_to_an_email_account(google):
    email = _email()
    _signup(_client(), email)
    c, cb, _ = google(email, sub="g-link")
    assert cb.status_code == 303
    page = _client().post("/login", data={"email": email, "password": "correct horse"})
    assert page.status_code == 303  # the password still works too
