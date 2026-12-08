"""Daily brief and weekly review.

A facts bundle is built only from the current serving generation and app.db (the
weekly review adds read-only wallet and universe tables). Every fact carries an
as_of, a source and its age; anything missing is listed as a gap. The bundle goes
to `claude -p` with no tools. The result, or the reason it failed, is stored in
app.db and, on success, as markdown under <data root>/briefs/.
"""
import json
import logging
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from cdash.serving.reader import open_current
from cdash.setups.config import load_setups, setups_hash
from cdash.setups.data import utc
from cdash.setups.state import clean, horizon_hours, records_by_hash, stamp
from cdash.store import app_db

log = logging.getLogger('cdash.briefs')

TIMEOUT_S = 600
MIN_BODY = 200
STALE_GENERATION_H = 2.0
TIME_COLUMNS = ('observed_at', 'ts', 'hour', 'day', 'date', 'as_of')
DROP = {'metrics', 'raw', 'bucket_key'}

RULES = """Rules:
- Use only the supplied facts. Never use remembered numbers, prices or news.
- Every fact has as_of, source and age_hours. State the age of each input you cite.
- Anything listed under gaps is unavailable, never neutral. Say what is missing.
- Do not draw a conclusion from an input older than 24 hours (intraday inputs: older than 2 hours); say so instead.
- No sizing, leverage or execution advice. Plain English with the specific numbers. Markdown, no preamble."""

DAILY_SECTIONS = ('What changed overnight', 'Live setups', 'Leverage and cascades', 'Off-hours board',
                  'Regime', 'Wallets', 'What would change this view')

DAILY_SYSTEM = f"""You are a crypto derivatives strategist writing the daily brief for one trader.
The dashboard shows each section in its own small box, so be short and scannable.
Reply with one JSON object and nothing else (no code fence, no preamble):
{{"bottom_line": "one to three sentences",
  "sections": [{{"title": "...", "headline": "one sentence, the key point", "points": ["...", "..."]}}]}}
Sections, in this order, with exactly these titles: {', '.join(DAILY_SECTIONS)}.
- Each section: a headline of at most 25 words and two to four points of at most 30 words each, with the specific numbers.
- Live setups: only setups whose status is passed. If none, the headline is exactly: No setup has passed its test yet. Points give open alerts and what would invalidate them.
- Off-hours board: include only when cash markets are closed and facts exist; otherwise leave the section out.
- Wallets: the biggest followed-wallet position changes and new entries in the top rankings.
- Points may use **bold** for the one number that matters; no other markdown.
{RULES.replace('Markdown, no preamble.', 'Plain text inside the JSON strings.')}"""

WEEKLY_SYSTEM = f"""You are a crypto derivatives strategist writing the Sunday weekly review for one trader.
Structure, in this order:
1. Bottom line: one to three sentences, first.
2. The week's alerts and how they were graded (net of costs), by setup.
3. How each setup's live record moved this week, S7 included; say plainly when samples are too small to read.
4. Wallet rank persistence and who entered or left the followed set.
5. Universe changes.
6. Regime narrative from the supplied leverage, funding and options facts.
7. What to watch next week.
{RULES}"""

UNITS = {'funding_per_hour': 'fraction per hour (x10000 for bp)', 'oi_usd': 'USD notional',
         'oi_change_24h': 'fraction (0.05 = +5%)', 'net outcome': 'bp net of costs, except S3 (volatility points)'}


