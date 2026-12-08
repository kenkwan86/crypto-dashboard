"""Command surface for the v2 rebuild."""

import json
from typing import Annotated

import typer

from cdash.paths import data_paths

app = typer.Typer(add_completion=False, pretty_exceptions_show_locals=False,
                  help="Crypto derivatives dashboard jobs and utilities.")
wallets_app = typer.Typer(help="Wallet activity and scoring.")
app.add_typer(wallets_app, name="wallets")


@app.command("brief")
def brief_cmd() -> None:
    """Daily brief from the current serving generation (claude -p, no tools)."""
    from datetime import UTC, datetime

    from cdash.briefs import daily
    from cdash.logging import setup_logging

    paths = data_paths()
    setup_logging("brief", paths=paths)
    raise typer.Exit(daily(paths, datetime.now(UTC)))


@app.command("weekly")
def weekly_cmd() -> None:
    """Grade alerts, rebuild the universe, then write the weekly review."""
    from datetime import UTC, datetime

    from cdash.briefs import weekly
    from cdash.logging import setup_logging

    paths = data_paths()
    setup_logging("weekly", paths=paths)
    raise typer.Exit(weekly(paths, datetime.now(UTC), emit=typer.echo))


backfill_app = typer.Typer(help="Hyperliquid history through the shared request budget.")
app.add_typer(backfill_app, name="backfill")


@backfill_app.command("hl-funding")
def hl_funding_cmd(
    days: int | None = typer.Option(None, '--days', min=1),
    coins: Annotated[list[str] | None, typer.Option('--coins', help="Repeat for each HL coin.")] = None,
) -> None:
    from datetime import UTC, datetime

    from cdash.pipeline.backfill import backfill

    raise typer.Exit(backfill(data_paths(), datetime.now(UTC), kind='funding',
                              days=days, coins=coins, emit=typer.echo))


@backfill_app.command("hl-candles")
def hl_candles_cmd(
    interval: str = typer.Option('1h', '--interval'),
    coins: Annotated[list[str] | None, typer.Option('--coins', help="Repeat for each HL coin.")] = None,
) -> None:
    from datetime import UTC, datetime

    from cdash.pipeline.backfill import backfill

    if interval not in {'1h', '1d'}:
        raise typer.BadParameter('Interval must be 1h or 1d')
    raise typer.Exit(backfill(data_paths(), datetime.now(UTC), kind='candles',
                              interval=interval, coins=coins, emit=typer.echo))


import_app = typer.Typer(help="Read-only imports from older stores.")
app.add_typer(import_app, name="import")


@import_app.command("v1")
def import_v1_cmd(
    source: str = typer.Option('/home/kk/code/crypto-dashboard/data', '--source'),
    dry_run: bool = typer.Option(False, '--dry-run'),
) -> None:
    """Reconcile v1 parquet and import it without changing the source tree."""
    from datetime import UTC, datetime
    from pathlib import Path

    from cdash.importer.v1 import import_v1

    raise typer.Exit(import_v1(data_paths(), datetime.now(UTC), Path(source), dry_run=dry_run,
                              emit=typer.echo))


@app.command("serve")
def serve_cmd() -> None:
    """Serve the immutable dashboard snapshots on the configured Tailscale address."""
    import uvicorn

    from cdash.settings import get_settings
    from cdash.web.app import create_app

    settings = get_settings()
    uvicorn.run(create_app(data_paths()), host=settings.host, port=settings.port)


@app.command("collect")
def collect_cmd() -> None:
    """Collect hourly reference markets using the latest universe membership."""
    from datetime import UTC, datetime

    from cdash.pipeline.collect import collect
    from cdash.settings import load_secrets

    load_secrets()
    raise typer.Exit(collect(data_paths(), now=datetime.now(UTC)))


@app.command("daily")
def daily_cmd() -> None:
    """Capture options, leaderboard and the reference universe."""
    from datetime import UTC, datetime

    from cdash.pipeline.daily import daily

    raise typer.Exit(daily(data_paths(), now=datetime.now(UTC)))


