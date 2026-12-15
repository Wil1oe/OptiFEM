"""Capture the STRUCTURE of an operator run folder into layout.json (T-229).

    python3 tests/fixtures/operator_run_test/capture.py <run folder> [<out>]

Reads every study.db under the folder read-only (mode=ro&immutable=1, so no
-wal/-shm is created) plus each row's variant job.json mesh and a small
subset of its result.json. No meshes, decks or FRD files are copied, and
absolute paths are replaced by {workdir} / {study_dir}. tests/operator_layout.py
rebuilds a hermetic workdir from the capture.
"""

import json
import sqlite3
import sys
from pathlib import Path

RESULT_KEYS = ("mass_kg", "mass_source", "max_stress_mpa", "max_displacement_mm")


def _scrub(value, workdir, study_dir):
    text = json.dumps(value)
    text = text.replace(str(workdir), "{workdir}").replace(str(study_dir), "{study_dir}")
    return json.loads(text)


def _read(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _rows(db):
    uri = "file:%s?mode=ro&immutable=1" % Path(db).resolve()
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(
            "SELECT * FROM runs ORDER BY run_id")]
    finally:
        connection.close()


def capture(workdir):
    workdir = Path(workdir).resolve()
    study_dir = workdir.parent
    stores = []
    for db in sorted(workdir.rglob("study.db")):
        if "variants" in db.relative_to(workdir).parts:
            continue
        store_dir = db.parent
        rows = []
        for row in _rows(db):
            variant = store_dir / "variants" / row["param_hash"][:16]
            job = _read(variant / "job.json") or {}
            result = _read(variant / "run" / "result.json")
            small = None
            if isinstance(result, dict):
                small = {key: result.get(key) for key in
                         ("status", "mesh", "mesh_order", "fallback_reason",
                          "failure_code") if key in result}
                metrics = result.get("results") or {}
                small["results"] = {key: metrics[key] for key in RESULT_KEYS
                                    if key in metrics}
                if result.get("error"):
                    small["error"] = {"type": (result["error"] or {}).get("type")}
            rows.append({
                "run_id": row["run_id"], "param_hash": row["param_hash"],
                "parameters": json.loads(row["parameters"]),
                "status": row["status"], "attempt": row.get("attempt"),
                "failure_code": row.get("failure_code"),
                "wall_time": row.get("wall_time"),
                "result_path": row.get("result_path"),
                "job_mesh": job.get("mesh"),
                "variant_dir": variant.is_dir(),
                "result": small})
        stores.append({"path": store_dir.relative_to(workdir).as_posix() or ".",
                       "rows": rows})
    layout = {
        "source": "operator run-test after the 2026-11-14 full chain (export failed "
                  "with 'missing result for run 20261111-004718-b53a:1'); captured "
                  "read-only for T-229",
        "optimization": _read(workdir / "optimization.json"),
        "dirs": sorted(p.name for p in workdir.iterdir() if p.is_dir()),
        "stores": stores}
    return _scrub(layout, workdir, study_dir)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    out = Path(argv[1]) if len(argv) > 1 else Path(__file__).with_name("layout.json")
    layout = capture(argv[0])
    out.write_text(json.dumps(layout, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print("%s: %d stores, %d rows" % (out, len(layout["stores"]),
                                      sum(len(s["rows"]) for s in layout["stores"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
