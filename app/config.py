"""Server-side settings. API keys are read from the environment only and never rendered."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    """Minimal .env loader so the app works without python-dotenv."""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.split(" #", 1)[0].strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


_load_dotenv()


def _flag(name: str, default: str = "1") -> bool:
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    anthropic_api_key: str = field(default_factory=lambda: os.environ.get("ANTHROPIC_API_KEY", ""), repr=False)
    odds_api_key: str = field(default_factory=lambda: os.environ.get("ODDS_API_KEY", ""), repr=False)
    model: str = field(default_factory=lambda: os.environ.get("NG_MODEL", "claude-sonnet-5-6"))
    # Sign in with Google: an OAuth client from Google Cloud (see README). Without it, only email sign-up shows.
    google_client_id: str = field(default_factory=lambda: os.environ.get("GOOGLE_CLIENT_ID", ""))
    google_client_secret: str = field(default_factory=lambda: os.environ.get("GOOGLE_CLIENT_SECRET", ""), repr=False)
    # Signs the session cookie. If unset, a random one is made once and kept in the database.
    session_secret: str = field(default_factory=lambda: os.environ.get("NG_SESSION_SECRET", ""), repr=False)
    # Comma-separated emails that may change Settings, lock picks and run paid research.
    # If unset, the first account created is the admin.
    admin_emails: str = field(default_factory=lambda: os.environ.get("NG_ADMIN_EMAILS", ""))
    database_url: str = field(
        default_factory=lambda: os.environ.get("NG_DATABASE_URL", f"sqlite:///{ROOT / 'data' / 'number_game.db'}")
    )
    data_dir: Path = ROOT / "data"
    scheduler: bool = field(default_factory=lambda: _flag("NG_SCHEDULER", "1"))
    auto_money_agent: bool = field(default_factory=lambda: _flag("NG_AUTO_MONEY_AGENT", "1"))
    odds_refresh_hours: float = field(default_factory=lambda: float(os.environ.get("NG_ODDS_REFRESH_HOURS", "6")))
    # How long agent results stay fresh before a refresh is needed.
    analysis_ttl_hours: float = 12.0
    # Picks lock this many minutes before kickoff.
    lock_minutes_before: int = 15
    # When the markets give the favorite at least this win chance, the pick follows the favorite;
    # below it (near coin flips), the Pick Score decides. 0 turns the rule off.
    follow_favorite_at: float = 0.55

    @property
    def has_google(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def has_claude(self) -> bool:
        return bool(self.anthropic_api_key)

    @property
    def has_odds(self) -> bool:
        return bool(self.odds_api_key)


settings = Settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)

DISCLAIMER = "For entertainment. Numerology does not predict outcomes."
HELPLINE_TEXT = "Gambling problem? Call 1-800-GAMBLER"
HELPLINE_URL = "https://www.ncpgambling.org/help-treatment/"

# Default Pick Score weights (editable in Settings, stored in the database).
# Equal by default: in a replay of every November 2026 NFL and NBA game, equal weights did best
# of the settings tried (67.8%, against 64.7% for 45/35/20).
DEFAULT_WEIGHTS = {"numerology": 34, "money": 33, "strength": 33}

# Pick strength labels, by the market's win chance for the picked team when the pick is made.
# "won"/"games" are from the replay of every NFL and NBA game Oct 1 - Dec 22, 2026 (reports/backtest_2026-*.md; picks made
# 15 minutes before start, graded on the final score). Highest tier first.
PICK_TIERS = (
    {"key": "very_strong", "label": "Very strong pick", "min_prob": 0.80, "won": 75, "games": 84},
    {"key": "strong", "label": "Strong pick", "min_prob": 0.75, "won": 55, "games": 73},
)

# Bet-size thresholds for reported single wagers.
WHALE_BET_USD = 5_000_000
BIG_BET_USD = 1_000_000

# Gap (in Pick Score points) under which a pick is labelled low confidence.
LOW_CONFIDENCE_GAP = 5.0
