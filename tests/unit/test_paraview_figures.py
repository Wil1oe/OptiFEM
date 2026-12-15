"""T-169: six headless renders, FOS math, markers, missing baseline, report."""

import base64
import importlib.util
import json
import os
import shutil
import struct
import sys
import tempfile
import time
import types
import unittest
import zlib
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import paraview, report


def png_bytes(width, height):
    """A valid PNG of the given size."""
    def chunk(kind, data):
        body = kind + data
        return (struct.pack(">I", len(data)) + body
                + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00" * 4 * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def fake_pvbatch(directory, width=1200, height=800, hang=False):
    """A dual-mode pvbatch: --version, PV_OK probe, and six-field rendering."""
    path = Path(directory) / "pvbatch"
    png = base64.b64encode(png_bytes(width, height)).decode()
    body = """#!/usr/bin/env python3
import base64, json, os, sys, time
if '--selftest' in sys.argv:
    print('SELFTEST_OK')
    sys.exit(0)
if '--version' in sys.argv:
    print('fake pvbatch 5.13.3')
    sys.exit(0)
if '--bounds' in sys.argv:
    print('BOUNDS ' + json.dumps({'raw': [0.0, 1.0, 0.0, 1.0, 0.0, 1.0],
                                  'warped': [0.0, 1.1, 0.0, 1.1, 0.0, 1.1]}))
    sys.exit(0)
if '--ranges' in sys.argv:
    print('RANGES ' + json.dumps({'displacement_magnitude': [0.0, 2.5],
                                  'von_mises_stress': [0.0, 15.0]}))
    sys.exit(0)
if HANG:
    time.sleep(120)
args = sys.argv[1:]
if args and args[-1].endswith('.py'):
    print('PV_OK')
    sys.exit(0)
try:
    index = args.index('--force-offscreen-rendering')
except ValueError:
    index = -1
script, vtu, out, label, meta_path = args[index + 1:index + 6]
label = label.lower()
meta = {}
if os.path.isfile(meta_path):
    with open(meta_path) as handle:
        meta = json.load(handle)
os.makedirs(out, exist_ok=True)
png = base64.b64decode('PNG')
units = {'displacement_magnitude': 'mm', 'von_mises_stress': 'MPa', 'fos': 'FOS'}
values = {'displacement_magnitude': 2.5, 'von_mises_stress': 15.0, 'fos': 3.0}
variants = (('displacement_magnitude', 'disp', 'warped'),
            ('displacement_magnitude', 'disp_undeformed', 'undeformed'),
            ('von_mises_stress', 'von_mises', 'undeformed'),
            ('fos', 'fos', 'undeformed'))
fields = {}
try:
    yield_mpa = float(meta.get('yield_mpa') or 0)
except (TypeError, ValueError):
    yield_mpa = 0
fos_reason = ('FOS skipped: set material.yield_mpa in the study'
              if yield_mpa <= 0 else None)
for field, slug, variant in variants:
    if field == 'fos' and fos_reason:
        fields[slug] = {'image': None, 'unit': units[field],
                        'extremum': 'min', 'skipped': True,
                        'reason': fos_reason, 'field': field,
                        'variant': variant}
        continue
    image = os.path.join(out, '%s_%s.png' % (label, slug))
    open(image, 'wb').write(png)
    fields[slug] = {'image': image, 'unit': units[field],
                    'extremum': 'min' if field == 'fos' else 'max',
                    'value': values[field],
                    'location': [1.0, 2.0, 3.0],
                    'range': [0.0, 10.0] if field == 'fos' else [0.0, 30.0],
                    'field': field, 'variant': variant}
open(os.path.join(out, 'paraview_displacement.png'), 'wb').write(png)
open(os.path.join(out, 'paraview_von_mises.png'), 'wb').write(png)
print('RESULT ' + json.dumps({'label': label.capitalize(), 'fields': fields,
                              'camera': {'position': [0, 0, 10]},
                              'warp': {'mode': 'warp', 'vector': 'displacement',
                                       'scale': meta.get('warp_scale') or 1.5,
                                       'fraction': 0.1},
                              'extra_fields': ['contact_pressure'],
                              'ranges': {'displacement_magnitude': [0.0, 30.0],
                                         'von_mises_stress': [0.0, 30.0]}}))
"""
    body = body.replace("HANG", "True" if hang else "False").replace("PNG", png)
    path.write_text(body)
    path.chmod(0o755)
    return path


class TestRenderModels(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="run-"))
        self.baseline = self.tmp / "baseline.vtu"
        self.optimum = self.tmp / "optimum.vtu"
        self.baseline.write_text("<VTKFile/>")
        self.optimum.write_text("<VTKFile/>")
        self.out = self.tmp / "figures"

    def test_eight_figures_with_yield(self):
        binary = fake_pvbatch(self.tmp)
        result = paraview.render_models(
            {"baseline": self.baseline, "optimum": self.optimum}, self.out,
            meta={"yield_mpa": 45}, binary=binary)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["figures"]), 8)
        for label in ("baseline", "optimum"):
            for slug in ("disp", "disp_undeformed", "von_mises", "fos"):
                self.assertIn(slug, result["models"][label]["figures"])
        self.assertEqual(len(result["manifest"]), 8)
        self.assertEqual(result["warp"]["baseline"]["scale"], 1.5)
        self.assertEqual(result["warp"]["baseline"]["scale"],
                         result["warp"]["optimum"]["scale"])
        self.assertEqual(result["extra_fields"], ["contact_pressure"])

    def test_manifest_records_value_and_location(self):
        binary = fake_pvbatch(self.tmp)
        result = paraview.render_models(
            {"baseline": self.baseline, "optimum": self.optimum}, self.out,
            meta={"yield_mpa": 45}, binary=binary)
        by_key = {(item["model"], item["field"]): item
                  for item in result["manifest"]}
        displacement = by_key[("baseline", "displacement_magnitude")]
        self.assertEqual(displacement["location"], [1.0, 2.0, 3.0])
        self.assertEqual(displacement["max"], 2.5)
        self.assertEqual(displacement["extremum"], "max")
        fos = by_key[("optimum", "fos")]
        self.assertEqual(fos["location"], [1.0, 2.0, 3.0])
        self.assertEqual(fos["extremum"], "min")
        self.assertEqual(fos["min"], 3.0)

    def test_missing_baseline_renders_optimum_only(self):
        binary = fake_pvbatch(self.tmp)
        result = paraview.render_models(
            {"optimum": self.optimum}, self.out, meta={"yield_mpa": 45},
            binary=binary)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["missing"], ["baseline"])
        self.assertEqual(len(result["figures"]), 4)
        self.assertIn("baseline", result["note"])
        self.assertFalse((self.out / "baseline_disp.png").exists())

    def test_small_images_are_rejected(self):
        binary = fake_pvbatch(self.tmp, width=640, height=480)
        result = paraview.render_models(
            {"optimum": self.optimum}, self.out, meta={"yield_mpa": 45},
            binary=binary)
        self.assertFalse(result["ok"])
        self.assertIn("need >=1200x800", result["error"])


