# Number Game

A mobile-friendly web app where a Claude-powered agent studies numerology in sports and makes **entertainment** picks.
NFL is live; NBA, MLB, NHL, soccer, college football and basketball, UFC, golf, tennis and NASCAR plug into the same engine next.

> For entertainment. Numerology does not predict outcomes. Adults 21+ only. The app never places bets or handles money.
> Gambling problem? Call 1-800-GAMBLER.

## Run it

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env        # add ANTHROPIC_API_KEY and ODDS_API_KEY
uvicorn app.main:app --reload
```

Both keys are optional. Without any key the app still makes every pick from free NFL data and Polymarket.
`ANTHROPIC_API_KEY` (paid, from https://platform.claude.com) turns on the pattern research and the Number Explorer.
`ODDS_API_KEY` (free tier at https://the-odds-api.com) adds sportsbook lines.
Keys are read only on the server and never sent to the browser.

Command line:

```bash
python scripts/run_game.py 2026_16_HOU_PHI --polymarket             # big trades and money flow (free)
python scripts/run_game.py 2026_15_SEA_PHI --backtest --polymarket # past game: pick as of kickoff, graded
python scripts/run_game.py 2026_15_NE_KC --odds --money --patterns  # upcoming game
python scripts/run_game.py --explore 73                             # number explorer
python -m app.jobs sync|odds|polymarket|lock|grade                             # background jobs by hand
pytest
```

## How it works

| Part | Where | What |
|---|---|---|
| Numerology | `app/numerology.py` | Add digits until one remains, keeping 11, 22 and 33. Fixed point table, versioned (`RULES_VERSION`). |
| Pick Score | `app/scoring.py` | Numerology 40 / Money 30 / Strength 30 (editable). The two teams split each part, so each team's score is out of 100. Every game gets a named winner. Gap under 5 = **low confidence**. Exact tie = betting favorite. |
| NFL data | `app/sports/nfl.py` | Free nflverse files: schedule and lines, rosters (jersey numbers), weekly stats, injury reports. Everything is read as of kickoff. |
| Polymarket | `app/sources/polymarket.py` | Free, no key. Win chance and its movement, money share vs trade share, and the biggest trades with a link to each transaction. Backtests only use trades made before kickoff. |
| Odds (optional) | `app/sources/odds_api.py` | The Odds API: median line across US books, stored as snapshots for line movement. |
| Agent | `app/agent/` | Claude (`claude-sonnet-5-6`, Messages API, web search and web fetch) records each pattern, split or bet with a source URL and an exact quote. |
| Verification | `app/agent/verify.py` | A claim is **verified** only if its quote is found in the page Claude fetched, or on the page fetched by the server. Everything else is shown as **unverified** and never counts toward a pick. |
| Bets | `app/scoring.py` | A reported single wager of $5M+ is a **whale bet**; $1M–$5M is a **big bet**. If none are reported, the app says so. |
| Record | `app/picks.py` | Picks lock 15 minutes before kickoff and never change. Graded on the final, compared with always picking the favorite. Backtests are kept separate. |
