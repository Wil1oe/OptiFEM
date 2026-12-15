#!/usr/bin/env python3
"""Bamboo-joint fixture helper (T-220): copy the fixture and measure golden values.

The fixture is a copy of the operator's bamboo-joint study (two bodies, one
frictional contact, +1000 N along the set direction, fixed plug face, limits
3.75 mm / 22.5 MPa, selection 'direct'). It is not an S-phase fixture.

Nothing here writes outside the destination directory it is given, and the
committed fixture files are only ever read. Functions that solve need FreeCAD
(run them through runner/optifem-run or inside the FreeCAD test runner).

    python3 tests/fixtures/bamboo_joint/make.py --out <dir>     # copy only
"""

import argparse
import csv
import importlib.util
import json
import shutil
import sys
from pathlib import Path

FIXTURE = Path(__file__).resolve().parent
ROOT = FIXTURE.parents[2]
FILES = ("test-1.FCStd", "materials.csv", "study.json")
GOLDEN = FIXTURE / "golden.json"

# The golden reference pair. The study's own nominal values (OD 50, wall 10)
# are NOT solvable: the bore (OD - 2 x wall = 30 mm) coincides with the 30 mm
# plug circle in Sketch002, so Pad001 is invalid in the CAD model itself and the
# worker's geometry gate rejects it (RUN.md section 6, "Model notes"). The golden
# baseline is therefore a valid mid-range design, and the reference is a fixed
# lighter design near the operator-chain optimum (T-210 chose OD 53.31 / wall
# 5.18). Export refuses a baseline equal to the optimum, so the PVD/VTU pins
# need two distinct solved designs.
BASELINE_DESIGN = {"Bamboo_OD": 70.0, "Bamboo_Wall_Thickness": 10.0}
REFERENCE_DESIGN = {"Bamboo_OD": 53.3, "Bamboo_Wall_Thickness": 5.2}


def copy_fixture(dest):
    """Copy the fixture into dest; return its paths. base_document stays relative."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        shutil.copy2(str(FIXTURE / name), str(dest / name))
    study = json.loads((dest / "study.json").read_text(encoding="utf-8"))
    if Path(study["base_document"]).is_absolute():
        raise ValueError("fixture study.json must keep base_document relative")
    return {"root": dest, "study": dest / "study.json",
            "model": dest / study["base_document"],
            "materials": dest / study["materials_file"]}


def load_golden():
    return json.loads(GOLDEN.read_text(encoding="utf-8"))


def study_limits(study):
    limits = (study.get("optimization") or {}).get("limits") or {}
    return float(limits["max_displacement_mm"]), float(limits["max_stress_mpa"])


def nominal_values(study):
    """Values dict the runner uses: active parameters at their study value, fixed ones None."""
    values = {}
    for parameter in study.get("parameters") or []:
        name = parameter.get("id") or parameter.get("name")
        values[name] = None if parameter.get("fixed") else parameter.get("value")
    return values


def design_values(study, design):
    values = nominal_values(study)
    values.update(design)
    return values


def densities(materials_path):
    """name -> density (kg/m3) from the fixture materials.csv."""
    rows = [line for line in Path(materials_path).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")]
    return {row["name"]: float(row["density"]) for row in csv.DictReader(rows)}


def cad_mass_kg(result, study, materials_path):
    """Sum of CAD part volume (mm3) x the part's own material density."""
    table = densities(materials_path)
    volumes = (result.get("results") or {}).get("mass_cad_volumes_mm3") or {}
    total = 0.0
    for part in study.get("parts") or []:
        total += float(volumes[part["name"]]) * table[part["material"]] * 1e-9
    return total