class TestDiscovery(unittest.TestCase):
    def test_env_binary_is_first_candidate(self):
        tmp = Path(tempfile.mkdtemp(prefix="run-env-"))
        binary = fake_pvbatch(tmp)
        with mock.patch.dict(os.environ, {"PARAVIEW_BIN": str(binary)}), \
                mock.patch.object(paraview.shutil, "which", return_value=None), \
                mock.patch.object(paraview.glob, "glob", return_value=[]):
            found = paraview.candidates()
            source = paraview._source_for(binary)
        self.assertEqual(found[0], binary)
        self.assertEqual(source, "PARAVIEW_BIN")

    def test_vendor_glob_is_newest_first(self):
        tmp = Path(tempfile.mkdtemp(prefix="run-vendor-"))
        root = tmp / "OptiFEM" / "vendor" / "paraview"
        newer = root / "ParaView-5.13.3" / "bin" / "pvbatch"
        older = root / "ParaView-5.10.0" / "bin" / "pvbatch"
        newer.parent.mkdir(parents=True)
        older.parent.mkdir(parents=True)
        fake_pvbatch(newer.parent)
        fake_pvbatch(older.parent)
        with mock.patch.dict(os.environ, {"PARAVIEW_BIN": "",
                                          "OPTIFEM_APPDATA": str(tmp)}), \
                mock.patch.object(paraview.shutil, "which", return_value=None):
            found = paraview.candidates()
            self.assertLess(found.index(newer), found.index(older))
            self.assertEqual(paraview._source_for(newer), "vendor")

    def test_no_system_scan_outside_config_vendor_env_path(self):
        with mock.patch.dict(os.environ, {"PARAVIEW_BIN": ""}), \
                mock.patch.object(paraview.shutil, "which", return_value=None), \
                mock.patch.object(paraview, "vendor_binaries", return_value=[]):
            found = paraview.candidates()
        self.assertNotIn(Path("/opt/paraview/bin/pvbatch"), found)
        self.assertNotIn(Path("/usr/bin/pvbatch"), found)

    def test_probe_records_source_and_version(self):
        tmp = Path(tempfile.mkdtemp(prefix="run-source-"))
        binary = fake_pvbatch(tmp)
        with mock.patch.object(paraview, "candidates", return_value=[binary]):
            info = paraview.probe()
        self.assertTrue(info["available"], info)
        self.assertEqual(info["binary"], str(binary))
        self.assertIn(info["source"], ("PATH", "path"))
        self.assertIn("fake pvbatch", info["version"])


class TestProbeBudget(unittest.TestCase):
    def test_t168_budgets_are_pinned(self):
        self.assertEqual(paraview.VERSION_TIMEOUT, 12)
        self.assertEqual(paraview.SCRIPT_TIMEOUT, 30)
        self.assertEqual(paraview.TOTAL_BUDGET, 30)


class TestFosMath(unittest.TestCase):
    def test_fos_is_yield_over_stress(self):
        self.assertAlmostEqual(paraview.fos_value(45, 15), 3.0)
        self.assertAlmostEqual(paraview.min_fos(45, 15), 3.0)

    def test_fos_clamps_and_handles_zero_stress(self):
        self.assertAlmostEqual(paraview.fos_value(45, 1), 10.0)
        self.assertAlmostEqual(paraview.fos_value(45, 0), 10.0)
        self.assertIsNone(paraview.fos_value(0, 15))
        self.assertIsNone(paraview.fos_value(None, 15))


