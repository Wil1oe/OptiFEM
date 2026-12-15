#!/usr/bin/env python3
"""Verify an offload check-kit output zip on the hub (T-239). Solves nothing.

    python3 tools/offload/verify_check_results.py <optifem-check-results-*.zip> \
        --study <COPY of the kit study>/study.json --evid <evidence folder>

1. parity: container-measured.json against tests/fixtures/bamboo_joint/golden.json
   at the golden tolerances (never loosened);
2. e2e: the result zip is 'completed'; it is imported into a fresh COPY of the
   study under --evid, then local Export and Report (no solve) and
   apply_optimum.preview run on the imported folder;
3. Stop/Resume: the stopped zip is 'stopped' during optimize with DOE
   1..total-1 done; the final zip is 'completed' and its DOE reused exactly the
   samples done before the stop (resume re-ran only the unfinished ones); the
   final zip imports and exports too.
Prints a PASS/FAIL table (also written to <evid>/verify-table.md); exit 1 on
any FAIL. Export/Report run through runner/optifem-run (FreeCAD snap); if they
fail, the reason is reported, never forced.
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Mod"))

from OptiFEM.core import offload  # noqa: E402

GOLDEN = ROOT / "tests" / "fixtures" / "bamboo_joint" / "golden.json"
RUNNER = ROOT / "runner" / "optifem-run"
STUDY_FILES = ("study.json", "materials.csv", "test-1.FCStd")


class Table:
    def __init__(self):
        self.rows = []

    def add(self, check, ok, detail):
        status = "PASS" if ok is True else ("FAIL" if ok is False else str(ok))
        self.rows.append((check, status, str(detail)))
        return ok

    @property
    def failed(self):
        return any(row[1] == "FAIL" for row in self.rows)

    def text(self):
        lines = ["| check | result | detail |", "|---|---|---|"]
        lines += ["| %s | %s | %s |" % row for row in self.rows]
        lines.append("")
        lines.append("OVERALL %s" % ("FAIL" if self.failed else "PASS"))
        return "\n".join(lines)


# ----------------------------------------------------------------- parity
def _rel(value, reference):
    return abs(value - reference) / abs(reference) if reference else abs(value - reference)


def parity_rows(measured, golden):
    """[(name, ok or None, detail)] container vs golden pins at the golden
    tolerances; element/node counts are informational (None)."""
    tol = golden["tolerances"]
    pins = golden["values"]
    # make_golden.py --out writes a golden-shaped document: the measured
    # values sit under "values" (the bare values dict is accepted too).
    if isinstance(measured.get("values"), dict) and "baseline" not in measured:
        measured = measured["values"]
    rows = []
    for point in ("baseline", "reference"):
        got, pin = measured[point], pins[point]
        for key, tkey in (("mass_cad_kg", "mass_rel"), ("mass_kg", "mass_rel"),
                          ("max_displacement_mm", "max_displacement_rel"),
                          ("max_stress_mpa", "max_stress_rel")):
            rel = _rel(float(got[key]), float(pin[key]))
            rows.append(("%s.%s" % (point, key), rel <= tol[tkey],
                         "%.6g vs pin %.6g (%.3f%%, tol %.1f%%)"
                         % (got[key], pin[key], 100 * rel, 100 * tol[tkey])))
        reaction = float(got["reaction_force_N"][0])
        rel = _rel(reaction, float(golden["applied_load_N"]))
        rows.append(("%s.reaction_x" % point, rel <= tol["reaction_rel"],
                     "%.6g N (%.3f%%, tol %.1f%%)" % (reaction, 100 * rel,
                                                     100 * tol["reaction_rel"])))
        for key in ("elements", "nodes", "mesh_order"):
            rows.append(("%s.mesh.%s" % (point, key), None,
                         "%s vs pin %s" % ((got.get("mesh") or {}).get(key),
                                           pin["mesh"].get(key))))
    for field, pin in pins["scalar_range"].items():
        for index in (0, 1):
            value = float(measured["scalar_range"][field][index])
            limit = abs(pin[index]) * tol["scalar_range_rel"] + tol["scalar_range_abs"]
            rows.append(("range.%s[%d]" % (field, index), abs(value - pin[index]) <= limit,
                         "%.6g vs pin %.6g" % (value, pin[index])))
    rows.append(("results.csv header", measured.get("results_csv_header") ==
                 pins["results_csv_header"], "column list and order"))
    rows.append(("pvd order", measured.get("pvd_order") == pins["pvd_order"]
                 and measured.get("pvd_datasets") == pins["pvd_datasets"],
                 "%s / %s" % (measured.get("pvd_order"), measured.get("pvd_datasets"))))
    rows.append(("versions", None, json.dumps(measured.get("versions"), sort_keys=True)))
    return rows


# ----------------------------------------------------------------- resources
RESOURCES_RE = re.compile(r"resources: (\d+) workers? \u00d7 (\d+) threads?")


def check_resources(table, label, manifest):
    """Every phase logged a resources line and workers x threads <= cores - 2
    of the remote (T-239 auto resources)."""
    cores = int((manifest.get("remote") or {}).get("cores") or 0)
    lines = []
    for item in manifest.get("stages") or []:
        lines += list((item.get("resources") or {}).values())
    worst = 0
    for line in lines:
        match = RESOURCES_RE.search(line)
        if match:
            worst = max(worst, int(match.group(1)) * int(match.group(2)))
    ok = bool(lines) and (cores <= 2 or worst <= cores - 2)
    table.add("%s resources" % label, ok, "remote cores %d; %s" % (
        cores, " | ".join(lines) or "no resources lines"))
    return ok


# ----------------------------------------------------------------- zips
def manifest_of(zip_path):
    with zipfile.ZipFile(str(zip_path)) as archive:
        return json.loads(archive.read("manifest.json"))


def member_json(zip_path, name):
    with zipfile.ZipFile(str(zip_path)) as archive:
        try:
            return json.loads(archive.read(name))
        except KeyError:
            return None


def stage(manifest, name):
    return next((item for item in manifest.get("stages") or [] if item["stage"] == name), {})


def study_copy(source_study, dest):
    """A fresh copy of the kit study (the three files the package recorded)."""
    source = Path(source_study).parent
    dest = Path(dest)
    if dest.exists():
        raise SystemExit("verify_check_results: %s already exists (never reused); "
                         "pass a new --evid folder" % dest)
    dest.mkdir(parents=True)
    for name in STUDY_FILES:
        shutil.copy2(str(source / name), str(dest / name))
    return dest / "study.json"


def cli(args, log):
    proc = subprocess.run([str(RUNNER), "run_study.py"] + [str(item) for item in args],
                          cwd=str(ROOT), capture_output=True, text=True, timeout=3600)
    Path(log).write_text("$ %s\nexit %s\n--- stdout\n%s\n--- stderr\n%s\n"
                         % (" ".join(map(str, args)), proc.returncode, proc.stdout,
                            proc.stderr), encoding="utf-8")
    return proc


def last_line(text):
    lines = [line for line in (text or "").splitlines() if line.strip()]
    return lines[-1][:200] if lines else ""


def import_and_report(table, label, zip_path, study_source, evid, report=True):
    """Import into a fresh study copy, then Export, Report and preview."""
    study = study_copy(study_source, Path(evid) / ("%s-study" % label))
    result = offload.import_results(zip_path, study_path=study)
    dest = Path(result["dest"])
    table.add("%s import" % label, True, "%s (%d files rewritten)" % (dest.name,
                                                                     result["rewritten_files"]))
    proc = cli(["--study", study, "--workdir", dest, "--export"],
               Path(evid) / ("%s-export.log" % label))
    ok = proc.returncode == 0 and (dest / "export" / "export_manifest.json").is_file()
    table.add("%s local export" % label, ok, "exit %s %s" % (
        proc.returncode, "" if ok else last_line(proc.stderr or proc.stdout)))
    if report:
        proc = cli(["--study", study, "--workdir", dest, "--report"],
                   Path(evid) / ("%s-report.log" % label))
        reports = sorted((dest / "export").rglob("report.pdf")) + \
            sorted((dest / "export").rglob("report.html"))
        pdf = [path for path in reports if path.suffix == ".pdf"]
        table.add("%s local report" % label, proc.returncode == 0 and bool(reports),
                  "exit %s, %s" % (proc.returncode, (pdf or reports or ["no report"])[0]))
    try:
        from OptiFEM.core import apply_optimum
        study_data = json.loads(Path(study).read_text(encoding="utf-8"))
        optimization = json.loads((dest / "optimization.json").read_text(encoding="utf-8"))
        rows = apply_optimum.preview(study_data, optimization)
        chosen = optimization.get("chosen", {}).get("values") or {}
        ok = bool(rows) and all(row["optimum"] == chosen.get(row["parameter"])
                                for row in rows if row.get("kind") == "parameter")
        table.add("%s apply-optimum preview" % label, ok,
                  ", ".join("%s %s->%s" % (row["parameter"], row["current"], row["optimum"])
                            for row in rows if row.get("selected")))
    except Exception as exc:
        table.add("%s apply-optimum preview" % label, False, "%s: %s" % (
            type(exc).__name__, exc))
    return dest


def verify(output_zip, study, evid):
    table = Table()
    # Absolute paths: export/report run with cwd = the repo (runner/optifem-run).
    output_zip = Path(output_zip).resolve()
    study = Path(study).resolve()
    evid = Path(evid).resolve()
    unpacked = evid / "returned"
    if unpacked.exists():
        raise SystemExit("verify_check_results: %s already holds a verification "
                         "(returned/ exists); results are never overwritten: pass "
                         "a new --evid folder" % evid)
    evid.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(str(output_zip)) as archive:
        bad = archive.testzip()
        table.add("output zip integrity", bad is None, bad or Path(output_zip).name)
        archive.extractall(str(unpacked))
    root = next(unpacked.iterdir())
    steps = (root / "steps.tsv").read_text() if (root / "steps.tsv").is_file() else ""
    ran = {line.split("\t")[0] for line in steps.splitlines() if "\t" in line}
    table.add("kit steps", "FAIL" not in steps, " / ".join(
        line.split("\t")[0] + " " + line.split("\t")[1] for line in steps.splitlines()
        if "\t" in line))
    # parity
    measured = root / "parity" / "container-measured.json"
    if steps and "parity" not in ran:
        table.add("parity", "not run", "not in this kit run (--only)")
    elif measured.is_file():
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        for name, ok, detail in parity_rows(json.loads(measured.read_text()), golden):
            table.add("parity %s" % name, ok if ok is not None else "info", detail)
    else:
        table.add("parity", False, "parity/container-measured.json missing")
    # e2e
    e2e = root / "e2e" / "e2e-result.zip"
    if steps and "e2e" not in ran:
        table.add("e2e", "not run", "not in this kit run (--only)")
    elif e2e.is_file():
        manifest = manifest_of(e2e)
        table.add("e2e status", manifest.get("status") == "completed",
                  "%s; stages %s; toolchain %s" % (
                      manifest.get("status"),
                      ", ".join("%s %s" % (item["stage"], item["state"])
                                for item in manifest.get("stages") or []),
                      json.dumps(manifest.get("toolchain"), sort_keys=True)))
        check_resources(table, "e2e", manifest)
        try:
            import_and_report(table, "e2e", e2e, study, evid)
        except Exception as exc:
            table.add("e2e import/export", False, "%s: %s" % (type(exc).__name__, exc))
    else:
        table.add("e2e result zip", False, "e2e/e2e-result.zip missing")
    # stop/resume
    stopped = root / "stopresume" / "stopped-result.zip"
    final = root / "stopresume" / "final-result.zip"
    if steps and "stopresume" not in ran:
        table.add("stop/resume", "not run", "not in this kit run (--only)")
    elif stopped.is_file() and final.is_file():
        first = manifest_of(stopped)
        doe = member_json(stopped, "work/doe/campaign/progress.json") or {}
        opt = stage(first, "optimize")
        done, total = int(doe.get("done") or 0), int(doe.get("total") or 0)
        table.add("stop zip status", first.get("status") == "stopped"
                  and opt.get("state") == "stopped",
                  "%s; optimize %s; DOE %d/%d done" % (first.get("status"), opt.get("state"),
                                                       done, total))
        table.add("stopped during DOE", 1 <= done < total, "%d of %d" % (done, total))
        record = member_json(stopped, "work/campaign/stopped.json") or {}
        table.add("stop record", record.get("stage") == "optimize",
                  "stage %s, chain %s" % (record.get("stage"), record.get("chain_active")))
        last = manifest_of(final)
        check_resources(table, "stopresume", last)
        table.add("resume status", last.get("status") == "completed",
                  "%s; stages %s" % (last.get("status"), ", ".join(
                      "%s %s" % (item["stage"], item["state"]) for item in last.get("stages") or [])))
        resumed = member_json(final, "work/doe/campaign/progress.json") or {}
        reused = int(resumed.get("reused") or 0)
        table.add("resume re-ran only unfinished DOE samples",
                  reused == done and int(resumed.get("done") or 0) == total,
                  "reused %d (done at stop %d), DOE %s/%s after resume"
                  % (reused, done, resumed.get("done"), resumed.get("total")))
        try:
            import_and_report(table, "stopresume", final, study, evid, report=False)
        except Exception as exc:
            table.add("stopresume import/export", False, "%s: %s" % (type(exc).__name__, exc))
    else:
        table.add("stop/resume zips", False, "stopresume/stopped-result.zip or "
                  "final-result.zip missing")
    text = table.text()
    (evid / "verify-table.md").write_text(text + "\n", encoding="utf-8")
    return table, text


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("output_zip")
    parser.add_argument("--study", required=True,
                        help="the kit study COPY (evidence/T-239/kit/study/study.json)")
    parser.add_argument("--evid", required=True,
                        help="a NEW evidence folder for this check (an existing "
                             "verification is never overwritten)")
    args = parser.parse_args(argv)
    table, text = verify(args.output_zip, args.study, args.evid)
    print(text)
    return 1 if table.failed else 0


if __name__ == "__main__":
    sys.exit(main())
