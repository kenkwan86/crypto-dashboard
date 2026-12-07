"""Command surface for the phased v2 rebuild. Stubs have no runtime side effects."""

import json

import typer

from cdash.paths import data_paths

app = typer.Typer(add_completion=False, pretty_exceptions_show_locals=False,
                  help="Crypto derivatives dashboard jobs and utilities.")
wallets_app = typer.Typer(help="Wallet activity and scoring.")
app.add_typer(wallets_app, name="wallets")


def _register_stub(target: typer.Typer, name: str, phase: int) -> None:
    def command() -> None:
        typer.echo(f"not implemented yet (phase {phase})", err=True)
        raise typer.Exit(2)

    target.command(name, help=f"Planned for phase {phase}.")(command)


for _name, _phase in {
    "tick": 1, "collect": 2, "daily": 2, "weekly": 5, "setups": 5,
    "brief": 5, "universe": 2, "serve": 3, "backfill": 2, "import": 2,
    "backup": 1, "compact": 1,
}.items():
    _register_stub(app, _name, _phase)
for _name in ("stream", "score"):
    _register_stub(wallets_app, _name, 4)


@app.command("validate")
def validate_cmd() -> None:
    """Initialize local stores and report counts from a locked read-only session."""
    from cdash.store import app_db, market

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


if __name__ == "__main__":
    app()
