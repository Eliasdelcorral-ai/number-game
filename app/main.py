"""Number Game web app (FastAPI, server-rendered)."""

from __future__ import annotations

import logging
import os
import secrets
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlmodel import Session, select
from starlette.middleware.sessions import SessionMiddleware

from . import auth, jobs, live
from .agent.client import AgentUnavailable
from .config import DEFAULT_WEIGHTS, DISCLAIMER, HELPLINE_TEXT, HELPLINE_URL, ROOT, settings
from .db import Analysis, Game, engine, get_session, get_weights, init_db, latest_analysis, set_weights, utcnow
from .picks import PickClosed, get_pick, lock_pick, pick_tier, record_summary, upsert_pick
from .sources import markets
from .sports.base import SPORTS, SPORTS_BY_KEY, team_name

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")

# Agent runs in progress: key -> {"started": datetime, "error": str|None}
RUNNING: dict[str, dict[str, Any]] = {}
_running_lock = threading.Lock()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(level=logging.INFO)
    init_db()
    with Session(engine) as s:
        if not s.exec(select(Game).limit(1)).first():
            try:
                jobs.sync_schedule(s, quick=True)  # Elo and drafts follow in the background
            except Exception:
                log.exception("initial schedule sync failed")
    sched = jobs.start_scheduler() if settings.scheduler else None
    yield
    if sched:
        sched.shutdown(wait=False)


app = FastAPI(title="Number Game", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=ROOT / "app" / "static"), name="static")
templates = Jinja2Templates(directory=ROOT / "app" / "templates")


# ---------------------------------------------------------------------------
# Template helpers
# ---------------------------------------------------------------------------


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fmt_et(dt: Optional[datetime], fmt: str = "%a %b %-d, %-I:%M %p ET") -> str:
    if not dt:
        return ""
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    return _aware(dt).astimezone(ET).strftime(fmt)


def fmt_odds(v: Optional[float]) -> str:
    if v is None:
        return "–"
    v = int(v)
    return f"+{v}" if v > 0 else str(v)


def fmt_spread(v: Optional[float]) -> str:
    if v is None:
        return "–"
    return "PK" if v == 0 else f"{v:+g}"


def fmt_pct(v: Optional[float], digits: int = 0) -> str:
    return "–" if v is None else f"{v * 100:.{digits}f}%"


def fmt_clock(v: Any) -> str:
    """A trade time: unix seconds or a datetime, as e.g. 8:14:03 PM (with the day if not today)."""
    if v is None or v == "":
        return ""
    dt = datetime.fromtimestamp(float(v), timezone.utc) if isinstance(v, (int, float)) else _aware(v)
    local = dt.astimezone(ET)
    if local.date() == datetime.now(ET).date():
        return local.strftime("%-I:%M:%S %p")
    return local.strftime("%a %-I:%M %p")


templates.env.filters.update(et=fmt_et, odds=fmt_odds, spread=fmt_spread, pct=fmt_pct, team=team_name, clock=fmt_clock)
templates.env.globals.update(
    DISCLAIMER=DISCLAIMER,
    HELPLINE_TEXT=HELPLINE_TEXT,
    HELPLINE_URL=HELPLINE_URL,
    SPORTS=SPORTS,
    tier=pick_tier,
    settings_public={"model": settings.model, "has_claude": settings.has_claude, "has_odds": settings.has_odds},
)


def render(request: Request, template: str, /, **ctx: Any) -> HTMLResponse:
    ctx.setdefault("user", getattr(request.state, "user", None))
    ctx.setdefault("is_admin", getattr(request.state, "is_admin", False))
    return templates.TemplateResponse(request, template, ctx)


# ---------------------------------------------------------------------------
# Accounts: sign in with email or Google (adults 21+ confirm at sign-up)
# ---------------------------------------------------------------------------

OPEN_PATHS = ("/login", "/signup", "/auth/google", "/static", "/healthz")


def _safe_next(path: Optional[str]) -> str:
    """Only same-site paths, so a sign-in link can't bounce people to another site."""
    if not path or not path.startswith("/") or path.startswith("//") or path.startswith("/\\"):
        return "/"
    return path


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() or (request.client.host if request.client else "?")


