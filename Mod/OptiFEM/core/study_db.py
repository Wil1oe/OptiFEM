"""SQLite run store for S4 variant batches.

One row per (parameter set, result signature): the canonical parameter hash
plus the T-233 result signature (core.result_signature: mesh, strategy, model
and study inputs). The same vector solved with other inputs gets a NEW row
(and its own variant folder); an older row is never overwritten. Rows without
a signature (written before T-233) keep the old one-row-per-hash rule. Resume
resets interrupted runs to pending; completed rows are re-run only when their
result is incomplete (T-235), and a fresh Start resets the rows it re-solves
(reset_row) before any worker starts. The connection is shared by worker threads, so all access is
guarded by a re-entrant lock.
"""

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

STATUSES = ("pending", "running", "done", "failed", "skipped")
FAILURE_CODES = ("G001", "G002", "G003", "P001", "P002", "M001", "M002",
                 "C001", "C002", "S001", "S002", "S003", "UNKNOWN")

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    param_hash TEXT NOT NULL,
    parameters TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempt INTEGER NOT NULL DEFAULT 0,
    failure_code TEXT,
    worker TEXT,
    started_at TEXT,
    finished_at TEXT,
    wall_time REAL,
    result_path TEXT,
    signature TEXT,
    variant TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_resume ON runs(status, run_id);
CREATE TABLE IF NOT EXISTS artifacts (
    key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


# T-233 (G-115): rows are unique per (param_hash, signature); NULL (legacy)
# signatures stay unique per param_hash, as before.
KEY_INDEX_SQL = ("CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_key ON runs"
                 "(param_hash, IFNULL(signature, ''))")
SIGNATURE_COLUMNS = ("signature", "variant")


def _columns(connection, table="runs"):
    return [(row[1], row[2], row[3], row[4], row[5]) for row in
            connection.execute("PRAGMA table_info(%s)" % table)]


def _hash_is_unique(connection):
    """True when runs still carries the pre-T-233 UNIQUE(param_hash)."""
    for index in connection.execute("PRAGMA index_list(runs)").fetchall():
        name, unique = index[1], index[2]
        if not unique:
            continue
        cols = [row[2] for row in connection.execute(
            "PRAGMA index_info(%s)" % _quote(name)).fetchall()]
        if cols == ["param_hash"]:
            return True
    return False


def _quote(name):
    return '"%s"' % str(name).replace('"', '""')


def migrate_signature(connection):
    """T-233 non-breaking migration of a runs table: add the nullable
    signature and variant columns and replace UNIQUE(param_hash) with
    UNIQUE(param_hash, signature). Every row, run_id and extra column
    (e.g. peak_rss_bytes) is kept; idempotent. Returns True when changed."""
    columns = _columns(connection)
    if not columns:
        return False
    names = [item[0] for item in columns]
    changed = False
    if _hash_is_unique(connection):
        # SQLite cannot drop a column constraint: rebuild the table.
        defs = []
        for name, kind, notnull, default, pk in columns:
            if name == "run_id":
                defs.append("run_id INTEGER PRIMARY KEY AUTOINCREMENT")
                continue
            text = "%s %s" % (_quote(name), kind or "")
            if notnull:
                text += " NOT NULL"
            if default is not None:
                text += " DEFAULT %s" % default
            defs.append(text.strip())
        for extra in SIGNATURE_COLUMNS:
            if extra not in names:
                defs.append("%s TEXT" % extra)
        quoted = ", ".join(_quote(name) for name in names)
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute("DROP TABLE IF EXISTS runs_t233")
            connection.execute("CREATE TABLE runs_t233 (%s)" % ", ".join(defs))
            connection.execute("INSERT INTO runs_t233 (%s) SELECT %s FROM runs"
                               % (quoted, quoted))
            connection.execute("DROP TABLE runs")
            connection.execute("ALTER TABLE runs_t233 RENAME TO runs")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_runs_resume"
                               " ON runs(status, run_id)")
            connection.execute(KEY_INDEX_SQL)
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        changed = True
    else:
        for extra in SIGNATURE_COLUMNS:
            if extra not in names:
                try:
                    connection.execute("ALTER TABLE runs ADD COLUMN %s TEXT" % extra)
                    changed = True
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise
        connection.execute(KEY_INDEX_SQL)
        connection.commit()
    return changed