def run_study_module():
    """Import the real CLI module (the same code --optimize uses)."""
    for path in (ROOT / "Mod", ROOT):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    name = "optifem_bamboo_run_study"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "Mod" / "OptiFEM" / "cli" / "run_study.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def solve_reference_pair(paths, workdir, workers=2):
    """Solve BASELINE_DESIGN + REFERENCE_DESIGN at the fixture mesh into workdir/doe.

    Uses run_study._run_fea, the solve path of --optimize, so the runs land in
    a study.db that the real --export reads. Returns (study, records).
    """
    rs = run_study_module()
    study = rs._study_load(paths["study"])
    values = [design_values(study, BASELINE_DESIGN),
              design_values(study, REFERENCE_DESIGN)]
    records = rs._run_fea(study, paths["study"], values, Path(workdir) / "doe", workers)
    return study, records


def write_reference_optimization(workdir, record):
    """optimization.json naming REFERENCE_DESIGN as chosen, so --export can run."""
    result = (record.get("result") or {}).get("results") or {}
    chosen = {"values": record["values"], "mass_kg": result.get("mass_kg"),
              "max_stress_mpa": result.get("max_stress_mpa"),
              "max_displacement_mm": result.get("max_displacement_mm"),
              "feasible": True}
    payload = {"schema": "optifem/optimization/v1", "status": "passed",
               "selection_mode": "direct", "selection_source": "study",
               "note": "golden harness (tests/fixtures/bamboo_joint/make.py): the "
                       "fixed reference design stands in for the chosen point",
               "chosen": chosen, "pareto": [chosen]}
    path = Path(workdir) / "optimization.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def cli_export(study_path, workdir, export_dir, timeout=900):
    """Run the real CLI --export (same launcher an operator uses)."""
    import subprocess
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from runner.childcmd import python_child
    argv = python_child(ROOT / "run_study.py", "--study", str(study_path), "--export",
                        "--workdir", str(workdir), "--export-dir", str(export_dir))
    proc = subprocess.run(argv, cwd=str(ROOT), capture_output=True, text=True,
                          timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError("export exited %s\n%s\n%s" % (
            proc.returncode, proc.stdout[-3000:], proc.stderr[-3000:]))
    return proc


def measure(paths, workdir, export_dir, workers=2):
    """Solve the reference pair, export through the CLI, return measured values."""
    study, records = solve_reference_pair(paths, workdir, workers)
    failed = [r for r in records if not r.get("ok")]
    if failed:
        raise RuntimeError("reference solve failed: %s" % [
            (r["values"], (r.get("result") or {}).get("failure_code")) for r in failed])
    baseline, reference = records
    write_reference_optimization(workdir, reference)
    cli_export(paths["study"], workdir, export_dir)
    export_dir = Path(export_dir)
    with (export_dir / "results.csv").open(newline="", encoding="utf-8") as handle:
        header = next(csv.reader(handle))
    manifest = json.loads((export_dir / "vtu_manifest.json").read_text(encoding="utf-8"))
    pvd = (export_dir / "optimum.pvd").read_text(encoding="utf-8")

    def point(record):
        result = record["result"]
        values = result["results"]
        return {"values": {k: v for k, v in record["values"].items() if v is not None},
                "mass_kg": values["mass_kg"],
                "mass_cad_kg": cad_mass_kg(result, study, paths["materials"]),
                "mass_source": values.get("mass_source"),
                "mass_cad_volumes_mm3": values.get("mass_cad_volumes_mm3"),
                "reaction_force_N": values["reaction_force_N"],
                "max_displacement_mm": values["max_displacement_mm"],
                "max_stress_mpa": values["max_stress_mpa"],
                "mesh": result.get("mesh")}

    return {"baseline": point(baseline), "reference": point(reference),
            "results_csv_header": header,
            "pvd_order": manifest["order"],
            "pvd_datasets": pvd.count("<DataSet"),
            "scalar_range": manifest["scalar_range"],
            "mesh": study.get("mesh"),
            # Tool versions only; launcher paths are machine-specific.
            "versions": {key: value for key, value in
                         ((baseline["result"] or {}).get("versions") or {}).items()
                         if key != "freecad_cli"}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, help="directory to copy the fixture into")
    args = parser.parse_args(argv)
    paths = copy_fixture(args.out)
    print(json.dumps({key: str(value) for key, value in paths.items()}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