def _base_url(request: Request) -> str:
    """The site's public address. Render's proxy speaks HTTPS to people and HTTP to the app."""
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    return f"{proto}://{request.url.netloc}"


@app.middleware("http")
async def require_sign_in(request: Request, call_next):
    with Session(engine) as s:
        user = auth.get_user(s, request.session.get("uid"))
        request.state.user = user
        request.state.is_admin = auth.is_admin(s, user)
    if user is None and not request.url.path.startswith(OPEN_PATHS):
        if request.url.path.endswith("/live"):
            return JSONResponse({"error": "signed out"}, status_code=401)
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse("/login" if nxt == "/" else f"/login?{urlencode({'next': nxt})}", status_code=303)
    return await call_next(request)


# Added after the gate, so it wraps it: the gate can read request.session.
init_db()
with Session(engine) as _s:
    _SECRET = auth.session_secret(_s)
app.add_middleware(
    SessionMiddleware, secret_key=_SECRET, session_cookie="ng_session", max_age=60 * 60 * 24 * 30,
    same_site="lax", https_only=bool(os.environ.get("RENDER")),
)


def _sign_in(request: Request, user, nxt: str) -> RedirectResponse:
    request.session.clear()  # a fresh session on every sign-in
    request.session["uid"] = user.id
    return RedirectResponse(_safe_next(nxt), status_code=303)


def require_admin(request: Request) -> None:
    if not request.state.is_admin:
        raise HTTPException(403, "Only the site's admin can do that.")


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/", error: str = ""):
    if request.state.user:
        return RedirectResponse(_safe_next(next), status_code=303)
    return render(request, "login.html", next=_safe_next(next), error=error, email="", has_google=settings.has_google)


@app.post("/login", response_class=HTMLResponse)
def login_submit(request: Request, email: str = Form(""), password: str = Form(""), next: str = Form("/")):
    keys = (f"ip:{_client_ip(request)}", f"email:{auth.normalize_email(email)}")
    ctx = {"next": _safe_next(next), "email": email, "has_google": settings.has_google}
    if auth.too_many_failures(*keys):
        return render(request, "login.html", error="Too many tries. Wait 15 minutes and try again.", **ctx)
    try:
        with Session(engine) as s:
            user = auth.log_in(s, email, password)
    except auth.AuthError as exc:
        auth.note_failure(*keys)
        return render(request, "login.html", error=str(exc), **ctx)
    auth.clear_failures(keys[1])
    return _sign_in(request, user, next)


@app.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request, next: str = "/"):
    if request.state.user:
        return RedirectResponse(_safe_next(next), status_code=303)
    return render(request, "signup.html", next=_safe_next(next), error="", email="", name="", has_google=settings.has_google)


@app.post("/signup", response_class=HTMLResponse)
def signup_submit(
    request: Request, email: str = Form(""), password: str = Form(""), name: str = Form(""),
    adult: str = Form(""), next: str = Form("/"),
):
    ctx = {"next": _safe_next(next), "email": email, "name": name, "has_google": settings.has_google}
    if auth.too_many_failures(f"signup:{_client_ip(request)}"):
        return render(request, "signup.html", error="Too many tries. Wait 15 minutes and try again.", **ctx)
    try:
        with Session(engine) as s:
            user = auth.sign_up(s, email, password, name, adult=adult == "yes")
    except auth.AuthError as exc:
        auth.note_failure(f"signup:{_client_ip(request)}")
        return render(request, "signup.html", error=str(exc), **ctx)
    return _sign_in(request, user, next)


@app.post("/auth/google")
def google_start(request: Request, adult: str = Form(""), next: str = Form("/")):
    if not settings.has_google:
        raise HTTPException(404, "Google sign-in isn't set up on this site yet.")
    if adult != "yes":
        return render(request, "signup.html", next=_safe_next(next), error="Tick \"I'm 21 or older\" first.",
                      email="", name="", has_google=True)
    url, pending = auth.google_start(_base_url(request) + "/auth/google/callback")
    request.session["google"] = {**pending, "adult": adult == "yes", "next": _safe_next(next)}
    return RedirectResponse(url, status_code=303)