def variant_name(row):
    """Folder of a row under <store>/variants/: its recorded name, else the
    first 16 hex digits of the parameter hash (every pre-T-233 row)."""
    row = row or {}
    name = row.get("variant") if hasattr(row, "get") else None
    return str(name) if name else str(row.get("param_hash") or "")[:16]


def variant_dir(store_dir, row):
    return Path(store_dir) / "variants" / variant_name(row)


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_hash(values):
    """Stable hash of a parameter vector, independent of order or int/float."""
    normalised = {}
    for key in sorted(values):
        value = values[key]
        if isinstance(value, bool):
            normalised[key] = bool(value)
        elif isinstance(value, (int, float)):
            normalised[key] = round(float(value), 12)
        else:
            normalised[key] = value
    payload = json.dumps(normalised, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class RunStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(self.path), timeout=30,
                                          check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.connection.executescript(SCHEMA_SQL)
        self.connection.commit()
        migrate_signature(self.connection)

    def close(self):
        with self._lock:
            self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def enqueue(self, values, run_id=None, signature=None):
        """Insert a pending row; False when (hash, signature) already exists.

        A signed row whose parameter hash already has a row of another
        signature gets its own variant folder (<hash16>-<sig8>), so the
        older result is never overwritten (T-233)."""
        payload = json.dumps(values, sort_keys=True)
        digest = canonical_hash(values)
        try:
            with self._lock, self.connection:
                variant = None
                if signature is not None:
                    other = self.connection.execute(
                        "SELECT 1 FROM runs WHERE param_hash = ? AND"
                        " IFNULL(signature, '') != ? LIMIT 1",
                        (digest, signature)).fetchone()
                    if other is not None:
                        variant = "%s-%s" % (digest[:16], str(signature)[:8])
                self.connection.execute(
                    "INSERT INTO runs (run_id, param_hash, parameters, status,"
                    " signature, variant) VALUES (?, ?, ?, 'pending', ?, ?)",
                    (run_id, digest, payload, signature, variant))
            return True
        except sqlite3.IntegrityError:
            return False

    _ANY = object()

    def get(self, param_hash, signature=_ANY):
        """The row of param_hash with exactly this signature (None = a legacy
        row). Without a signature: the legacy row, else the newest row."""
        with self._lock:
            if signature is RunStore._ANY:
                row = self.connection.execute(
                    "SELECT * FROM runs WHERE param_hash = ?"
                    " ORDER BY (signature IS NULL) DESC, run_id DESC LIMIT 1",
                    (param_hash,)).fetchone()
            elif signature is None:
                row = self.connection.execute(
                    "SELECT * FROM runs WHERE param_hash = ? AND signature IS NULL",
                    (param_hash,)).fetchone()
            else:
                row = self.connection.execute(
                    "SELECT * FROM runs WHERE param_hash = ? AND signature = ?",
                    (param_hash, signature)).fetchone()
        return dict(row) if row else None

    def rows_for(self, param_hash):
        """Every row of one parameter hash (all signatures), oldest first."""
        with self._lock:
            rows = list(self.connection.execute(
                "SELECT * FROM runs WHERE param_hash = ? ORDER BY run_id",
                (param_hash,)))
        return [dict(row) for row in rows]

    def set_signature(self, run_id, signature):
        """Adopt a legacy (unsigned) row for a signature (T-233): only a
        row without a signature, and only when no row of the same hash has
        that signature yet. Returns True when the row was adopted."""
        try:
            with self._lock, self.connection:
                cursor = self.connection.execute(
                    "UPDATE runs SET signature = ? WHERE run_id = ? AND"
                    " signature IS NULL", (signature, run_id))
            return cursor.rowcount == 1
        except sqlite3.IntegrityError:
            return False

    def rows(self):
        with self._lock:
            rows = list(self.connection.execute(
                "SELECT * FROM runs ORDER BY run_id"))
        return [dict(row) for row in rows]

    def counts(self, signature=_ANY):
        """Rows per status; with a signature only that signature's rows."""
        counts = {status: 0 for status in STATUSES}
        with self._lock:
            if signature is RunStore._ANY:
                rows = list(self.connection.execute(
                    "SELECT status, COUNT(*) AS total FROM runs GROUP BY status"))
            else:
                rows = list(self.connection.execute(
                    "SELECT status, COUNT(*) AS total FROM runs WHERE"
                    " IFNULL(signature, '') = IFNULL(?, '') GROUP BY status",
                    (signature,)))
        for row in rows:
            counts[row["status"]] = row["total"]
        return counts

    def claim(self, worker, signature=_ANY):
        """Claim the oldest pending row; with a signature, only rows of that
        signature (T-233: a batch never solves another batch's rows)."""
        with self._lock, self.connection:
            if signature is RunStore._ANY:
                row = self.connection.execute(
                    "SELECT run_id FROM runs WHERE status = 'pending'"
                    " ORDER BY run_id LIMIT 1").fetchone()
            else:
                row = self.connection.execute(
                    "SELECT run_id FROM runs WHERE status = 'pending' AND"
                    " IFNULL(signature, '') = IFNULL(?, '')"
                    " ORDER BY run_id LIMIT 1", (signature,)).fetchone()
            if row is None:
                return None
            self.connection.execute(
                "UPDATE runs SET status='running', attempt=attempt+1, worker=?,"
                " started_at=?, finished_at=NULL, failure_code=NULL"
                " WHERE run_id = ?", (worker, _now(), row["run_id"]))
        return self.get_row(row["run_id"])

    def get_row(self, run_id):
        with self._lock:
            row = self.connection.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def finish(self, run_id, status, failure_code=None, result_path=None,
               wall_time=None):
        if status not in STATUSES:
            raise ValueError("unknown status %r" % status)
        if failure_code is not None and failure_code not in FAILURE_CODES:
            failure_code = "UNKNOWN"
        with self._lock, self.connection:
            self.connection.execute(
                "UPDATE runs SET status=?, failure_code=?, result_path=?,"
                " finished_at=?, wall_time=? WHERE run_id=?",
                (status, failure_code, result_path, _now(), wall_time, run_id))

    def bump_attempt(self, run_id):
        """Count a retry on the same row; never insert a new row or dir."""
        with self._lock, self.connection:
            self.connection.execute(
                "UPDATE runs SET attempt=attempt+1 WHERE run_id=?", (run_id,))

    def reconcile(self, run_id):
        """Return a stale running row to pending and count the attempt."""
        with self._lock, self.connection:
            self.connection.execute(
                "UPDATE runs SET status='pending', worker=NULL, started_at=NULL,"
                " attempt=attempt+1 WHERE run_id=? AND status='running'", (run_id,))

    def reset_row(self, run_id):
        """T-235: a finished row a fresh Start re-solves, or a 'done' row
        whose result is incomplete, goes back to pending (attempt+1) and
        forgets its result path, so a Stop, crash or kill can never leave
        it 'done' with old or partial files."""
        with self._lock, self.connection:
            cursor = self.connection.execute(
                "UPDATE runs SET status='pending', attempt=attempt+1, worker=NULL,"
                " started_at=NULL, finished_at=NULL, failure_code=NULL,"
                " result_path=NULL WHERE run_id=? AND status != 'skipped'",
                (run_id,))
        return cursor.rowcount == 1

    def mark_running(self, run_id, worker):
        """T-235: a row the optimize phases solve is 'running' while its
        worker runs (store.claim() does this for run_batch)."""
        with self._lock, self.connection:
            self.connection.execute(
                "UPDATE runs SET status='running', attempt=attempt+1, worker=?,"
                " started_at=?, finished_at=NULL, failure_code=NULL,"
                " result_path=NULL WHERE run_id=?", (worker, _now(), run_id))
        return self.get_row(run_id)

    def reset_running(self):
        with self._lock, self.connection:
            cursor = self.connection.execute(
                "UPDATE runs SET status='pending', worker=NULL, started_at=NULL"
                " WHERE status='running'")
        return cursor.rowcount

    def incomplete(self):
        return [row for row in self.rows() if row["status"] in ("pending", "running")]

    def put_artifact(self, key, payload):
        with self._lock, self.connection:
            self.connection.execute(
                "INSERT OR REPLACE INTO artifacts (key, payload, created_at)"
                " VALUES (?, ?, ?)", (key, json.dumps(payload, sort_keys=True), _now()))

    def get_artifact(self, key):
        with self._lock:
            row = self.connection.execute(
                "SELECT payload FROM artifacts WHERE key = ?", (key,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def artifact_keys(self):
        with self._lock:
            rows = list(self.connection.execute(
                "SELECT key FROM artifacts ORDER BY key"))
        return [row["key"] for row in rows]


def connect_readonly(path, timeout=5):
    """Read-only connection that leaves an idle store untouched (T-226).

    Without a -wal file nobody is writing the store, so it is opened
    immutable: SQLite then creates no -wal/-shm beside a copied or archived
    store. A live store (with its -wal) is opened mode=ro, which sees the
    writer's latest commits."""
    path = Path(path)
    wal = Path(str(path) + "-wal")
    flags = "mode=ro" if wal.exists() else "mode=ro&immutable=1"
    return sqlite3.connect("file:%s?%s" % (path, flags), uri=True,
                           timeout=timeout)


def status_counts(path, since=None, hashes=None, signature=None):
    """Read-only row counts per status of the store at path (T-226 filter
    helper). since (ISO 'YYYY-MM-DDTHH:MM:SSZ') keeps pending/running rows and
    rows finished at or after it; hashes keeps only those param_hash values.
    Returns {pending, running, done, failed, skipped, total}; zeros when the
    file or its schema is missing."""
    counts = {status: 0 for status in STATUSES}
    path = Path(path)
    if path.is_dir():
        path = path / "study.db"
    if not path.is_file():
        counts["total"] = 0
        return counts
    try:
        connection = connect_readonly(path)
    except sqlite3.Error:
        counts["total"] = 0
        return counts
    try:
        try:
            rows = connection.execute(
                "SELECT status, param_hash, finished_at, signature FROM runs"
            ).fetchall()
        except sqlite3.OperationalError:
            rows = [tuple(item) + (None,) for item in connection.execute(
                "SELECT status, param_hash, finished_at FROM runs").fetchall()]
    except sqlite3.Error:
        rows = []
    finally:
        connection.close()
    wanted = set(hashes) if hashes is not None else None
    for status, param_hash, finished_at, row_signature in rows:
        if wanted is not None and param_hash not in wanted:
            continue
        if signature is not None and row_signature != signature:
            continue
        if since and status not in ("pending", "running") and \
                (finished_at or "") < since:
            continue
        counts[status] = counts.get(status, 0) + 1
    counts["total"] = sum(counts[status] for status in STATUSES)
    return counts


def read_rows(path):
    """Every runs row of the store at path, read-only (T-229).

    Unlike RunStore this never creates the file, the schema or a -wal/-shm
    beside an idle store, so export can read a copied or archived run
    folder without touching it. Raises sqlite3.Error when the store cannot
    be read."""
    connection = connect_readonly(path)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute("SELECT * FROM runs ORDER BY run_id").fetchall()
    finally:
        connection.close()
    return [dict(row) for row in rows]


# ------------------------------------------- measurements (T-245, G-129)
# One record per finished solve: the measured peak RSS (worker + solver tree)
# with what it depends on (elements, nodes, element order, contact type, part
# count) and where it was measured (host). The memory guard fits its
# measured basis from these records of the same study (core.mesh_advisor);
# they travel inside study.db in an offload result zip, so a remote
# measurement counts like a local one.
MEASUREMENT_COLUMNS = (
    ("run_id", "INTEGER PRIMARY KEY"), ("param_hash", "TEXT"),
    ("signature", "TEXT"), ("status", "TEXT"), ("elements", "INTEGER"),
    ("nodes", "INTEGER"), ("mesh_order", "INTEGER"), ("mesh_size", "REAL"),
    ("contact_type", "TEXT"), ("parts", "INTEGER"), ("peak_rss_bytes", "INTEGER"),
    ("wall_time", "REAL"), ("killed", "INTEGER DEFAULT 0"), ("host", "TEXT"),
    ("source", "TEXT"), ("recorded_at", "TEXT"))
MEASUREMENTS_SQL = ("CREATE TABLE IF NOT EXISTS measurements (%s)"
                    % ", ".join("%s %s" % item for item in MEASUREMENT_COLUMNS))


def ensure_measurements(connection):
    """Create the measurements table (idempotent; runs is never touched)."""
    connection.execute(MEASUREMENTS_SQL)
    connection.commit()
    return True


def record_measurement(connection, record):
    """INSERT OR REPLACE one measurement record (dict keyed by
    MEASUREMENT_COLUMNS; run_id required). A re-solved row replaces its
    record. Returns True when written."""
    if not record or record.get("run_id") is None:
        return False
    ensure_measurements(connection)
    names = [name for name, _kind in MEASUREMENT_COLUMNS]
    values = dict(record)
    values.setdefault("recorded_at", _now())
    values["killed"] = 1 if values.get("killed") else 0
    connection.execute(
        "INSERT OR REPLACE INTO measurements (%s) VALUES (%s)"
        % (", ".join(names), ", ".join("?" for _name in names)),
        tuple(values.get(name) for name in names))
    connection.commit()
    return True


def read_measurements(path):
    """Every measurement record of the store at path, read-only; [] when the
    file or the table is missing (stores written before T-245)."""
    path = Path(path)
    if path.is_dir():
        path = path / "study.db"
    if not path.is_file():
        return []
    try:
        connection = connect_readonly(path)
    except sqlite3.Error:
        return []
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            "SELECT * FROM measurements ORDER BY run_id").fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        connection.close()
    return [dict(row) for row in rows]


def stamp_measurements(path, host=None, source=None):
    """Set source on every record of the store at path, and host where none
    was recorded (offload import, T-245). Returns the number of records."""
    connection = sqlite3.connect(str(path), timeout=10)
    try:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "measurements" not in tables:
            return 0
        if host:
            connection.execute("UPDATE measurements SET host=? WHERE host IS NULL "
                               "OR host=''", (host,))
        if source:
            connection.execute("UPDATE measurements SET source=?", (source,))
        count = connection.execute("SELECT COUNT(*) FROM measurements").fetchone()[0]
        connection.commit()
        return int(count)
    finally:
        connection.close()


def open_store(path):
    return RunStore(path)


__all__ = ["STATUSES", "FAILURE_CODES", "canonical_hash", "RunStore", "open_store",
           "status_counts", "connect_readonly", "read_rows", "migrate_signature",
           "variant_name", "variant_dir", "KEY_INDEX_SQL", "MEASUREMENT_COLUMNS",
           "ensure_measurements", "record_measurement", "read_measurements",
           "stamp_measurements"]
