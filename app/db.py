"""SQLite storage via SQLModel."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

from sqlalchemy import event
from sqlmodel import Field, Session, SQLModel, create_engine, select

from .config import DEFAULT_WEIGHTS, settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Game(SQLModel, table=True):
    id: str = Field(primary_key=True)  # e.g. 2026_15_SEA_PHI
    sport: str = Field(index=True)
    season: int
    week: int
    game_type: str = "REG"
    kickoff: datetime = Field(index=True)  # UTC
    local_date: str  # YYYY-MM-DD in the home market's league time (ET for NFL)
    away: str
    home: str
    away_score: Optional[int] = None
    home_score: Optional[int] = None
    # Reference lines from the schedule feed (nflverse); live lines come from OddsSnapshot.
    away_ml: Optional[int] = None
    home_ml: Optional[int] = None
    spread_line: Optional[float] = None  # home team favoured by this many points when positive
    away_qb_id: Optional[str] = None
    home_qb_id: Optional[str] = None
    stadium: Optional[str] = None
    updated_at: datetime = Field(default_factory=utcnow)

    @property
    def is_final(self) -> bool:
        return self.away_score is not None and self.home_score is not None


class OddsSnapshot(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    game_id: str = Field(index=True)
    taken_at: datetime = Field(default_factory=utcnow, index=True)
    source: str  # "odds_api" or "schedule"
    away_ml: Optional[int] = None
    home_ml: Optional[int] = None
    home_spread: Optional[float] = None  # e.g. -3.5 means home favoured by 3.5
    total: Optional[float] = None
    books: int = 0


class Analysis(SQLModel, table=True):
    """Cached agent output: pattern lists, money signals, number explorer results."""

    id: Optional[int] = Field(default=None, primary_key=True)
    kind: str = Field(index=True)  # "patterns" | "money" | "explorer"
    key: str = Field(index=True)  # game id, or "73|nfl|" for the explorer
    created_at: datetime = Field(default_factory=utcnow)
    model: str = ""
    payload_json: str = "{}"

    @property
    def payload(self) -> dict[str, Any]:
        return json.loads(self.payload_json)


class Pick(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    game_id: str = Field(index=True, unique=True)
    sport: str = Field(index=True)
    backtest: bool = False  # made after the fact for testing; kept out of the live record
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    locked_at: Optional[datetime] = None
    kickoff: datetime
    winner: str
    loser: str
    winner_score: float
    loser_score: float
    low_confidence: bool = False
    tiebreak: bool = False
    favorite: Optional[str] = None  # betting favourite at the time of the pick
    rules_version: str = ""
    detail_json: str = "{}"  # part scores, reasons, weights, inputs
    result: Optional[str] = None  # "W" | "L" | "P"
    favorite_result: Optional[str] = None  # how "always pick the favourite" did
    graded_at: Optional[datetime] = None

    @property
    def detail(self) -> dict[str, Any]:
        return json.loads(self.detail_json)

    @property
    def locked(self) -> bool:
        return self.locked_at is not None


class AppSetting(SQLModel, table=True):
    key: str = Field(primary_key=True)
    value: str


engine = create_engine(settings.database_url, connect_args={"check_same_thread": False})


@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_conn, _):  # pragma: no cover - trivial
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.close()


def init_db() -> None:
    SQLModel.metadata.create_all(engine)


def get_session() -> Iterator[Session]:
    with Session(engine) as session:
        yield session


def get_weights(session: Session) -> dict[str, int]:
    row = session.get(AppSetting, "weights")
    if not row:
        return dict(DEFAULT_WEIGHTS)
    data = json.loads(row.value)
    return {k: int(data.get(k, v)) for k, v in DEFAULT_WEIGHTS.items()}


def set_weights(session: Session, weights: dict[str, int]) -> None:
    row = session.get(AppSetting, "weights") or AppSetting(key="weights", value="{}")
    row.value = json.dumps(weights)
    session.add(row)
    session.commit()


def latest_analysis(session: Session, kind: str, key: str) -> Optional[Analysis]:
    return session.exec(
        select(Analysis).where(Analysis.kind == kind, Analysis.key == key).order_by(Analysis.created_at.desc())
    ).first()
