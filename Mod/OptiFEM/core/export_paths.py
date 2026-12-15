"""T-219 (G-082): resolve run-folder files from the export dir it is given.

export_manifest.json records absolute paths ('workdir', 'study') taken at
export time. After the study folder is moved or copied those paths are stale.
Resolution rule, per file, first hit wins:

1. relative field recorded at export time ('workdir_rel', 'study_rel'),
   resolved against the export dir actually passed in;
2. legacy manifests without *_rel fields: the workdir is export_dir.parent
   when it holds optimization.json; study.json keeps the stored study's
   position relative to the stored workdir, applied to the resolved workdir;
3. the stored absolute path (a fallback, reported as such).

When a relative candidate wins while the stored absolute path also exists,
is a different file and has different content, a one-line note names both.
Nothing resolvable raises ExportPathError naming the export dir and every
path tried.
"""

import hashlib
import os
from pathlib import Path

OPTIMIZATION = "optimization.json"


class ExportPathError(RuntimeError):
    """No candidate for a manifest path exists; message lists the tries."""


def relative_fields(export_dir, workdir, study):
    """'workdir_rel'/'study_rel' for export_manifest.json (empty on failure)."""
    fields = {}
    for key, target in (("workdir_rel", workdir), ("study_rel", study)):
        if target is None:
            continue
        try:
            fields[key] = Path(os.path.relpath(str(target), str(export_dir))).as_posix()
        except ValueError:  # different drives on Windows
            continue
    return fields


def sha256(path):
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _norm(path):
    """Collapse '..' lexically so messages show the real candidate."""
    return Path(os.path.normpath(str(path)))


def _same_file(a, b):
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return False


def _pick(candidates, probe):
    """First (method, path) whose probe(path) is a file; plus all tried."""
    tried = []
    for method, path in candidates:
        if path is None:
            continue
        target = probe(path)
        tried.append(str(target))
        if target.is_file():
            return method, path, tried
    return None, None, tried


def _conflict_note(label, chosen_file, absolute_file):
    """One line when a stale absolute path points at different content."""
    if absolute_file is None or not absolute_file.is_file():
        return None
    if _same_file(chosen_file, absolute_file):
        return None
    try:
        if sha256(chosen_file) == sha256(absolute_file):
            return None
    except OSError:
        return None
    return ("note: %s: using %s (from the export dir); ignoring %s recorded at "
            "export time (different content)" % (label, chosen_file, absolute_file))


def resolve_sources(export_dir, manifest):
    """Resolve the run folder, optimization.json and study.json.

    Returns {"workdir", "optimization", "study": Path, "methods": {...},
    "fallback": bool, "legacy": bool, "notes": [str]}.
    """
    export_dir = Path(export_dir)
    manifest = manifest or {}
    stored_workdir = manifest.get("workdir")
    stored_study = manifest.get("study")
    workdir_rel = manifest.get("workdir_rel")
    study_rel = manifest.get("study_rel")
    legacy = workdir_rel is None and study_rel is None
    notes = []

    candidates = []
    if workdir_rel is not None:
        candidates.append(("relative", _norm(export_dir / workdir_rel)))
    else:
        candidates.append(("export_dir.parent", export_dir.parent))
    if stored_workdir:
        candidates.append(("absolute", Path(stored_workdir)))
    method_w, workdir, tried = _pick(candidates, lambda p: p / OPTIMIZATION)
    if workdir is None:
        raise ExportPathError(
            "cannot find %s for export dir %s; tried: %s. Re-run --export in "
            "the run folder that holds %s"
            % (OPTIMIZATION, export_dir, ", ".join(tried) or "(nothing recorded)",
               OPTIMIZATION))
    if method_w != "absolute" and stored_workdir:
        note = _conflict_note(OPTIMIZATION, workdir / OPTIMIZATION,
                              Path(stored_workdir) / OPTIMIZATION)
        if note:
            notes.append(note)

    candidates = []
    if study_rel is not None:
        candidates.append(("relative", _norm(export_dir / study_rel)))
    elif stored_study and stored_workdir:
        try:
            offset = os.path.relpath(str(stored_study), str(stored_workdir))
        except ValueError:
            offset = None
        if offset is not None:
            candidates.append(("workdir-relative",
                               Path(os.path.normpath(str(workdir / offset)))))
    if stored_study:
        candidates.append(("absolute", Path(stored_study)))
    method_s, study, tried_s = _pick(candidates, lambda p: p)
    if study is None:
        raise ExportPathError(
            "cannot find study.json for export dir %s; tried: %s. Re-run "
            "--export with --study <study.json>"
            % (export_dir, ", ".join(tried_s) or "(nothing recorded)"))
    if method_s != "absolute" and stored_study:
        note = _conflict_note("study.json", study, Path(stored_study))
        if note:
            notes.append(note)

    return {"workdir": workdir, "optimization": workdir / OPTIMIZATION,
            "study": study,
            "methods": {"optimization": method_w, "study": method_s},
            "fallback": "absolute" in (method_w, method_s),
            "legacy": legacy, "notes": notes}


def describe_sources(sources, report_dir):
    """JSON-ready record: path relative to report_dir, sha256, method."""
    report_dir = Path(report_dir)
    record = {"fallback": bool(sources.get("fallback")),
              "legacy_manifest": bool(sources.get("legacy")),
              "notes": list(sources.get("notes") or [])}
    for key in ("optimization", "study"):
        path = Path(sources[key])
        try:
            rel = Path(os.path.relpath(str(path.resolve()),
                                       str(report_dir.resolve()))).as_posix()
        except ValueError:
            rel = str(path)
        record[key] = {"path": rel, "absolute": str(path.resolve()),
                       "sha256": sha256(path),
                       "method": (sources.get("methods") or {}).get(key)}
    return record


def summary_line(record):
    """The single CLI line naming the files the report used."""
    parts = []
    for key, name in (("optimization", "optimization.json"), ("study", "study.json")):
        item = record.get(key) or {}
        parts.append("%s=%s (sha256 %s, via %s)"
                     % (name, item.get("path"), (item.get("sha256") or "")[:12],
                        item.get("method")))
    tail = "; FALLBACK to stored absolute path" if record.get("fallback") else ""
    return "report: sources " + ", ".join(parts) + tail
