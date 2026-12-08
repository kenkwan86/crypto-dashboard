"""HUD-style shell. Requests read one immutable serving generation, never market storage."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import plotly
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.gzip import GZipMiddleware

from cdash.paths import DataPaths, data_paths
from cdash.serving import reader
from cdash.store import app_db

from . import wallets
from .debug import TracedSnapshot
from .formatting import FILTERS, market
from .health import summaries
from .pages import build_page

HERE = Path(__file__).parent
NAV_GROUPS = (
    ('Now', (('Home', '/'),)),
    ('Markets', (('Crypto', '/crypto'), ('Equity and macro', '/tradfi'))),
    ('Positioning', (('Leverage', '/leverage'), ('Liquidations', '/liquidations'))),
    ('Wallets', (('Top wallets', '/wallets'), ('Flow', '/flow'), ('Consensus', '/consensus'))),
    ('Context', (('Regime', '/regime'),)),
    ('Research', (('Setups', '/setups'), ('Lab', '/lab'))),
    ('System', (('Data health', '/health'),)),
)


def health_context(snapshot, now):
    """Present published facts only; missing operational history stays explicitly unknown."""
    health = snapshot.json('health') or {}
    sources = []
    for name, value in health.get('per_source_status', {}).items():
        item = value if isinstance(value, dict) else {'status': value}
        sources.append({'source': name, **item})
    latest = snapshot.table('latest_snapshots')
    unknown = None
    if latest is not None and {'asset_class', 'instrument_id'} <= set(latest.columns):
        unknown = sorted(latest.loc[latest.asset_class == 'unclassified',
                                    'instrument_id'].dropna().unique())
    jobs = {}
    for run in health.get('jobs', health.get('run_times', [])):
        if str(run.get('job', '')).startswith('backfill-'):
            name = run['job']
            if name not in jobs or str(run.get('started_at')) > str(jobs[name].get('started_at')):
                jobs[name] = run
    for item in sources:
        if item['source'].startswith('backfill-'):
            name = item['source'].split(':')[0]
            if name not in jobs:
                jobs[name] = dict(job=name, status=item.get('status'), started_at=item.get('as_of'))
    chips, groups = summaries(sources, now)
    return dict(health=health, sources=chips, source_groups=groups, jobs=list(jobs.values()), unclassified=unknown)


def create_app(paths: DataPaths | None = None, *, debug: bool = False) -> FastAPI:
    paths = paths if paths is not None else data_paths()
    app = FastAPI(title='Crypto Dashboard')
    app.state.paths = paths
    templates = Jinja2Templates(directory=HERE / 'templates')
    templates.env.filters.update(FILTERS)
    # Cache-busting stamp for /static links: changes whenever any static file changes.
    import hashlib
    stamp = hashlib.sha256(b''.join(f.read_bytes() for f in sorted((HERE / 'static').glob('*')) if f.is_file())).hexdigest()[:10]
    templates.env.globals['asset_v'] = lambda: stamp
    app.add_middleware(GZipMiddleware, minimum_size=1000)

    @app.middleware('http')
    async def serving_request(request: Request, call_next):
        # HUD's host gate, extended to this machine's Tailscale names.
        host = (request.url.hostname or '').lower()
        if host not in {'100.91.17.94', 'localhost', '127.0.0.1', 'testserver'} and not host.startswith('kk-vps1'):
            return PlainTextResponse('Invalid host header', status_code=400)
        request.state.snapshot = reader.open_current(paths)
        if debug:
            request.state.snapshot = TracedSnapshot(request.state.snapshot)
        response = await call_next(request)
        if debug:
            response.headers['X-CDash-Generation'] = json.dumps(request.state.snapshot.report())
        return response

    if debug:
        @app.get('/_debug/generation')
        def generation_debug(request: Request):
            snapshot = request.state.snapshot
            for name, entry in snapshot.manifest.get('artifacts', {}).items():
                if entry['path'].endswith('.parquet'):
                    snapshot.table(name)
                else:
                    snapshot.json(name)
            return snapshot.report()

    app.mount('/static', StaticFiles(directory=HERE / 'static'), name='static')

    @app.get('/vendor/plotly.min.js')
    def plotly_js():
        """HUD vendor route: serve the installed package, including its licence header."""
        return FileResponse(Path(plotly.__file__).parent / 'package_data' / 'plotly.min.js',
                            media_type='application/javascript',
                            headers={'Cache-Control': 'public, max-age=2592000, immutable'})

    def page(request: Request):
        snapshot = request.state.snapshot
        route = request.url.path
        title = next((label for _, pages in NAV_GROUPS for label, path in pages
                      if path == route), 'Market detail' if route.startswith('/m/') else 'Wallet profile')
        if route.startswith('/m/'):
            title = market(request.path_params.get('instrument', '')) or title
        now = pd.Timestamp(datetime.now(UTC))
        sections, status = build_page(
            snapshot, '/m/' if route.startswith('/m/') else route, paths,
            now=pd.Timestamp(snapshot.as_of) if snapshot.as_of else pd.Timestamp(datetime.now(UTC)),
            instrument=request.path_params.get('instrument'),
        )
        address = request.path_params.get('address', '').lower()
        wallet_state = None
        if route in {'/wallets', '/flow', '/consensus'} or route.startswith('/wallet/'):
            sections, status = wallets.build(snapshot, '/wallet/' if address else route,
                now=pd.Timestamp(snapshot.as_of) if snapshot.as_of else now,
                address=address, filters=request.query_params)
            if address and status == 200:
                label, pinned = wallets.personal(paths, address)
                wallet_state = dict(address=address, label=label, pinned=pinned)
        return templates.TemplateResponse(request=request, name='page.html', status_code=status, context={
            'snapshot': snapshot, 'nav_groups': NAV_GROUPS, 'title': title,
            'wallet': wallet_state, 'sections': sections, 'now': now, **health_context(snapshot, now),
        })

    for _, pages in NAV_GROUPS:
        for title, route in pages:
            app.add_api_route(route, page, methods=['GET'], name=title)
    app.add_api_route('/m/{instrument:path}', page, methods=['GET'])
    app.add_api_route('/wallet/{address}', page, methods=['GET'])

    @app.post('/wallet/{address}/{action}')
    async def wallet_edit(request: Request, address: str, action: str):
        # Require an explicit matching Origin. Missing and opaque origins fail closed.
        origin = request.headers.get('origin')
        if origin != str(request.base_url).rstrip('/') or request.headers.get('sec-fetch-site') == 'cross-site':
            return PlainTextResponse('Same-origin request required', status_code=403)
        address = address.lower()
        profiles = wallets.frame(request.state.snapshot, 'wallet_profiles')
        rankings = wallets.frame(request.state.snapshot, 'wallet_rankings')
        # Any listed wallet can be labelled or pinned, including bots and unranked ones.
        known = not (wallets.select(profiles, 'address', address).empty
                     and wallets.select(rankings, 'address', address).empty)
        if not known or action not in {'label', 'pin'}:
            return PlainTextResponse('Unknown wallet or action', status_code=404)
        if len(await request.body()) > 4096:
            return PlainTextResponse('Form too large', status_code=413)
        form = await request.form()
        stamp = datetime.now(UTC).isoformat()
        with app_db.connect(paths, write=True) as conn:
            if action == 'label':
                label = str(form.get('label', '')).strip()
                if len(label) > 120:
                    return PlainTextResponse('Label must be at most 120 characters', status_code=422)
                conn.execute('INSERT INTO wallet_labels VALUES (?, ?, ?) ON CONFLICT(address) '
                             'DO UPDATE SET label=excluded.label, updated_at=excluded.updated_at',
                             (address, label, stamp))
            elif form.get('pinned') == '1':
                conn.execute('INSERT INTO pinned_wallets VALUES (?, ?) ON CONFLICT DO NOTHING', (address, stamp))
            else:
                conn.execute('DELETE FROM pinned_wallets WHERE address=?', (address,))
        return RedirectResponse('/wallet/' + address, status_code=303)

    return app
