"""Remove collector leftovers that neither the dashboard nor the briefing reads.

Run after each successful hourly collection (tools/run_hourly.sh). Parquet tables,
universe files and analytics_cache are always kept: analytics, the dashboard and
the briefing read them. Only these write-only files are removed:

- data/_backfill_manifest.json: resume list for the one-off Binance Vision
  backfill. A later backfill re-fetches archives and dedupes on table keys.
- data/collection_health/latest-<tag>.json for writers other than this one
  (cloud and PC writers are retired). The current writer's file is kept as the
  last-run summary.

Run: python -m collectors.prune [--dry-run]
"""

from __future__ import annotations

import os
import sys

from collectors.common import DATA_DIR


def prune_candidates(tag: str) -> list:
    paths = [DATA_DIR / "_backfill_manifest.json"]
    health = DATA_DIR / "collection_health"
    if health.is_dir():
        keep = f"latest-{tag}.json"
        paths += [p for p in sorted(health.glob("latest-*.json")) if p.name != keep]
    return [p for p in paths if p.is_file()]


def main() -> None:
    dry_run = "--dry-run" in sys.argv
    tag = os.environ.get("DATA_WRITER_TAG", "local")
    total = 0
    for path in prune_candidates(tag):
        size = path.stat().st_size
        total += size
        if not dry_run:
            path.unlink()
        print(f"  prune {'(dry run) ' if dry_run else ''}{path.relative_to(DATA_DIR.parent)} ({size:,} bytes)")
    print(f"prune: {total:,} bytes {'would be ' if dry_run else ''}freed")


if __name__ == "__main__":
    main()
