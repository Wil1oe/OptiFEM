#!/usr/bin/env python3
"""Build the offload check kit (T-239): dist/offload/check-kit/optifem-check-kit-<ver>.zip.

    python3 tools/offload/build_check_kit.py --study <COPY of a study>/study.json \
        [--image-id sha256:...] [--out DIR]

The kit holds run_checks.sh, the parity scripts, the bamboo-joint fixture, the
launcher files the fixture helper needs, and one job package (pilot 1 +
optimize 6, Direct, workers auto) built from the given study copy at its own
mesh. The runner image tar and the toolchain tar (T-241) are NOT in the kit
(IMAGE and TOOLCHAIN_ID name them). Nothing is solved here.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "Mod"))

from OptiFEM.core import offload  # noqa: E402

KIT_SRC = ROOT / "tools" / "offload" / "check_kit"
FIXTURE = ROOT / "tests" / "fixtures" / "bamboo_joint"
FIXTURE_FILES = ("study.json", "materials.csv", "test-1.FCStd", "make.py",
                 "make_golden.py", "golden.json")
EXECUTABLE = ("run_checks.sh", "parity_container.sh", "optifem-run")
PACKAGE_SETTINGS = {"workers": "auto", "threads_per_worker": "auto", "samples": 6,
                    "seed": 0, "selection": "direct", "timeout_s": 1800}


def kit_files(package):
    files = [("README.txt", KIT_SRC / "README.txt"),
             ("run_checks.sh", KIT_SRC / "run_checks.sh"),
             ("scripts/parity_container.sh", KIT_SRC / "parity_container.sh"),
             ("scripts/cgroup_guarded.py", KIT_SRC / "cgroup_guarded.py"),
             ("scripts/child_check.py", KIT_SRC / "child_check.py"),
             ("repo/run_study.py", ROOT / "run_study.py"),
             ("repo/runner/optifem-run", ROOT / "runner" / "optifem-run"),
             ("repo/runner/childcmd.py", ROOT / "runner" / "childcmd.py"),
             ("package/%s" % Path(package).name, Path(package))]
    files += [("fixture/bamboo_joint/%s" % name, FIXTURE / name) for name in FIXTURE_FILES]
    return files


def git_head():
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=str(ROOT),
                              capture_output=True, text=True).stdout.strip()
    except OSError:
        return None


def build(study, out_dir, image_id=None, package=None, token=None):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    version = offload.addon_version()
    holder = Path(tempfile.mkdtemp(prefix="optifem-kit-"))
    if package is None:
        built = offload.build_package(study, ["pilot", "optimize"], PACKAGE_SETTINGS,
                                      out_dir=holder, token=token, full_chain=True)
        package = built["path"]
    package = Path(package)
    job, _names = offload.read_package(package)
    info = {"schema": "optifem/check-kit/v1", "version": version,
            "git_head": git_head(), "image": offload.runner_image(),
            "toolchain_id": offload.TOOLCHAIN_ID,
            "image_id": image_id, "package": package.name,
            "package_sha256": offload.sha256_file(package),
            "plan": offload.plan_text(job), "job_id": job["id"],
            "study_files": job["study_files"],
            "golden_sha256": offload.sha256_file(FIXTURE / "golden.json")}
    name = "optifem-check-kit-%s" % version
    target = out_dir / ("%s.zip" % name)
    with zipfile.ZipFile(str(target), "w", zipfile.ZIP_DEFLATED) as archive:
        entries = kit_files(package)
        extra = [("KIT_INFO.json", (json.dumps(info, indent=2, sort_keys=True) + "\n")
                  .encode())]
        if image_id:
            extra.append(("IMAGE_ID", (image_id + "\n").encode()))
        # T-241: the slim image and the toolchain folder it mounts.
        extra.append(("IMAGE", (offload.runner_image() + "\n").encode()))
        extra.append(("TOOLCHAIN_ID", (offload.TOOLCHAIN_ID + "\n").encode()))
        for arcname, source in entries:
            zinfo = zipfile.ZipInfo("%s/%s" % (name, arcname), date_time=offload.ZIP_DATE)
            zinfo.compress_type = zipfile.ZIP_DEFLATED
            mode = 0o755 if Path(arcname).name in EXECUTABLE else 0o644
            zinfo.external_attr = mode << 16
            archive.writestr(zinfo, Path(source).read_bytes())
        for arcname, data in extra:
            zinfo = zipfile.ZipInfo("%s/%s" % (name, arcname), date_time=offload.ZIP_DATE)
            zinfo.compress_type = zipfile.ZIP_DEFLATED
            zinfo.external_attr = 0o644 << 16
            archive.writestr(zinfo, data)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    (out_dir / (target.name + ".sha256")).write_text("%s  %s\n" % (digest, target.name))
    for path in holder.glob("*"):
        path.unlink()
    holder.rmdir()
    return {"path": str(target), "bytes": target.stat().st_size, "sha256": digest,
            "info": info}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--study", required=True, help="a COPY of the study (never the operator's folder)")
    parser.add_argument("--image-id", default=None)
    parser.add_argument("--package", default=None, help="use this job package instead of building one")
    parser.add_argument("--out", default=str(ROOT / "dist" / "offload" / "check-kit"))
    args = parser.parse_args(argv)
    result = build(args.study, args.out, image_id=args.image_id, package=args.package)
    print(json.dumps({key: value for key, value in result.items() if key != "info"},
                     indent=2))
    print("runs: %s" % result["info"]["plan"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
