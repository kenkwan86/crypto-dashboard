"""One read-only analytics run for parity checks and future serving publication."""

from cdash.analytics import (
    crowding,
    flush,
    funding_basis,
    liquidations,
    options_metrics,
    regime,
    regime_returns,
    snapshot,
    vol,
    zscores,
)
from cdash.analytics import (
    data_access as da,
)


def run(paths, now, *, frozen_inputs=False) -> dict:
    """Return v1 outputs at an explicit UTC observation cutoff, after applying pending schema migrations."""
    from cdash.store import market

    now = da.analytics_now(now)
    with market.write_session(paths, 'analytics-migrate') as conn:
        market.run_migrations(conn)
    with da.read_session(paths, now=now, frozen_inputs=frozen_inputs):
        return compute_outputs(now)


def compute_outputs(now):
    """The step 2c output inventory, also used with isolated v1 modules."""
    cross_section = zscores.cross_sectional_table()
    flush_panel = flush.flush_panel()
    snap = snapshot.build_snapshot(now)
    return {
        'cross_sectional_table': cross_section,
        'compute_regime': regime.compute_regime(),
        'flush_panel': flush_panel,
        'flush_events': flush.flush_events(flush_panel, now=now),
        'funding_basis': funding_basis.spread_panels(),
        'chain_metrics': options_metrics.chain_metrics(),
        'term_structure': options_metrics.latest_term_structure(),
        'vol_spread': vol.vol_spread(),
        'crowding_labels': crowding.label_panel(),
        'crowding_latest': crowding.label_table(cross_section),
        'regime_returns': regime_returns.bucket_table(),
        'daily_liquidations': liquidations.daily_liquidations(),
        'snapshot': snap,
        'snapshot_facts': snapshot.briefing_facts(snap),
    }


def row_counts(outputs, prefix=''):
    """Flatten nested outputs for a small, source-labelled CLI report."""
    for name, value in outputs.items():
        name = f'{prefix}.{name}' if prefix else name
        if isinstance(value, dict):
            yield from row_counts(value, name)
        elif hasattr(value, '__len__') and not isinstance(value, str):
            yield name, len(value)
