"""T-174: pinned checksum, cache, real size, snap-aware tool validation."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "install.sh"
UNINSTALL = ROOT / "uninstall.sh"
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from tests.envguard import skip_if_snap_tar_blocked  # noqa: E402


def _exe(path, text):
    path.write_text(text)
    path.chmod(0o755)
    return path


def _pvbatch(path):
    return _exe(path, """#!/bin/sh
missing="${FAKE_MISSING_LIB:-}"
[ "${FAKE_SNAP:-0}" = 1 ] && missing="${FAKE_MISSING_LIB_SNAP:-$missing}"
marker="$(dirname "$0")/../lib/.snap-missing"
if [ -f "$marker" ]; then
  snap_missing="$(cat "$marker")"
  [ -n "$snap_missing" ] && [ ! -e "$(dirname "$0")/../lib/$snap_missing" ] && missing="$snap_missing"
fi
if [ -n "$missing" ] && [ ! -e "$(dirname "$0")/../lib/$missing" ]; then
  echo "pvbatch: error while loading shared libraries: $missing: cannot open shared object file" >&2
  exit 127
fi
case "$*" in
  *--version*) echo "ParaView 5.13.3"; exit 0 ;;
  *--selftest*) echo "SELFTEST_OK"; exit 0 ;;
esac
echo PV_OK
""")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t174-"))
        self.home = self.tmp / "home"; self.home.mkdir()
        self.appdata = self.tmp / "appdata"
        self.bin = self.tmp / "bin"; self.bin.mkdir()
        self.curllog = self.tmp / "curl.log"
        self.fixture = self.tmp / "para.tar.gz"
        stage = self.tmp / "stage" / "ParaView-5.13.3-test" / "bin"
        stage.mkdir(parents=True)
        _pvbatch(stage / "pvbatch")
        with tarfile.open(self.fixture, "w:gz") as archive:
            archive.add(self.tmp / "stage" / "ParaView-5.13.3-test",
                        arcname="ParaView-5.13.3-test")
        self.fixture_sha = hashlib.sha256(self.fixture.read_bytes()).hexdigest()
        bad_stage = self.tmp / "badstage" / "ParaView-5.13.3-test" / "bin"
        bad_stage.mkdir(parents=True)
        _exe(bad_stage / "pvbatch", "#!/bin/sh\necho NO_OK\n")
        self.bad_fixture = self.tmp / "bad.tar.gz"
        with tarfile.open(self.bad_fixture, "w:gz") as archive:
            archive.add(self.tmp / "badstage" / "ParaView-5.13.3-test",
                        arcname="ParaView-5.13.3-test")
        tex_stage = self.tmp / "texstage" / "TinyTeX" / "bin" / "x86_64-linux"
        tex_stage.mkdir(parents=True)
        _exe(tex_stage / "pdflatex", "#!/bin/sh\necho 'pdfTeX 3.141592653-2.6-1.40.25'\n")
        broken = self.tmp / "brokenstage" / "ParaView-5.13.3-test"
        (broken / "bin").mkdir(parents=True); (broken / "lib").mkdir()
        _pvbatch(broken / "bin" / "pvbatch")
        (broken / "lib" / "libOSMesa.so.8").symlink_to("libOSMesa.so.8.0.0")
        self.broken_fixture = self.tmp / "broken.tar.gz"
        with tarfile.open(self.broken_fixture, "w:gz") as archive:
            archive.add(broken, arcname="ParaView-5.13.3-test")
        self.tex_fixture = self.tmp / "tinytex.tar.gz"
        with tarfile.open(self.tex_fixture, "w:gz") as archive:
            archive.add(self.tmp / "texstage" / "TinyTeX", arcname="TinyTeX")
        _exe(self.bin / "uname", """#!/bin/sh
case "$1" in
  -s) echo "${FAKE_OS:-Linux}" ;;
  -m) echo "${FAKE_ARCH:-x86_64}" ;;
  *) echo "${FAKE_OS:-Linux}" ;;
esac
""")
        _exe(self.bin / "df", """#!/bin/sh
avail="${FAKE_DF_KB:-10485760}"
echo "Filesystem 1024-blocks Used Available Capacity Mounted"
echo "overlay 100000000 1 $avail 1% /"
""")
        self.freecad = _exe(self.bin / "freecad.cmd", """#!/bin/sh
if [ "$1" = "-c" ]; then
  if [ "${FAKE_HARNESS_CRASH:-0}" = 1 ]; then
    echo "Application unexpectedly terminated" >&2
    exit 77
  fi
  case "$2" in
    *OPTIFEM_CHECK_BIN*)
      bin="${OPTIFEM_CHECK_BIN:-}"
      if [ -n "$bin" ] && [ -n "${FAKE_MISSING_LIB_SNAP:-}" ]; then
        mkdir -p "$(dirname "$bin")/../lib"
        printf '%s\n' "$FAKE_MISSING_LIB_SNAP" > "$(dirname "$bin")/../lib/.snap-missing"
      fi ;;
  esac
  case "$2" in
    *OPTIFEM_PROBE*|*subprocess.run*) export FAKE_SNAP=1; exec python3 -c "$2" ;;
    *OPTIFEM_SCRIPT*) export FAKE_SNAP=1; exec python3 -c "$2" ;;
    *shutil.which*|*OPTIFEM_PDFLATEX*) export FAKE_SNAP=1
      PY="$(command -v python3)"
      exec env PATH="${FAKE_SNAP_PATH:-/usr/bin:/bin}" "$PY" -c "$2" ;;
  esac