def structured_brief(text):
    """The daily brief JSON as a normalised string, or None when the reply is not usable JSON."""
    raw = (text or '').strip()
    start, end = raw.find('{'), raw.rfind('}')
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(raw[start:end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get('bottom_line'), str):
        return None
    sections = []
    for item in data.get('sections') or []:
        if not isinstance(item, dict) or not str(item.get('title') or '').strip():
            continue
        points = [str(point).strip() for point in item.get('points') or [] if str(point).strip()]
        sections.append(dict(title=str(item['title']).strip(),
                             headline=str(item.get('headline') or '').strip(), points=points))
    if not data['bottom_line'].strip() or not sections:
        return None
    return json.dumps(dict(bottom_line=data['bottom_line'].strip(), sections=sections), ensure_ascii=False)


def brief_markdown(body):
    """Markdown for the archive file: structured briefs are expanded, markdown passes through."""
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return body
    if not isinstance(data, dict) or 'sections' not in data:
        return body
    lines = ['## Bottom line', '', data['bottom_line']]
    for section in data['sections']:
        lines += ['', '## ' + section['title'], '']
        if section.get('headline'):
            lines += [section['headline'], '']
        lines += ['- ' + point for point in section.get('points', [])]
    return '\n'.join(lines)


class BriefError(Exception):
    """A brief could not be produced; the message is stored as the reason."""


class Bundle:
    def __init__(self, kind, now, snapshot):
        self.kind, self.now, self.snapshot = kind, utc(now), snapshot
        self.facts, self.gaps = [], []

    def add(self, fact_id, title, as_of, source, value):
        stamped = utc(as_of) if as_of is not None and not pd.isna(as_of) else None
        self.facts.append({
            'id': fact_id, 'title': title,
            'as_of': stamped.isoformat() if stamped is not None else self.snapshot.as_of,
            'source': source or 'serving snapshot',
            'age_hours': round((self.now - (stamped or utc(self.snapshot.as_of))).total_seconds() / 3600, 1),
            'value': value})

    def gap(self, text):
        self.gaps.append(text)

    def table(self, artifact, fact_id, title, *, limit=15, pick=None, period=None):
        """One fact from an artifact. `period` dates rows by the end of the period they cover
        (a daily row stamped 00:00 covers the whole day), so ages are not overstated."""
        frame = self.snapshot.table(artifact)
        notes = self.snapshot.manifest.get('notes', {})
        if frame is None or frame.empty:
            self.gap(f'{title}: ' + (notes.get(artifact) or ('not in the serving generation' if frame is None
                                                             else 'no rows')))
            return
        if pick is not None:
            frame = pick(frame)
        frame = frame.drop(columns=[c for c in DROP if c in frame]).head(limit)
        column = next((c for c in TIME_COLUMNS if c in frame), None)
        as_of = pd.to_datetime(frame[column], utc=True).max() if column else None
        if as_of is not None and period is not None and not pd.isna(as_of):
            as_of = min(as_of + period, self.now)
        sources = sorted(frame['source'].dropna().astype(str).unique())[:5] if 'source' in frame else []
        self.add(fact_id, title, as_of, ', '.join(sources) or f'serving artifact {artifact}',
                 json.loads(frame.to_json(orient='records', date_format='iso')))

    def as_dict(self):
        return clean({'kind': self.kind, 'generated_at': self.now.isoformat(),
                      'generation_id': self.snapshot.generation_id,
                      'generation_as_of': self.snapshot.as_of, 'facts': self.facts,
                      'gaps': self.gaps, 'units': UNITS})


def _latest_options(frame):
    """The newest observation of each options component per currency (every expiry for the
    term structure and 25-delta skew; one row each for DVOL and the vol spread)."""
    if not {'ts', 'component', 'currency'} <= set(frame):
        return frame
    newest = frame.groupby(['component', 'currency']).ts.transform('max')
    keep = frame[frame.ts.eq(newest) & frame.component.ne('rr25')]  # the term structure carries RR25
    return keep.dropna(axis=1, how='all').sort_values(['component', 'currency'])


def _largest(column, n=15):
    return lambda f: f.reindex(f[column].abs().sort_values(ascending=False).index) if column in f else f


def serving_facts(bundle):
    """Facts from the serving generation and the setup state published with it."""
    snap = bundle.snapshot
    bundle.table('leverage_map', 'leverage_map', 'Open interest by asset class', limit=12)
    bundle.table('movers', 'movers_24h', 'Biggest 24h OI and funding movers', limit=20,
                 pick=lambda f: f[f.period.eq('24h')] if 'period' in f else f)
    bundle.table('liquidations_24h', 'liquidations_24h', 'Rolling 24h liquidations by coin', limit=10,
                 pick=lambda f: f.sort_values('total_usd', ascending=False) if 'total_usd' in f else f)
    bundle.table('top_flush_now', 'flush_now', 'Current flush observations', limit=10)
    bundle.table('offhours_board', 'offhours', 'Off-hours move board', limit=15,
                 pick=_largest('move_since_cash_close'))
    bundle.table('regime', 'regime', 'Regime score and components (daily; as_of is the end of the day)',
                 limit=3, pick=lambda f: f.sort_values('ts', ascending=False) if 'ts' in f else f,
                 period=pd.Timedelta(days=1))
    bundle.table('options_metrics', 'options', 'Options context (DVOL, skew, term structure)', limit=48,
                 pick=_latest_options)
    bundle.table('consensus', 'wallet_consensus', 'Followed-wallet consensus', limit=15)
    bundle.table('prints_feed', 'wallet_prints', 'Newest followed-wallet prints', limit=15)
    bundle.table('wallet_rankings', 'wallet_rankings', 'Top ranked human-paced wallets by segment (30-day PnL)',
                 limit=20, pick=lambda f: f[f.tradytics_rank.notna()].sort_values(['tradytics_rank', 'segment'])
                 if 'tradytics_rank' in f else f)
    state = snap.json('setups_state')
    if state is None:
        bundle.gap('Setups: setups_state is not in the serving generation')
    else:
        from cdash.web.setups import direction_label
        slim = [{'id': s['id'], 'name': s['name'], 'status': s['status'], 'horizon': s['horizon'],
                 'open_alerts': [{**a, 'direction': direction_label(s['id'], a.get('direction'))}
                                 for a in s['open_alerts']],
                 'records': s['records']} for s in state['setups']]
        bundle.add('setups', 'Setup status, open alerts and live records', state['as_of'], state['source'], slim)
        bundle.gaps.extend(state.get('gaps', []))
    health = snap.json('health')
    if health:
        bundle.add('source_health', 'Source status at the last publish', health.get('as_of'),
                   'serving health artifact', health.get('per_source_status'))
    else:
        bundle.gap('Source health: not in the serving generation')


def daily_bundle(paths, now):
    snap = open_current(paths)
    if snap.kind == 'empty' or not snap.as_of:
        raise BriefError('No serving generation exists yet; nothing to summarise.')
    bundle = Bundle('daily', now, snap)
    age = (bundle.now - utc(snap.as_of)).total_seconds() / 3600
    if age > STALE_GENERATION_H:
        bundle.gap(f'The serving generation is {age:.1f} hours old (as of {snap.as_of}); intraday inputs are stale.')
    if snap.stale_note:
        bundle.gap(snap.stale_note)
    serving_facts(bundle)
    return bundle.as_dict()


def weekly_bundle(paths, now, *, universe_status=None):
    from cdash.store import market
    snap = open_current(paths)
    if snap.kind == 'empty' or not snap.as_of:
        raise BriefError('No serving generation exists yet; nothing to review.')
    now = utc(now)
    since = now - pd.Timedelta('7D')
    bundle = Bundle('weekly', now, snap)
    bundle.table('leverage_map', 'leverage_map', 'Open interest by asset class', limit=12)
    bundle.table('regime', 'regime', 'Regime score and components (daily; as_of is the end of the day)', limit=7,
                 pick=lambda f: f.sort_values('ts', ascending=False) if 'ts' in f else f, period=pd.Timedelta(days=1))
    bundle.table('options_metrics', 'options', 'Options context', limit=48, pick=_latest_options)
    if universe_status not in (None, 0, 3):
        bundle.gap(f'Universe rebuild did not complete ({universe_status}); universe changes may be incomplete.')
    _setup_week(bundle, paths, now, since)
    if paths.db_path.exists():
        with market.connect(paths, write=False, wait_s=60) as conn:
            _wallet_week(bundle, conn, now, since)
            _universe_week(bundle, conn, now, since, universe_status)
    else:
        bundle.gap('Wallet and universe changes: market database does not exist')
    return bundle.as_dict()


def _setup_week(bundle, paths, now, since):
    if not paths.app_db.exists():
        bundle.gap('Setup alerts and records: app.db does not exist yet')
        return
    current = setups_hash()
    with app_db.connect(paths) as app:
        alerts = [dict(r) for r in app.execute(
            '''SELECT a.alert_id, a.setup, a.instrument_id, a.ts, a.direction, a.entry_price, a.status,
                      a.setups_hash, g.return_net, g.outcome, g.graded_at
               FROM alerts a LEFT JOIN alert_grades g ON g.alert_id = a.alert_id
               WHERE a.ts >= ? ORDER BY a.ts''', [stamp(since)])]
        from cdash.web.setups import direction_label
        alerts = [{**a, 'direction': direction_label(a['setup'], a['direction'])} for a in alerts]
        bundle.add('week_alerts', 'Alerts fired in the last 7 days with outcomes (net of costs)',
                   now, 'app.db alerts, alert_grades', alerts)
        if not alerts:
            bundle.gap('No alert fired in the last 7 days.')
        changes = []
        for spec in load_setups().setups:
            h = horizon_hours(spec)
            changes.append({'setup': spec.id, 'name': spec.name,
                            'record_now': records_by_hash(app, spec.id, h, current=current),
                            'record_7d_ago': records_by_hash(app, spec.id, h, graded_by=since, current=current)})
        bundle.add('setup_records', 'Live record per setup now and 7 days ago, by pre-registration hash',
                   now, 'app.db alerts, alert_grades', changes)


def _wallet_week(bundle, conn, now, since):
    tables = {r[0] for r in conn.execute('SHOW TABLES').fetchall()}
    if 'wallet_scores' not in tables:
        bundle.gap('Wallet persistence and followed-set changes: wallet_scores does not exist')
        return
    scores = conn.execute('SELECT date, segment, address, followed FROM wallet_scores WHERE date <= ?',
                          [now.date()]).df()
    if scores.empty:
        bundle.gap('Wallet persistence and followed-set changes: wallet_scores is empty')
        return
    changes = {}
    for segment, group in scores.groupby('segment'):
        latest = group.date.max()
        before = group[group.date <= pd.Timestamp(since.date())].date.max()
        if pd.isna(before):
            bundle.gap(f'Followed-set changes for {segment}: no ranking from a week ago')
            continue
        new = set(group.loc[group.date.eq(latest) & group.followed.eq(True), 'address'])
        old = set(group.loc[group.date.eq(before) & group.followed.eq(True), 'address'])
        changes[segment] = {'latest_ranking': str(pd.Timestamp(latest).date()),
                            'compared_with': str(pd.Timestamp(before).date()),
                            'entered': sorted(new - old), 'exited': sorted(old - new), 'followed_now': len(new)}
    if changes:
        bundle.add('followed_set', 'Wallets that entered or left the followed set', scores.date.max(),
                   'market.duckdb wallet_scores', changes)
    if 'wallet_rank_persistence' in tables:
        rows = conn.execute('SELECT * FROM wallet_rank_persistence WHERE date <= ? ORDER BY date DESC LIMIT 14',
                            [now.date()]).df()
        if rows.empty:
            bundle.gap('Wallet rank persistence: no rows')
        else:
            bundle.add('rank_persistence', 'Share of the top ranks retained after one week and one month',
                       rows.date.max(), 'market.duckdb wallet_rank_persistence',
                       json.loads(rows.to_json(orient='records', date_format='iso')))
    else:
        bundle.gap('Wallet rank persistence: table does not exist')


def _universe_week(bundle, conn, now, since, universe_status):
    members = conn.execute('SELECT as_of, instrument_id FROM universe_membership WHERE as_of <= ?', [now]).df()
    if members.empty:
        bundle.gap('Universe changes: no membership snapshots')
        return
    snapshots = sorted(members.as_of.unique())
    latest = snapshots[-1]
    earlier = [s for s in snapshots if pd.Timestamp(s) <= since]
    if not earlier:
        bundle.gap('Universe changes: no snapshot from a week ago to compare with')
        return
    new = set(members.loc[members.as_of.eq(latest), 'instrument_id'])
    old = set(members.loc[members.as_of.eq(earlier[-1]), 'instrument_id'])
    bundle.add('universe_changes', 'Universe additions and removals over the last 7 days', latest,
               'market.duckdb universe_membership',
               {'latest_snapshot': str(latest), 'compared_with': str(earlier[-1]),
                'added': sorted(new - old), 'removed': sorted(old - new), 'members_now': len(new)})


def find_claude():
    for candidate in (shutil.which('claude'), str(Path.home() / '.local/bin/claude')):
        if candidate and Path(candidate).exists():
            return candidate
    return 'claude'


def ask_claude(prompt, model):
    """claude -p on the machine's login: no tools, one prompt on stdin."""
    try:
        result = subprocess.run([find_claude(), '-p', '--model', model, '--tools', ''], input=prompt,
                                capture_output=True, text=True, encoding='utf-8', timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired as error:
        raise BriefError(f'claude timed out after {TIMEOUT_S} seconds') from error
    except OSError as error:
        raise BriefError(f'claude could not be started ({type(error).__name__})') from error
    if result.returncode != 0:
        # claude -p reports some errors (for example not logged in) on stdout.
        detail = (result.stderr.strip() or result.stdout.strip())[:500]
        raise BriefError(f'claude failed ({result.returncode}): {detail}')
    body = result.stdout.strip()
    if len(body) < MIN_BODY:
        raise BriefError(f'claude returned only {len(body)} characters: {body[:200]}')
    return body


def store(paths, kind, now, bundle, status, body, model, reason):
    now = utc(now)
    as_of = (bundle or {}).get('generation_as_of') or now.isoformat()
    brief_id = f'{kind}-{now:%Y%m%dT%H%M%S}'
    with app_db.connect(paths, write=True) as app:
        app.execute('''INSERT OR REPLACE INTO briefs (brief_id, as_of, kind, body, created_at,
            generation_id, facts_json, status, model, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    [brief_id, as_of, kind, body, datetime.now(UTC).isoformat(),
                     (bundle or {}).get('generation_id'), json.dumps(bundle, allow_nan=False) if bundle else None,
                     status, model, reason])
    if status == 'ok':
        paths.briefs.mkdir(parents=True, exist_ok=True)
        target = paths.briefs / f'{now:%Y-%m-%d}-{kind}.md'
        target.write_text(f'# {kind.title()} brief {now:%Y-%m-%d}\n\nAs of {as_of} · generation '
                          f"{(bundle or {}).get('generation_id')} · model {model}\n\n{brief_markdown(body)}\n",
                          encoding='utf-8')
    return brief_id


def generate(paths, kind, now, make_bundle, system, *, model=None) -> int:
    """Build facts, ask claude, store the brief or a failed row. Returns an exit code."""
    from cdash.settings import get_settings
    model = model or get_settings().brief_model
    paths.ensure()
    bundle = None
    try:
        bundle = make_bundle()
        prompt = (f"{system}\n\nWrite the {kind} brief from this facts bundle (JSON):\n\n"
                  + json.dumps(bundle, default=str, allow_nan=False))
        body = ask_claude(prompt, model)
        if kind == 'daily':
            # Structured replies render as boxes; anything else is kept as markdown.
            body = structured_brief(body) or body
    except BriefError as error:
        reason = str(error)
    except Exception as error:
        log.exception('%s brief failed', kind)
        reason = f'Facts could not be built ({type(error).__name__}: {str(error)[:200]})'
    else:
        store(paths, kind, now, bundle, 'ok', body, model, None)
        return 0
    store(paths, kind, now, bundle, 'failed', None, model, reason)
    log.error('%s brief failed: %s', kind, reason)
    return 1


def daily(paths, now) -> int:
    now = utc(now)
    return generate(paths, 'daily', now, lambda: daily_bundle(paths, now), DAILY_SYSTEM)


def weekly(paths, now, *, emit=print) -> int:
    """Grade, rebuild the universe, then review the week."""
    from cdash.setups import live
    from cdash.universe import universe
    now = utc(now)
    status = {}
    for name, step in (('grading', lambda: live.run(paths, now, emit=emit, evaluate=False)),
                       ('universe', lambda: universe(paths, now))):
        try:
            status[name] = step()
        except Exception as error:
            log.exception('weekly %s failed', name)
            status[name] = type(error).__name__
    emit(f'Weekly steps: {status}')

    def bundle():
        result = weekly_bundle(paths, now, universe_status=status.get('universe'))
        if status.get('grading') not in (0, 3):
            result['gaps'].append(f"Grading did not complete ({status.get('grading')}); outcomes may be missing.")
        return result

    return generate(paths, 'weekly', now, bundle, WEEKLY_SYSTEM)
