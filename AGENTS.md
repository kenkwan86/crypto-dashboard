# Crypto Dashboard

Read `CLAUDE.md` first: it describes the `cdash` app in `src/cdash/`, its jobs, data
stores, the Hyperliquid wallet focus and the test commands.

Protect secret-bearing files (`~/.config/crypto-dashboard/secrets.env`, any `.env`).
Read one only when the user explicitly authorizes that exact file in the current turn,
and never copy keys into code, unit files or output. Tests use synthetic fixtures and
need no credentials.