fi
bin="${OPTIFEM_CHECK_BIN:-}"
allow="${FAKE_SNAP_ALLOW:-$APPDATA}"
case "$bin" in
  "$allow"/*) [ -x "$bin" ] && echo "$bin" ;;
esac
""")
        self.libdir = self.tmp / "libs"; self.libdir.mkdir()
        (self.libdir / "libglapi.so.0").write_text("lib")
        (self.libdir / "libgomp.so.1").write_text("libgomp")
        _exe(self.bin / "ldd", """#!/bin/sh
root="$(dirname "$(dirname "$1")")"
echo "$1:"
if [ -e "$root/lib/libglapi.so.0" ]; then
  echo " libglapi.so.0 => $root/lib/libglapi.so.0"
else
  echo " libglapi.so.0 => not found"
fi
exit 0
""")
        (self.tmp / "pkg").mkdir()
        (self.tmp / "pkg" / "libgomp.so.1.0.0").write_text("libgomp")
        _exe(self.bin / "apt-get", """#!/bin/sh
touch "$PWD/libgomp1_1.0_amd64.deb"
exit 0
""")
        _exe(self.bin / "dpkg-deb", """#!/bin/sh
mkdir -p "$3/usr/lib/x86_64-linux-gnu"
cp "$APT_LIB" "$3/usr/lib/x86_64-linux-gnu/libgomp.so.1.0.0"
exit 0
""")
        _exe(self.bin / "curl", """#!/bin/sh
out=""; url=""; head=0
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    -I|--head|-sSI|-sS) head=1; shift ;;
    --retry) shift 2 ;;
    --fail|-L|--progress-bar) shift ;;
    *) url="$1"; shift ;;
  esac
done
printf '%s\n' "$url" >> "$CURL_LOG"
if [ "$head" = 1 ]; then
  echo "HTTP/1.1 200 OK"
  echo "Content-Length: $(wc -c < "$FIXTURE_TAR")"
  exit 0
fi
[ "${CURL_FAIL:-0}" = 1 ] && exit 22
case "$url" in
  *TinyTeX-1.tar.gz) cp "$TINYTEX_FIXTURE" "$out" ;;
  *install-bin-unix.sh)
    cat > "$out" <<'EOS'
#!/bin/sh
[ "${TINYTEX_FAIL:-0}" = 1 ] && exit 1
printf '%s\n' "$TINYTEX_DIR" > "$TINYTEX_DIR/tinytex-dir.txt"
mkdir -p "$TINYTEX_DIR/.TinyTeX/bin/x86_64-linux"
if [ "${TINYTEX_LINK_OUTSIDE:-0}" = 1 ]; then
  ln -s /bin/true "$TINYTEX_DIR/.TinyTeX/bin/x86_64-linux/pdflatex"
else
  cat > "$TINYTEX_DIR/.TinyTeX/bin/x86_64-linux/pdflatex" <<'EOP'
#!/bin/sh
echo "pdfTeX 3.141592653-2.6-1.40.25"
EOP
  chmod +x "$TINYTEX_DIR/.TinyTeX/bin/x86_64-linux/pdflatex"
fi
EOS
    ;;
  *) cp "$FIXTURE_TAR" "$out" ;;
esac
exit 0
""")
        self.sysbin = self.tmp / "sysbin"
        self.sysbin.mkdir()
        for tool in ("bash", "sh", "cp", "mv", "rm", "mkdir", "tar",
                     "sha256sum", "awk", "head", "cut", "dirname", "mktemp",
                     "python3", "find", "wc", "tr", "date", "grep", "cat",
                     "chmod", "sed", "sort", "sleep", "true", "printf", "du",
                     "tail", "basename"):
            for directory in ("/usr/bin", "/bin", "/usr/local/bin"):
                candidate = Path(directory) / tool
                if candidate.exists():
                    (self.sysbin / tool).symlink_to(candidate)
                    break
        self.vendor = self.appdata / "OptiFEM" / "vendor"
        self.config_dir = self.appdata / "OptiFEM" / "config"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, **extra):
        env = dict(os.environ)
        env.update({
            "HOME": str(self.home), "APPDATA": str(self.appdata),
            "PATH": str(self.bin) + os.pathsep + env.get("PATH", ""),
            "CURL_LOG": str(self.curllog), "FIXTURE_TAR": str(self.fixture),
            "OPTIFEM_PARAVIEW_URL": "https://example.invalid/ParaView.tar.gz",
            "OPTIFEM_PARAVIEW_SHA256": self.fixture_sha,
            "OPTIFEM_TINYTEX_URL": "https://example.invalid/install-bin-unix.sh",
            "OPTIFEM_TINYTEX_BUNDLE_URL": "https://example.invalid/TinyTeX-1.tar.gz",
            "TINYTEX_FIXTURE": str(self.tex_fixture),
            "OPTIFEM_LIB_DIRS": str(self.libdir),
            "APT_LIB": str(self.tmp / "pkg" / "libgomp.so.1.0.0"),
        })
        env.update(extra)
        return env

    def install(self, *args, **env):
        return subprocess.run(["bash", str(INSTALL), *args], env=self.env(**env),
                              capture_output=True, text=True, timeout=180,
                              stdin=subprocess.DEVNULL)

    def uninstall(self, *args, **env):
        return subprocess.run(["bash", str(UNINSTALL), *args], env=self.env(**env),
                              capture_output=True, text=True, timeout=120,
                              stdin=subprocess.DEVNULL)

    def config(self, name):
        return json.loads((self.config_dir / name).read_text())


class TestParaView(Fixture):
    def test_external_binary_goes_to_discovered_json(self):
        external = self.home / "opt" / "ParaView-user" / "bin"
        external.mkdir(parents=True)
        binary = _pvbatch(external / "pvbatch")
        result = self.install("--paraview=auto", "--tex=no",
                              PARAVIEW_BIN=str(binary),
                              FAKE_SNAP_ALLOW=str(self.home))
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertFalse((self.config_dir / "paraview.json").exists())
        data = json.loads((self.config_dir / "discovered.json").read_text())
        self.assertEqual(data["paraview"]["binary"], str(binary))
        self.assertTrue(binary.is_file())

    def test_external_binary_from_env_is_found(self):
        bindir = self.home / "ParaView-5.13.3" / "bin"
        bindir.mkdir(parents=True)
        binary = _pvbatch(bindir / "pvbatch")
        result = self.install("--paraview=auto", "--tex=no",
                              PARAVIEW_BIN=str(binary),
                              FAKE_SNAP_ALLOW=str(self.home))
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("ParaView found:", result.stdout)
        self.assertFalse(self.curllog.exists())

    def test_vendored_binary_wins_over_home_opt(self):
        (self.vendor / "paraview" / "ParaView-5.13.3" / "bin").mkdir(parents=True)
        vbin = _pvbatch(self.vendor / "paraview" / "ParaView-5.13.3" / "bin" / "pvbatch")
        (self.home / "opt" / "ParaView-9" / "bin").mkdir(parents=True)
        _pvbatch(self.home / "opt" / "ParaView-9" / "bin" / "pvbatch")
        result = self.install("--paraview=auto", "--tex=no")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("ParaView found: %s" % vbin, result.stdout)
        self.assertFalse(self.curllog.exists())

    @skip_if_snap_tar_blocked()
    def test_download_uses_content_length_and_cache(self):
        result = self.install("--paraview=yes", "--tex=no")
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        size = self.fixture.stat().st_size
        self.assertIn("(%d bytes)" % size, result.stdout)
        self.assertIn("downloaded %d bytes" % size, result.stdout)
        binary = self.vendor / "paraview" / "ParaView-5.13.3-test" / "bin" / "pvbatch"
        self.assertTrue(binary.is_file())
        cache = self.appdata / "OptiFEM" / "cache" / "paraview-5.13.3.tar.gz"
        self.assertTrue(cache.is_file())
        data = self.config("paraview.json")
        self.assertEqual(data["installed_by"], "optifem")
        self.assertNotIn(".sha256", self.curllog.read_text())

    def test_cache_hit_skips_download(self):
        self.install("--paraview=yes", "--tex=no")
        before = len(self.curllog.read_text().splitlines())
        shutil.rmtree(self.vendor / "paraview")
        result = self.install("--paraview=yes", "--tex=no")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("using cached ParaView tarball", result.stdout)
        self.assertEqual(len(self.curllog.read_text().splitlines()), before)

    def test_mismatch_aborts_and_keeps_optifem(self):
        result = self.install("--paraview=required", "--tex=no",
                              OPTIFEM_PARAVIEW_SHA256="deadbeef")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("checksum mismatch", result.stdout)
        self.assertTrue((self.appdata / "Mod" / "OptiFEM" / "package.xml").is_file())
        cache = self.appdata / "OptiFEM" / "cache" / "paraview-5.13.3.tar.gz"
        self.assertFalse(cache.exists())

    def test_offline_keeps_optifem(self):
        result = self.install("--paraview=yes", "--tex=no", CURL_FAIL="1")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("download failed", result.stdout)
        self.assertTrue((self.appdata / "Mod" / "OptiFEM" / "package.xml").is_file())

    def test_low_disk_aborts(self):
        result = self.install("--paraview=yes", "--tex=no", FAKE_DF_KB="1000")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("3 GB", result.stdout)
        self.assertFalse(self.curllog.exists())

    def test_vendor_survives_target_replacement(self):
        self.vendor.mkdir(parents=True)
        (self.vendor / "marker.txt").write_text("keep")
        old = self.appdata / "Mod" / "OptiFEM"
        old.mkdir(parents=True)
        (old / "package.xml").write_text("<old/>")
        result = self.install("--paraview=no", "--tex=no")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertTrue((self.vendor / "marker.txt").is_file())

    def test_macos_manual_instruction(self):
        result = self.install("--paraview=auto", "--tex=no", FAKE_OS="Darwin")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("macOS", result.stdout)
        self.assertIn("paraview.org/download", result.stdout)
        self.assertFalse(self.curllog.exists())

    def test_legacy_config_is_read_and_migrated(self):
        external = self.home / "opt" / "ParaView-user" / "bin"
        external.mkdir(parents=True)
        binary = _pvbatch(external / "pvbatch")
        legacy = self.home / ".config" / "OptiFEM"
        legacy.mkdir(parents=True)
        (legacy / "paraview.json").write_text(json.dumps({
            "binary": str(binary), "version": "x", "installed_by": "found"}))
        result = self.install("--paraview=auto", "--tex=no",
                              FAKE_SNAP_ALLOW=str(self.home))
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertFalse((self.config_dir / "paraview.json").exists())
        discovered = json.loads((self.config_dir / "discovered.json").read_text())
        self.assertEqual(discovered["paraview"]["binary"], str(binary))
        self.assertTrue((legacy / "paraview.json").is_file())

    def test_adopt_default_no_keeps_external_install(self):
        external = self.home / "opt" / "ParaView-user" / "bin"
        external.mkdir(parents=True)
        binary = _pvbatch(external / "pvbatch")
        self.config_dir.mkdir(parents=True)
        (self.config_dir / "paraview.json").write_text(json.dumps({
            "binary": str(binary), "version": "x", "installed_by": "optifem"}))
        result = self.install("--paraview=auto", "--tex=no",
                              FAKE_SNAP_ALLOW=str(self.home))
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("outside the plugin space", result.stdout)
        self.assertTrue(binary.is_file())

    def test_opt_pvbatch_is_rejected_as_snap_blocked(self):
        result = self.install("--paraview=no", "--tex=no",
                              PARAVIEW_BIN="/opt/ParaView-5.13.3/bin/pvbatch")
        self.assertIn("not visible to the FreeCAD snap", result.stderr)
        self.assertNotIn("ParaView found:", result.stdout)

    def test_freecad_validated_candidate_is_accepted(self):
        (self.vendor / "paraview" / "ParaView-5.13.3" / "bin").mkdir(parents=True)
        binary = _pvbatch(self.vendor / "paraview" / "ParaView-5.13.3" / "bin" / "pvbatch")
        result = self.install("--paraview=auto", "--tex=no")
        self.assertIn("ParaView found: %s" % binary, result.stdout)

    def test_missing_freecad_falls_back_with_warning(self):
        self.freecad.rename(self.freecad.with_suffix(".off"))
        (self.vendor / "paraview" / "ParaView-5.13.3" / "bin").mkdir(parents=True)
        binary = _pvbatch(self.vendor / "paraview" / "ParaView-5.13.3" / "bin" / "pvbatch")
        result = self.install("--paraview=auto", "--tex=no",
                              PATH=str(self.bin) + os.pathsep + str(self.sysbin))
        combined = result.stdout + result.stderr
        self.assertIn("warning: freecad.cmd not found", combined)
        self.assertIn("ParaView found: %s" % binary, combined)


class TestTex(Fixture):
    def test_auto_vendors_when_only_host_pdflatex_exists(self):
        _exe(self.bin / "pdflatex", "#!/bin/sh\necho 'pdfTeX 3.14'\n")
        empty = self.tmp / "emptysnap"
        empty.mkdir()
        result = self.install("--paraview=no", "--tex=auto",
                              FAKE_SNAP_ALLOW=str(self.bin),
                              FAKE_SNAP_PATH=str(empty))
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("No snap-visible pdflatex", result.stdout)
        self.assertTrue((self.vendor / "tex").is_dir())
        self.assertTrue(self.curllog.exists())
        data = self.config("tex.json")
        self.assertTrue(data["in_snap_ok"])
        self.assertIn("verified_at", data)

    def test_auto_reuses_snap_visible_pdflatex(self):
        snapbin = self.tmp / "snapbin"
        snapbin.mkdir()
        snap_pdf = _exe(snapbin / "pdflatex",
                        "#!/bin/sh\necho 'pdfTeX snap'\n")
        result = self.install("--paraview=no", "--tex=auto",
                              FAKE_SNAP_ALLOW=str(self.bin),
                              FAKE_SNAP_PATH=str(snapbin))
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("TeX found in the FreeCAD snap: %s" % snap_pdf,
                      result.stdout)
        self.assertFalse((self.vendor / "tex").exists())
        self.assertFalse(self.curllog.exists())
        data = self.config("tex.json")
        self.assertEqual(data["pdflatex"], str(snap_pdf))
        self.assertTrue(data["in_snap_ok"])

    def test_auto_ignores_host_only_pdflatex(self):
        hostbin = self.tmp / "hostbin"
        hostbin.mkdir()
        _exe(hostbin / "pdflatex", "#!/bin/sh\necho 'pdfTeX host'\n")
        result = self.install("--paraview=no", "--tex=auto",
                              PATH=(str(self.bin) + os.pathsep + str(hostbin)
                                    + os.pathsep + str(self.sysbin)))
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        self.assertIn("No snap-visible pdflatex", result.stdout)
        self.assertTrue((self.vendor / "tex").is_dir())
        self.assertTrue(self.curllog.exists())
        self.assertFalse((self.config_dir / "discovered.json").exists())

    def test_tex_yes_vendors_even_with_host_pdflatex(self):
        hostbin = self.tmp / "hostbin"
        hostbin.mkdir()
        _exe(hostbin / "pdflatex", "#!/bin/sh\necho 'pdfTeX host'\n")
        result = self.install("--paraview=no", "--tex=yes",
                              PATH=(str(self.bin) + os.pathsep + str(hostbin)
                                    + os.pathsep + str(self.sysbin)))
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        combined = result.stdout + result.stderr
        self.assertNotIn("TeX found: %s" % (hostbin / "pdflatex"), combined)
        pdflatex = self.vendor / "tex" / "bin" / "x86_64-linux" / "pdflatex"
        self.assertTrue(pdflatex.is_file())
        self.assertEqual((self.vendor / "tinytex-dir.txt").read_text().strip(),
                         str(self.vendor))
        data = self.config("tex.json")
        self.assertEqual(data["installed_by"], "optifem")
        self.assertEqual(data["pdflatex"], str(pdflatex))


    def _proof_tree(self):
        bindir = self.vendor / "tex" / "bin" / "x86_64-linux"
        bindir.mkdir(parents=True)
        _exe(bindir / "pdflatex", """#!/bin/sh
if [ "$1" = "--version" ]; then echo "pdfTeX 3.14"; exit 0; fi
marker="$(dirname "$0")/hyperref.ok"
if [ ! -f "$marker" ]; then
  echo "! LaTeX Error: File 'hyperref.sty' not found." >&2
  exit 1
fi
for arg in "$@"; do
  case "$arg" in *.tex) : > "${arg%.tex}.pdf" ;; esac
done
exit 0
""")
        _exe(bindir / "tlmgr", """#!/bin/sh
[ -f "$(dirname "$0")/tlmgr.fail" ] && exit 1
pkg="$2"
: > "$(dirname "$0")/$pkg.ok"
exit 0
""")
        return bindir

    def test_pdf_proof_installs_the_missing_package(self):
        bindir = self._proof_tree()
        result = self.install("--paraview=no", "--tex=yes",
                              FAKE_SNAP_PATH=str(bindir))
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        self.assertIn("PDF available", result.stdout)
        data = self.config("tex.json")
        self.assertTrue(data["pdf_ok"])
        self.assertIn("hyperref", data["packages_installed"])

    def test_pdf_proof_exhausted_records_the_missing_package(self):
        bindir = self._proof_tree()
        (bindir / "tlmgr.fail").write_text("fail")
        result = self.install("--paraview=no", "--tex=yes",
                              FAKE_SNAP_PATH=str(bindir))
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        self.assertIn("PDF unavailable: missing hyperref", result.stdout)
        data = self.config("tex.json")
        self.assertFalse(data["pdf_ok"])
        self.assertEqual(data["missing_package"], "hyperref")


class TestUninstall(Fixture):
    def _component(self, kind, root, installed_by="optifem"):
        name = "pvbatch" if kind == "paraview" else "pdflatex"
        path = root / "bin" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _pvbatch(path)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        field = "binary" if kind == "paraview" else "pdflatex"
        (self.config_dir / (kind + ".json")).write_text(json.dumps({
            field: str(path), "version": "x", "installed_by": installed_by}))
        return path

    def test_default_no_keeps_vendor(self):
        root = self.vendor / "paraview" / "ParaView-5.13.3"
        self._component("paraview", root)
        result = self.uninstall("--yes")
        self.assertIn("Keeping ParaView", result.stdout)
        self.assertTrue(root.is_dir())
        self.assertFalse((self.config_dir / "paraview.json").exists())

    def test_yes_removes_only_vendor_tree(self):
        root = self.vendor / "paraview" / "ParaView-5.13.3"
        self._component("paraview", root)
        user = self.home / "opt" / "ParaView-user" / "bin"
        user.mkdir(parents=True)
        _pvbatch(user / "pvbatch")
        result = self.uninstall("--yes", "--remove-paraview=yes")
        self.assertFalse(root.exists())
        self.assertTrue((user / "pvbatch").is_file())

    def test_external_install_is_never_removed(self):
        root = self.home / "opt" / "ParaView-user"
        user = self._component("paraview", root, installed_by="optifem")
        result = self.uninstall("--yes", "--remove-paraview=yes")
        self.assertNotIn("outside", result.stdout.lower())
        self.assertNotIn("ParaView-user", result.stdout)
        self.assertNotIn("recorded", result.stdout.lower())
        self.assertTrue(user.is_file())

    def test_tex_yes_removes_vendor_tex(self):
        root = self.vendor / "tex"
        self._component("tex", root / "bin" / "x86_64-linux")
        result = self.uninstall("--yes", "--remove-tex=yes")
        self.assertFalse(root.exists(), result.stdout)

    def test_tex_is_swept_without_config(self):
        root = self.vendor / "tex"
        (root / "bin" / "x86_64-linux").mkdir(parents=True)
        result = self.uninstall("--yes", "--remove-tex=yes")
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertFalse(root.exists(), result.stdout)
        self.assertIn("removed %s" % root, result.stdout)

    def test_paraview_is_swept_without_config(self):
        root = self.vendor / "paraview"
        (root / "ParaView-5.13.3" / "bin").mkdir(parents=True)
        result = self.uninstall("--yes", "--remove-paraview=yes")
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertFalse(root.exists(), result.stdout)
        self.assertIn("removed %s" % root, result.stdout)


class TestUninstallBackups(Fixture):
    """T-213 / G-059: backups survive unless --remove-backups=yes."""

    def _tree(self):
        self.backups = self.appdata / "OptiFEM" / "backups"
        (self.backups / "OptiFEM-20261101-000000").mkdir(parents=True)
        (self.backups / "study-20261101T000000Z.json").write_text('{"a": 1}')
        (self.backups / "study-20261102T000000Z.json").write_text('{"b": 2}')
        (self.backups / "OptiFEM-20261101-000000" / "package.xml").write_text("<x/>")
        self.mod = self.appdata / "Mod" / "OptiFEM"
        self.mod.mkdir(parents=True)
        (self.mod / "package.xml").write_text("<x/>")
        self.logs = self.appdata / "OptiFEM" / "logs"
        self.logs.mkdir(parents=True)
        (self.logs / "run.log").write_text("log")
        self.pv = self.vendor / "paraview" / "ParaView-5.13.3" / "bin"
        self.pv.mkdir(parents=True)
        self.foreign = self.appdata / "Mod" / "Other"
        self.foreign.mkdir(parents=True)
        return self._snapshot()

    def _snapshot(self):
        return {p.relative_to(self.backups).as_posix():
                hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.backups.rglob("*") if p.is_file()}

    def test_default_yes_keeps_backups_byte_identical(self):
        before = self._tree()
        result = self.uninstall("--yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self._snapshot(), before)
        self.assertIn("kept %s (3 files); pass --remove-backups=yes to delete"
                      % self.backups, result.stdout)
        self.assertNotIn("removed %s" % self.backups, result.stdout)
        self.assertFalse(self.mod.exists())
        self.assertTrue(self.pv.is_dir())
        self.assertTrue(self.foreign.is_dir())

    def test_remove_backups_no_keeps_backups(self):
        before = self._tree()
        result = self.uninstall("--yes", "--remove-backups=no")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self._snapshot(), before)
        self.assertIn("kept %s" % self.backups, result.stdout)

    def test_remove_backups_yes_deletes_only_backups(self):
        self._tree()
        result = self.uninstall("--yes", "--remove-backups=yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.backups.exists())
        self.assertIn("removed %s" % self.backups, result.stdout)
        self.assertTrue((self.logs / "run.log").is_file())
        self.assertTrue(self.pv.is_dir())
        self.assertTrue(self.foreign.is_dir())
        self.assertTrue((self.appdata / "OptiFEM").is_dir())

    def test_dry_run_lists_keep_and_remove(self):
        before = self._tree()
        result = self.uninstall("--dry-run", "--yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("would keep %s (3 files); pass --remove-backups=yes to delete"
                      % self.backups, result.stdout)
        self.assertIn("would remove %s" % self.mod, result.stdout)
        self.assertNotIn("would remove %s" % self.backups, result.stdout)
        self.assertTrue(self.mod.is_dir())
        self.assertEqual(self._snapshot(), before)

    def test_dry_run_with_remove_backups_yes_lists_removal_only(self):
        before = self._tree()
        result = self.uninstall("--dry-run", "--remove-backups=yes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("would remove %s" % self.backups, result.stdout)
        self.assertNotIn("would keep %s" % self.backups, result.stdout)
        self.assertEqual(self._snapshot(), before)

    def test_dry_run_prints_backup_flag_state(self):
        self._tree()
        result = self.uninstall("--dry-run")
        self.assertIn("--remove-backups=no", result.stdout)

    def test_help_lists_remove_backups(self):
        result = self.uninstall("--help")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for flag in ("--dry-run", "--yes", "--remove-paraview=yes|no",
                     "--remove-tex=yes|no", "--remove-backups=yes|no"):
            self.assertIn(flag, result.stdout)

    def test_bad_remove_backups_value_is_rejected(self):
        before = self._tree()
        result = self.uninstall("--yes", "--remove-backups=maybe")
        self.assertEqual(result.returncode, 2)
        self.assertTrue(self.mod.is_dir())
        self.assertEqual(self._snapshot(), before)

    def test_appdata_equal_home_is_refused(self):
        backups = self.home / "OptiFEM" / "backups"
        backups.mkdir(parents=True)
        (backups / "study-x.json").write_text("{}")
        result = self.uninstall("--yes", "--remove-backups=yes",
                                APPDATA=str(self.home))
        self.assertIn("REFUSE app data", result.stdout)
        self.assertTrue((backups / "study-x.json").is_file())

    def test_root_home_is_refused(self):
        self._tree()
        result = self.uninstall("--yes", "--remove-backups=yes", HOME="/")
        self.assertEqual(result.returncode, 2)
        self.assertIn("REFUSE", result.stdout)
        self.assertTrue(self.backups.is_dir())


class TestT177(Fixture):
    def _vendor_pvbatch(self, body):
        bindir = self.vendor / "paraview" / "ParaView-5.13.3" / "bin"
        bindir.mkdir(parents=True)
        binary = _exe(bindir / "pvbatch", body)
        return binary

    def _fixture_with_pvbatch(self, body):
        stage = self.tmp / "envstage" / "ParaView-env" / "bin"
        stage.mkdir(parents=True)
        _exe(stage / "pvbatch", body)
        archive_path = self.tmp / "env-fixture.tar.gz"
        with tarfile.open(archive_path, "w:gz") as archive:
            archive.add(self.tmp / "envstage" / "ParaView-env",
                        arcname="ParaView-env")
        return archive_path, hashlib.sha256(archive_path.read_bytes()).hexdigest()

    @unittest.skip("superseded by T-190: clean-env selftest is the only verdict")
    def test_probe_env_has_no_pythonpath_or_pythonhome(self):
        archive_path, digest = self._fixture_with_pvbatch("""#!/bin/sh
case "$*" in
  *--version*) echo "ParaView 5.13.3"; exit 0 ;;
esac
for arg in "$@"; do
  case "$arg" in
    *.py) exec python3 "$arg" ;;
  esac
done
echo PV_OK
""")
        result = self.install("--paraview=yes", "--tex=no",
                              FIXTURE_TAR=str(archive_path),
                              OPTIFEM_PARAVIEW_SHA256=digest,
                              PYTHONPATH="/tmp",
                              PYTHONHOME="/usr")
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        lines = [line for line in result.stdout.splitlines()
                 if line.startswith("PV_ENV_KEYS=")]
        self.assertTrue(lines, result.stdout[-1200:])
        self.assertNotIn("PYTHONPATH", lines[0])
        self.assertNotIn("PYTHONHOME", lines[0])
        self.assertIn("LD_LIBRARY_PATH", lines[0])
        self.assertIn("QT_QPA_PLATFORM", lines[0])

    @unittest.skip("superseded by T-190: clean-env selftest is the only verdict")
    def test_probe_failure_prints_last_40_stderr_lines(self):
        archive_path, digest = self._fixture_with_pvbatch("""#!/bin/sh
case "$*" in
  *--version*) echo "ParaView 5.13.3"; exit 0 ;;
esac
i=1
while [ "$i" -le 50 ]; do
  echo "probe-line-$i" >&2
  i=$((i + 1))
done
exit 1
""")
        result = self.install("--paraview=required", "--tex=no",
                              FIXTURE_TAR=str(archive_path),
                              OPTIFEM_PARAVIEW_SHA256=digest)
        self.assertEqual(result.returncode, 2, result.stderr[-1200:])
        combined = result.stdout + result.stderr
        self.assertIn("pvbatch stderr (last 40 lines):", combined)
        self.assertIn("probe-line-50", combined)
        self.assertIn("probe-line-11", combined)
        self.assertNotIn("probe-line-10\n", combined)

    @unittest.skip("superseded by T-190: clean-env selftest is the only verdict")
    def test_freecad_snap_library_is_preferred(self):
        snap = self.tmp / "fakesnap"
        libdir = snap / "usr" / "lib" / "x86_64-linux-gnu"
        libdir.mkdir(parents=True)
        (libdir / "libglapi.so.0").write_text("snap-lib")
        result = self.install("--paraview=yes", "--tex=no",
                              SNAP=str(snap),
                              OPTIFEM_LIB_DIRS=str(self.tmp / "empty-host"),
                              FAKE_MISSING_LIB="libglapi.so.0")
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        self.assertIn("libglapi.so.0 <- FreeCAD snap:", result.stdout)
        self.assertIn("stable", result.stdout)
        binary = self.vendor / "paraview" / "ParaView-5.13.3-test" / "lib"
        self.assertTrue((binary / "libglapi.so.0").is_file())

    @unittest.skip("superseded by T-190: clean-env selftest is the only verdict")
    def test_other_snap_library_is_marked_unstable(self):
        other = self.tmp / "othersnap"
        other.mkdir()
        (other / "libglapi.so.0").write_text("other-lib")
        result = self.install("--paraview=yes", "--tex=no",
                              OPTIFEM_OTHER_SNAP_DIRS=str(other),
                              OPTIFEM_LIB_DIRS=str(self.tmp / "empty-host"),
                              FAKE_MISSING_LIB="libglapi.so.0")
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        combined = result.stdout + result.stderr
        self.assertIn("resolved from another snap", combined)
        self.assertIn("unstable", combined)

    def test_pdflatex_outside_vendor_is_rejected(self):
        result = self.install("--paraview=no", "--tex=yes",
                              TINYTEX_LINK_OUTSIDE="1")
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        combined = result.stdout + result.stderr
        self.assertIn("resolves outside", combined)
        self.assertFalse((self.config_dir / "tex.json").exists())


class TestT178(Fixture):
    def _fixture_with_pvbatch(self, body):
        stage = self.tmp / "envstage" / "ParaView-env" / "bin"
        stage.mkdir(parents=True)
        _exe(stage / "pvbatch", body)
        archive_path = self.tmp / "env-fixture.tar.gz"
        with tarfile.open(archive_path, "w:gz") as archive:
            archive.add(self.tmp / "envstage" / "ParaView-env",
                        arcname="ParaView-env")
        return archive_path, hashlib.sha256(archive_path.read_bytes()).hexdigest()

    @skip_if_snap_tar_blocked()
    def test_parent_survives_probe_timeout(self):
        archive_path, digest = self._fixture_with_pvbatch("""#!/bin/sh
case "$*" in
  *--version*) echo "ParaView 5.13.3"; exit 0 ;;
esac
echo PV_OK
sleep 60
""")
        result = self.install("--paraview=yes", "--tex=no",
                              FIXTURE_TAR=str(archive_path),
                              OPTIFEM_PARAVIEW_SHA256=digest,
                              OPTIFEM_SELFTEST_TIMEOUT="2")
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        combined = result.stdout + result.stderr
        self.assertIn("in_snap_selftest failed", combined)
        self.assertNotIn("snap probe unavailable", combined)
        binary = (self.vendor / "paraview" / "ParaView-env"
                  / "bin" / "pvbatch")
        self.assertTrue(binary.is_file())
        self.assertFalse(self.config("paraview.json")["in_snap_selftest"]["ok"])

    @skip_if_snap_tar_blocked()
    def test_harness_crash_keeps_the_verified_tree(self):
        result = self.install("--paraview=yes", "--tex=no",
                              FAKE_HARNESS_CRASH="1")
        self.assertEqual(result.returncode, 0, result.stderr[-1500:])
        combined = result.stdout + result.stderr
        binary = (self.vendor / "paraview" / "ParaView-5.13.3-test"
                  / "bin" / "pvbatch")
        self.assertTrue(binary.is_file())
        self.assertNotIn("snap probe unavailable", combined)
        self.assertIn("in_snap_selftest failed", combined)
        self.assertNotIn("removed unverified", combined)
        self.assertFalse(self.config("paraview.json")["in_snap_selftest"]["ok"])


class TestWiring(unittest.TestCase):
    def test_common_config_found_with_remapped_home(self):
        from OptiFEM.core import paraview
        tmp = Path(tempfile.mkdtemp(prefix="t175home-"))
        try:
            common = tmp / "common"
            cfg = common / "OptiFEM" / "config"; cfg.mkdir(parents=True)
            binary = _pvbatch(tmp / "pvbatch")
            (cfg / "paraview.json").write_text(json.dumps({
                "binary": str(binary), "version": "x", "installed_by": "optifem"}))
            env = {k: v for k, v in os.environ.items()
                   if k not in ("OPTIFEM_APPDATA", "APPDATA")}
            env.update({"HOME": str(tmp / "snap" / "freecad" / "2904"),
                        "SNAP_USER_COMMON": str(common)})
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(paraview.shutil, "which", return_value=None):
                found = paraview.candidates(env_bin="")
            self.assertEqual(found[0], binary)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    def test_probe_prefers_plugin_config_then_vendor(self):
        from OptiFEM.core import paraview
        tmp = Path(tempfile.mkdtemp(prefix="t174wire-"))
        try:
            appdata = tmp / "appdata"
            cfg = appdata / "OptiFEM" / "config"; cfg.mkdir(parents=True)
            binary = _pvbatch(tmp / "pvbatch")
            (cfg / "paraview.json").write_text(json.dumps({
                "binary": str(binary), "version": "x", "installed_by": "optifem"}))
            with mock.patch.dict(os.environ, {"OPTIFEM_APPDATA": str(appdata)}), \
                    mock.patch.object(paraview.shutil, "which", return_value=None):
                found = paraview.candidates(env_bin="")
                info = paraview.probe(env_bin="")
            self.assertEqual(found[0], binary)
            self.assertEqual(info["source"], "config")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_report_reads_plugin_tex_config(self):
        from OptiFEM.core import report
        tmp = Path(tempfile.mkdtemp(prefix="t174tex-"))
        try:
            appdata = tmp / "appdata"
            cfg = appdata / "OptiFEM" / "config"; cfg.mkdir(parents=True)
            tex = tmp / "pdflatex"; tex.write_text("")
            (cfg / "tex.json").write_text(json.dumps({
                "pdflatex": str(tex), "version": "x", "installed_by": "optifem"}))
            with mock.patch.dict(os.environ, {"OPTIFEM_APPDATA": str(appdata)}):
                self.assertEqual(report.resolve_pdflatex(), str(tex))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestT175Regressions(Fixture):
    @skip_if_snap_tar_blocked()
    def test_probe_works_with_an_empty_global_tmp_dir(self):
        result = self.install("--paraview=yes", "--tex=no", TMP_DIR="")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        binary = self.vendor / "paraview" / "ParaView-5.13.3-test" / "bin" / "pvbatch"
        self.assertTrue(binary.is_file())
        self.assertIn("ParaView installed:", result.stdout)
        self.assertFalse(Path("/pv_probe.py").exists())

    @unittest.skip("superseded by T-190: clean-env selftest is the only verdict")
    def test_probe_write_failure_reports_the_path(self):
        bad = self.tmp / "not-a-dir"
        bad.write_text("x")
        result = self.install("--paraview=yes", "--tex=no", TMPDIR=str(bad))
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("probe temp dir failed", result.stderr + result.stdout)
        self.assertTrue((self.appdata / "Mod" / "OptiFEM" / "package.xml").is_file())

    @unittest.skip("superseded by T-190: clean-env selftest is the only verdict")
    def test_pv_ok_failure_removes_tree_and_keeps_cache(self):
        bad_sha = hashlib.sha256(self.bad_fixture.read_bytes()).hexdigest()
        result = self.install("--paraview=yes", "--tex=no",
                              FIXTURE_TAR=str(self.bad_fixture),
                              OPTIFEM_PARAVIEW_SHA256=bad_sha)
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("removed unverified ParaView tree", result.stdout)
        self.assertFalse((self.vendor / "paraview" / "ParaView-5.13.3-test").exists())
        self.assertTrue((self.appdata / "OptiFEM" / "cache" / "paraview-5.13.3.tar.gz").is_file())

    @skip_if_snap_tar_blocked()
    def test_tex_falls_back_to_bundle_when_installer_fails(self):
        result = self.install("--paraview=no", "--tex=yes", TINYTEX_FAIL="1")
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        self.assertIn("falling back to bundle extraction", result.stdout)
        pdflatex = self.vendor / "tex" / "bin" / "x86_64-linux" / "pdflatex"
        self.assertTrue(pdflatex.is_file())
        self.assertEqual(self.config("tex.json")["installed_by"], "optifem")

    @skip_if_snap_tar_blocked()
    def test_missing_mesa_library_is_copied(self):
        result = self.install("--paraview=yes", "--tex=no",
                              FAKE_MISSING_LIB="libglapi.so.0")
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        binary = self.vendor / "paraview" / "ParaView-5.13.3-test" / "bin" / "pvbatch"
        self.assertTrue((binary.parent.parent / "lib" / "libglapi.so.0").is_file())

    @unittest.skip("superseded by T-190: clean-env selftest is the only verdict")
    def test_still_missing_library_fails_with_names(self):
        empty = self.tmp / "empty-libs"; empty.mkdir()
        result = self.install("--paraview=yes", "--tex=no",
                              OPTIFEM_LIB_DIRS=str(empty),
                              FAKE_MISSING_LIB="libglapi.so.0")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        combined = result.stdout + result.stderr
        self.assertIn("unresolved shared libraries", combined)
        self.assertIn("libglapi.so.0", combined)
        self.assertIn("libglapi-mesa", combined)
        self.assertTrue((self.appdata / "Mod" / "OptiFEM" / "package.xml").is_file())

    @unittest.skip("superseded by T-190: clean-env selftest is the only verdict")
    def test_host_and_snap_have_different_missing_sets(self):
        result = self.install("--paraview=yes", "--tex=no",
                              FAKE_MISSING_LIB="libglapi.so.0",
                              FAKE_MISSING_LIB_SNAP="libgomp.so.1")
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        self.assertIn("deps host: missing libglapi.so.0", result.stdout)
        self.assertIn("deps snap: missing libgomp.so.1", result.stdout)
        lib = self.vendor / "paraview" / "ParaView-5.13.3-test" / "lib"
        self.assertTrue((lib / "libglapi.so.0").is_file())
        self.assertTrue((lib / "libgomp.so.1").is_file())

    @unittest.skip("superseded by T-190: clean-env selftest is the only verdict")
    def test_apt_download_extracts_a_missing_library(self):
        empty = self.tmp / "empty-libs"; empty.mkdir()
        result = self.install("--paraview=yes", "--tex=no",
                              OPTIFEM_LIB_DIRS=str(empty),
                              FAKE_MISSING_LIB="libgomp.so.1")
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        lib = self.vendor / "paraview" / "ParaView-5.13.3-test" / "lib"
        self.assertTrue((lib / "libgomp.so.1").is_file())
        self.assertIn("package libgomp1", result.stdout)

    @unittest.skip("superseded by T-190: clean-env selftest is the only verdict")
    def test_unknown_soname_fails_with_the_name(self):
        result = self.install("--paraview=yes", "--tex=no",
                              FAKE_MISSING_LIB="libUNKNOWN.so.9")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        combined = result.stdout + result.stderr
        self.assertIn("unknown shared library: libUNKNOWN.so.9", combined)
        self.assertTrue((self.appdata / "Mod" / "OptiFEM" / "package.xml").is_file())

    def test_broken_library_link_is_removed(self):
        sha = hashlib.sha256(self.broken_fixture.read_bytes()).hexdigest()
        result = self.install("--paraview=yes", "--tex=no",
                              FIXTURE_TAR=str(self.broken_fixture),
                              OPTIFEM_PARAVIEW_SHA256=sha,
                              FAKE_MISSING_LIB="")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        lib = self.vendor / "paraview" / "ParaView-5.13.3-test" / "lib"
        self.assertFalse((lib / "libOSMesa.so.8").exists())
        self.assertTrue((lib / "libOSMesa.so.8").is_symlink() is False)

    @skip_if_snap_tar_blocked()
    def test_config_paths_are_absolute(self):
        self.install("--paraview=yes", "--tex=no")
        data = self.config("paraview.json")
        self.assertTrue(data["binary"].startswith("/"))
        self.assertNotIn("~", data["binary"])

    @skip_if_snap_tar_blocked()
    def test_second_run_reports_already_installed_without_download(self):
        first = self.install("--paraview=yes", "--tex=yes")
        self.assertEqual(first.returncode, 0, first.stderr[-800:])
        before = len(self.curllog.read_text().splitlines())
        second = self.install("--paraview=yes", "--tex=yes")
        self.assertEqual(second.returncode, 0, second.stderr[-800:])
        self.assertIn("ParaView already installed:", second.stdout)
        self.assertIn("TeX already installed:", second.stdout)
        self.assertEqual(len(self.curllog.read_text().splitlines()), before)


class TestT188(Fixture):
    """T-188: verification is unconditional and verify mode is side-effect free."""

    def _vendor(self, body=None):
        bindir = self.vendor / "paraview" / "ParaView-5.13.3" / "bin"
        bindir.mkdir(parents=True, exist_ok=True)
        binary = _exe(bindir / "pvbatch", body or """#!/bin/sh
case "$*" in
  *--version*) echo "ParaView 5.13.3"; exit 0 ;;
esac
case "$*" in
  *--selftest*)
    marker="$(dirname "$0")/../lib/.snap-missing"
    if [ -f "$marker" ]; then
      missing="$(cat "$marker")"
      if [ -n "$missing" ] && [ ! -e "$(dirname "$0")/../lib/$missing" ]; then
        echo "pvbatch: error while loading shared libraries: $missing: cannot open shared object file" >&2
        exit 127
      fi
    fi ;;
esac
case "$*" in
  *--version*) echo "ParaView 5.13.3" ;;
  *--selftest*) echo "SELFTEST_OK" ;;
  *) echo "PV_OK" ;;
esac
""")
        return binary

    @skip_if_snap_tar_blocked()
    def test_existing_vendor_binary_is_reverified(self):
        first = self.install("--paraview=yes", "--tex=no")
        self.assertEqual(first.returncode, 0, first.stderr[-800:])
        self.assertIn("in_snap_selftest ok", first.stdout)
        config = self.config("paraview.json")
        self.assertTrue(config["in_snap_selftest"]["ok"])
        self.assertIn("verified_at", config)
        self.assertGreaterEqual(config["rounds"], 1)

        before = config.get("verified_at")
        second = self.install("--paraview=yes", "--tex=no")
        self.assertEqual(second.returncode, 0, second.stderr[-800:])
        self.assertIn("(re-verifying)", second.stdout)
        self.assertIn("in_snap_selftest ok", second.stdout)
        after = self.config("paraview.json")
        self.assertIn("verified_at", after)
        self.assertGreaterEqual(after["rounds"], 1)
        self.assertNotEqual(before, after.get("verified_at"))

    def test_verify_mode_does_not_download_or_copy(self):
        binary = self._vendor()
        self.assertFalse((self.appdata / "Mod" / "OptiFEM").exists())
        result = self.install("--paraview=verify", "--tex=no")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("verify: ok", result.stdout)
        self.assertFalse(self.curllog.exists())
        self.assertFalse((self.appdata / "Mod" / "OptiFEM").exists())
        config = self.config("paraview.json")
        self.assertTrue(config["in_snap_selftest"]["ok"])
        self.assertTrue(binary.is_file())

    def test_verify_mode_fails_with_the_soname(self):
        self._vendor()
        result = self.install("--paraview=verify", "--tex=no",
                              FAKE_MISSING_LIB_SNAP="libOSMesa.so.8")
        self.assertEqual(result.returncode, 2, result.stderr[-800:])
        self.assertIn("in_snap_selftest failed: libOSMesa.so.8", result.stdout)
        config = self.config("paraview.json")
        self.assertFalse(config["in_snap_selftest"]["ok"])
        self.assertIn("libOSMesa.so.8", config["in_snap_selftest"]["reason"])

    def test_failure_keeps_the_tree_and_records_false(self):
        binary = self._vendor()
        result = self.install("--paraview=yes", "--tex=no",
                              FAKE_MISSING_LIB_SNAP="libOSMesa.so.8")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertTrue(binary.is_file())
        self.assertIn("in_snap_selftest failed: libOSMesa.so.8", result.stdout)
        config = self.config("paraview.json")
        self.assertFalse(config["in_snap_selftest"]["ok"])
        self.assertFalse(config["self_contained"])

    @skip_if_snap_tar_blocked()
    def test_harness_crash_records_zero(self):
        binary = self._vendor()
        self.config_dir.mkdir(parents=True, exist_ok=True)
        (self.config_dir / "paraview.json").write_text(json.dumps({
            "binary": str(binary), "version": "5.13.3",
            "installed_by": "optifem", "self_contained": True,
            "in_snap_selftest": {"ok": True, "reason": None, "rounds": 2},
            "verified_at": "2026-11-05T12:00:00.000Z"}))
        result = self.install("--paraview=yes", "--tex=no",
                              FAKE_HARNESS_CRASH="1")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertNotIn("snap probe unavailable", result.stdout)
        data = self.config("paraview.json")
        self.assertFalse(data["self_contained"])

    @skip_if_snap_tar_blocked()
    def test_second_install_is_still_verified(self):
        self.install("--paraview=yes", "--tex=no")
        second = self.install("--paraview=yes", "--tex=no")
        self.assertEqual(second.returncode, 0, second.stderr[-800:])
        self.assertIn("in_snap_selftest ok", second.stdout)
        self.assertIn("ParaView self-contained: 1", second.stdout)


class TestT190(Fixture):
    """T-190: the clean-env SELFTEST_OK is the only verdict."""

    def _vendor(self, selftest_body="echo SELFTEST_OK"):
        bindir = self.vendor / "paraview" / "ParaView-5.13.3" / "bin"
        bindir.mkdir(parents=True, exist_ok=True)
        binary = _exe(bindir / "pvbatch", """#!/bin/sh
case "$*" in
  *--version*) echo "ParaView 5.13.3"; exit 0 ;;
  *--selftest*) %s ;;
esac
echo PV_OK
""" % selftest_body)
        return binary

    def test_selftest_pass_wins_over_a_host_missing_libstdcxx(self):
        self._vendor()
        result = self.install("--paraview=yes", "--tex=no",
                              FAKE_MISSING_LIB="libstdc++.so.6")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("in_snap_selftest ok", result.stdout)
        data = self.config("paraview.json")
        self.assertTrue(data["self_contained"])
        self.assertTrue(data["in_snap_selftest"]["ok"])

    def test_selftest_failure_records_zero_and_stderr(self):
        self._vendor('echo "boom: SELFTEST failed" >&2; exit 1')
        result = self.install("--paraview=yes", "--tex=no")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("in_snap_selftest failed", result.stdout)
        data = self.config("paraview.json")
        self.assertFalse(data["self_contained"])
        self.assertFalse(data["in_snap_selftest"]["ok"])
        self.assertIn("boom", data["in_snap_selftest"].get("stderr_tail", ""))

    def test_copy_pass_is_not_duplicated(self):
        self._vendor()
        result = self.install("--paraview=yes", "--tex=no")
        copied = [line.split()[1] for line in result.stdout.splitlines()
                  if line.startswith("COPIED ")]
        self.assertEqual(len(copied), len(set(copied)), copied)

    @skip_if_snap_tar_blocked()
    def test_harness_crash_is_recorded(self):
        self._vendor()
        result = self.install("--paraview=yes", "--tex=no",
                              FAKE_HARNESS_CRASH="1")
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        data = self.config("paraview.json")
        self.assertFalse(data["in_snap_selftest"]["ok"])
        self.assertTrue(data["in_snap_selftest"].get("harness_crash"))
        self.assertIn("installer_command", data["in_snap_selftest"])

    def test_harness_output_is_gone(self):
        self._vendor()
        result = self.install("--paraview=yes", "--tex=no")
        combined = result.stdout + result.stderr
        self.assertNotIn("deps snap:", combined)
        self.assertNotIn("snap probe unavailable", combined)
        self.assertNotIn("Application unexpectedly terminated", combined)


if __name__ == "__main__":
    unittest.main()