@app.command("universe")
def universe_cmd() -> None:
    """Record the crypto reference universe using stored Hyperliquid snapshots."""
    from datetime import UTC, datetime

    from cdash.universe import universe

    raise typer.Exit(universe(data_paths(), now=datetime.now(UTC)))


@app.command("tick")
def tick_cmd() -> None:
    """Collect every Hyperliquid venue into a five-minute observation."""
    from datetime import UTC, datetime

    from cdash.pipeline.tick import tick

    raise typer.Exit(tick(data_paths(), now=datetime.now(UTC)))


@app.command("validate")
def validate_cmd() -> None:
    """Initialize local stores and report counts from a locked read-only session."""
    from cdash.config import load_instruments
    from cdash.store import app_db, market

    config = load_instruments()
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, "validate") as conn:
        market.run_migrations(conn)
    with app_db.connect(paths, write=True):
        pass
    with market.connect(paths, write=False) as conn:
        as_of = conn.execute("SELECT current_timestamp").fetchone()[0]
        typer.echo(f"Source: {paths.db_path}; as of {as_of.isoformat()}")
        for (table,) in conn.execute("SHOW TABLES").fetchall():
            count = conn.execute(f"SELECT count(*) FROM {market.identifier(table)}").fetchone()[0]
            typer.echo(f"{table}: {count}")

        unknown = {row[0] for row in conn.execute(
            "SELECT instrument_id FROM instruments WHERE asset_class = 'unclassified'"
        ).fetchall()}
        unknown.update(key for key, value in config.instruments.items()
                       if value.asset_class == 'unclassified')
        typer.echo("Unclassified instruments (config and observed markets):")
        for instrument_id in sorted(unknown):
            typer.echo(instrument_id)


@app.command("paths")
def paths_cmd() -> None:
    """Print resolved runtime paths without creating directories or loading secrets."""
    paths = data_paths()
    names = (
        "root", "db_path", "app_db", "serving", "generations", "current", "spool",
        "wallet_trades", "locks", "db_lock", "hl_budget", "logs", "status", "backups", "briefs",
    )
    result = {name: str(getattr(paths, name)) for name in names}
    result["job_lock"] = str(paths.locks / "<job>.lock")
    typer.echo(json.dumps(result, indent=2))


@app.command("backup")
def backup_cmd() -> None:
    """Verify backups of market and app state and keep the newest seven."""
    from datetime import UTC, datetime

    from cdash.ops.backup import backup

    raise typer.Exit(backup(data_paths(), now=datetime.now(UTC)))


@app.command("compact")
def compact_cmd(dry_run: bool = typer.Option(False, "--dry-run")) -> None:
    """Apply wallet retention and reclaim space, or preview deleted row counts."""
    from datetime import UTC, datetime

    from cdash.ops.compact import compact

    raise typer.Exit(compact(data_paths(), now=datetime.now(UTC), dry_run=dry_run))


analytics_app = typer.Typer(help="Read-only v1 analytics and descriptive context.")
app.add_typer(analytics_app, name="analytics")


@analytics_app.command("run")
def analytics_run_cmd(as_of: str | None = typer.Option(None, '--as-of')) -> None:
    from cdash.analytics.data_access import analytics_now
    from cdash.analytics.run import row_counts, run

    try:
        now = analytics_now(as_of)
    except (ValueError, TypeError) as error:
        raise typer.BadParameter('Use an ISO-8601 timestamp for --as-of') from error
    paths = data_paths()
    outputs = run(paths, now)
    typer.echo(f'Source: {paths.db_path}; as of {now.isoformat()}')
    for name, count in row_counts(outputs):
        typer.echo(f'{name}: {count} rows')


parity_app = typer.Typer(help="Frozen-input analytics parity.")
app.add_typer(parity_app, name="parity")


@parity_app.command("v1")
def parity_v1_cmd(
    v1_data: str = typer.Option(..., '--v1-data'),
    as_of: str | None = typer.Option(None, '--as-of'),
    report: str | None = typer.Option(None, '--report'),
) -> None:
    from cdash.analytics.data_access import analytics_now
    from cdash.parity.v1 import parity

    try:
        now = analytics_now(as_of)
        code = parity(v1_data, now, report, emit=typer.echo)
    except (ValueError, TypeError) as error:
        raise typer.BadParameter(str(error)) from error
    raise typer.Exit(code)