class TestProbe(unittest.TestCase):
    def test_probe_finds_a_binary_on_path(self):
        tmp = Path(tempfile.mkdtemp(prefix="run-path-"))
        binary = fake_pvbatch(tmp)
        env = {"PATH": str(tmp) + os.pathsep + os.environ.get("PATH", "")}
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(paraview, "candidates", return_value=[binary]):
            info = paraview.probe()
        self.assertTrue(info["available"], info)
        self.assertEqual(info["binary"], str(binary))

    def test_probe_script_uses_offscreen_env_dict_and_no_wrappers(self):
        seen = {}

        def bounded(command, timeout, cancel=None, env=None):
            seen["command"] = list(command)
            seen["env"] = env
            return (0, "PV_OK", "", False, command)

        with mock.patch.object(paraview, "_bounded", side_effect=bounded):
            info = paraview._script_probe(Path("/opt/paraview/bin/pvbatch"), 5)
        self.assertTrue(info["ok"], info)
        command = seen["command"]
        self.assertEqual(command[0], "/opt/paraview/bin/pvbatch")
        self.assertNotIn("timeout", command)
        self.assertNotIn("env", command)
        self.assertIn("--force-offscreen-rendering", command)
        env = seen["env"]
        self.assertEqual(set(env), {"HOME", "PATH", "LD_LIBRARY_PATH",
                                    "QT_QPA_PLATFORM",
                                    "LIBGL_ALWAYS_SOFTWARE"})
        self.assertNotIn("DISPLAY", env)
        self.assertEqual(env["QT_QPA_PLATFORM"], "offscreen")
        self.assertEqual(env["LIBGL_ALWAYS_SOFTWARE"], "1")
        self.assertEqual(env["LD_LIBRARY_PATH"], "/opt/paraview/lib")

    def test_probe_requires_the_pv_ok_script_probe(self):
        tmp = Path(tempfile.mkdtemp(prefix="run-nook-"))
        path = tmp / "pvbatch"
        path.write_text("#!/usr/bin/env python3\n"
                        "import sys\n"
                        "if '--version' in sys.argv:\n"
                        "    print('fake 5.11')\n"
                        "    sys.exit(0)\n"
                        "print('NO_OK')\n")
        path.chmod(0o755)
        env = {"PATH": str(tmp) + os.pathsep + os.environ.get("PATH", "")}
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(paraview, "candidates", return_value=[path]):
            info = paraview.probe()
        self.assertFalse(info["available"])
        self.assertIn("PV_OK", info["reason"])

    def test_probe_reports_a_timeout(self):
        with mock.patch.object(paraview, "_version_probe", return_value={
                "command": "timeout 12 pvbatch --version", "returncode": 124,
                "version": None, "timed_out": True, "stderr_tail": ""}):
            with mock.patch.object(paraview, "candidates",
                                   return_value=[Path("/usr/bin/pvbatch")]), \
                    mock.patch.object(Path, "is_file", return_value=True), \
                    mock.patch.object(paraview.os, "access", return_value=True):
                info = paraview.probe()
        self.assertFalse(info["available"])
        self.assertEqual(info["reason"], "probe timeout")


class TestLegacyRender(unittest.TestCase):
    def test_render_adapter_returns_the_two_legacy_names(self):
        tmp = Path(tempfile.mkdtemp(prefix="run-legacy-"))
        vtu = tmp / "optimum.vtu"
        vtu.write_text("<VTKFile/>")
        binary = fake_pvbatch(tmp)
        result = paraview.render(vtu, tmp / "out", binary=binary)
        self.assertTrue(result["ok"], result)
        self.assertEqual(sorted(result["figures"]),
                         ["paraview_displacement", "paraview_von_mises"])


class TestReportComparison(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="run-report-"))

    def _six_images(self):
        images = []
        for label in ("baseline", "optimum"):
            for slug in ("disp", "von_mises", "fos"):
                path = self.tmp / ("%s_%s.png" % (label, slug))
                path.write_bytes(png_bytes(1200, 800))
                images.append(str(path))
        return images

    def test_html_embeds_six_comparison_images(self):
        images = self._six_images()
        rows = []
        for index in range(3):
            rows.append([
                {"image": images[index], "caption": "baseline figure"},
                {"image": images[index + 3], "caption": "optimum figure"}])
        model = {"title": "OptiFEM", "sections": [{
            "heading": "Baseline vs optimum", "paragraphs": ["same range"],
            "comparison": {"headers": ["Baseline", "Optimum"], "rows": rows}}]}
        out = report.render_html(model, self.tmp / "report.html")
        text = out.read_text(encoding="utf-8")
        self.assertEqual(text.count("data:image/png;base64,"), 6)
        self.assertIn("Baseline vs optimum", text)
        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)

    def test_missing_baseline_cell_is_not_available(self):
        images = self._six_images()
        rows = [[None, {"image": images[0], "caption": "optimum"}]]
        model = {"title": "OptiFEM", "sections": [{
            "heading": "Baseline vs optimum", "paragraphs": ["no baseline"],
            "comparison": {"headers": ["Baseline", "Optimum"], "rows": rows}}]}
        out = report.render_html(model, self.tmp / "report.html")
        self.assertIn("not available", out.read_text(encoding="utf-8"))

    def test_build_report_embeds_eight_comparison_figures(self):
        images = self._six_images()
        images = images + images[-2:]
        fields = (("displacement_magnitude", "warped"),
                  ("displacement_magnitude", "undeformed"),
                  ("von_mises_stress", "undeformed"),
                  ("fos", "undeformed"))
        manifest = []
        index = 0
        for model in ("baseline", "optimum"):
            for field, variant in fields:
                manifest.append({
                    "model": model, "field": field, "variant": variant,
                    "image": images[index],
                    "max": 2.5 if field != "fos" else None,
                    "min": 3.0 if field == "fos" else None,
                    "value": 2.5, "location": [1.0, 2.0, 3.0],
                    "extremum": "min" if field == "fos" else "max",
                    "unit": "mm", "backend": "paraview"})
                index += 1
        base_model = {"title": "OptiFEM", "sections": [
            {"heading": "Intro", "paragraphs": [], "figures": []}]}
        figures = {"%s_%s" % (item["model"], item["field"]): item["image"]
                   for item in manifest}
        paraview_info = {"available": True, "binary": "/opt/paraview/bin/pvbatch",
                         "figures": figures, "models": {}, "missing": [],
                         "manifest": manifest, "note": None, "reason": None,
                         "warp": {"baseline": {"mode": "warp"},
                                  "optimum": {"mode": "warp"}},
                         "extra_fields": ["contact_pressure"]}
        with mock.patch.object(report, "load_report_data",
                               return_value={"vtu_manifest": {"entries": []}}), \
                mock.patch.object(report, "make_figures",
                                  return_value={"figures": {}}), \
                mock.patch.object(report, "build_report_model",
                                  return_value=base_model), \
                mock.patch.object(report, "_paraview_figures",
                                  return_value=paraview_info), \
                mock.patch.object(report, "render_latex",
                                  side_effect=lambda m, path, t: Path(path).write_text("tex")), \
                mock.patch.object(report.shutil, "which", return_value=None):
            report.build_report(self.tmp / "export", self.tmp / "report",
                                "html")
        page = (self.tmp / "report" / "report.html").read_text(encoding="utf-8")
        self.assertIn("Baseline vs optimum", page)
        self.assertEqual(page.count("data:image/png;base64,"), 8)
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)
        self.assertIn("Additional VTU scalar fields: contact_pressure.", page)
        self.assertIn("<th>location</th>", page)
        self.assertIn("<td>baseline</td>", page)
        self.assertIn("<td>fos</td>", page)

    def test_missing_vtu_manifest_is_not_a_keyerror(self):
        seen = {}

        def render_fn(vtu_paths, out_dir, meta=None, binary=None):
            seen["vtu_paths"] = vtu_paths
            return {"ok": False, "figures": {}, "models": {}, "missing": [],
                    "error": "no VTUs", "manifest": []}

        info = report._paraview_figures(
            self.tmp, self.tmp / "report", {}, "auto",
            probe_fn=lambda: {"available": True, "binary": "/x",
                              "reason": None, "probed": []},
            render_fn=render_fn)
        self.assertEqual(seen["vtu_paths"], {})
        self.assertFalse(info["available"])
        self.assertIn("no VTUs", info["reason"])

    def test_paraview_figures_records_manifest(self):
        images = self._six_images()
        manifest = [{"model": label, "field": field, "image": images[index],
                     "max": 2.5, "value": 2.5, "location": [1.0, 2.0, 3.0],
                     "extremum": "max", "unit": "mm"}
                    for index, (label, field) in enumerate(
                        (label, field) for label in ("baseline", "optimum")
                        for field in ("displacement_magnitude",
                                      "von_mises_stress", "fos"))]
        rendered = {"ok": True, "figures": {}, "models": {}, "missing": [],
                    "manifest": manifest, "note": None}

        def render_fn(vtu_paths, out_dir, meta=None, binary=None):
            return rendered

        info = report._paraview_figures(
            self.tmp, self.tmp / "report", {"vtu_manifest": {"entries": []}},
            "auto", probe_fn=lambda: {"available": True, "binary": "/x",
                                      "reason": None, "probed": []},
            render_fn=render_fn)
        self.assertTrue(info["available"], info)
        self.assertEqual(len(info["manifest"]), 6)
        stored = json.loads((self.tmp / "report" / "figures" /
                             "paraview_manifest.json").read_text())
        self.assertTrue(stored["available"])
        self.assertEqual(len(stored["manifest"]), 6)
        self.assertTrue(all(item.get("backend") == "paraview"
                            for item in stored["manifest"]))


