"""T-179 rev 3: renderer cancellation, hang salvage, HTML-only fallback."""

import base64
import json
import os
import shutil
import signal
import struct
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import paraview, report


def png_bytes(width=1200, height=800):
    def chunk(kind, data):
        body = kind + data
        return (struct.pack(">I", len(data)) + body
                + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00" * 4 * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def hang_renderer(directory):
    """Writes the six figures, then never exits (PV_OK-then-hang)."""
    path = Path(directory) / "pvbatch"
    png = base64.b64encode(png_bytes()).decode()
    path.write_text("""#!/usr/bin/env python3
import base64, json, os, sys, time
if '--selftest' in sys.argv:
    print('SELFTEST_OK'); sys.exit(0)
if '--version' in sys.argv:
    print('fake pvbatch 5.13.3'); sys.exit(0)
if '--ranges' in sys.argv:
    print('RANGES ' + json.dumps({'displacement_magnitude': [0.0, 2.5],
                                  'von_mises_stress': [0.0, 15.0]}))
    sys.exit(0)
args = sys.argv[1:]
index = args.index('--force-offscreen-rendering')
script, vtu, out, label, meta_path = args[index + 1:index + 6]
os.makedirs(out, exist_ok=True)
png = base64.b64decode('PNG')
for slug in ('disp', 'disp_undeformed', 'von_mises'):
    open(os.path.join(out, '%s_%s.png' % (label.lower(), slug)), 'wb').write(png)
print('PV_OK')
time.sleep(120)
""".replace("PNG", png))
    path.chmod(0o755)
    return path


def sleeper(directory):
    """A child that announces its pid, then sleeps until killed."""
    path = Path(directory) / "sleeper"
    path.write_text("""#!/usr/bin/env python3
import os, sys, time
open(sys.argv[1], 'w').write(str(os.getpid()))
time.sleep(120)
""")
    path.chmod(0o755)
    return path


class TestRendererCancel(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cancel-"))

    def test_cancel_kills_the_child_and_not_this_process(self):
        script = sleeper(self.tmp)
        pidfile = self.tmp / "child.pid"
        event = threading.Event()
        errors = []

        def run():
            try:
                paraview._bounded([script, str(pidfile)], 30, cancel=event)
            except Exception as exc:  # RenderCancelled expected
                errors.append(exc)

        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.time() + 10
        while not pidfile.is_file() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(pidfile.is_file(), "child never started")
        child = int(pidfile.read_text())
        event.set()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertTrue(any(isinstance(exc, paraview.RenderCancelled)
                            for exc in errors), errors)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_written_figures_survive_a_hang_with_a_warning(self):
        binary = hang_renderer(self.tmp)
        baseline = self.tmp / "baseline.vtu"
        optimum = self.tmp / "optimum.vtu"
        baseline.write_text("<VTKFile/>")
        optimum.write_text("<VTKFile/>")
        out = self.tmp / "figures"
        result = paraview.render_models({"baseline": baseline,
                                         "optimum": optimum}, out,
                                        binary=binary, timeout=2)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["manifest"]), 6)
        expected = {"baseline_disp.png", "baseline_disp_undeformed.png",
                    "baseline_von_mises.png", "optimum_disp.png",
                    "optimum_disp_undeformed.png", "optimum_von_mises.png"}
        self.assertEqual({Path(item["image"]).name for item in result["manifest"]},
                         expected)
        for item in result["manifest"]:
            path = Path(item["image"])
            self.assertTrue(path.is_file())
            self.assertGreater(path.stat().st_size, 0)
        self.assertTrue(any("did not exit cleanly" in problem
                            for problem in result["problems"]), result["problems"])
        self.assertFalse(result["models"]["baseline"]["clean_exit"])
        self.assertFalse(result["models"]["optimum"]["clean_exit"])


class TestHtmlOnlyFallback(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="htmlonly-"))

    def test_missing_pvbatch_still_writes_html_and_says_why(self):
        unavailable = {"available": False, "reason": "no pvbatch found",
                       "probed": [], "binary": None}
        base_model = {"title": "OptiFEM", "sections": [
            {"heading": "Intro", "paragraphs": [], "figures": []}]}
        with mock.patch.object(report, "_inside_freecad",
                               return_value=False), \
                mock.patch.object(report, "load_report_data",
                               return_value={"vtu_manifest": {"entries": []}}), \
                mock.patch.object(report, "make_figures",
                                  return_value={"figures": {}}), \
                mock.patch.object(report, "build_report_model",
                                  return_value=base_model), \
                mock.patch.object(report, "render_latex",
                                  side_effect=lambda m, path, t: Path(path).write_text("tex")), \
                mock.patch.object(report.shutil, "which", return_value=None), \
                mock.patch("OptiFEM.core.paraview.probe",
                           return_value=unavailable):
            manifest = report.build_report(self.tmp / "export",
                                           self.tmp / "report", "auto",
                                           pdflatex="pdflatex")
        self.assertEqual(manifest["backend_used"], "html")
        self.assertTrue((self.tmp / "report" / "report.html").is_file())
        self.assertIn("no pvbatch found", manifest["paraview"]["reason"])
        self.assertIn("pdflatex not found", manifest["latex_reason"])


if __name__ == "__main__":
    unittest.main()
