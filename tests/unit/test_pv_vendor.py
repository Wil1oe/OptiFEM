"""T-187: ELF closure, minimal env, in-snap config and fallbacks."""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import elf, paraview, pv_vendor, report, report_job

LIB_DIRS = [d for d in ("/lib/x86_64-linux-gnu", "/usr/lib/x86_64-linux-gnu",
                        "/lib", "/usr/lib") if os.path.isdir(d)]


def real_lib(name):
    for directory in LIB_DIRS:
        candidate = Path(directory) / name
        if candidate.exists():
            return candidate.resolve()
    return None


class TestElf(unittest.TestCase):
    @unittest.skipUnless(Path("/bin/ls").is_file(), "no /bin/ls")
    def test_needed_and_soname(self):
        needed = elf.needed("/bin/ls")
        self.assertTrue(any(name.startswith("libc.so") for name in needed), needed)
        libc = real_lib("libc.so.6")
        if libc:
            self.assertEqual(elf.soname(libc), "libc.so.6")

    def test_non_elf_raises(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt") as handle:
            handle.write("not elf")
            handle.flush()
            with self.assertRaises(elf.ElfError):
                elf.read(handle.name)


class TestClosure(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pv-vendor-"))
        self.lib = self.tmp / "lib"
        self.source = self.tmp / "source"
        self.lib.mkdir()
        self.source.mkdir()

    def test_copy_creates_real_file_and_soname_link(self):
        real = self.source / "libexample.so.1.2.3"
        real.write_bytes(b"fake-lib")
        (self.source / "libexample.so.1").symlink_to(real.name)
        item = pv_vendor.copy_library(self.source / "libexample.so.1",
                                      "libexample.so.1", self.lib)
        self.assertEqual(Path(item["target"]).name, "libexample.so.1.2.3")
        self.assertTrue((self.lib / "libexample.so.1").is_symlink())
        self.assertEqual(os.readlink(self.lib / "libexample.so.1"),
                         "libexample.so.1.2.3")
        self.assertEqual(Path(item["source"]), real.resolve())

    def test_closure_round_copies_needed_and_is_idempotent(self):
        (self.source / "libgomp.so.1").write_bytes(b"gomp")
        binary = self.tmp / "not-elf"
        binary.write_text("x")
        result = pv_vendor.closure_round(
            binary, self.lib, [str(self.source)],
            candidates=("libgomp.so.1",))
        self.assertTrue(result["copied"], result)
        names = [item["soname"] for item in result["copied"]]
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(pv_vendor.has_library("libgomp.so.1", self.lib))
        second = pv_vendor.closure_round(
            binary, self.lib, [str(self.source)],
            candidates=("libgomp.so.1",))
        self.assertFalse(set(names) & {item["soname"]
                                       for item in second["copied"]})

    def test_empty_target_round_has_no_new_sonames(self):
        binary = self.tmp / "not-elf"
        binary.write_text("x")
        result = pv_vendor.closure_round(binary, self.lib, [], candidates=())
        self.assertEqual(result["copied"], [])
        self.assertEqual(result["missing"], [])

    def test_render_env_keys_are_exact(self):
        old = dict(os.environ)
        try:
            os.environ["PYTHONPATH"] = "/wrong"
            os.environ["LD_LIBRARY_PATH"] = "/wrong"
            env = pv_vendor.render_env(str(self.tmp / "PV" / "bin" / "pvbatch"))
        finally:
            os.environ.clear(); os.environ.update(old)
        self.assertEqual(set(env), {"HOME", "PATH", "LD_LIBRARY_PATH",
                                    "QT_QPA_PLATFORM",
                                    "LIBGL_ALWAYS_SOFTWARE"})
        self.assertEqual(env["LD_LIBRARY_PATH"], str(self.tmp / "PV" / "lib"))
        self.assertNotIn("PYTHONPATH", env)

    def test_child_process_sees_only_the_minimal_env(self):
        env = paraview.render_env(str(self.tmp / "PV" / "bin" / "pvbatch"))
        # T-214: the child is /bin/sh, not sys.executable. Inside the snap
        # sys.executable is FreeCADCmd, which cannot even load
        # libFreeCADApp.so under the minimal env (that is the point of the
        # env), so it could never report what it saw. A POSIX shell runs
        # on the host and in the snap and lists exactly its exported names.
        command = ["/bin/sh", "-c", "export -p"]
        rc, out, err, timed_out, _ = paraview._bounded(command, 10, env=env)
        self.assertEqual(rc, 0, err)
        self.assertFalse(timed_out)
        seen = set(re.findall(r"^(?:export|declare -x)\s+([A-Za-z_][A-Za-z0-9_]*)",
                              out, re.M))
        # CPython may add LC_CTYPE for locale coercion; the five T-187 keys
        # must be exactly what we set, and no inherited path may leak in.
        self.assertTrue(set(env) <= seen, seen)
        self.assertNotIn("PYTHONPATH", seen)
        self.assertNotIn("PYTHONHOME", seen)
        self.assertEqual(seen & {"LD_LIBRARY_PATH", "QT_QPA_PLATFORM",
                                 "LIBGL_ALWAYS_SOFTWARE"},
                         {"LD_LIBRARY_PATH", "QT_QPA_PLATFORM",
                          "LIBGL_ALWAYS_SOFTWARE"})


class TestReferenceSet(unittest.TestCase):
    def test_gl_x_reference_set_is_seeded(self):
        tmp = Path(tempfile.mkdtemp(prefix="pv-ref-"))
        lib = tmp / "lib"; lib.mkdir()
        source = tmp / "src"; source.mkdir()
        expected = ("libgomp.so.1", "libGL.so.1", "libGLX.so.0",
                    "libGLdispatch.so.0", "libX11.so.6", "libXext.so.6",
                    "libXrender.so.1", "libxcb.so.1", "libXau.so.6",
                    "libXdmcp.so.6")
        for name in expected:
            (source / name).write_bytes(b"fake-lib")
        binary = tmp / "not-elf"
        binary.write_text("x")
        result = pv_vendor.closure_round(binary, lib, [str(source)])
        copied = {item["soname"] for item in result["copied"]}
        self.assertEqual(set(expected), copied & set(expected))
        for name in expected:
            self.assertTrue((lib / name).is_file(), name)
        self.assertEqual(set(pv_vendor.CANDIDATE_SONAMES) & set(expected),
                         set(expected))

    def test_two_closure_rounds_pick_up_new_sources(self):
        tmp = Path(tempfile.mkdtemp(prefix="pv-rounds-"))
        lib = tmp / "lib"; lib.mkdir()
        one = tmp / "one"; one.mkdir()
        two = tmp / "two"; two.mkdir()
        (one / "libgomp.so.1").write_bytes(b"gomp")
        (two / "libGL.so.1").write_bytes(b"gl")
        binary = tmp / "not-elf"; binary.write_text("x")
        first = pv_vendor.closure_round(binary, lib, [str(one)],
                                        candidates=("libgomp.so.1",))
        self.assertEqual([item["soname"] for item in first["copied"]],
                         ["libgomp.so.1"])
        second = pv_vendor.closure_round(binary, lib, [str(two)],
                                         candidates=("libGL.so.1",))
        self.assertEqual([item["soname"] for item in second["copied"]],
                         ["libGL.so.1"])
        self.assertTrue(pv_vendor.has_library("libGL.so.1", lib))


class TestDenylist(unittest.TestCase):
    def test_snap_base_libraries_are_never_copied(self):
        tmp = Path(tempfile.mkdtemp(prefix="pv-deny-"))
        lib = tmp / "lib"; lib.mkdir()
        source = tmp / "src"; source.mkdir()
        for name in ("libc.so.6", "ld-linux-x86-64.so.2", "libm.so.6",
                     "libgomp.so.1"):
            (source / name).write_bytes(b"host")
        (lib / "libc.so.6").write_bytes(b"old")
        binary = tmp / "not-elf"; binary.write_text("x")
        result = pv_vendor.closure_round(
            binary, lib, [str(source)],
            candidates=("libc.so.6", "ld-linux-x86-64.so.2", "libm.so.6",
                        "libgomp.so.1"))
        names = {item["soname"] for item in result["copied"]}
        self.assertIn("libgomp.so.1", names)
        self.assertNotIn("libc.so.6", names)
        self.assertNotIn("ld-linux-x86-64.so.2", names)
        self.assertFalse((lib / "libc.so.6").exists())
        self.assertFalse((lib / "ld-linux-x86-64.so.2").exists())
        with self.assertRaises(ValueError):
            pv_vendor.copy_library(source / "libc.so.6", "libc.so.6", lib)

    def test_prepopulated_host_copies_are_removed(self):
        tmp = Path(tempfile.mkdtemp(prefix="pv-purge-"))
        lib = tmp / "lib"; lib.mkdir()
        for name in ("libc.so.6.0.35", "libstdc++.so.6.0.33",
                     "libm.so.6", "libnsl.so.1", "libgomp.so.1"):
            (lib / name).write_bytes(b"host")
        binary = tmp / "not-elf"; binary.write_text("x")
        pv_vendor.closure_round(binary, lib, [], candidates=())
        for name in ("libc.so.6.0.35", "libstdc++.so.6.0.33",
                     "libm.so.6", "libnsl.so.1"):
            self.assertFalse((lib / name).exists(), name)
        self.assertTrue((lib / "libgomp.so.1").exists())

    def test_libstdcxx_comes_only_from_snap_kf6(self):
        tmp = Path(tempfile.mkdtemp(prefix="pv-kf6-"))
        lib = tmp / "lib"; lib.mkdir()
        host = tmp / "host"; host.mkdir()
        kf6 = tmp / "snap" / "core" / "kf6" / "usr" / "lib" / "x86_64-linux-gnu"
        kf6.mkdir(parents=True)
        (host / "libstdc++.so.6").write_bytes(b"host")
        (kf6 / "libstdc++.so.6").write_bytes(b"snap")
        binary = tmp / "not-elf"; binary.write_text("x")
        result = pv_vendor.closure_round(
            binary, lib, [str(host), str(kf6)],
            candidates=("libstdc++.so.6",))
        self.assertEqual([item["soname"] for item in result["copied"]],
                         ["libstdc++.so.6"])
        self.assertIn("/kf6/", result["copied"][0]["source"])
        self.assertEqual((lib / "libstdc++.so.6").read_bytes(), b"snap")


class TestConfig(unittest.TestCase):
    def test_record_config_merges_t187_fields(self):
        path = Path(tempfile.mkdtemp(prefix="pv-config-")) / "paraview.json"
        path.write_text(json.dumps({"binary": "/x/pvbatch", "version": "5.13"}))
        data = pv_vendor.record_config(
            path, "/x/pvbatch", "5.13.3", True,
            {"ok": True, "reason": None, "rounds": 2},
            [{"soname": "libc.so.6", "source": "/lib/libc.so.6"}], 2)
        self.assertEqual(data["binary"], "/x/pvbatch")
        self.assertTrue(data["self_contained"])
        self.assertEqual(data["in_snap_selftest"]["rounds"], 2)
        self.assertEqual(data["libraries"][0]["soname"], "libc.so.6")
        self.assertIn("LD_LIBRARY_PATH", data["env"])
        stored = json.loads(path.read_text())
        self.assertEqual(stored["version"], "5.13.3")

    def test_record_cli_writes_the_config(self):
        tmp = Path(tempfile.mkdtemp(prefix="pv-cli-"))
        config = tmp / "paraview.json"
        libs = tmp / "libs.json"
        libs.write_text(json.dumps({"copied": [
            {"soname": "libgomp.so.1", "source": "/snap/lib/libgomp.so.1"}]}))
        rc = pv_vendor.main([
            "record", "--path", str(config), "--binary", "/x/pvbatch",
            "--version", "5.13.3", "--self-contained", "1",
            "--in-snap-ok", "0", "--in-snap-reason",
            "missing soname: libOSMesa.so.8", "--rounds", "3",
            "--libraries-file", str(libs)])
        self.assertEqual(rc, 0)
        data = json.loads(config.read_text())
        self.assertFalse(data["in_snap_selftest"]["ok"])
        self.assertIn("libOSMesa", data["in_snap_selftest"]["reason"])
        self.assertEqual(data["libraries"][0]["soname"], "libgomp.so.1")


class TestInSnapFallback(unittest.TestCase):
    def test_probe_names_the_missing_soname(self):
        reason = "missing soname: libOSMesa.so.8"
        with mock.patch.object(paraview, "in_snap_unavailable",
                               return_value=reason):
            result = paraview.probe()
        self.assertFalse(result["available"])
        self.assertIn("ParaView unavailable inside FreeCAD", result["reason"])
        self.assertIn("libOSMesa.so.8", result["reason"])

    def test_report_job_warning_keeps_the_freecad_phrase(self):
        tmp = Path(tempfile.mkdtemp(prefix="pv-job-"))
        export = tmp / "work" / "export"
        export.mkdir(parents=True)
        (export / "baseline.vtu").write_text("<VTKFile/>")
        (export / "export_manifest.json").write_text(json.dumps(
            {"vtu": [{"label": "baseline", "vtu": "baseline.vtu"}]}))

        def build(export_dir, out_dir, backend="auto", pdflatex="pdflatex",
                  paraview="auto", paraview_bin=None, progress=None,
                  cancel=None):
            Path(out_dir).mkdir(parents=True, exist_ok=True)
            (Path(out_dir) / "report.html").write_text("<html/>")
            return {"backend_used": "html", "html": {"path": str(
                        Path(out_dir) / "report.html")},
                    "paraview": {"available": False,
                                 "reason": "ParaView unavailable inside FreeCAD: "
                                           "missing soname: libOSMesa.so.8",
                                 "problems": [], "skipped": []}}

        result = report_job.run_report(
            tmp / "study.json", tmp / "work", pdflatex="pdflatex",
            build_fn=build)
        self.assertEqual(result["backend"], "html")
        self.assertTrue(any("ParaView unavailable inside FreeCAD: missing "
                            "soname: libOSMesa.so.8" in warning
                            for warning in result["warnings"]), result["warnings"])

    def test_pdf_falls_back_when_pdflatex_is_not_vendored(self):
        tmp = Path(tempfile.mkdtemp(prefix="pv-tex-"))
        base_model = {"title": "OptiFEM", "sections": []}
        with mock.patch.object(report, "_inside_freecad", return_value=True), \
                mock.patch.object(report, "load_report_data",
                                  return_value={"vtu_manifest": {"entries": []}}), \
                mock.patch.object(report, "make_figures",
                                  return_value={"figures": {}}), \
                mock.patch.object(report, "build_report_model",
                                  return_value=base_model), \
                mock.patch.object(report, "render_latex",
                                  side_effect=lambda m, path, t: Path(path).write_text("tex")), \
                mock.patch.object(report, "_paraview_figures",
                                  return_value={"available": False,
                                                "reason": "no pvbatch",
                                                "skipped": [],
                                                "manifest": []}):
            manifest = report.build_report(tmp / "export", tmp / "report",
                                           "auto", pdflatex="pdflatex")
        self.assertEqual(manifest["backend_used"], "html")
        self.assertEqual(manifest["latex_reason"],
                         "PDF unavailable: pdflatex not visible inside FreeCAD")
        self.assertTrue((tmp / "report" / "report.html").is_file())


class TestStatusText(unittest.TestCase):
    def test_ok_includes_the_verified_time(self):
        tmp = Path(tempfile.mkdtemp(prefix="pv-status-"))
        path = tmp / "paraview.json"
        pv_vendor.record_config(path, "/x/pvbatch", "5.13.3", True,
                                {"ok": True, "reason": None, "rounds": 2},
                                [], 2, verified_at="2026-11-05T12:00:00Z")
        self.assertEqual(paraview.status_text(path),
                         "ParaView: ok (verified 2026-11-05T12:00:00Z)")

    def test_failure_names_the_reason(self):
        tmp = Path(tempfile.mkdtemp(prefix="pv-status-"))
        path = tmp / "paraview.json"
        pv_vendor.record_config(path, "/x/pvbatch", "5.13.3", False,
                                {"ok": False, "reason": "missing soname: libOSMesa.so.8",
                                 "rounds": 3}, [], 3)
        text = paraview.status_text(path)
        self.assertIn("ParaView: unavailable inside FreeCAD", text)
        self.assertIn("libOSMesa.so.8", text)


class TestInstallerWiring(unittest.TestCase):
    def test_closure_rounds_and_selftest_are_wired(self):
        text = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("pv_prepare_libs", text)
        self.assertIn("SELFTEST_OK", text)
        self.assertIn('while [ "$round" -lt 10 ]', text)
        self.assertIn("in_snap_selftest ok", text)
        self.assertIn("--self-contained", text)
        self.assertIn("--libraries-file", text)

    def test_installer_and_runtime_use_the_minimal_env(self):
        text = (ROOT / "install.sh").read_text(encoding="utf-8")
        for key in ("HOME", "PATH", "LD_LIBRARY_PATH", "QT_QPA_PLATFORM",
                    "LIBGL_ALWAYS_SOFTWARE"):
            self.assertIn(key, text)
        self.assertIn("PYTHONPATH", text)  # explicitly unset, never inherited


if __name__ == "__main__":
    unittest.main()
