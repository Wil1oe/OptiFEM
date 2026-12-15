"""Captured Run-tab payload fixtures (T-228, G-109).

tests/fixtures/run_tab_payloads/ holds REAL --status payloads and stage
artefacts (summary.json, progress.json, result.json), captured from a real
chain run and from the operator's 2026-11-13 pilot, with the machine paths
replaced by placeholders:

    {run_dir}   the stage's run directory (a pilot-<token> folder or the workdir)
    {workdir}   the Run-tab workdir
    {study_dir} the folder of the study.json

load() substitutes them (and the pid/alive of the fake stage process), so the
GUI-model chain tests consume exactly what --status returns today. A change
to the --status shape that the Run tab does not follow breaks those tests.
"""

import json
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "run_tab_payloads"
PLACEHOLDERS = ("{run_dir}", "{workdir}", "{study_dir}")


def names():
    return sorted(path.stem for path in FIXTURES.glob("*.json"))


def raw(name):
    """The fixture file as stored: {"source": ..., "payload": ...}."""
    return json.loads((FIXTURES / ("%s.json" % name)).read_text(encoding="utf-8"))


def _substitute(value, mapping):
    if isinstance(value, str):
        for key, target in mapping.items():
            value = value.replace(key, target)
        return value
    if isinstance(value, list):
        return [_substitute(item, mapping) for item in value]
    if isinstance(value, dict):
        return {key: _substitute(item, mapping) for key, item in value.items()}
    return value


def load(name, run_dir=".", workdir=None, study_dir=None, **overrides):
    """The captured payload with placeholders filled in; keyword overrides
    (pid=, alive=, ...) replace top-level keys, None values included."""
    workdir = workdir if workdir is not None else run_dir
    mapping = {"{run_dir}": str(run_dir), "{workdir}": str(workdir),
               "{study_dir}": str(study_dir if study_dir is not None else workdir)}
    payload = _substitute(raw(name)["payload"], mapping)
    if isinstance(payload, dict):
        payload.update(overrides)
    return payload


def write(name, path, **kwargs):
    """Write a captured artefact fixture (summary.json, progress.json,
    result.json) to `path`, placeholders filled in."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(load(name, **kwargs), indent=1), encoding="utf-8")
    return path


__all__ = ["FIXTURES", "PLACEHOLDERS", "names", "raw", "load", "write"]
