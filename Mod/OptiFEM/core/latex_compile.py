"""Shared LaTeX compile pipeline (CLI and report backend use this one path).

Copies the .tex and referenced local assets into a TemporaryDirectory, runs the
engine with -interaction=nonstopmode, runs biber/bibtex only when a bibliography
is present, performs 2-3 passes, checks the final pass, and moves the PDF out.
"""

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ENGINES = ("pdflatex", "lualatex", "xelatex", "latexmk")
SIBLING_SUFFIXES = {".bib", ".sty", ".cls", ".bst", ".def", ".cfg"}

REF_PATTERNS = (
    r"\\includegraphics(?:\[[^\]]*\])?\{([^}]+)\}",
    r"\\input\{([^}]+)\}",
    r"\\include\{([^}]+)\}",
    r"\\bibliography\{([^}]+)\}",
    r"\\addbibresource(?:\[[^\]]*\])?\{([^}]+)\}",
)


class CompileError(Exception):
    def __init__(self, message, code=1, log_tail=None):
        super().__init__(message)
        self.code = code
        self.log_tail = log_tail or []


def _which(name):
    return shutil.which(name)


def engine_argv(engine, engine_path=None):
    exe = engine_path or engine
    if engine == "latexmk":
        return ["latexmk", "-pdf", "-interaction=nonstopmode"]
    return [exe, "-interaction=nonstopmode"]


def bib_tool(text):
    if re.search(r"\\addbibresource|\\printbibliography", text):
        return "biber"
    if re.search(r"\\bibliography\{", text):
        return "bibtex"
    return None


def _references(text):
    refs = set()
    for pattern in REF_PATTERNS:
        for match in re.finditer(pattern, text):
            for part in match.group(1).split(","):
                part = part.strip()
                if part:
                    refs.add(part)
    return refs


def _copy_assets(tex, work, text):
    root = tex.parent
    copied = []
    for ref in _references(text):
        candidate = Path(ref)
        if not candidate.is_absolute():
            candidate = root / candidate
        options = [candidate]
        if candidate.suffix == "":
            options.append(candidate.with_suffix(".tex"))
        for option in options:
            if option.is_file():
                try:
                    relative = option.relative_to(root)
                except ValueError:
                    relative = Path(option.name)
                target = work / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(option, target)
                copied.append(str(relative))
                break
    for item in root.iterdir():
        if (item.is_file() and item.suffix.lower() in SIBLING_SUFFIXES
                and item.name != tex.name):
            target = work / item.name
            if not target.exists():
                shutil.copy2(item, target)
                copied.append(item.name)
    return copied


def _log_tail(work, stem, limit=40):
    log = work / (stem + ".log")
    if not log.is_file():
        return []
    lines = log.read_text(errors="replace").splitlines()
    return lines[-limit:]


def compile_tex(tex, out=None, engine="pdflatex", bib=None, passes=None,
                engine_path=None, timeout=600):
    """Compile tex; return dict(ok, pdf, pages, passes, log_tail, error, code)."""
    tex = Path(tex).resolve()
    if not tex.is_file():
        raise CompileError("tex file not found: %s" % tex, code=2)
    if engine not in ENGINES:
        raise CompileError("unknown engine %r (choose %s)"
                           % (engine, ", ".join(ENGINES)), code=2)
    if engine != "latexmk" and _which(engine_path or engine) is None:
        raise CompileError(
            "%s not found; install TeX Live (sudo apt install texlive-latex-recommended) "
            "or run this compiler with a Python that can see host TeX" % engine,
            code=3)
    text = tex.read_text(errors="replace")
    tool = bib or bib_tool(text)
    if tool and _which(tool) is None:
        raise CompileError(
            "%s unavailable but the document has a bibliography; install biber "
            "(sudo apt install biber) or remove the bibliography" % tool, code=4)

    total = passes or (3 if tool else 2)
    result = {"ok": False, "pdf": None, "pages": None, "passes": 0,
              "log_tail": [], "error": None, "code": 1, "engine": engine,
              "assets": []}
    with tempfile.TemporaryDirectory(prefix="optifem-tex-") as tmp:
        work = Path(tmp)
        target_tex = work / tex.name
        shutil.copy2(tex, target_tex)
        result["assets"] = _copy_assets(tex, work, text)

        runs = []
        if engine == "latexmk":
            proc = subprocess.run(engine_argv(engine), cwd=str(work),
                                  capture_output=True, text=True, timeout=timeout)
            runs.append(proc.returncode)
        else:
            for index in range(total):
                proc = subprocess.run(engine_argv(engine, engine_path) + [tex.name],
                                      cwd=str(work), capture_output=True,
                                      text=True, timeout=timeout)
                runs.append(proc.returncode)
                result["passes"] = index + 1
                if tool and index == 0:
                    subprocess.run([tool, tex.stem], cwd=str(work),
                                   capture_output=True, text=True, timeout=120)
        result["runs"] = runs
        result["log_tail"] = _log_tail(work, tex.stem)
        produced = work / (tex.stem + ".pdf")
        if runs and runs[-1] == 0 and produced.is_file():
            destination = Path(out) if out else (tex.parent / produced.name)
            destination.parent.mkdir(parents=True, exist_ok=True)
            staged = destination.with_name(destination.name + ".tmp")
            shutil.copy2(produced, staged)
            os.replace(staged, destination)
            result.update(ok=True, pdf=str(destination), code=0,
                          pages=pdf_pages(destination))
        else:
            result["error"] = (
                "LaTeX compile failed on the final pass (exit %s); log tail below"
                % (runs[-1] if runs else "?"))
            result["code"] = 1
    return result


def pdf_pages(path):
    import zlib
    try:
        data = Path(path).read_bytes()
    except Exception:
        return None
    if not data.startswith(b"%PDF"):
        return None
    blobs = [data]
    for match in re.finditer(rb"stream\r?\n", data):
        start = match.end()
        end = data.find(b"endstream", start)
        if end == -1:
            continue
        try:
            blobs.append(zlib.decompress(data[start:end]))
        except Exception:
            pass
    best = 0
    for blob in blobs:
        best = max(best, len(re.findall(rb"/Type\s*/Page(?![a-zA-Z])", blob)))
        counts = [int(item) for item in re.findall(rb"/Count\s+(\d+)", blob)]
        if counts:
            best = max(best, max(counts))
    return best or None