costs_app = typer.Typer(help="Observe book costs without running setup tests.")
app.add_typer(costs_app, name="costs")


@costs_app.command("sample")
def costs_sample_cmd(markets: int = typer.Option(5, '--markets', min=1)) -> None:
    """Sample the top N fresh-OI Hyperliquid markets per asset class."""
    from datetime import UTC, datetime

    from cdash.setups.costs import sample

    raise typer.Exit(sample(data_paths(), datetime.now(UTC), markets=markets, emit=typer.echo))


setups_app = typer.Typer(help="Pre-registered offline setup tests.")
app.add_typer(setups_app, name="setups")


@setups_app.command("backtest")
def setups_backtest_cmd(
    setup: str | None = typer.Option(None, '--setup', help='S1-S8 or archive_crowding/archive_regime'),
) -> None:
    """Read market.duckdb read-only and record every result in app.db."""
    from datetime import UTC, datetime

    from cdash.setups.backtest import backtest

    if setup is not None and setup not in {*[f'S{i}' for i in range(1, 9)], 'archive_crowding', 'archive_regime'}:
        raise typer.BadParameter('Choose S1-S8, archive_crowding or archive_regime')
    backtest(data_paths(), datetime.now(UTC), setup, emit=typer.echo)


@setups_app.command("run")
def setups_run_cmd() -> None:
    """Log new alerts from every setup's triggers and grade alerts past their horizon."""
    from datetime import UTC, datetime

    from cdash.logging import setup_logging
    from cdash.setups.live import run

    paths = data_paths()
    setup_logging("setups", paths=paths)
    raise typer.Exit(run(paths, datetime.now(UTC), emit=typer.echo))


if __name__ == "__main__":
    app()


@wallets_app.command("stream")
def wallet_stream_cmd() -> None:
    """Stream public wallet trades into atomic spool batches."""
    import asyncio

    from cdash.wallets.stream import serve

    asyncio.run(serve())


@wallets_app.command("score")
def wallet_score_cmd(
    limit: int | None = typer.Option(None, '--limit', min=1),
    as_of: str | None = typer.Option(None, '--as-of'),
) -> None:
    """Score public wallets; historical cutoffs require stored account snapshots."""
    from cdash.analytics.data_access import analytics_now
    from cdash.logging import setup_logging
    from cdash.wallets.score import score

    now = analytics_now(as_of)
    paths = data_paths()
    setup_logging("wallets-score", paths=paths)
    code = score(paths, now=now, limit=limit, historical=as_of is not None)
    typer.echo(f'Wallet scoring as of {now.isoformat()}; source: Hyperliquid and local wallet history')
    raise typer.Exit(code)


@wallets_app.command('budget-report')
def wallet_budget_report(since: str = typer.Option(..., '--since')):
    """Peak rolling-minute weight and source-part totals since a UTC timestamp."""
    import json

    from cdash.ops.budget import Budget
    from cdash.paths import DataPaths
    from cdash.settings import get_settings
    from cdash.sources.hyperliquid import timestamp

    paths = DataPaths(get_settings().data)
    typer.echo(json.dumps(Budget(paths).report(timestamp(since)), sort_keys=True))


@wallets_app.command("rank")
def wallet_rank_cmd(as_of: str | None = typer.Option(None, '--as-of')) -> None:
    """Rank Hyperliquid wallets from the leaderboard and the trade stream; pick the followed set."""
    from cdash.analytics.data_access import analytics_now
    from cdash.logging import setup_logging
    from cdash.wallets.rank import run

    now = analytics_now(as_of)
    paths = data_paths()
    setup_logging("wallets-rank", paths=paths)
    code = run(paths, now)
    typer.echo(f'Wallet ranking as of {now.isoformat()}; source: Hyperliquid leaderboard and trade stream')
    raise typer.Exit(code)
