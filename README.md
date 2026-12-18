# Polymarket research pipeline (`pmidas`)

A Python data pipeline that collects public Polymarket data into DuckDB, measures what actually wins in
prediction markets, and only then lets a guarded trading system act on it. Trading is **off by default**.

> Documentation and code comments are in Spanish. A Spanish overview is in [README.es.md](README.es.md).

## What it does

| Piece | Command | What it does |
| --- | --- | --- |
| Data collector | `pmidas explore collect all` | Pulls markets, price history, leaderboards and wallet activity from Polymarket's public APIs (Gamma, CLOB, Data API) into DuckDB, resumable. |
| Analysis lenses | `pmidas explore lens <name>` | Point-in-time studies: price calibration, near-certain outcomes, consistent winners, US sports and politics, structural mispricings. |
| Backtester | `pmidas explore backtest <strategy>` | Replays a strategy over history with the same code that runs live. |
| Report | `pmidas explore report` | Joins every lens and backtest into one Markdown report ([example](reports/2026-12-12_explorador.md)). |
| Oracles | `pmidas oracle backtest <name>` | Models that read outside data (weather forecasts, crypto option volatility, sportsbook odds, Kalshi) and are scored against the market price with the Brier score, after costs. |
| Trading system | `pmidas run --paper` | Strategies propose, an allocator sizes, a planner builds orders and risk guards check them. Live trading needs `PMIDAS_LIVE=1`, `--live` and `SAFETY_*` caps. |

## Findings (data as of 12 Dec 2026)

- **Skill exists, but it is rare.** In a random sample of 3,454 accounts active in markets that closed
  Jul–Nov 2026 (about 530,000 in total), a per-wallet test with false-discovery control finds about
  6,000 accounts (95% CI 2,000–12,600) whose profit cannot be explained by chance alone. 79% of accounts lose.
- **Counting "consistent winners" proves nothing:** luck alone produces about 4,400 such accounts; about
  5,800 are observed. Copying last period's top 10% lost 2.9 cents per dollar afterwards.
- **No simple price rule wins after costs.** Buying near-certain outcomes (90–99¢) loses in all 16
  variants; 306 calibration cells were tested and none held up out of sample.
- **Outside data did not beat the price** in US sports and politics: Kalshi ties, DraftKings openers,
  election ratings and a post-count model lose on Brier score.
- **Two biases were caught and fixed:** filtering by final volume manufactured a false edge of about
  20 points, and reading outside data at the wrong timestamp manufactured a false +21%.

Method and full tables: [docs/GANADORES.md](docs/GANADORES.md), [docs/ESTRATEGIAS.md](docs/ESTRATEGIAS.md),
[docs/BACKTEST.md](docs/BACKTEST.md) and [docs/ORACULOS.md](docs/ORACULOS.md).

## Stack

Python 3.12+, DuckDB, PyArrow/Parquet, pandas, NumPy, SciPy, httpx, pytest. About 32,000 lines of Python
across the package and 39 test modules. Runs the same on Windows and Linux (systemd units and Windows
scheduled tasks in [`deploy/`](deploy/)).

## Run it

```bash
bash deploy/install.sh          # Linux / macOS: installs uv, Python and the venv, then runs the tests
.venv/bin/python -m pmidas explore collect markets
.venv/bin/python -m pmidas explore lens calibracion
.venv/bin/python -m pmidas run   # prints the plan; sends nothing
```

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\install.ps1   # Windows
```

## Design principles

- Decisions are pure functions (strategies, sizing, planning, guards); network and money live in
  separate layers.
- The same strategy code runs in the backtest and live.
- A new strategy starts with `VALIDATED = False` and cannot trade live until it passes backtest,
  a forward journal and paper trading.

## About

Built by [Adrian Yaroslav Nemec Cabero](https://github.com/YaroNemec) in 2026, with an agent-assisted
workflow (Claude Code). Research code, not financial advice.
