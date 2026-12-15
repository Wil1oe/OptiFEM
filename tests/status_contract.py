"""Status contract helpers.

Primary contract: run_study --status --json-out PATH writes exactly one JSON
document to PATH. The stdout parser below is a documented fallback for older
builds and for hosts whose FreeCAD wrapper prints a banner before Python; it is
never the primary path.
"""

import json
from pathlib import Path


def read_status(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def parse_status_output(text):
    """Fallback: skip leading non-JSON lines (e.g. the FreeCAD snap banner)."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.lstrip().startswith("{"):
            return json.loads("\n".join(lines[index:]))
    raise ValueError("no JSON object in status output: %r" % text[:200])