class TestReportSkip(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="run-skip-"))

    def test_unavailable_records_reason_and_probed(self):
        info = report._paraview_figures(
            self.tmp, self.tmp / "report",
            {"vtu_manifest": {"entries": []}}, "auto",
            probe_fn=lambda: {"available": False, "reason": "nothing found",
                              "probed": ["/usr/bin/pvbatch"], "binary": None,
                              "version": None})
        self.assertFalse(info["available"])
        self.assertEqual(info["probed"], ["/usr/bin/pvbatch"])
        self.assertIn("nothing found", info["reason"])

    def test_on_plus_missing_is_an_error(self):
        with self.assertRaises(RuntimeError) as ctx:
            report._paraview_figures(
                self.tmp, self.tmp / "report",
                {"vtu_manifest": {"entries": []}}, "on",
                probe_fn=lambda: {"available": False, "reason": "nothing found",
                                  "probed": [], "binary": None,
                                  "version": None})
        self.assertIn("nothing found", str(ctx.exception))

    def test_off_skips_without_probing(self):
        calls = []

        def probe():
            calls.append(1)
            return {"available": True, "binary": "/x", "version": "v",
                    "probed": []}

        info = report._paraview_figures(
            self.tmp, self.tmp / "report", {"vtu_manifest": {"entries": []}},
            "off", probe_fn=probe)
        self.assertEqual(calls, [])
        self.assertIn("disabled", info["reason"])


class _Array:
    def __init__(self, name, components, tuples):
        self.name = name
        self.components = components
        self.tuples = tuples

    def GetName(self):
        return self.name

    def GetNumberOfComponents(self):
        return self.components

    def GetNumberOfTuples(self):
        return len(self.tuples)

    def GetTuple1(self, index):
        value = self.tuples[index]
        return value[0] if isinstance(value, (list, tuple)) else value

    def GetTuple3(self, index):
        value = self.tuples[index]
        return tuple(value) if isinstance(value, (list, tuple)) else (value, 0, 0)


class _PointData:
    def __init__(self, arrays):
        self.arrays = arrays

    def GetNumberOfArrays(self):
        return len(self.arrays)

    def GetArray(self, index):
        if isinstance(index, str):
            return self.arrays.get(index)
        return self.arrays[list(self.arrays)[index]]


class _Data:
    def __init__(self, arrays, bounds):
        self.point_data = _PointData(arrays)
        self.bounds = bounds

    def GetPointData(self):
        return self.point_data

    def GetBounds(self):
        return self.bounds


class _Source:
    def __init__(self, arrays, bounds):
        self.data = _Data(arrays, bounds)
        self._arrays = arrays

    def GetPointDataInformation(self):
        return _Data(self._arrays, (0,) * 6)


