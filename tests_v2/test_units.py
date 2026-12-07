"""Offline guardrails for v2 units; no systemd manager or jobs are started."""

import re
import shlex
from pathlib import Path

import pytest

UNITS = Path(__file__).resolve().parents[1] / "ops/systemd"
WORKTREE = "/home/kk/code/crypto-dashboard-v2"


def directives(path):
    """Keep repeated directives, such as Environment and OnCalendar."""
    result = {}
    section = None
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("["):
            section = line.strip("[]")
            continue
        key, value = line.split("=", 1)
        result.setdefault((section, key), []).append(value)
    return result


def calendar_minutes(expression):
    """Expand explicit clock minutes; fail closed on unsupported calendar syntax."""
    clocks = [part for part in expression.split() if ":" in part]
    assert len(clocks) == 1, f"Use an explicit clock in OnCalendar: {expression}"
    fields = clocks[0].split(":")
    assert len(fields) in (2, 3), expression
    minutes = set()
    for component in fields[1].split(","):
        match = re.fullmatch(r"(\*|\d{1,2})(?:\.\.(\d{1,2}))?(?:/(\d+))?", component)
        assert match, f"Unsupported minute syntax: {expression}"
        start, end, step = match.groups()
        first = 0 if start == "*" else int(start)
        last = int(end) if end else (59 if start == "*" or step else first)
        stride = int(step) if step else 1
        assert 0 <= first <= last <= 59 and stride > 0, expression
        minutes.update(range(first, last + 1, stride))
    return minutes


@pytest.mark.parametrize("path", sorted(UNITS.glob("cdash-*.timer")), ids=lambda p: p.name)
def test_timers_avoid_v1_minute(path):
    unit = directives(path)
    calendars = unit[("Timer", "OnCalendar")]
    assert calendars
    for calendar in calendars:
        assert 7 not in calendar_minutes(calendar), (path.name, calendar)
    assert path.with_suffix(".service").is_file()


@pytest.mark.parametrize("path", sorted(UNITS.glob("cdash-*.service")), ids=lambda p: p.name)
def test_services_use_v2_paths_without_unit_secrets(path):
    text = path.read_text()
    assert "8501" not in text
    assert "/home/kk/code/crypto-dashboard/" not in text
    unit = directives(path)
    assert unit[("Service", "WorkingDirectory")] == [WORKTREE]
    environment = dict(
        item.split("=", 1)
        for value in unit[("Service", "Environment")]
        for item in shlex.split(value)
    )
    assert environment["CDASH_DATA"] == "/home/kk/data/crypto-dashboard"
    assert set(environment) <= {"CDASH_DATA", "PYTHONUNBUFFERED"}
    assert ("Service", "EnvironmentFile") not in unit
    for command in unit[("Service", "ExecStart")]:
        assert shlex.split(command)[0] == f"{WORKTREE}/.venv/bin/cdash"


def test_phase_one_unit_contracts():
    tick = directives(UNITS / "cdash-tick.service")
    for key, value in {
        "Type": "oneshot", "ExecStart": f"{WORKTREE}/.venv/bin/cdash tick",
        "SuccessExitStatus": "0 3 75", "TimeoutStartSec": "4min", "Nice": "5", "UMask": "0022",
    }.items():
        assert tick[("Service", key)] == [value]
    assert "PYTHONUNBUFFERED=1" in tick[("Service", "Environment")]
    for job, calendar, persistent in (
        ("tick", "*:00/5:30", "false"),
        ("backup", "*-*-* 03:30:00 UTC", "true"),
        ("compact", "*-*-01 04:30:00 UTC", "true"),
    ):
        timer = directives(UNITS / f"cdash-{job}.timer")
        assert timer[("Timer", "OnCalendar")] == [calendar]
        assert timer[("Timer", "Persistent")] == [persistent]
        assert timer[("Install", "WantedBy")] == ["timers.target"]
        if job == "tick":
            assert timer[("Timer", "AccuracySec")] == ["5s"]


@pytest.mark.parametrize("minute", ["07", "7", "*", "*/1", "00/1", "02/5", "05..10", "00,07,30"])
def test_minute_expansion_detects_collisions(minute):
    assert 7 in calendar_minutes(f"Mon..Fri *-*-* 03:{minute}:30 UTC")


@pytest.mark.parametrize("minute", ["00/5", "*/5", "30", "00,05,10", "10..20/2"])
def test_minute_expansion_allows_safe_schedules(minute):
    assert 7 not in calendar_minutes(f"*:{minute}:30")


@pytest.mark.parametrize("calendar", ["minutely", "hourly", "*:bad:00", "*:60:00"])
def test_unknown_calendar_syntax_requires_review(calendar):
    with pytest.raises(AssertionError):
        calendar_minutes(calendar)


@pytest.mark.parametrize('job,calendar', [
    ('collect', '*-*-* *:22:00 UTC'), ('daily', '*-*-* 00:20:00 UTC'),
])
def test_phase_two_unit_contracts(job, calendar):
    timer = directives(UNITS / f'cdash-{job}.timer')
    service = directives(UNITS / f'cdash-{job}.service')
    assert timer[('Timer', 'OnCalendar')] == [calendar]
    assert service[('Service', 'ExecStart')] == [f'{WORKTREE}/.venv/bin/cdash {job}']
    assert service[('Service', 'SuccessExitStatus')] == ['0 3 75']


def test_web_unit_contract():
    unit = directives(UNITS / 'cdash-web.service')
    for key, value in {
        'Type': 'simple', 'ExecStart': f'{WORKTREE}/.venv/bin/cdash serve',
        'Restart': 'always', 'RestartSec': '5',
    }.items():
        assert unit[('Service', key)] == [value]
    assert unit[('Install', 'WantedBy')] == ['default.target']
    assert unit[('Unit', 'After')] == ['network-online.target tailscaled.service']
    assert unit[('Service', 'ExecStartPre')] == [
        '/usr/bin/timeout 60 /bin/sh -c \'until [ -n "$(tailscale ip -4 2>/dev/null)" ]; do sleep 1; done\''
    ]


def test_wallet_stream_unit():
    unit = directives(UNITS / 'cdash-wallet-stream.service')
    for key, value in {
        'Type': 'simple', 'Restart': 'always', 'RestartSec': '30',
        'KillSignal': 'SIGTERM', 'TimeoutStopSec': '30', 'Nice': '10',
        'ExecStart': f'{WORKTREE}/.venv/bin/cdash wallets stream',
    }.items():
        assert unit[('Service', key)] == [value]
