-- Application state only: market history belongs in DuckDB.
CREATE TABLE alerts (
    alert_id TEXT PRIMARY KEY NOT NULL, setup TEXT, instrument_id TEXT,
    ts TEXT, horizon_h REAL, status TEXT, evidence TEXT
);
CREATE TABLE alert_grades (
    alert_id TEXT NOT NULL, horizon_h REAL NOT NULL, graded_at TEXT,
    return_net REAL, outcome TEXT, PRIMARY KEY (alert_id, horizon_h)
);
CREATE TABLE briefs (
    brief_id TEXT PRIMARY KEY NOT NULL, as_of TEXT, kind TEXT, body TEXT, created_at TEXT
);
CREATE TABLE notes (
    note_id TEXT PRIMARY KEY NOT NULL, body TEXT, created_at TEXT, updated_at TEXT
);
CREATE TABLE wallet_labels (
    address TEXT PRIMARY KEY NOT NULL, label TEXT, updated_at TEXT
);
CREATE TABLE pinned_wallets (
    address TEXT PRIMARY KEY NOT NULL, pinned_at TEXT
);
