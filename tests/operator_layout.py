"""Hermetic run folders for the export-scope tests (T-229, G-110).

build_operator() rebuilds the operator's real failing run-test from the
structure captured in tests/fixtures/operator_run_test/layout.json (stores,
rows, each variant's job.json mesh and a small result.json); build() writes a
small synthetic folder with doe/, verify/, an old pilot-*/ and a
history/<token>/ archive. No FreeCAD, no solver.
"""

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import study_db  # noqa: E402

LAYOUT = ROOT / "tests" / "fixtures" / "operator_run_test" / "layout.json"
MESH = {"size": 3.0, "order": 1}
VERIFY_MESH = {"size": 2.0, "order": 1}
OTHER_MESH = {"size": 8.0, "order": 1}


def _fill(text, workdir):
    return (text.replace("{workdir}", str(workdir))
            .replace("{study_dir}", str(Path(workdir).parent)))


def write_store(store_dir, rows):
    """study.db with exactly these rows (run_id, param_hash, ... as given)."""
    store_dir = Path(store_dir)
    store_dir.mkdir(parents=True, exist_ok=True)
    store = study_db.RunStore(store_dir / "study.db")
    with store.connection:
        for row in rows:
            store.connection.execute(
                "INSERT INTO runs (run_id, param_hash, parameters, status, attempt,"
                " failure_code, wall_time, result_path) VALUES (?,?,?,?,?,?,?,?)",
                (row["run_id"], row["param_hash"],
                 json.dumps(row["parameters"], sort_keys=True), row["status"],
                 row.get("attempt") or 1, row.get("failure_code"),
                 row.get("wall_time"), row.get("result_path")))
    # Checkpoint so the store is a plain file a read-only reader can open.
    store.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    store.close()
    for suffix in ("-wal", "-shm"):
        extra = Path(str(store_dir / "study.db") + suffix)
        if extra.exists():
            extra.unlink()


def write_variant(store_dir, param_hash, mesh=None, result=None):
    variant = Path(store_dir) / "variants" / param_hash[:16]
    (variant / "run").mkdir(parents=True, exist_ok=True)
    if mesh is not None:
        (variant / "job.json").write_text(json.dumps({"mesh": mesh}), encoding="utf-8")
    if result is not None:
        path = variant / "run" / "result.json"
        path.write_text(result if isinstance(result, str) else json.dumps(result),
                        encoding="utf-8")
    return variant


def load_layout():
    return json.loads(LAYOUT.read_text(encoding="utf-8"))


def build_operator(root):
    """The operator's run-test (structure only) under root/run-test."""
    layout = load_layout()
    workdir = Path(root) / "run-test"
    workdir.mkdir(parents=True)
    for name in layout["dirs"]:
        (workdir / name).mkdir(exist_ok=True)
    optimization = json.loads(_fill(json.dumps(layout["optimization"]), workdir))
    (workdir / "optimization.json").write_text(json.dumps(optimization, indent=2),
                                               encoding="utf-8")
    for store in layout["stores"]:
        store_dir = workdir / store["path"]
        rows = []
        for row in store["rows"]:
            row = dict(row)
            if row.get("result_path"):
                row["result_path"] = _fill(row["result_path"], workdir)
            rows.append(row)
            if row.get("variant_dir"):
                write_variant(store_dir, row["param_hash"], row.get("job_mesh"),
                              row.get("result"))
        write_store(store_dir, rows)
    return workdir, optimization


def values(od, wall):
    return {"Bamboo_OD": float(od), "Bamboo_Wall_Thickness": float(wall)}


def ok_result(mass, stress, disp, elements=1000):
    return {"status": "ok", "mesh": {"elements": elements, "nodes": elements // 4,
                                     "mesh_order": 1, "fallback_reason": ""},
            "results": {"mass_kg": mass, "max_stress_mpa": stress,
                        "max_displacement_mm": disp, "mass_source": "cad"}}


def row(run_id, vals, status="done", result_path=None, failure_code=None):
    return {"run_id": run_id, "param_hash": study_db.canonical_hash(vals),
            "parameters": vals, "status": status, "failure_code": failure_code,
            "wall_time": 1.5, "result_path": result_path}