def _stub_renderer():
    """Import paraview_render against a recording paraview.simple stub."""
    calls = {}
    pv = types.ModuleType("paraview")
    simple = types.ModuleType("paraview.simple")

    class WarpByVector:
        def __init__(self, Input=None):
            self.Input = Input
            self.Vectors = None
            self.ScaleFactor = None
            calls["warp"] = self

    for name in ("Calculator", "ColorBy", "FindData", "GetActiveViewOrCreate",
                 "GetColorTransferFunction", "GetScalarBar", "Hide",
                 "OpenDataFile", "Render", "SaveScreenshot", "Show", "Sphere",
                 "Text"):
        setattr(simple, name, lambda *args, **kwargs: None)
    simple.WarpByVector = WarpByVector
    simple.UpdatePipeline = lambda **kwargs: calls.setdefault("updates", []).append(kwargs)
    server = types.ModuleType("paraview.servermanager")
    server.Fetch = lambda source: source.data
    pv.simple = simple
    pv.servermanager = server
    saved = {name: sys.modules.get(name) for name in
             ("paraview", "paraview.simple", "paraview.servermanager")}
    sys.modules.update({"paraview": pv, "paraview.simple": simple,
                        "paraview.servermanager": server})
    path = ROOT / "Mod" / "OptiFEM" / "resources" / "paraview_render.py"
    spec = importlib.util.spec_from_file_location("paraview_render_t169", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def restore():
        for name, value in saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value

    return module, calls, restore


class TestWarp(unittest.TestCase):
    def setUp(self):
        self.module, self.calls, cleanup = _stub_renderer()
        self.addCleanup(cleanup)
        self.bounds = (0.0, 10.0, 0.0, 10.0, 0.0, 10.0)

    def test_warp_uses_displacement_vector_and_positive_scale(self):
        arrays = {"displacement": _Array("displacement", 3, [(1.0, 0.0, 0.0),
                                                             (2.0, 0.0, 0.0)]),
                  "displacement_magnitude": _Array("displacement_magnitude", 1,
                                                   [1.0, 2.0]),
                  "von_mises_stress": _Array("von_mises_stress", 1, [5.0, 6.0])}
        source = _Source(arrays, self.bounds)
        plan = self.module.warp_plan(source)
        self.assertEqual(plan["mode"], "warp")
        self.assertEqual(plan["vector"], "displacement")
        self.assertGreater(plan["scale"], 0.0)
        diagonal = (3 * 10.0 ** 2) ** 0.5
        self.assertAlmostEqual(plan["scale"], 0.1 * diagonal / 2.0, places=6)
        warp = self.module.apply_warp(source, plan["vector"], plan["scale"])
        self.assertIs(self.calls["warp"].Input, source)
        self.assertEqual(self.calls["warp"].Vectors, "displacement")
        self.assertGreater(self.calls["warp"].ScaleFactor, 0.0)
        self.assertIs(warp, self.calls["warp"])

    def test_missing_vector_records_unavailable(self):
        arrays = {"displacement_magnitude": _Array("displacement_magnitude", 1,
                                                   [1.0, 2.0]),
                  "von_mises_stress": _Array("von_mises_stress", 1, [5.0, 6.0])}
        plan = self.module.warp_plan(_Source(arrays, self.bounds))
        self.assertEqual(plan["mode"], "unavailable")
        self.assertIsNone(plan["vector"])
        self.assertIsNone(plan["scale"])

    def test_extra_scalar_fields_are_reported(self):
        arrays = {"displacement_magnitude": _Array("displacement_magnitude", 1,
                                                   [1.0, 2.0]),
                  "von_mises_stress": _Array("von_mises_stress", 1, [5.0, 6.0]),
                  "contact_pressure": _Array("contact_pressure", 1, [0.5, 0.7])}
        source = _Source(arrays, self.bounds)
        self.assertEqual(self.module.extra_scalar_fields(source),
                         ["contact_pressure"])


@unittest.skipUnless(importlib.util.find_spec("matplotlib"),
                     "matplotlib not installed")
class TestParetoZorder(unittest.TestCase):
    def test_knee_is_below_the_verified_points(self):
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        pareto = [{"mass_kg": 1.0, "max_stress_mpa": 10.0},
                  {"mass_kg": 2.0, "max_stress_mpa": 8.0},
                  {"mass_kg": 3.0, "max_stress_mpa": 7.0}]
        fig, axis = plt.subplots()
        self.addCleanup(plt.close, fig)
        artists = report.draw_pareto(axis, pareto, {"index": 1})
        self.assertEqual(artists["knee"].get_zorder(), 2)
        self.assertEqual(artists["points"].get_zorder(), 3)
        self.assertLessEqual(artists["label"].get_zorder(), 2)
        self.assertIs(axis.collections[0], artists["knee"])
        self.assertIs(axis.collections[1], artists["points"])
        legend = axis.get_legend()
        self.assertEqual([text.get_text() for text in legend.get_texts()],
                         ["verified Pareto", "knee"])


class TestDiscoveryT170(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pvroot-"))
        self.appdata = self.tmp / "appdata"
        self.vendor = self.appdata / "OptiFEM" / "vendor" / "paraview"
        kitware = self.vendor / "ParaView-5.13.3-MPI-Linux-Python3.10-x86_64" / "bin"
        kitware.mkdir(parents=True)
        self.bin = fake_pvbatch(kitware)
        self.empty = self.tmp / "empty"
        self.empty.mkdir()

    def _no_path(self):
        return mock.patch.object(paraview.shutil, "which", return_value=None)

    def _appdata(self):
        return mock.patch.dict(os.environ,
                               {"OPTIFEM_APPDATA": str(self.appdata),
                                "PARAVIEW_BIN": ""})

    def test_vendor_tree_is_discovered(self):
        with self._no_path(), self._appdata():
            found = paraview.candidates(env_bin="")
            info = paraview.probe(env_bin="")
        self.assertIn(self.bin, found)
        self.assertTrue(info["available"], info)
        self.assertEqual(info["binary"], str(self.bin))
        self.assertEqual(info["source"], "vendor")
        attempt = info["attempts"][0]
        self.assertEqual(attempt["path"], str(self.bin))
        self.assertTrue(attempt["exists"])
        self.assertEqual(attempt["version_rc"], 0)
        self.assertEqual(attempt["script_rc"], 0)
        self.assertEqual(attempt["reason"], "PV_OK")
        for key in ("version_cmd", "version_stdout_tail", "script_cmd",
                    "stderr_tail", "exists", "reason"):
            self.assertIn(key, attempt)

    def test_custom_tree_outside_vendor_is_not_scanned(self):
        custom = self.tmp / "opt" / "CustomPV" / "bin"
        custom.mkdir(parents=True)
        binary = fake_pvbatch(custom)
        with self._no_path(), self._appdata():
            found = paraview.candidates(env_bin="")
        self.assertNotIn(binary, found)

    def test_flag_wins_over_env_and_discovery(self):
        envdir = self.tmp / "envpv"
        envdir.mkdir()
        env_bin = fake_pvbatch(envdir)
        with self._no_path():
            found = paraview.candidates(extra_bin=self.bin, env_bin=env_bin)
            info = paraview.probe(extra_bin=self.bin, env_bin=env_bin)
        self.assertEqual(found[0], self.bin)
        self.assertEqual(found[1], env_bin)
        self.assertEqual(info["binary"], str(self.bin))
        self.assertEqual(info["source"], "paraview-bin")

    def test_invalid_flag_path_errors_and_names_it(self):
        missing = self.tmp / "nope" / "pvbatch"
        with self.assertRaises(ValueError) as ctx:
            paraview.probe(extra_bin=missing, env_bin="")
        self.assertIn(str(missing), str(ctx.exception))
        with self.assertRaises(ValueError):
            paraview.validate_binary(self.tmp)

    def test_missing_candidates_get_exists_false_attempts(self):
        missing = self.tmp / "gone" / "pvbatch"
        with self._no_path():
            info = paraview.probe(env_bin=str(missing))
        self.assertFalse(info["available"])
        self.assertTrue(info["attempts"])
        first = info["attempts"][0]
        self.assertEqual(first["path"], str(missing))
        self.assertFalse(first["exists"])
        self.assertIsNone(first["version_rc"])
        self.assertEqual(first["reason"], "missing")

    def test_pv_ok_is_required_and_recorded(self):
        nook = self.tmp / "nook"
        nook.mkdir()
        path = nook / "pvbatch"
        path.write_text("#!/usr/bin/env python3\n"
                        "import sys\n"
                        "if '--version' in sys.argv:\n"
                        "    print('fake 5.11')\n"
                        "    sys.exit(0)\n"
                        "print('NO_OK')\n")
        path.chmod(0o755)
        with self._no_path():
            info = paraview.probe(env_bin=str(path))
        self.assertFalse(info["available"])
        attempt = [item for item in info["attempts"]
                   if item["path"] == str(path)][0]
        self.assertEqual(attempt["version_rc"], 0)
        self.assertEqual(attempt["script_rc"], 0)
        self.assertIn("PV_OK", attempt["reason"])


class TestReportBinaryT170(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pvbin-"))
        self.bin = fake_pvbatch(self.tmp)

    def test_report_passes_explicit_binary_to_probe(self):
        seen = {}

        def probe_fn(binary):
            seen["binary"] = binary
            return {"available": False, "reason": "explicit failed",
                    "probed": [str(binary)], "attempts": [
                        {"path": str(binary), "exists": True,
                         "version_cmd": None, "version_rc": 1,
                         "version_stdout_tail": "", "script_cmd": None,
                         "script_rc": None, "stderr_tail": "boom",
                         "reason": "script probe failed"}],
                    "binary": None, "version": None}

        info = report._paraview_figures(
            self.tmp, self.tmp / "report", {"vtu_manifest": {"entries": []}},
            "auto", probe_fn=probe_fn, paraview_bin=str(self.bin))
        self.assertEqual(seen["binary"], str(self.bin))
        self.assertEqual(info["reason"], "explicit failed")
        self.assertEqual(info["attempts"][0]["version_rc"], 1)
        self.assertEqual(info["attempts"][0]["stderr_tail"], "boom")

    def test_report_rejects_an_invalid_explicit_binary(self):
        missing = self.tmp / "nope" / "pvbatch"
        with self.assertRaises(ValueError) as ctx:
            report._paraview_figures(
                self.tmp, self.tmp / "report", {"vtu_manifest": {"entries": []}},
                "auto", paraview_bin=str(missing))
        self.assertIn(str(missing), str(ctx.exception))


class TestSnapT171(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="snap-"))
        self.empty = self.tmp / "empty"
        self.empty.mkdir()

    def _no_path(self):
        return mock.patch.object(paraview.shutil, "which", return_value=None)

    def test_snap_opt_path_message_names_the_snap(self):
        with mock.patch.dict(os.environ, {"SNAP": "/snap/freecad/1"}, clear=False), \
                mock.patch.object(Path, "exists", return_value=True), \
                mock.patch.object(paraview.os, "access", return_value=False):
            with self.assertRaises(ValueError) as ctx:
                paraview.validate_binary(
                    "/opt/ParaView-5.13.3-MPI-Linux-Python3.10-x86_64/bin/pvbatch")
        message = str(ctx.exception)
        self.assertIn("FreeCAD snap", message)
        self.assertIn("vendor directory", message)

    def test_snap_message_for_a_missing_opt_path(self):
        with mock.patch.dict(os.environ, {"SNAP_NAME": "freecad"}, clear=False):
            with self.assertRaises(ValueError) as ctx:
                paraview.validate_binary("/opt/ParaView-5.13.3/bin/pvbatch")
        self.assertIn("FreeCAD snap", str(ctx.exception))

    def test_hidden_home_path_is_snap_blocked_even_on_path(self):
        hidden = str(Path.home() / ".local" / "bin" / "pvbatch")
        with mock.patch.dict(os.environ, {"SNAP": "1"}, clear=False), \
                mock.patch.object(paraview.shutil, "which", return_value=hidden):
            info = paraview.probe()
        self.assertEqual(info["attempts"][0]["path"], hidden)
        self.assertEqual(info["attempts"][0]["reason"], "snap_blocked")

    def test_not_found_and_not_executable_messages(self):
        with mock.patch.dict(os.environ, {"SNAP": "", "SNAP_NAME": ""}):
            with self.assertRaises(ValueError) as ctx:
                paraview.validate_binary(self.tmp / "nope" / "pvbatch")
            self.assertIn("not found", str(ctx.exception))
            plain = self.tmp / "plain"
            plain.write_text("#!/bin/sh\n")
            plain.chmod(0o644)
            with self.assertRaises(ValueError) as ctx:
                paraview.validate_binary(plain)
            self.assertIn("not executable (chmod +x)", str(ctx.exception))

    def test_snap_blocked_attempt_has_exists_xok_and_reason(self):
        with mock.patch.dict(os.environ, {"SNAP": "1"}, clear=False), \
                mock.patch.object(Path, "exists", return_value=False), \
                mock.patch.object(paraview.os, "access", return_value=False), \
                self._no_path():
            info = paraview.probe(
                env_bin="/opt/ParaView-5.13.3/bin/pvbatch")
        first = info["attempts"][0]
        self.assertEqual(first["path"], "/opt/ParaView-5.13.3/bin/pvbatch")
        self.assertFalse(first["exists"])
        self.assertFalse(first["xok"])
        self.assertEqual(first["reason"], "snap_blocked")

    def test_vendor_binary_wins_over_env_binary(self):
        tmp = Path(tempfile.mkdtemp(prefix="pvorder-"))
        appdata = tmp / "appdata"
        vendor_bin = appdata / "OptiFEM" / "vendor" / "paraview" / "ParaView-5.13.3" / "bin"
        vendor_bin.mkdir(parents=True)
        vendor = fake_pvbatch(vendor_bin)
        envdir = tmp / "envpv"
        envdir.mkdir()
        env_bin = fake_pvbatch(envdir)
        with mock.patch.object(paraview.shutil, "which", return_value=None), \
                mock.patch.dict(os.environ, {"OPTIFEM_APPDATA": str(appdata),
                                             "PARAVIEW_BIN": ""}):
            found = paraview.candidates(env_bin=env_bin)
            info = paraview.probe(env_bin=env_bin)
        self.assertLess(found.index(vendor), found.index(env_bin))
        self.assertTrue(info["available"], info)
        self.assertEqual(info["binary"], str(vendor))
        self.assertEqual(info["source"], "vendor")

    def test_normal_executable_is_accepted(self):
        binary = fake_pvbatch(self.tmp)
        self.assertEqual(paraview.validate_binary(binary), binary)
        with self._no_path():
            info = paraview.probe(extra_bin=binary, env_bin="")
        self.assertTrue(info["available"], info)
        self.assertEqual(info["attempts"][0]["reason"], "PV_OK")
        self.assertTrue(info["attempts"][0]["xok"])


class TestSnapSafeT172(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="snapsafe-"))
        self.empty = self.tmp / "empty"
        self.empty.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()

    def test_probe_does_not_execute_timeout_or_env_wrappers(self):
        bindir = self.tmp / "bin"
        bindir.mkdir()
        fake_pvbatch(bindir)
        markers = []
        for name in ("timeout", "env"):
            marker = self.tmp / ("called-" + name)
            markers.append(marker)
            wrapper = bindir / name
            wrapper.write_text("#!/bin/sh\ntouch %s\nexit 127\n" % marker)
            wrapper.chmod(0o755)
        env = dict(os.environ)
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        with mock.patch.dict(os.environ, env, clear=False):
            info = paraview.probe(env_bin=str(bindir / "pvbatch"))
        self.assertTrue(info["available"], info)
        self.assertIn("PV_OK", info["attempts"][0]["reason"])
        for marker in markers:
            self.assertFalse(marker.exists(), marker)

    def test_probe_env_dict_removes_display_without_mutating_os_environ(self):
        with mock.patch.dict(os.environ, {"DISPLAY": ":99"}, clear=False):
            env = paraview.probe_env()
            self.assertNotIn("DISPLAY", env)
            self.assertEqual(os.environ["DISPLAY"], ":99")
        self.assertEqual(env["QT_QPA_PLATFORM"], "offscreen")
        self.assertEqual(env["LIBGL_ALWAYS_SOFTWARE"], "1")

    def test_timeout_kills_the_process_group(self):
        script = self.tmp / "hang.py"
        pidfile = self.tmp / "pid.txt"
        script.write_text("import os, sys, time\n"
                          "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
                          "time.sleep(30)\n")
        python = shutil.which("python3") or sys.executable
        started = time.monotonic()
        rc, out, err, timed_out, command = paraview._bounded(
            [python, str(script), str(pidfile)], 1)
        elapsed = time.monotonic() - started
        self.assertTrue(timed_out, (rc, err))
        self.assertEqual(rc, paraview.HANG_EXIT)
        self.assertLess(elapsed, 10.0)
        pid = int(pidfile.read_text())
        alive = True
        for _ in range(40):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        self.assertFalse(alive, "timed-out child still alive: %s" % pid)

    def test_probe_script_lives_under_home_when_snap_is_set(self):
        with mock.patch.dict(os.environ, {"SNAP": "/snap/freecad/1"}, clear=False):
            directory = paraview.probe_script_dir()
        try:
            self.assertTrue(
                str(directory).startswith(str(Path.home()) + os.sep), directory)
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    def test_budgets_are_still_12_30_30(self):
        self.assertEqual(paraview.VERSION_TIMEOUT, 12)
        self.assertEqual(paraview.SCRIPT_TIMEOUT, 30)
        self.assertEqual(paraview.TOTAL_BUDGET, 30)


class TestT180Discovery(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t180-"))

    def _vendor(self, appdata):
        bindir = (appdata / "OptiFEM" / "vendor" / "paraview"
                  / "ParaView-5.13.3" / "bin")
        bindir.mkdir(parents=True)
        return fake_pvbatch(bindir)

    def _env(self, **extra):
        env = {key: value for key, value in os.environ.items()
               if key not in ("OPTIFEM_APPDATA", "APPDATA", "SNAP_USER_COMMON",
                              "PARAVIEW_BIN")}
        env.update(extra)
        return mock.patch.dict(os.environ, env, clear=True)

    def test_appdata_config_and_vendor_without_freecad(self):
        appdata = self.tmp / "appdata"
        binary = self._vendor(appdata)
        cfg = appdata / "OptiFEM" / "config"
        cfg.mkdir(parents=True)
        (cfg / "paraview.json").write_text(json.dumps(
            {"binary": str(binary), "installed_by": "optifem"}))
        with self._env(OPTIFEM_APPDATA=str(appdata)), \
                mock.patch.object(paraview.shutil, "which", return_value=None):
            info = paraview.probe()
        self.assertTrue(info["available"], info)
        self.assertEqual(info["binary"], str(binary))
        self.assertTrue(info["attempts"])
        self.assertTrue(any(item["path"] == str(binary)
                            for item in info["attempts"]))

    def test_legacy_config_only_is_enough(self):
        home = self.tmp / "home"
        legacy = home / ".config" / "OptiFEM"
        legacy.mkdir(parents=True)
        (self.tmp / "legacy").mkdir()
        binary = fake_pvbatch(self.tmp / "legacy")
        (legacy / "paraview.json").write_text(json.dumps(
            {"binary": str(binary), "installed_by": "found"}))
        # An empty plugin root (T-214): without it, appdata_dir() falls back to
        # FreeCAD.getUserAppDataDir() inside the snap and reads the real
        # install's paraview.json instead of the legacy file under test.
        empty = self.tmp / "empty-appdata"
        empty.mkdir()
        with self._env(HOME=str(home), OPTIFEM_APPDATA=str(empty)), \
                mock.patch.object(paraview.shutil, "which", return_value=None), \
                mock.patch.object(paraview, "vendor_binaries", return_value=[]):
            info = paraview.probe()
        self.assertTrue(info["available"], info)
        self.assertEqual(info["binary"], str(binary))

    def test_empty_config_and_vendor_tree_is_enough(self):
        appdata = self.tmp / "appdata"
        binary = self._vendor(appdata)
        with self._env(OPTIFEM_APPDATA=str(appdata)), \
                mock.patch.object(paraview.shutil, "which", return_value=None):
            info = paraview.probe()
        self.assertTrue(info["available"], info)
        self.assertEqual(info["binary"], str(binary))
        self.assertTrue(any(item["path"] == str(binary)
                            for item in info["attempts"]))


class TestT180Fos(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t180fos-"))
        self.baseline = self.tmp / "baseline.vtu"
        self.optimum = self.tmp / "optimum.vtu"
        self.baseline.write_text("<VTKFile/>")
        self.optimum.write_text("<VTKFile/>")
        self.out = self.tmp / "figures"
        self.binary = fake_pvbatch(self.tmp)

    def test_no_yield_renders_four_and_skips_fos(self):
        result = paraview.render_models(
            {"baseline": self.baseline, "optimum": self.optimum},
            self.out, meta={}, binary=self.binary)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["manifest"]), 6)
        self.assertEqual(len(result["figures"]), 6)
        self.assertEqual(len(result["skipped"]), 2)
        self.assertIn("material.yield_mpa",
                      result["skipped"][0]["reason"])

    def test_yield_renders_six(self):
        result = paraview.render_models(
            {"baseline": self.baseline, "optimum": self.optimum},
            self.out, meta={"yield_mpa": 45}, binary=self.binary)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["manifest"]), 8)
        self.assertEqual(result["skipped"], [])

    def test_one_model_missing_keeps_the_other(self):
        result = paraview.render_models(
            {"baseline": self.baseline}, self.out, meta={},
            binary=self.binary)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["manifest"]), 3)
        self.assertEqual(result["missing"], ["optimum"])

    def test_nothing_rendered_is_false(self):
        result = paraview.render_models({}, self.out, meta={},
                                        binary=self.binary)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["manifest"], [])