@app.get("/auth/google/callback", response_class=HTMLResponse)
def google_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    pending = request.session.pop("google", None)
    ctx = {"next": "/", "email": "", "has_google": settings.has_google}
    if error:
        return render(request, "login.html", error="Google sign-in was cancelled.", **ctx)
    if not pending or not code or not secrets.compare_digest(state, pending.get("state", "")):
        return render(request, "login.html", error="That sign-in link expired. Please try again.", **ctx)
    try:
        claims = auth.google_finish(code, _base_url(request) + "/auth/google/callback", pending)
        with Session(engine) as s:
            user = auth.google_user(s, claims, adult=pending.get("adult", False))
    except auth.AuthError as exc:
        return render(request, "login.html", error=str(exc), **ctx)
    return _sign_in(request, user, pending.get("next", "/"))


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/healthz")
def healthz():
    # Says which kind of database is in use (never its address or password).
    return {"ok": True, "db": engine.dialect.name}


# ---------------------------------------------------------------------------
# Background agent runs
# ---------------------------------------------------------------------------


def _start(key: str, background: BackgroundTasks, fn, *args) -> None:
    with _running_lock:
        if key in RUNNING and not RUNNING[key].get("done"):
            return
        RUNNING[key] = {"started": utcnow(), "error": None, "done": False}

    def task():
        try:
            with Session(engine) as s:
                fn(s, *args)
        except AgentUnavailable as exc:
            RUNNING[key]["error"] = str(exc)
        except Exception as exc:
            log.exception("agent run %s failed", key)
            RUNNING[key]["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            RUNNING[key]["done"] = True

    background.add_task(task)


def _status(key: str) -> Optional[dict[str, Any]]:
    return RUNNING.get(key)


# ---------------------------------------------------------------------------
# Today
# ---------------------------------------------------------------------------


DRAFT_FRESH_MINUTES = 60  # the Today page reuses a draft scored this recently; background jobs re-score hourly


def _pick_for(session: Session, game: Game, *, reuse_fresh: bool = False, weights: Optional[dict] = None) -> Any:
    """Locked pick if there is one; otherwise a fresh draft (only before kickoff).
    reuse_fresh: keep a draft scored in the last hour with the current weights, instead of
    re-scoring it (re-scoring every game made the Today page slow)."""
    pick = get_pick(session, game.id)
    if pick and pick.locked:
        return pick
    if reuse_fresh and pick and _aware(game.kickoff) > utcnow():
        recent = _aware(pick.updated_at) > utcnow() - timedelta(minutes=DRAFT_FRESH_MINUTES)
        if recent and (pick.detail or {}).get("weights") == (weights or get_weights(session)):
            return pick
    if _aware(game.kickoff) > utcnow():
        try:
            return upsert_pick(session, game)
        except Exception:
            log.exception("could not build pick for %s", game.id)
            return None
    return pick  # unlocked draft from before kickoff, shown as "not locked"


# The NBA plays up to 15 games a day, so its Today page covers fewer days than the NFL's.
TODAY_DAYS_BACK = {"nfl": 4, "nba": 1}
TODAY_DAYS_AHEAD = {"nfl": 8, "nba": 2}


@app.get("/", response_class=HTMLResponse)
def today(request: Request, sport: str = "nfl", session: Session = Depends(get_session)):
    sp = SPORTS_BY_KEY.get(sport) or SPORTS_BY_KEY["nfl"]
    sections: list[tuple[str, list]] = []
    if sp.enabled:
        now = utcnow()
        today_et = now.astimezone(ET).date()
        games = session.exec(
            select(Game)
            .where(
                Game.sport == sp.key,
                Game.kickoff >= now - timedelta(days=TODAY_DAYS_BACK.get(sp.key, 4)),
                Game.kickoff <= now + timedelta(days=TODAY_DAYS_AHEAD.get(sp.key, 8)),
            )
            .order_by(Game.kickoff)
        ).all()
        groups: dict[str, list] = {"Today": [], "Coming up": [], "Recent results": []}
        weights = get_weights(session)
        for g in games:
            local = _aware(g.kickoff).astimezone(ET).date()
            item = {"game": g, "pick": _pick_for(session, g, reuse_fresh=True, weights=weights), "started": _aware(g.kickoff) <= now}
            if local == today_et:
                groups["Today"].append(item)
            elif local > today_et:
                groups["Coming up"].append(item)
            else:
                groups["Recent results"].append(item)
        groups["Recent results"].reverse()
        sections = [(k, v) for k, v in groups.items() if v]
    return render(request, "today.html", sport=sp, sections=sections, now=utcnow())


# ---------------------------------------------------------------------------
# Game page
# ---------------------------------------------------------------------------


def _market_ctx(game: Game, detail: Optional[dict]) -> dict[str, Any]:
    """Prediction-market data for the game page: live while the markets trade, otherwise the
    data the pick was made with."""
    live_on = live.is_live(game)
    lv = live.snapshot(game) if live_on else None
    if lv and lv["ready"]:
        pm, ks, mk, source = lv["polymarket"], lv["kalshi"], lv["markets"], "live"
    elif detail:
        pm, ks = detail.get("polymarket") or None, detail.get("kalshi") or None
        mk = detail.get("markets") or markets.combine({"Polymarket": pm, "Kalshi": ks}, game.away, game.home)
        source = "pick"
    else:
        pm = ks = mk = None
        source = ""
    return {"pm": pm, "ks": ks, "mk": mk, "lv": lv, "live_on": live_on, "market_from": source, "live_seconds": live.LIVE_SECONDS}


@app.get("/game/{game_id}/live")
def game_live(request: Request, game_id: str, session: Session = Depends(get_session)):
    """Fresh HTML for the live parts of the game page (big money and the pick). Polled by the page."""
    game = session.get(Game, game_id)
    if not game:
        raise HTTPException(404, "Game not found")
    pick = get_pick(session, game.id) or _pick_for(session, game)  # the draft is re-scored by the live refresh
    detail = pick.detail if pick else None
    ctx = {"game": game, "pick": pick, "detail": detail, "started": _aware(game.kickoff) <= utcnow(),
           "is_admin": request.state.is_admin, **_market_ctx(game, detail)}
    return JSONResponse(
        {
            "live": ctx["live_on"],
            "bigmoney": templates.get_template("_bigmoney.html").render(ctx),
            "pick": templates.get_template("_pick_section.html").render(ctx) if detail else None,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/game/{game_id}", response_class=HTMLResponse)
def game_page(request: Request, game_id: str, session: Session = Depends(get_session)):
    game = session.get(Game, game_id)
    if not game:
        raise HTTPException(404, "Game not found")
    pick = _pick_for(session, game)
    patterns = latest_analysis(session, "patterns", game.id)
    money = latest_analysis(session, "money", game.id)
    started = _aware(game.kickoff) <= utcnow()
    detail = pick.detail if pick else None
    return render(
        request,
        "game.html",
        **_market_ctx(game, detail),
        game=game,
        pick=pick,
        detail=detail,
        patterns=patterns.payload if patterns else None,
        patterns_at=patterns.created_at if patterns else None,
        money=money.payload if money else None,
        money_at=money.created_at if money else None,
        started=started,
        run_patterns=_status(f"patterns:{game.id}"),
        run_money=_status(f"money:{game.id}"),
    )


@app.post("/game/{game_id}/patterns", dependencies=[Depends(require_admin)])
def game_patterns(game_id: str, background: BackgroundTasks, session: Session = Depends(get_session)):
    game = session.get(Game, game_id) or _404()
    _start(f"patterns:{game.id}", background, lambda s: jobs.run_patterns(s, s.get(Game, game_id)))
    return RedirectResponse(f"/game/{game_id}#patterns", status_code=303)


@app.post("/game/{game_id}/money", dependencies=[Depends(require_admin)])
def game_money(game_id: str, background: BackgroundTasks, session: Session = Depends(get_session)):
    game = session.get(Game, game_id) or _404()

    def work(s: Session):
        g = s.get(Game, game_id)
        jobs.run_money(s, g)
        if _aware(g.kickoff) > utcnow():
            upsert_pick(s, g)  # refresh the draft pick with the new money signals

    _start(f"money:{game.id}", background, work)
    return RedirectResponse(f"/game/{game_id}#money", status_code=303)


@app.post("/game/{game_id}/lock", dependencies=[Depends(require_admin)])
def game_lock(game_id: str, session: Session = Depends(get_session)):
    game = session.get(Game, game_id) or _404()
    try:
        lock_pick(session, game)
    except PickClosed:
        pass
    return RedirectResponse(f"/game/{game_id}", status_code=303)


def _404():
    raise HTTPException(404, "Game not found")


# ---------------------------------------------------------------------------
# Number explorer
# ---------------------------------------------------------------------------


def _explore_key(q: str, sport: str) -> str:
    return f"{q.strip().lower()}|{sport}"


@app.get("/explore", response_class=HTMLResponse)
def explore(request: Request, q: str = "", sport: str = "nfl", session: Session = Depends(get_session)):
    result = None
    created = None
    if q.strip():
        row = latest_analysis(session, "explorer", _explore_key(q, sport))
        if row and _aware(row.created_at) > utcnow() - timedelta(hours=24):
            result, created = row.payload, row.created_at
    status = _status(f"explore:{_explore_key(q, sport)}") if q.strip() else None
    return render(request, "explore.html", q=q, sport=sport, result=result, created=created, run=status)


@app.post("/explore", dependencies=[Depends(require_admin)])
def explore_run(background: BackgroundTasks, q: str = Form(...), sport: str = Form("nfl")):
    q = q.strip()[:80]
    if not q:
        return RedirectResponse("/explore", status_code=303)
    sp = SPORTS_BY_KEY.get(sport) or SPORTS_BY_KEY["nfl"]
    key = _explore_key(q, sp.key)

    def work(s: Session):
        from .agent.research import find_patterns

        payload = find_patterns(q, sport=sp.name, max_claims=8)
        jobs.store_analysis(s, "explorer", key, payload)

    _start(f"explore:{key}", background, work)
    from urllib.parse import urlencode

    return RedirectResponse(f"/explore?{urlencode({'q': q, 'sport': sp.key})}", status_code=303)


# ---------------------------------------------------------------------------
# Record and settings
# ---------------------------------------------------------------------------


@app.get("/record", response_class=HTMLResponse)
def record(request: Request, session: Session = Depends(get_session)):
    from .db import Pick

    live = record_summary(session, backtest=False)
    back = record_summary(session, backtest=True)
    rows = session.exec(select(Pick).where(Pick.locked_at.is_not(None)).order_by(Pick.kickoff.desc()).limit(60)).all()
    games = {g.id: g for g in session.exec(select(Game).where(Game.id.in_([p.game_id for p in rows]))).all()}
    return render(request, "record.html", live=live, back=back, rows=rows, games=games)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, session: Session = Depends(get_session), saved: int = 0):
    return render(request, "settings.html", weights=get_weights(session), defaults=DEFAULT_WEIGHTS, error=None, saved=saved)


@app.post("/settings", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def settings_save(
    request: Request,
    numerology: int = Form(...),
    money: int = Form(...),
    strength: int = Form(...),
    session: Session = Depends(get_session),
):
    w = {"numerology": numerology, "money": money, "strength": strength}
    if any(v < 0 or v > 100 for v in w.values()) or sum(w.values()) != 100:
        return render(request, "settings.html", weights=w, defaults=DEFAULT_WEIGHTS, error="Weights must each be 0-100 and add up to 100.", saved=0)
    set_weights(session, w)
    threading.Thread(target=jobs.rescore_drafts_now, daemon=True, name="rescore").start()
    return RedirectResponse("/settings?saved=1", status_code=303)