def build(root, recorded=True, missing=(), other_mesh_rows=2):
    """Synthetic run folder.

    doe/: 6 rows of this optimization at MESH + other_mesh_rows older rows
    at OTHER_MESH (one failed); verify/: the chosen row at VERIFY_MESH;
    pilot-old/: one row; history/<token>/: 3 done rows WITHOUT result files.
    missing: DOE indices (0..5) whose result.json is not written. recorded:
    optimization.json lists its stores (T-229) or not (legacy layout).
    Returns (workdir, info).
    """
    workdir = Path(root) / "run"
    doe_values = [values(45 + 5 * i, 5 + i) for i in range(6)]
    old_values = [values(80 + i, 14) for i in range(other_mesh_rows)]
    chosen_values = doe_values[2]
    doe = workdir / "doe"
    rows = []
    for index, vals in enumerate(doe_values):
        digest = study_db.canonical_hash(vals)
        result = None if index in missing else ok_result(0.1 + 0.01 * index, 10 + index,
                                                         0.2 + 0.01 * index)
        write_variant(doe, digest, MESH, result)
        rows.append(row(index + 1, vals, result_path=str(
            doe / "variants" / digest[:16] / "run" / "result.json")))
    for offset, vals in enumerate(old_values):
        digest = study_db.canonical_hash(vals)
        failed = offset == 0
        write_variant(doe, digest, OTHER_MESH,
                      {"status": "failed", "failure_code": "M001"} if failed
                      else ok_result(0.3, 5.0, 0.1))
        rows.append(row(100 + offset, vals, status="failed" if failed else "done",
                        failure_code="M001" if failed else None))
    write_store(doe, rows)
    verify = workdir / "verify"
    chosen_hash = study_db.canonical_hash(chosen_values)
    write_variant(verify, chosen_hash, VERIFY_MESH,
                  None if "verify" in missing else ok_result(0.12, 12.5, 0.25, 4000))
    write_store(verify, [row(1, chosen_values)])
    pilot = workdir / "pilot-20261111-000000-aaaa"
    pilot_values = values(60, 9)
    write_variant(pilot, study_db.canonical_hash(pilot_values), OTHER_MESH,
                  ok_result(0.2, 8.0, 0.1))
    write_store(pilot, [row(1, pilot_values)])
    history = workdir / "history" / "20261111-004718-b53a"
    stale = [values(52.5 + i, 6.5) for i in range(3)]
    # Archived copy of a killed campaign: done rows, result.json never written.
    write_store(history, [row(i + 1, vals, result_path=str(
        workdir / "variants" / study_db.canonical_hash(vals)[:16] / "run" / "result.json"))
        for i, vals in enumerate(stale)])
    write_store(workdir, [])
    chosen = {"values": chosen_values, "mass_kg": 0.12, "max_stress_mpa": 12.5,
              "max_displacement_mm": 0.25, "feasible": True}
    optimization = {"schema": "optifem/optimization/v1", "status": "passed",
                    "selection_mode": "direct", "chosen": chosen, "pareto": [chosen],
                    "mesh": dict(MESH), "verify_mesh": dict(VERIFY_MESH),
                    "fea": {"doe_runs": 6, "verify_runs": 1, "infill": []},
                    "doe": {"n": 6, "seed": 0}}
    if recorded:
        optimization["stores"] = [
            {"path": "doe", "phase": "doe", "token": "tok-opt", "mesh": dict(MESH),
             "hashes": [study_db.canonical_hash(v) for v in doe_values], "count": 6},
            {"path": "verify", "phase": "verify", "token": "tok-opt",
             "mesh": dict(VERIFY_MESH), "hashes": [chosen_hash], "count": 1}]
    (workdir / "optimization.json").write_text(json.dumps(optimization, indent=2),
                                               encoding="utf-8")
    return workdir, {"doe_values": doe_values, "chosen_values": chosen_values,
                     "chosen_hash": chosen_hash, "old_values": old_values,
                     "stale_values": stale, "optimization": optimization}


def read_only_rows(path):
    uri = "file:%s?mode=ro&immutable=1" % Path(path).resolve()
    connection = sqlite3.connect(uri, uri=True)
    try:
        return connection.execute("SELECT param_hash, status FROM runs").fetchall()
    finally:
        connection.close()
