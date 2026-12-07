"""Re-run the archived descriptive diagnostics, without treating them as setups."""
import pandas as pd

from cdash.analytics import crowding, data_access, regime_returns
from cdash.setups.data import LIMITATION, utc

CROWDING_ARCHIVE = {
    'crowded long': [3230, -.56, 2.65, -7.23, 7.94, 47.4],
    'short-squeeze fuel': [1571, -.71, 1.39, -7.05, 6.72, 47.0],
    'capitulation': [2857, .36, 1.57, -5.46, 7.15, 52.2],
    'apathy': [43441, -.83, .58, -7.16, 5.73, 46.0],
    'ALL coin-days': [65859, -.58, 1.18, -7.47, 6.71, 46.9],
}
REGIME_ARCHIVE = [-.95, 2.09, 1.81, -2.36, 1.81]


def archive_results(conn, now, selected=None, emit=print):
    # Daily SQL buckets and closing-hour filters in the v1-compatible analytics
    # must use UTC, just as analytics.read_session does. SET is session-only.
    previous = conn.execute("SELECT current_setting('TimeZone')").fetchone()[0]
    conn.execute("SET TimeZone = 'UTC'")
    try:
        return _archive_results(conn, now, selected, emit)
    finally:
        conn.execute('SET TimeZone = ?', [previous])


def _archive_results(conn, now, selected, emit):
    results = []
    with data_access.connection_session(conn, now=now):
        if selected in (None, 'archive_crowding'):
            labels = crowding.label_panel()
            table = crowding.forward_return_by_quadrant(7)
            archived = pd.DataFrame.from_dict(CROWDING_ARCHIVE, orient='index', columns=[
                'n', 'median_%', 'mean_%', 'p25_%', 'p75_%', 'win_rate_%'])
            emit('Crowding 7d returns (%), docs/signals.md archive 2026-09-05 versus current '
                 f'2026-10-15 funding definition, as of {utc(now)}')
            emit(pd.concat({'archived': archived, 'current': table}, axis=1).to_string())
            summary = {'conclusion': crowding_conclusion(table), 'current': table.reset_index().to_dict('records'),
                       'archived': archived.reset_index().to_dict('records'),
                       'frequency': crowding.frequency_table(labels).reset_index().to_dict('records'),
                       'methodology': 'Fixed quadrant thresholds, unfilled daily endpoint returns; 7d horizon.',
                       'source': 'Binance funding 00/08/16 UTC normalized per 8h; fixed-source OI; Binance closes'}
            results.append(_row('archive_crowding', labels.index, now, summary))
        if selected in (None, 'archive_regime'):
            frame = regime_returns.forward_return_frame()
            # docs/signals.md's archived experiment used whole-history quintiles.
            # Keep that retrospective experiment distinct from today's prior-only panel.
            frame['bucket'] = pd.Series(index=frame.index, dtype='string')
            valid = frame.regime.dropna()
            if valid.nunique() >= 5:
                frame.loc[valid.index, 'bucket'] = pd.qcut(valid, 5, labels=[f'{i}/5' for i in range(1, 6)]).astype('string')
            table = regime_returns.bucket_table(frame)
            emit('Regime archive BTC 30d medians (%), docs/signals.md 2026-09-05: '
                 + ', '.join(map(str, REGIME_ARCHIVE)))
            emit(f'Current whole-history quintiles, 2026-10-15 funding definition, as of {utc(now)}')
            emit(table.to_string())
            summary = {'conclusion': regime_conclusion(table), 'current': table.reset_index().to_dict('records'),
                       'archived_btc_30d_medians_pct': REGIME_ARCHIVE,
                       'flat': regime_returns.is_flat(table),
                       'methodology': 'Archived whole-history quintiles; BTC and equal-weight universe 7d/30d returns. '
                                      'Current v1 __main__ uses prior-only boundaries; not substituted for the archive.',
                       'source': 'Current compute_regime with Binance funding definition; Binance daily closes'}
            results.append(_row('archive_regime', frame.index, now, summary))
    return results


def _row(name, index, now, summary):
    return {'setup_id': name, 'period_start': str(index.min()) if len(index) else None,
            'period_end': str(utc(now)), 'events': 0, 'status': 'descriptive', 'summary': summary,
            'limitations': [LIMITATION, 'Descriptive archive: overlapping coin-days are not independent events; '
                            'no pre-registered pass rule or transaction-cost model. Status is descriptive.',
                            'Historical universe membership is unknown before recorded snapshots; tuned thresholds '
                            'and retrospective archive quintiles are not a trading-edge test.']}


def crowding_conclusion(table):
    """Compare absolute label/base gaps with archived across-label spreads."""
    if 'ALL coin-days' not in table.index:
        return 'Crowding comparison unavailable: no ALL coin-days baseline.'
    lines = []
    for label in CROWDING_ARCHIVE:
        if label == 'ALL coin-days':
            continue
        comparisons = []
        for column, offset, name in [('median_%', 1, 'median 7d return'), ('win_rate_%', 5, 'win rate')]:
            archived = [v[offset] for k, v in CROWDING_ARCHIVE.items() if k != 'ALL coin-days']
            spread = max(archived) - min(archived)
            value = table.loc[label, column] if label in table.index else float('nan')
            gap = abs(value - table.loc['ALL coin-days', column])
            if pd.isna(gap):
                comparisons.append(f'{name} comparison unavailable')
            else:
                relation = 'exceeds' if gap > spread else 'does not exceed'
                comparisons.append(f'{name} differs from ALL coin-days by {gap:.2f} percentage points; '
                                   f'this {relation} the archived label spread of {spread:.2f} percentage points')
        lines.append(f'{label}: ' + '; '.join(comparisons))
    return '. '.join(lines) + '. Descriptive comparisons only; no pass rule.'


def regime_conclusion(table):
    values = table.get('btc_30d_med_%', pd.Series(dtype=float)).dropna()
    if len(values) < 5:
        return 'Regime comparison unavailable: fewer than five BTC 30d bucket medians. No pass rule.'
    spread = values.max() - values.min()
    archived = max(REGIME_ARCHIVE) - min(REGIME_ARCHIVE)
    relation = 'exceeds' if spread > archived else 'does not exceed'
    return (f'BTC 30d median returns span {spread:.2f} percentage points across five regime buckets; '
            f'this {relation} the archived spread of {archived:.2f} percentage points. '
            'Descriptive comparison only; no pass rule.')
