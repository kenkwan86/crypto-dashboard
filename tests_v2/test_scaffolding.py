import json
import logging
import os
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from cdash.cli import app
from cdash.logging import setup_logging
from cdash.paths import DataPaths, data_paths
from cdash.settings import KEY_VARIABLES, get_settings, load_secrets


def test_settings_and_cache(monkeypatch, tmp_path):
    settings = get_settings()
    assert settings.data == tmp_path / "data"
    assert (settings.host, settings.port, settings.hl_budget_per_minute) == (
        "100.91.17.94", 8502, 800,
    )
    monkeypatch.setenv("CDASH_DATA", str(tmp_path / "other"))
    assert get_settings() is settings
    get_settings.cache_clear()
    assert get_settings().data == tmp_path / "other"
    monkeypatch.setenv("CDASH_HOST", "127.0.0.1")
    monkeypatch.setenv("CDASH_PORT", "9000")
    monkeypatch.setenv("CDASH_HL_BUDGET_PER_MINUTE", "400")
    get_settings.cache_clear()
    assert get_settings().host == "127.0.0.1"
    assert get_settings().port == 9000
    assert get_settings().hl_budget_per_minute == 400
    monkeypatch.setenv("CDASH_HL_BUDGET_PER_MINUTE", "801")
    get_settings.cache_clear()
    with pytest.raises(ValidationError):
        get_settings()


def test_default_data_root(monkeypatch):
    monkeypatch.delenv("CDASH_DATA")
    assert get_settings().data == Path("/home/kk/data/crypto-dashboard")


def test_paths(tmp_path):
    paths = data_paths()
    assert paths == DataPaths(tmp_path / "data")
    assert paths.db_path == paths.root / "market.duckdb"
    assert paths.app_db == paths.root / "app.db"
    assert paths.db_lock == paths.root / "locks/db.lock"
    assert paths.hl_budget == paths.root / "locks/hl-budget.json"
    assert paths.job_lock("wallets-score") == paths.root / "locks/wallets-score.lock"
    with pytest.raises(ValueError):
        paths.job_lock("../escape")
    paths.ensure()
    paths.ensure()
    for name in ("generations", "wallet_trades", "locks", "logs", "status", "backups", "briefs"):
        assert getattr(paths, name).is_dir()
    assert not paths.current.exists()
    assert not paths.db_path.exists()
    assert not paths.app_db.exists()


def test_secrets_are_explicit_and_process_wins(tmp_path, monkeypatch):
    assert all(key not in os.environ for key in KEY_VARIABLES)
    secret_file = tmp_path / ".config/crypto-dashboard/secrets.env"
    secret_file.parent.mkdir(parents=True)
    secret_file.write_text("# synthetic only\nCOINALYZE_API_KEY = 'fixture-one'\n"
                           'OPENAI_API_KEY="fixture=two"\nTRADYTICS_API_KEY=file-value\n'
                           "UNKNOWN_KEY=ignored\nmalformed\n", encoding="utf-8")
    get_settings()
    assert "COINALYZE_API_KEY" not in os.environ
    monkeypatch.setenv("TRADYTICS_API_KEY", "process-value")
    # Register cleanup for variables installed by the loader.
    monkeypatch.setenv("COINALYZE_API_KEY", "")
    monkeypatch.delenv("COINALYZE_API_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.delenv("OPENAI_API_KEY")
    load_secrets(secret_file)
    assert os.environ["COINALYZE_API_KEY"] == "fixture-one"
    assert os.environ["OPENAI_API_KEY"] == "fixture=two"
    assert os.environ["TRADYTICS_API_KEY"] == "process-value"
    assert "UNKNOWN_KEY" not in os.environ
    load_secrets(tmp_path / "absent")
    logger = setup_logging("secrets")
    logger.warning("Loaded %s", os.environ["COINALYZE_API_KEY"])
    output = (data_paths().logs / "secrets.log").read_text()
    assert "fixture-one" not in output
    assert "[REDACTED]" in output


def test_redaction_in_both_handlers(monkeypatch, capsys):
    paths = data_paths()
    setup_logging("test", paths=paths)
    logger = setup_logging("test", paths=paths)
    assert len(logger.handlers) == 2
    # Values installed after configuration must also be masked.
    for index, key in enumerate(KEY_VARIABLES):
        monkeypatch.setenv(key, f"synthetic-secret-{index}")
    child = logging.getLogger("cdash.test")
    for key in KEY_VARIABLES:
        child.warning("literal " + os.environ[key])
        child.warning("argument %s", os.environ[key])
    try:
        raise ValueError(os.environ["OPENAI_API_KEY"])
    except ValueError:
        child.exception("failed")
    for output in (capsys.readouterr().err, (paths.logs / "test.log").read_text()):
        assert "[REDACTED]" in output
        assert "ValueError" in output
        assert "synthetic-secret" not in output


@pytest.mark.parametrize("family", [socket.AF_INET, socket.AF_INET6])
def test_socket_guard(family):
    # Exercise the installed guards without creating an OS socket: the sandbox
    # can prohibit socket creation before connect is reached.
    sock = SimpleNamespace(family=family)
    for connect in (socket.socket.connect, socket.socket.connect_ex):
        with pytest.raises(AssertionError, match="Network access"):
            connect(sock, ("127.0.0.1", 443))
    with pytest.raises(AssertionError, match="Network access"):
        socket.create_connection(("example.invalid", 443))
    with pytest.raises(AssertionError, match="Network access"):
        socket.getaddrinfo("example.invalid", 443)



STUBS = {
    "tick": 1, "collect": 2, "daily": 2, "weekly": 5, "setups": 5, "brief": 5,
    "wallets stream": 4, "wallets score": 4, "universe": 2, "serve": 3,
    "backfill": 2, "import": 2, "validate": 1, "backup": 1, "compact": 1,
}


@pytest.mark.parametrize("command,phase", STUBS.items())
def test_cli_stubs(command, phase):
    result = CliRunner().invoke(app, command.split())
    assert result.exit_code == 2
    assert f"not implemented yet (phase {phase})" in result.output
    assert not data_paths().root.exists()


def test_cli_help_and_paths():
    runner = CliRunner()
    assert runner.invoke(app, ["--help"]).exit_code == 0
    assert runner.invoke(app, ["wallets", "--help"]).exit_code == 0
    result = runner.invoke(app, ["paths"])
    assert result.exit_code == 0
    paths = json.loads(result.output)
    assert paths["root"] == str(get_settings().data)
    assert paths["current"] == str(get_settings().data / "serving/current")
    assert len(paths) == 16
    assert all(value.startswith(paths["root"]) for value in paths.values())
    assert not data_paths().root.exists()
