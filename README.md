# Number Game

A mobile-friendly web app where a Claude-powered agent studies numerology in sports and makes **entertainment** picks.
NFL and NBA are live; MLB, NHL, soccer, college football and basketball, UFC, golf, tennis and NASCAR can plug into the same engine later.

> For entertainment. Numerology does not predict outcomes. Adults 21+ only. The app never places bets or handles money.
> Gambling problem? Call 1-800-GAMBLER.

## Run it

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env        # add ANTHROPIC_API_KEY and ODDS_API_KEY
uvicorn app.main:app --reload
```

Both keys are optional. Without any key the app still makes every pick from free NFL data, Polymarket and Kalshi.
`ANTHROPIC_API_KEY` (paid, from https://platform.claude.com) turns on the pattern research and the Number Explorer.
`ODDS_API_KEY` (free tier at https://the-odds-api.com) adds sportsbook lines.
Keys are read only on the server and never sent to the browser.

Command line:

```bash
python scripts/run_game.py nba_20261222_TOR_WAS --markets            # NBA game ids: nba_<date>_<away>_<home>
python scripts/run_game.py 2026_16_HOU_PHI --markets                # Polymarket + Kalshi big trades and money flow (free)
python scripts/run_game.py 2026_15_SEA_PHI --backtest --markets    # past game: pick as of kickoff, graded
python scripts/run_game.py 2026_15_NE_KC --odds --money --patterns  # upcoming game
python scripts/run_game.py --explore 73                             # number explorer
python -m app.jobs sync|odds|markets|lock|grade                             # background jobs by hand
pytest
```

## Put it online

GitHub Pages can't run this app (it only serves static files), so it needs a host that runs Python.

**Render (easiest):** sign in at render.com with GitHub, choose **New → Blueprint**, pick this repo, and deploy. `render.yaml` sets everything up.
Keys are optional; add them under the service's **Environment** tab if you want them.
On Render's free plan the app sleeps after about 15 minutes with no visitors (the first visit then takes up to a minute), picks only lock automatically while it's awake,
and saved picks are wiped whenever it restarts. A paid plan with a disk keeps it awake and keeps the record.

**Anywhere with Docker:** `docker build -t number-game . && docker run -p 8000:8000 -v $PWD/data:/app/data number-game`.

Run a single process (no `--workers`): live data and the pick-locking scheduler are kept in memory.

## How it works

| Part | Where | What |
|---|---|---|
| Numerology | `app/numerology.py` | Add digits until one remains, keeping 11, 22 and 33. Fixed point table, versioned (`RULES_VERSION`). |
| Pick Score | `app/scoring.py` | Numerology 34 / Money 33 / Strength 33 by default (editable in Settings). The two teams split each part, so each team's score is out of 100. Every game gets a named winner. Gap under 5 = **low confidence**. Exact tie = betting favorite. When the markets give the favorite 55%+ (`NG_FOLLOW_FAVORITE_AT`), the pick follows the favorite and is labelled low confidence if the score disagreed. |
| NFL data | `app/sports/nfl.py` | Free nflverse files: schedule and lines, rosters (jersey numbers), weekly stats, injury reports. Everything is read as of kickoff. |
| NBA | `app/sports/nba.py` | Free, no key (ESPN's public site API). Every game and score this season, DraftKings lines (opening and current), each team's points/rebounds/assists leaders with jersey numbers, and the injury report. Leaders and injuries are saved whenever they change, so a pick uses the copy from before tip-off. |
| Polymarket | `app/sources/polymarket.py` | Free, no key. Win chance and its movement, money share vs trade share, and the biggest trades with the trader's name and a link to each transaction. |
| Kalshi | `app/sources/kalshi.py` | Free, no key. Same signals; often far more volume. Trades are anonymous, linked to their public API record. |
| Live view | `app/live.py` | While a game's markets trade, its page updates every 15 seconds with new trades. Only new trades are fetched each time. The draft pick is re-scored every 5 minutes; a locked pick never changes. Backtests only use trades made before the lock. |
| Odds (optional) | `app/sources/odds_api.py` | The Odds API: median line across US books, stored as snapshots for line movement. |
| Agent | `app/agent/` | Claude (`claude-sonnet-5-6`, Messages API, web search and web fetch) records each pattern, split or bet with a source URL and an exact quote. |
| Verification | `app/agent/verify.py` | A claim is **verified** only if its quote is found in the page Claude fetched, or on the page fetched by the server. Everything else is shown as **unverified** and never counts toward a pick. |
| Bets | `app/scoring.py` | A reported single wager of $5M+ is a **whale bet**; $1M–$5M is a **big bet**. If none are reported, the app says so. |
| Record | `app/picks.py` | Picks lock 15 minutes before kickoff and never change. Graded on the final, compared with always picking the favorite. Backtests are kept separate. |

## Replays (backtests)

`python scripts/backtest.py --start 2026-11-01 --end 2026-11-30` replays every finished game in a date range on a
copy of the database, picking each one with only what was known 15 minutes before it started, then grades it
(`reports/backtest_*.md` and `.csv`). Add `--rescore` to pick again with changed rules without downloading the
market trades again.

| Rules | October 2026 | November 2026 | Both |
|---|---|---|---|
| 45/35/20, no favorite rule | 61.2% | 64.7% | 63.5% |
| 34/33/33, follow favorites at 55%+ | 63.3% | 69.6% | 67.4% |
| Always the favorite | 66.7% | 69.2% | 68.4% |

Numerology rules 1.1 (team name numbers, life path numbers, Chinese zodiac) are shown on the game page but not
counted: in these replays they called the winner 45–54% of the time, no better than a coin flip.
