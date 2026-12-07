# Crypto Dashboard

Self-hosted crypto positioning analytics, modeled on tradingriot.com's crypto
stack, built entirely on free data sources.

- **Data**: hourly funding, open interest (Binance + Bybit + Hyperliquid),
  aggregated liquidations (Coinalyze), BTC/ETH options (Deribit), 1h OHLCV.
  History backfilled from Jan 2021 via Binance Vision bulk archives.
- **Storage**: parquet files in `data/` (git-ignored, local to the VPS), queried
  with DuckDB. A systemd --user timer on the VPS collects hourly.
- **Analytics**: rolling z-scores for funding/OI/momentum, cross-sectional
  screener, composite regime index, options term structure and 25-delta skew.
- **Dashboard**: Streamlit (`streamlit run dashboard/app.py`).
- **LLM layer**: `CLAUDE.md` documents schemas for ad hoc analysis with Claude
  Code; `python -m briefing.generate` writes a Claude market briefing via
  headless Claude Code (`claude -p`) - uses the Claude subscription, no API key
  (weekly on the VPS).

## Setup

Python 3.13. `requirements.txt` pins exact versions that pass the tests; upgrade
one deliberately, run `python -m unittest discover -s tests`, then commit.

```
pip install -r requirements.txt
python -m collectors.universe
python -m collectors.hourly --daily
streamlit run dashboard/app.py
```

Secrets: only `COINALYZE_API_KEY` (free at https://coinalyze.net/account/api;
liquidations, aggregated OI). On the VPS it lives in
`~/.config/crypto-dashboard/secrets.env` (mode 600); elsewhere copy `.env.example`
to `.env`. The briefing uses the machine's Claude Code login, no token.

## VPS operation

GitHub Actions only runs the tests (on push or manually). Everything scheduled runs
on the VPS as systemd --user units (linger enabled):

- `crypto-dashboard-collect.timer` - hourly at :07, runs `tools/run_hourly.sh`
  (collect every venue as writer tag `vps`, then `python -m collectors.prune`;
  log `logs/hourly.log`, status `logs/sync-status.json`). Data is not committed.
- `crypto-dashboard-briefing.timer` - Sunday 14:30 SGT (06:30 UTC), runs
  `tools/run_briefing.sh` (generate, then commit and push `briefing/reports/`
  only; log `logs/briefing.log`).

- `crypto-dashboard-universe.timer` - monthly on day 1 at 00:37 UTC, runs
  `tools/run_universe.sh` (log `logs/universe.log`, status `logs/universe-status.json`).
  Unit files are in `ops/systemd/` for installation by the operator.

All three jobs share `logs/.collect.lock` and wait up to 30 minutes for it.
- `crypto-dashboard-web.service` - the Streamlit dashboard, always on, bound to
  the VPS Tailscale IP only: http://kk-vps1.tail7fcf8c.ts.net:8501 (or
  http://100.91.17.94:8501) from any device on the tailnet.

See `CLAUDE.md` for schemas and commands, `docs/` for system docs.

## Reliability and development

See `AGENTS.md` and `.agents/skills/crypto-dashboard/SKILL.md` for portable project
guidance. Current rankings and briefings share freshness/coverage gates; Research
and Coin Detail are available in the sidebar. New observations carry ingestion
provenance and options retain actual capture times. Existing historical data is
not rewritten and legacy limitations remain visible.

Run `python -m unittest discover -s tests -v` for synthetic regression checks.
Tests and analytics imports do not load local credentials. Operational collector
entry points load their existing local environment configuration explicitly.
