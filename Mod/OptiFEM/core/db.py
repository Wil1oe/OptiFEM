"""SQLite schema and connection helpers.

The run database lives in the per-user config directory by default and is
independent of any FreeCAD document. `init_db()` is idempotent and safe to call
on every startup.
"""

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from OptiFEM.core import paths

SCHEMA_VERSION = 1

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_info (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS studies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    document_path TEXT,
    study_json TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    study_id INTEGER NOT NULL REFERENCES studies(id) ON DELETE CASCADE,
    variant_index INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    parameter_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,
    failure_code TEXT,
    wall_time_s REAL,
    model_hash TEXT,
    mesh_hash TEXT,
    solver_version TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    started_at TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS run_parameters (
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    value_json TEXT NOT NULL,
    unit TEXT,
    PRIMARY KEY (run_id, name)
);

CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT,
    bytes INTEGER,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER REFERENCES runs(id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    message TEXT,
    parameter_json TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_runs_study_status ON runs(study_id, status);
CREATE INDEX IF NOT EXISTS idx_runs_created_at ON runs(created_at);
CREATE INDEX IF NOT EXISTS idx_run_parameters_name ON run_parameters(name);
CREATE INDEX IF NOT EXISTS idx_failures_code ON failures(code);
CREATE INDEX IF NOT EXISTS idx_artifacts_run ON artifacts(run_id);
"""


def _target_path(database=None):
    if database is None:
        return paths.database_path()
    return Path(database).expanduser()


def connect(database=None, timeout=30.0):
    """Open a database connection with foreign keys enabled.

    Creates parent directories for file databases. Pass `:memory:` for an
    in-memory database.
    """
    target = _target_path(database)
    raw = str(target)
    if raw != ":memory:":
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = str(target)
    connection = sqlite3.connect(raw, timeout=timeout)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    return connection


def init_db(database=None, connection=None):
    """Create or upgrade the OptiFEM schema; return the database path.

    If `connection` is supplied it is used and left open. Otherwise a connection
    is opened, initialised, and closed.
    """
    target = _target_path(database)
    owned = connection is None
    conn = connection if connection is not None else connect(target)
    try:
        conn.executescript(SCHEMA_SQL)
        ensure_peak_rss_column(conn, "runs")
        conn.execute(
            "INSERT OR REPLACE INTO schema_info(key, value) VALUES(?, ?)",
            ("schema_version", str(SCHEMA_VERSION)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO schema_info(key, value) VALUES(?, ?)",
            ("product", "OptiFEM"),
        )
        conn.commit()
    finally:
        if owned:
            conn.close()
    return target


PEAK_RSS_COLUMN = "peak_rss_bytes"


def ensure_peak_rss_column(connection, table="runs"):
    """T-223 migration: add runs.peak_rss_bytes (INTEGER) when it is missing.

    Works on this database and on a campaign study.db (both name the table
    runs). Idempotent; returns True when the column exists afterwards.
    """
    try:
        columns = [row[1] for row in connection.execute(
            "PRAGMA table_info(%s)" % table)]
    except sqlite3.Error:
        return False
    if not columns:
        return False
    if PEAK_RSS_COLUMN not in columns:
        try:
            connection.execute("ALTER TABLE %s ADD COLUMN %s INTEGER"
                               % (table, PEAK_RSS_COLUMN))
            connection.commit()
        except sqlite3.OperationalError as exc:
            # A concurrent writer may have added it first.
            if "duplicate column" not in str(exc).lower():
                raise
    return True


def record_peak_rss(connection, run_id, peak_bytes, key="run_id", table="runs"):
    """Store the measured peak RSS (worker + solver tree) of one run."""
    if not ensure_peak_rss_column(connection, table):
        return False
    with connection:
        connection.execute("UPDATE %s SET %s = ? WHERE %s = ?"
                           % (table, PEAK_RSS_COLUMN, key),
                           (int(peak_bytes or 0) or None, run_id))
    return True


def get_schema_version(connection):
    """Return the stored schema version, or 0 when the database is uninitialised."""
    try:
        row = connection.execute(
            "SELECT value FROM schema_info WHERE key = 'schema_version'"
        ).fetchone()
    except sqlite3.OperationalError:
        return 0
    if row is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return 0


@contextmanager
def open_database(database=None):
    """Context manager yielding an initialised connection."""
    connection = connect(database)
    try:
        init_db(connection=connection)
        yield connection
    finally:
        connection.close()
