"""Accounts: email + password sign-up, and sign in with Google (OpenID Connect, code flow with PKCE).

Passwords are hashed with scrypt (standard library). The session is a signed cookie holding only the
user id. Google's ID token comes straight from Google's token endpoint over HTTPS, so its claims are
checked (issuer, audience, expiry, nonce, verified email) without fetching signing keys, as Google's
OpenID Connect docs allow for tokens received that way.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Any, Optional
from urllib.parse import urlencode

import httpx
from sqlmodel import Session, select

from .config import settings
from .db import AppSetting, User, utcnow

GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_ISSUERS = {"https://accounts.google.com", "accounts.google.com"}

MIN_PASSWORD = 8
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class AuthError(Exception):
    """A sign-in or sign-up problem to show the person (never includes secrets)."""


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------

_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(key).decode()


def check_password(password: str, stored: Optional[str]) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        return False
    _, salt_b64, key_b64 = stored.split("$")
    key = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt_b64), **_SCRYPT)
    return hmac.compare_digest(key, base64.b64decode(key_b64))


_DUMMY_HASH = hash_password(secrets.token_urlsafe(12))  # same work whether or not the email exists


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def get_user(session: Session, user_id: Optional[int]) -> Optional[User]:
    return session.get(User, user_id) if user_id else None


def sign_up(session: Session, email: str, password: str, name: str = "", *, adult: bool) -> User:
    email = normalize_email(email)
    if not adult:
        raise AuthError("Number Game is for adults 21 and over.")
    if not EMAIL_RE.match(email):
        raise AuthError("Enter a valid email address.")
    if len(password) < MIN_PASSWORD:
        raise AuthError(f"Use a password of at least {MIN_PASSWORD} characters.")
    existing = session.exec(select(User).where(User.email == email)).first()
    if existing:
        if existing.password_hash:
            raise AuthError("That email already has an account. Sign in instead.")
        raise AuthError("That email signs in with Google. Use \"Continue with Google\".")
    user = User(email=email, name=name.strip()[:80], password_hash=hash_password(password), last_login_at=utcnow())
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


def log_in(session: Session, email: str, password: str) -> User:
    user = session.exec(select(User).where(User.email == normalize_email(email))).first()
    if not user or not user.password_hash:
        check_password(password, _DUMMY_HASH)
        if user and user.google_sub:
            raise AuthError("That email signs in with Google. Use \"Continue with Google\".")
        raise AuthError("Wrong email or password.")
    if not check_password(password, user.password_hash):
        raise AuthError("Wrong email or password.")
    user.last_login_at = utcnow()
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


def is_admin(session: Session, user: Optional[User]) -> bool:
    if not user:
        return False
    listed = {normalize_email(e) for e in settings.admin_emails.split(",") if e.strip()}
    if listed:
        return user.email in listed
    first = session.exec(select(User).order_by(User.id)).first()
    return bool(first and first.id == user.id)


# ---------------------------------------------------------------------------
# Session secret
# ---------------------------------------------------------------------------


def session_secret(session: Session) -> str:
    """NG_SESSION_SECRET if set; otherwise a random secret made once and kept in the database,
    so sign-ins survive restarts once the database does."""
    if settings.session_secret:
        return settings.session_secret
    row = session.get(AppSetting, "session_secret")
    if not row:
        row = AppSetting(key="session_secret", value=secrets.token_urlsafe(48))
        session.add(row)
        session.commit()
    return row.value


# ---------------------------------------------------------------------------
# Failed sign-in limiter (per email and per IP, in memory)
# ---------------------------------------------------------------------------

MAX_FAILURES = 8
FAILURE_WINDOW = 15 * 60
_failures: dict[str, deque] = defaultdict(deque)
_fail_lock = threading.Lock()


def too_many_failures(*keys: str) -> bool:
    now = time.time()
    with _fail_lock:
        for k in keys:
            q = _failures[k]
            while q and now - q[0] > FAILURE_WINDOW:
                q.popleft()
            if len(q) >= MAX_FAILURES:
                return True
    return False


def note_failure(*keys: str) -> None:
    with _fail_lock:
        for k in keys:
            _failures[k].append(time.time())


def clear_failures(*keys: str) -> None:
    with _fail_lock:
        for k in keys:
            _failures.pop(k, None)


# ---------------------------------------------------------------------------
# Google
# ---------------------------------------------------------------------------


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def google_start(redirect_uri: str) -> tuple[str, dict[str, str]]:
    """The Google sign-in URL, and the state to keep in the session until the callback."""
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return f"{GOOGLE_AUTH}?{urlencode(params)}", {"state": state, "nonce": nonce, "verifier": verifier}


def _claims(id_token: str) -> dict[str, Any]:
    try:
        payload = id_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError) as exc:
        raise AuthError("Google sign-in failed. Please try again.") from exc


def google_finish(code: str, redirect_uri: str, pending: dict[str, str], post=None) -> dict[str, Any]:
    """Swap the code for tokens and return the checked ID-token claims."""
    post = post or httpx.post
    try:
        resp = post(GOOGLE_TOKEN, data={
            "code": code,
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": pending["verifier"],
        }, timeout=15)
    except httpx.HTTPError as exc:
        raise AuthError("Couldn't reach Google. Please try again.") from exc
    if resp.status_code != 200 or "id_token" not in resp.json():
        raise AuthError("Google sign-in failed. Please try again.")
    c = _claims(resp.json()["id_token"])
    if c.get("iss") not in GOOGLE_ISSUERS or c.get("aud") != settings.google_client_id:
        raise AuthError("Google sign-in failed. Please try again.")
    if float(c.get("exp", 0)) < time.time() or not hmac.compare_digest(str(c.get("nonce", "")), pending["nonce"]):
        raise AuthError("That sign-in link expired. Please try again.")
    if not c.get("email") or c.get("email_verified") not in (True, "true"):
        raise AuthError("Your Google account's email isn't verified.")
    return c


def google_user(session: Session, claims: dict[str, Any], *, adult: bool) -> User:
    """Find or create the account for a Google sign-in. A Google-verified email links to an
    existing email account with the same address."""
    sub, email = str(claims["sub"]), normalize_email(claims["email"])
    user = session.exec(select(User).where(User.google_sub == sub)).first()
    if not user:
        user = session.exec(select(User).where(User.email == email)).first()
        if user:
            user.google_sub = sub
        else:
            if not adult:
                raise AuthError("Number Game is for adults 21 and over.")
            user = User(email=email, name=str(claims.get("name") or "")[:80], google_sub=sub)
    user.last_login_at = utcnow()
    session.add(user)
    session.commit()
    session.refresh(user)
    return user
