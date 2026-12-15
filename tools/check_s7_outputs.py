#!/usr/bin/env python3
"""Check the self-contained S7 self-test outputs (4-variant journey)."""

import argparse
import csv
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for candidate in (ROOT / "Mod", ROOT):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from OptiFEM.core import report  # noqa: E402

RESULTS = []


def check(name, ok, detail="", required=True):
    status = "PASS" if ok else ("FAIL" if required else "SKIP")
    RESULTS.append({"check": name, "status": status, "detail": str(detail)[:300]})
    print("%s %s %s" % (status, name, detail))


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture", required=True)
    parser.add_argument("--campaign", required=True)
    parser.add_argument("--export", required=True)
    parser.add_argument("--report", required=True)
    args = parser.parse_args(argv)

    fixture = json.loads((Path(args.fixture) / "fixture.json").read_text())
    model = Path(fixture["path"])
    digest = hashlib.sha256(model.read_bytes()).hexdigest()
    check("fixture model hash", model.is_file() and digest == fixture["sha256"], digest[:16])
    check("fixture parameters", sorted(fixture.get("parameters", [])) ==
          ["Height", "Length", "Width"], fixture.get("parameters"))

    store = Path(args.campaign) / "study.db"
    check("campaign database", store.is_file(), store)
    if store.is_file():
        import sqlite3
        con = sqlite3.connect(str(store))
        try:
            done = con.execute("select count(*) from runs where status='done'").fetchone()[0]
        finally:
            con.close()
        check("campaign 4 variants done", done == 4, done)

    export = Path(args.export)
    csv_path = export / "results.csv"
    check("csv exists", csv_path.is_file(), csv_path)
    if csv_path.is_file():
        rows = list(csv.DictReader(csv_path.open(newline="")))
        check("csv 4 rows", len(rows) == 4, len(rows))
        check("csv 29 columns", len(rows[0].keys()) == 29 if rows else False,
              len(rows[0].keys()) if rows else 0)
    manifest_path = export / "vtu_manifest.json"
    if manifest_path.is_file():
        order = json.loads(manifest_path.read_text()).get("order") or []
        check("pvd order 4 entries", len(order) == 4 and order[0] == "baseline"
              and order[-1] == "optimum", order)
    else:
        check("vtu manifest", False, manifest_path)
    check("optimum model", (export / "model_optimum.FCStd").is_file())

    report_dir = Path(args.report)
    info = json.loads((report_dir / "report_manifest.json").read_text()) if (
        report_dir / "report_manifest.json").is_file() else {}
    backend = info.get("backend_used") or info.get("backend")
    pdf = None
    if backend == "latex" and info.get("latex"):
        pdf = Path(info["latex"].get("pdf", ""))
    elif backend == "qt" and info.get("qt"):
        pdf = Path(info["qt"].get("pdf", ""))
    if pdf is None:
        for candidate in (report_dir / "report.pdf", report_dir / "report_qt.pdf"):
            if candidate.is_file():
                pdf = candidate
                break
    if pdf is not None and pdf.is_file():
        pages, error = report.pdf_page_count(pdf)
        check("report pdf parseable", error is None and pages >= 1,
              "%s pages %s" % (pages, error or ""))
    else:
        check("report pdf", False, "no report pdf in %s" % report_dir)

    failures = [item for item in RESULTS if item["status"] == "FAIL"]
    print(json.dumps({"checks": RESULTS, "failures": len(failures)}, indent=2))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
