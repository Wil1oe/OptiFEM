"""T-174: init_db repairs empty and partial databases; schema version."""

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import db

TABLES = {"schema_info", "studies", "runs", "run_parameters", "artifacts", "failures"}
INDEXES = {"idx_runs_study_status", "idx_runs_created_at",
           "idx_run_parameters_name", "idx_failures_code", "idx_artifacts_run"}


def names(connection, kind):
    return {row[0] for row in connection.execute(
        "select name from sqlite_master where type=?", (kind,))}


class TestInitDb(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "study.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_empty_file_gets_the_full_schema(self):
        self.path.write_bytes(b"")
        db.init_db(self.path)
        con = sqlite3.connect(str(self.path))
        try:
            self.assertEqual(names(con, "table") & TABLES, TABLES)
            self.assertEqual(names(con, "index") & INDEXES, INDEXES)
        finally:
            con.close()

    def test_partial_schema_is_repaired(self):
        con = sqlite3.connect(str(self.path))
        try:
            con.executescript(
                "CREATE TABLE schema_info (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                "CREATE TABLE studies (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL);")
            con.commit()
        finally:
            con.close()
        db.init_db(self.path)
        con = sqlite3.connect(str(self.path))
        try:
            self.assertEqual(names(con, "table") & TABLES, TABLES)
            self.assertEqual(names(con, "index") & INDEXES, INDEXES)
        finally:
            con.close()

    def test_schema_version_zero_then_one(self):
        self.path.write_bytes(b"")
        con = sqlite3.connect(str(self.path))
        try:
            self.assertEqual(db.get_schema_version(con), 0)
            db.init_db(connection=con)
            self.assertEqual(db.get_schema_version(con), 1)
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
