# Crypto Dashboard

Self-hosted crypto and Hyperliquid analytics on free data, running on a Singapore VPS.

- **Markets**: every Hyperliquid perp (crypto and HIP-3 equity/macro) every five minutes,
  with hourly Binance, Bybit, Coinalyze and Deribit reference data.
- **Positioning**: leverage, open interest, funding, liquidations and a regime index.
- **Wallets**: Hyperliquid top wallets ranked by 30-day PnL, split into crypto and
  equity/macro, with their positions, trades and net flow per market.
- **Brief**: a daily Claude market brief from the same published data.

The web app is FastAPI with Plotly (`cdash serve`) at http://100.91.17.94:8501 on the
tailnet. Data lives in DuckDB and SQLite under `/home/kk/data/crypto-dashboard`, outside
the repository.

## Setup

Python 3.13 with [uv](https://docs.astral.sh/uv/):

```sh
uv sync
.venv/bin/cdash --help
```

Scheduled jobs are systemd `--user` units; see `ops/systemd/README.md`. Secrets
(`COINALYZE_API_KEY` and optional others) go in `~/.config/crypto-dashboard/secrets.env`.

See `CLAUDE.md` for layout, commands and gotchas. The retired Streamlit version is
the git tag `v1-final`.