class TestT181(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t181-"))
        self.baseline = self.tmp / "baseline.vtu"
        self.optimum = self.tmp / "optimum.vtu"
        self.baseline.write_text("<VTKFile/>")
        self.optimum.write_text("<VTKFile/>")
        self.out = self.tmp / "figures"

    def _import_failure(self):
        path = self.tmp / "pvbatch"
        path.write_text("""#!/bin/sh
case "$*" in
  *--version*) echo "ParaView 5.13.3"; exit 0 ;;
  *--selftest*)
    echo "ImportError: cannot import name 'FindData' from 'paraview.simple'" >&2
    exit 1 ;;
esac
echo PV_OK
""")
        path.chmod(0o755)
        return path

    def test_import_error_surfaces_in_the_report(self):
        binary = self._import_failure()
        result = paraview.render_models(
            {"baseline": self.baseline, "optimum": self.optimum},
            self.out, meta={}, binary=binary)
        self.assertFalse(result["ok"], result)
        self.assertIn("ImportError", result["error"])
        self.assertEqual(result["selftest"]["returncode"], 1)
        self.assertNotIn("missing or not a PNG", result["error"])

        probe = {"available": True, "binary": str(binary), "reason": None,
                 "probed": [str(binary)], "attempts": []}
        info = report._paraview_figures(
            self.tmp, self.tmp / "report", {"vtu_manifest": {"entries": []}},
            "auto", probe_fn=lambda: probe,
            render_fn=lambda *args, **kwargs: result)
        self.assertFalse(info["available"], info)
        self.assertIn("ImportError", info["reason"])
        stored = json.loads((self.tmp / "report" / "figures" /
                             "paraview_manifest.json").read_text())
        self.assertIn("ImportError", stored["reason"])
        self.assertEqual(stored["selftest"]["returncode"], 1)

    def test_manifest_persists_model_returncodes(self):
        binary = fake_pvbatch(self.tmp)
        result = paraview.render_models(
            {"baseline": self.baseline, "optimum": self.optimum},
            self.out, meta={"yield_mpa": 45}, binary=binary)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["selftest"]["returncode"], 0)
        self.assertEqual(set(result["models"]), {"baseline", "optimum"})
        for entry in result["models"].values():
            self.assertIn("returncode", entry)
            self.assertIn("command", entry)
            self.assertIn("stderr_tail", entry)
        probe = {"available": True, "binary": str(binary), "reason": None,
                 "probed": [str(binary)], "attempts": []}
        report._paraview_figures(
            self.tmp, self.tmp / "report", {"vtu_manifest": {"entries": []}},
            "auto", probe_fn=lambda: probe,
            render_fn=lambda *args, **kwargs: result)
        stored = json.loads((self.tmp / "report" / "figures" /
                             "paraview_manifest.json").read_text())
        self.assertEqual(stored["models"]["baseline"]["returncode"], 0)
        self.assertEqual(stored["selftest"]["returncode"], 0)


if __name__ == "__main__":
    unittest.main()
