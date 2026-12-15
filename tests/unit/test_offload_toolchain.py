"""T-241 (F-04): the slim runner image + the toolchain folder, with fakes (no
Docker, no ssh, no solve): toolchain manifest build/verify, the optifem-job
refusal lines, the read-only toolchain mount, preflight states, first-time
setup order and atomic rename, a second launch that moves only the job zip,
the artifact lookup order (G-123), job.json fields and the Test connection
line."""

import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod", ROOT / "tools" / "offload"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import toolchain as tcmod  # noqa: E402  (tools/offload/toolchain.py)
from OptiFEM.core import offload, offload_ssh as ossh  # noqa: E402
from tests.unit.test_offload import TempCase, copy_study  # noqa: E402
from tests.unit.test_offload_ssh import (AttachCase, FakeRemote, FakeTransport,  # noqa: E402
                                         REMOTE, sha, write_tar)

WRAPPER = ROOT / "tools" / "offload" / "optifem-job"
TCPY = ROOT / "tools" / "offload" / "toolchain.py"
TID = offload.TOOLCHAIN_ID


def make_tree(root, toolchain_id=TID):
    """A tiny toolchain folder with the three key binaries, a library and a
    relative link, plus TOOLCHAIN.json/MANIFEST.sha256/LINKS.txt."""
    root = Path(root)
    for relative, data in (("freecad/usr/bin/freecadcmd", b"FC" * 50),
                           ("freecad/usr/lib/libFreeCADApp.so", b"lib" * 40),
                           ("gmsh/bin/gmsh", b"GMSH" * 30),
                           ("ccx/bin/ccx", b"CCX" * 30),
                           ("ccx/lib/libspooles.so.2.2", b"SP" * 20),
                           ("bin/ccx", b"#!/bin/sh\nexec ccx\n")):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    os.symlink("../gmsh/bin/gmsh", str(root / "bin" / "gmsh"))
    return tcmod.build(root, toolchain_id, versions={"freecad": "1.1.4"})


def make_tar(folder, tree, toolchain_id=TID):
    """optifem-toolchain-<id>.tar.gz (+ .sha256 and .json) of tree."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    name = offload.toolchain_name(toolchain_id)
    tar = folder / (name + ".tar.gz")
    with tarfile.open(str(tar), "w:gz") as archive:
        archive.add(str(tree), arcname=name)
    (folder / (tar.name + ".sha256")).write_text("%s  %s\n" % (sha(tar.read_bytes()),
                                                               tar.name))
    info = json.loads((Path(tree) / "TOOLCHAIN.json").read_text())
    info["tar"] = {"name": tar.name, "bytes": tar.stat().st_size,
                   "sha256": sha(tar.read_bytes())}
    (folder / (name + ".json")).write_text(json.dumps(info))
    return tar


# ------------------------------------------------------------------ manifest
class TestManifest(TempCase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / "tc"
        self.info = make_tree(self.root)

    def test_good_tree_passes_quick_and_full(self):
        self.assertEqual(self.info["file_count"], 6)
        self.assertEqual(self.info["link_count"], 1)
        self.assertEqual(sorted(self.info["keys"]), ["ccx", "freecadcmd", "gmsh"])
        self.assertEqual(tcmod.check(self.root, TID)["id"], TID)
        full = tcmod.verify(self.root, TID, full=True)
        self.assertEqual((full["files"], full["links"]), (6, 1))
        lines = (self.root / "MANIFEST.sha256").read_text().splitlines()
        self.assertEqual(len(lines), 6)
        self.assertTrue(all(len(line.split("  ")[0]) == 64 for line in lines))

    def test_missing_file(self):
        (self.root / "ccx" / "lib" / "libspooles.so.2.2").unlink()
        tcmod.check(self.root, TID)  # not a key binary: the quick check passes
        with self.assertRaises(tcmod.ToolchainError) as ctx:
            tcmod.verify(self.root, TID, full=True)
        self.assertIn("1 file(s) missing", str(ctx.exception))
        (self.root / "gmsh" / "bin" / "gmsh").unlink()
        with self.assertRaises(tcmod.ToolchainError) as ctx:
            tcmod.check(self.root, TID)
        self.assertIn("gmsh/bin/gmsh (gmsh) is missing", str(ctx.exception))

    def test_changed_byte(self):
        lib = self.root / "freecad" / "usr" / "lib" / "libFreeCADApp.so"
        data = bytearray(lib.read_bytes())
        data[3] ^= 1
        lib.write_bytes(bytes(data))
        tcmod.check(self.root, TID)
        with self.assertRaises(tcmod.ToolchainError) as ctx:
            tcmod.verify(self.root, TID, full=True)
        self.assertIn("libFreeCADApp.so sha256 differs", str(ctx.exception))
        ccx = self.root / "ccx" / "bin" / "ccx"
        data = bytearray(ccx.read_bytes())
        data[0] ^= 1
        ccx.write_bytes(bytes(data))
        with self.assertRaises(tcmod.ToolchainError) as ctx:
            tcmod.check(self.root, TID)
        self.assertIn("ccx/bin/ccx (ccx) sha256 differs from MANIFEST.sha256",
                      str(ctx.exception))
        self.assertIn("verify-toolchain --full", str(ctx.exception))

    def test_wrong_id_extra_file_link_and_manifest_tamper(self):
        with self.assertRaises(tcmod.ToolchainError) as ctx:
            tcmod.check(self.root, "fc9-other")
        self.assertIn("is %s, this image needs fc9-other" % TID, str(ctx.exception))
        (self.root / "gmsh" / "extra.txt").write_text("x")
        with self.assertRaises(tcmod.ToolchainError) as ctx:
            tcmod.verify(self.root, TID, full=True)
        self.assertIn("not in the manifest", str(ctx.exception))
        (self.root / "gmsh" / "extra.txt").unlink()
        (self.root / "bin" / "gmsh").unlink()
        os.symlink("/usr/bin/gmsh", str(self.root / "bin" / "gmsh"))
        with self.assertRaises(tcmod.ToolchainError) as ctx:
            tcmod.verify(self.root, TID, full=True)
        self.assertIn("link bin/gmsh points elsewhere", str(ctx.exception))
        with open(str(self.root / "MANIFEST.sha256"), "a") as handle:
            handle.write("%s  forged\n" % ("0" * 64))
        with self.assertRaises(tcmod.ToolchainError) as ctx:
            tcmod.check(self.root, TID)
        self.assertIn("MANIFEST.sha256 does not match TOOLCHAIN.json", str(ctx.exception))

    def test_missing_folder_and_json(self):
        with self.assertRaises(tcmod.ToolchainError) as ctx:
            tcmod.check(self.tmp / "nothing", TID)
        self.assertIn("no toolchain at", str(ctx.exception))
        self.assertIn(":/opt/toolchain:ro", str(ctx.exception))
        (self.root / "TOOLCHAIN.json").unlink()
        with self.assertRaises(tcmod.ToolchainError) as ctx:
            tcmod.check(self.root, TID)
        self.assertIn("TOOLCHAIN.json is missing", str(ctx.exception))

    def test_cli_prints_one_line(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = tcmod.main(["verify", "--root", str(self.root), "--expect", TID, "--full"])
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue().strip(),
                         "toolchain %s ok (full: 6 files verified, 1 links)" % TID)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = tcmod.main(["check", "--root", str(self.root), "--expect", "fc0"])
        self.assertEqual(code, 2)
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1)
        self.assertTrue(err.getvalue().startswith("optifem-job: refused: toolchain at"))


# ------------------------------------------------------------------ entry point
@unittest.skipIf(shutil.which("sh") is None, "sh not available")
class TestEntryPoint(TempCase):
    """tools/offload/optifem-job (the image's entry point) with its paths
    pointed at a temp folder."""

    def setUp(self):
        super().setUp()
        self.root = self.tmp / "tc"
        make_tree(self.root)
        self.expect = self.tmp / "expected-toolchain"
        self.expect.write_text(TID + "\n")
        self.job = self.tmp / "job.py"
        self.job.write_text("import sys\nprint('JOB ' + ' '.join(sys.argv[1:]))\n")

    def run_job(self, *argv, root=None):
        env = dict(os.environ, OPTIFEM_TOOLCHAIN_ROOT=str(root or self.root),
                   OPTIFEM_EXPECTED_TOOLCHAIN_FILE=str(self.expect),
                   OPTIFEM_TOOLCHAIN_PY=str(TCPY), OPTIFEM_JOB_PY=str(self.job),
                   HOME=str(self.tmp))
        return subprocess.run(["sh", str(WRAPPER)] + list(argv), capture_output=True,
                              text=True, env=env, timeout=60)

    def test_good_toolchain_starts_the_job(self):
        proc = self.run_job("run", "/data/jobs/x.zip")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "JOB run /data/jobs/x.zip")

    def test_refusal_lines(self):
        proc = self.run_job("run", "x", root=self.tmp / "absent")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(len(proc.stderr.strip().splitlines()), 1)
        self.assertIn("optifem-job: refused: no toolchain at", proc.stderr)
        self.expect.write_text("fc9-other\n")
        proc = self.run_job("resume", "--workdir", "/data/runs/t")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("is %s, this image needs fc9-other" % TID, proc.stderr)
        self.expect.write_text(TID + "\n")
        gmsh = self.root / "gmsh" / "bin" / "gmsh"
        data = bytearray(gmsh.read_bytes())
        data[-1] ^= 1
        gmsh.write_bytes(bytes(data))
        proc = self.run_job("plan", "x.zip")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(len(proc.stderr.strip().splitlines()), 1)
        self.assertIn("is damaged: gmsh/bin/gmsh (gmsh) sha256 differs", proc.stderr)
        self.assertNotIn("JOB", proc.stdout)

    def test_status_stop_help_need_no_toolchain(self):
        for argv in (["status", "--workdir", "/d"], ["stop", "--workdir", "/d"], ["--help"]):
            proc = self.run_job(*argv, root=self.tmp / "absent")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(proc.stdout.startswith("JOB"))

    def test_verify_toolchain_command(self):
        proc = self.run_job("verify-toolchain", "--full")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("toolchain %s ok (full: 6 files verified" % TID, proc.stdout)
        (self.root / "ccx" / "lib" / "libspooles.so.2.2").write_bytes(b"changed")
        proc = self.run_job("verify-toolchain")
        self.assertEqual(proc.returncode, 0)                       # quick: key binaries
        proc = self.run_job("verify-toolchain", "--full", "--json")
        self.assertEqual(proc.returncode, 2)
        result = json.loads(proc.stdout)
        self.assertFalse(result["ok"])
        self.assertIn("libspooles.so.2.2 sha256 differs", result["line"])


# ------------------------------------------------------------------ fake remote
class SetupRemote(FakeRemote):
    """FakeRemote that also runs the toolchain setup script: unpack the real
    tar into <id>.partial, verify it with tools/offload/toolchain.py (what
    `optifem-job verify-toolchain --full` does in the container), rename."""

    def __init__(self, root, **kwargs):
        super().__init__(root, **kwargs)
        self.toolchain = "absent"
        self.steps = []
        self.setup_lock = False

    def __call__(self, argv, stdin):
        if argv[0] == "ssh" and "verify-toolchain" in argv[-1]:
            command = argv[-1]
            self.commands.append(command)
            if self.setup_lock:
                return 75, "", ""
            words = shlex.split(command)
            script = words[words.index("sh") + 2]
            return self.setup(script)
        if argv[0] == "ssh":
            words = shlex.split(argv[-1])
            if words[:2] == ["docker", "load"]:
                self.steps.append("load")
            if words and words[0] == "if" and "flock" in words and "cat" in argv[-1]:
                self.steps.append("upload " + Path(words[-2].rstrip(";")).name)
        if argv[0] == "scp":
            self.steps.append("scp " + Path(argv[-1].split(":", 1)[-1]).name)
        return super().__call__(argv, stdin)

    def setup(self, script):
        values = {}
        for line in script.splitlines():
            if "=" in line and line.split("=", 1)[0] in ("D", "ID", "TAR", "IMG", "N", "U"):
                key, value = line.split("=", 1)
                values[key] = shlex.split(value)[0]
        parent = self.local(values["D"])
        partial = parent / (values["ID"] + ".partial")
        final = parent / values["ID"]
        out = ["STEP=unpack"]
        if partial.exists():
            shutil.rmtree(str(partial))
        partial.mkdir(parents=True)
        with tarfile.open(str(self.local(values["TAR"]))) as archive:
            for member in archive.getmembers():
                parts = member.name.split("/", 1)
                if len(parts) < 2:
                    continue
                member.name = parts[1]
                archive.extract(member, str(partial))
        self.steps.append("unpack")
        out += ["UNPACKED=1", "STEP=verify"]
        self.steps.append("verify (final exists: %s)" % final.exists())
        try:
            summary = tcmod.verify(partial, values["ID"], full=True)
            line, rc = "toolchain %s ok (full: %d files verified)" % (
                summary["id"], summary["files"]), 0
        except tcmod.ToolchainError as exc:
            line, rc = tcmod.PREFIX + str(exc), 2
        out += ["VERIFY_RC=%d" % rc, "VERIFY_LINE=%s" % line]
        if rc:
            shutil.rmtree(str(partial))
            return 5, "\n".join(out) + "\n", ""
        out.append("STEP=rename")
        if final.exists():
            aside = parent / (values["ID"] + ".damaged-x")
            os.replace(str(final), str(aside))
            out.append("MOVED_ASIDE=%s" % aside.name)
        os.replace(str(partial), str(final))
        self.steps.append("rename")
        mark = sha((final / "MANIFEST.sha256").read_bytes())
        Path(str(final) + ".verified").write_text(mark + "\n")
        out += ["RENAMED=1", "MARK=%s" % mark, "SETUP_OK=1"]
        return 0, "\n".join(out) + "\n", ""


class ToolchainCase(TempCase):
    def setUp(self):
        super().setUp()
        self.remote = SetupRemote(self.tmp / "remote")
        self.transport = FakeTransport(self.remote)
        self.tars = self.tmp / "dist"
        self.tar = write_tar(self.tars, version=offload.RUNNER_IMAGE_VERSION)
        self.local = ossh.local_image(offload.runner_image(), self.tar)
        self.tree = self.tmp / "tree" / offload.toolchain_name()
        make_tree(self.tree)
        self.tc_tar = make_tar(self.tars, self.tree)
        self.tc_local = ossh.local_toolchain(tar=self.tc_tar)

    def pre(self, **kwargs):
        kwargs.setdefault("toolchain", self.tc_local)
        return ossh.preflight(self.transport, REMOTE, offload.runner_image(), self.local,
                              **kwargs)


class TestPreflightStates(ToolchainCase):
    def test_local_toolchain_facts(self):
        self.assertEqual(self.tc_local["id"], TID)
        self.assertEqual(self.tc_local["tar_bytes"], self.tc_tar.stat().st_size)
        self.assertEqual(self.tc_local["tar_sha256"], sha(self.tc_tar.read_bytes()))
        self.assertEqual(self.tc_local["file_count"], 6)

    def test_states(self):
        pre = self.pre()
        self.assertTrue(pre["ok"], pre["reasons"])
        self.assertEqual((pre["image"]["decision"], pre["toolchain"]["state"],
                          pre["toolchain"]["decision"]), ("upload", "absent", "setup"))
        self.assertIn("Will upload image 4.9 KB and toolchain", pre["line"])
        self.assertTrue(pre["line"].endswith(" once"), pre["line"])
        self.assertEqual(pre["toolchain"]["dir"], "%s/toolchain/%s" % (REMOTE, TID))
        self.remote.image_id = "sha256:new"
        self.remote.toolchain = "verified"
        pre = self.pre()
        self.assertIn("; Image ready %s toolchain ready" % chr(0xB7), pre["line"])
        self.assertEqual(pre["toolchain"]["state"], "verified")
        self.remote.toolchain = "damaged"
        pre = self.pre()
        self.assertEqual((pre["toolchain"]["state"], pre["toolchain"]["decision"]),
                         ("damaged", "setup"))
        self.assertIn("is damaged", pre["warnings"][0])
        self.assertIn("Will upload toolchain", pre["line"])
        self.assertIn("image ready", pre["line"])
        self.remote.toolchain = "foreign"
        pre = self.pre()
        self.assertEqual(pre["toolchain"]["state"], "damaged")
        self.assertIn("it is fc0-old", pre["toolchain"]["detail"])
        self.remote.toolchain = "partial"
        pre = self.pre()
        self.assertEqual(pre["toolchain"]["state"], "absent")
        self.assertIn(".partial", pre["toolchain"]["detail"])
        # image different on the remote = upload; image absent and no tar = refused
        self.remote.image_id = "sha256:old"
        self.assertEqual(self.pre()["image"]["decision"], "upload")
        self.remote.image_id = None
        pre = ossh.preflight(self.transport, REMOTE, offload.runner_image(),
                             dict(self.local, tar=None, image_id=None),
                             toolchain=self.tc_local)
        self.assertEqual(pre["kinds"], ["image"])

    def test_no_local_toolchain_tar_is_refused(self):
        self.remote.image_id = "sha256:new"
        pre = self.pre(toolchain=dict(self.tc_local, tar=None, tar_bytes=None))
        self.assertFalse(pre["ok"])
        self.assertEqual(pre["kinds"], ["toolchain"])
        self.assertIn("--offload-install-artifacts", pre["line"])

    def test_custom_folder_is_mounted_not_set_up(self):
        self.remote.image_id = "sha256:new"
        custom = REMOTE + "/t241/toolchain-copy"
        shutil.copytree(str(self.tree), str(self.remote.local(custom)), symlinks=True)
        pre = self.pre(toolchain_dir=custom)
        self.assertEqual((pre["toolchain"]["state"], pre["toolchain"]["decision"]),
                         ("present", "ready"))
        self.assertEqual(pre["toolchain"]["dir"], custom)
        pre = self.pre(toolchain_dir=REMOTE + "/t241/none")
        self.assertEqual(pre["kinds"], ["toolchain"])
        self.assertIn("never set up automatically", pre["line"])

    def test_old_image_needs_no_toolchain(self):
        tar = write_tar(self.tmp / "old", version="0.1.0")
        pre = ossh.preflight(self.transport, REMOTE, "optifem-runner:0.1.0",
                             ossh.local_image("optifem-runner:0.1.0", tar))
        self.assertEqual(pre["toolchain"]["decision"], "none")
        self.assertNotIn("TC=", self.remote.commands[-1])
        record = ossh.new_record("user@box", REMOTE, "tok0", None, self.tmp / "r",
                                 tag="optifem-runner:0.1.0")
        record.update(uid=1, gid=1, package={"name": "p.zip"})
        self.assertNotIn("/opt/toolchain:ro", " ".join(ossh.docker_run_argv(record, "4g")))


class TestMount(ToolchainCase):
    def test_launch_and_resume_mount_the_toolchain_read_only(self):
        record = ossh.new_record("user@box", REMOTE, "tok1", None, self.tmp / "r",
                                 prefix="optifem-t241-")
        record.update(uid=1000, gid=1000, package={"name": "p.zip"})
        self.assertEqual(record["toolchain"]["id"], TID)
        mount = "%s/toolchain/%s:/opt/toolchain:ro" % (REMOTE, TID)
        for resume in (False, True):
            argv = ossh.docker_run_argv(record, "8g", resume=resume)
            self.assertIn(mount, argv)
            self.assertEqual(argv[argv.index(mount) - 1], "-v")
            self.assertLess(argv.index(mount), argv.index(offload.runner_image()))
            self.assertNotIn("--allow-memory-overcommit", argv)
        custom = ossh.new_record("user@box", REMOTE, "tok2", None, self.tmp / "r",
                                 toolchain_dir="/mnt/x/copy")
        custom.update(uid=1, gid=1, package={"name": "p.zip"})
        self.assertIn("/mnt/x/copy:/opt/toolchain:ro", ossh.docker_run_argv(custom, "4g"))
        with self.assertRaises(ossh.SSHError):
            ossh.new_record("user@box", REMOTE, "t", None, self.tmp / "r",
                            toolchain_dir="/mnt/x;rm")


class TestSetup(ToolchainCase):
    def test_first_setup_order_and_atomic_rename(self):
        pre = self.pre()
        lines = []
        ossh.ensure_image(self.transport, pre, self.local, on_line=lines.append)
        outcome = ossh.ensure_toolchain(self.transport, pre, self.tc_local,
                                        prefix="optifem-t241-", on_line=lines.append)
        self.assertEqual(outcome["decision"], "ready")
        self.assertEqual(outcome["upload"]["action"], "uploaded")
        self.assertEqual(self.remote.steps, [
            "upload %s.part" % self.tar.name, "load",
            "upload %s.part" % self.tc_tar.name, "unpack",
            "verify (final exists: False)", "rename"])
        final = self.remote.local("%s/toolchain/%s" % (REMOTE, TID))
        self.assertTrue((final / "TOOLCHAIN.json").is_file())
        self.assertFalse(Path(str(final) + ".partial").exists())
        self.assertEqual(Path(str(final) + ".verified").read_text().strip(),
                         sha((final / "MANIFEST.sha256").read_bytes()))
        self.assertTrue(outcome["setup"]["verifier"].startswith("optifem-t241-verify-"))
        setup = self.remote.commands[-1]
        self.assertIn("flock -n -E 75", setup)
        self.assertIn("toolchain/.setup.lock", setup)
        self.assertIn("--network none", setup)
        self.assertIn(":/opt/toolchain:ro", setup)
        self.assertIn("verify-toolchain --full", setup)
        self.assertIn("mv -T --", setup)
        # now verified: preflight says ready, nothing is set up again
        pre = self.pre()
        self.assertEqual(pre["toolchain"]["state"], "verified")
        self.assertIn("Image ready %s toolchain ready" % chr(0xB7), pre["line"])
        before = list(self.remote.steps)
        self.assertEqual(ossh.ensure_toolchain(self.transport, pre)["decision"], "ready")
        self.assertEqual(self.remote.steps, before)

    def test_a_damaged_tar_is_never_renamed(self):
        lib = self.tree / "freecad" / "usr" / "lib" / "libFreeCADApp.so"
        lib.write_bytes(b"corrupt")          # tree no longer matches its manifest
        bad = make_tar(self.tmp / "bad", self.tree)
        local = ossh.local_toolchain(tar=bad)
        self.remote.image_id = "sha256:new"
        pre = self.pre(toolchain=local)
        with self.assertRaises(ossh.SSHError) as ctx:
            ossh.ensure_toolchain(self.transport, pre, local)
        self.assertEqual(ctx.exception.kind, "toolchain")
        self.assertIn("failed at verify", str(ctx.exception))
        self.assertIn("libFreeCADApp.so sha256 differs", str(ctx.exception))
        parent = self.remote.local(REMOTE + "/toolchain")
        self.assertFalse((parent / TID).exists())
        self.assertFalse((parent / (TID + ".partial")).exists())
        self.assertEqual(self.pre(toolchain=local)["toolchain"]["state"], "absent")

    def test_a_damaged_folder_is_moved_aside_and_set_up_again(self):
        self.remote.image_id = "sha256:new"
        pre = self.pre()
        ossh.ensure_toolchain(self.transport, pre, self.tc_local)
        final = self.remote.local("%s/toolchain/%s" % (REMOTE, TID))
        Path(str(final) + ".verified").write_text("0" * 64)    # e.g. interrupted
        pre = self.pre()
        self.assertEqual(pre["toolchain"]["state"], "damaged")
        uploads = len(self.remote.uploads)
        outcome = ossh.ensure_toolchain(self.transport, pre, self.tc_local)
        self.assertEqual(outcome["upload"]["action"], "skipped")   # tar already there
        self.assertEqual(len(self.remote.uploads), uploads)
        self.assertEqual(outcome["setup"]["moved_aside"], TID + ".damaged-x")
        self.assertEqual(self.pre()["toolchain"]["state"], "verified")

    def test_busy_setup_is_reported(self):
        self.remote.image_id = "sha256:new"
        self.remote.setup_lock = True
        with self.assertRaises(ossh.SSHError) as ctx:
            ossh.ensure_toolchain(self.transport, self.pre(), self.tc_local)
        self.assertEqual(ctx.exception.kind, "busy")


# ------------------------------------------------------------------ campaigns
class TestCampaigns(AttachCase):
    """Two CLI launches against one fake remote: the first sets up image and
    toolchain, the second moves only the job zip."""

    def setUp(self):
        super().setUp()
        self.remote = SetupRemote(self.tmp / "remote")
        self.transport = FakeTransport(self.remote)
        self.tars = self.tmp / "dist2"
        write_tar(self.tars, version=offload.RUNNER_IMAGE_VERSION, image_id="sha256:new")
        tree = self.tmp / "tree" / offload.toolchain_name()
        make_tree(tree)
        make_tar(self.tars, tree)

    def run_cli(self, argv):
        import importlib
        live_ssh = importlib.import_module("OptiFEM.core.offload_ssh")
        live_cli = importlib.import_module("OptiFEM.cli.run_study")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(live_ssh, "Transport", lambda host, **kw: self.transport), \
                mock.patch.object(ossh, "Transport", lambda host, **kw: self.transport), \
                mock.patch.dict(os.environ, {"OPTIFEM_RUNNER_DIR": str(self.tars)}), \
                redirect_stdout(out), redirect_stderr(err):
            code = live_cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def campaign(self, name, token):
        study = copy_study(self.tmp / name)
        folder = self.tmp / name / "run" / ("offload-" + token)

        def on_status(remote):
            if not remote.runs:
                return
            job_dir = self.tmp / "remote" / "runs" / token
            if not (job_dir / ("optifem-results-%s.zip" % token)).is_file():
                package = remote.local(REMOTE + "/jobs/" + Path(remote.runs[-1][-3]).name)
                self.job_dir = job_dir
                self.built = {"path": str(package), "sha256": offload.sha256_file(package),
                              "bytes": package.stat().st_size}
                runner, state = self.start(self.simulate)
                runner.run_plan(state)
                remote.container = "exited"
        self.remote.on_status = on_status
        start = len(self.transport.log)
        code, out, err = self.run_cli([
            "--study", str(study), "--workdir", str(folder), "--offload", "ssh",
            "--host", "user@box", "--remote-dir", REMOTE, "--offload-stages",
            "pilot,optimize", "--optimize-samples", "6", "--selection", "direct",
            "--offload-token", token, "--offload-prefix", "optifem-t241-"])
        self.assertEqual(code, 0, out + err)
        transfers = []
        for entry in self.transport.log[start:]:
            argv = entry["argv"]
            if argv[0] == "scp" and ":" in argv[-1]:
                transfers.append(Path(argv[-1].split(":", 1)[1]).name)
            elif argv[-1].startswith("< "):
                transfers.append(Path(argv[-1][2:].rsplit("@", 1)[0]).name)
        return code, out, ossh.read_record(folder), transfers

    def test_second_campaign_moves_only_the_job_zip(self):
        _code, out, record, transfers = self.campaign("s1", "tokA")
        self.assertEqual(record["state"], "imported")
        image = "optifem-runner-%s.tar.gz" % offload.RUNNER_IMAGE_VERSION
        toolchain = offload.toolchain_name() + ".tar.gz"
        self.assertEqual(transfers[:2], [image, toolchain])
        self.assertTrue(transfers[2].startswith("optifem-job-"), transfers)
        self.assertEqual(len(transfers), 3)
        self.assertIn("Will upload image", out)
        self.assertEqual(record["toolchain"]["decision"], "setup")
        self.assertTrue(record["toolchain"]["setup"]["renamed"])
        mount = "%s/toolchain/%s:/opt/toolchain:ro" % (REMOTE, TID)
        self.assertIn(mount, record["docker_run"])
        self.remote.container = "missing"
        _code, out, record, transfers = self.campaign("s2", "tokB")
        self.assertEqual(len(transfers), 1, transfers)
        self.assertTrue(transfers[0].startswith("optifem-job-"))
        self.assertIn("Image ready %s toolchain ready" % chr(0xB7), out)
        self.assertEqual(record["toolchain"]["decision"], "ready")
        self.assertEqual(self.remote.loads[1:], [])                 # loaded once

    def test_container_refused_at_start_is_reported(self):
        # The entry point refused (damaged toolchain): no state.json, a log line.
        self.remote.image_id = "sha256:new"
        real = self.remote.__call__

        def handler(argv, stdin):
            if argv[0] == "ssh" and "docker logs --tail 20" in argv[-1]:
                return 0, ("optifem-job: refused: toolchain at /opt/toolchain is damaged: "
                           "ccx/bin/ccx (ccx) sha256 differs from MANIFEST.sha256\n"), ""
            return real(argv, stdin)
        self.transport.remote = handler
        self.remote.container = "exited"
        self.remote.exit_code = 2
        code, record = ossh.Attacher(self.transport, self.folder, on_line=self.lines.append,
                                     sleep=lambda _s: None).run()
        self.assertEqual(code, 2)
        self.assertEqual(record["state"], "refused")
        self.assertIn("ccx/bin/ccx (ccx) sha256 differs", record["reason"])
        self.assertEqual(self.remote.removed, ["optifem-tok1"])
        self.assertTrue(any("did not start" in line for line in self.lines))


# ------------------------------------------------------------------ G-123
class TestArtifacts(TempCase):
    def test_lookup_order(self):
        appdata = self.tmp / "appdata"
        env = {"OPTIFEM_RUNNER_DIR": str(self.tmp / "own")}
        with mock.patch.dict(os.environ, {"OPTIFEM_APPDATA": str(appdata)}):
            dirs = ossh.tar_dirs(env)
            self.assertEqual(dirs[0], self.tmp / "own")
            self.assertEqual(dirs[1], appdata / "OptiFEM" / "offload")
            self.assertEqual(dirs[2], offload.ADDON_DIR.parents[1] / "dist" / "offload")
            self.assertEqual(ossh.tar_dirs({})[0], appdata / "OptiFEM" / "offload")
            # the first folder that holds the tar wins
            tag = offload.runner_image()
            write_tar(appdata / "OptiFEM" / "offload", version=offload.RUNNER_IMAGE_VERSION,
                      image_id="sha256:app")
            found = ossh.local_image(tag, environ=env)
            self.assertEqual(found["image_id"], "sha256:app")
            write_tar(self.tmp / "own", version=offload.RUNNER_IMAGE_VERSION,
                      image_id="sha256:own")
            self.assertEqual(ossh.local_image(tag, environ=env)["image_id"], "sha256:own")
            tree = self.tmp / "tree" / offload.toolchain_name()
            make_tree(tree)
            make_tar(appdata / "OptiFEM" / "offload", tree)
            found = ossh.local_toolchain(environ=env)
            self.assertEqual(Path(found["tar"]).parent, appdata / "OptiFEM" / "offload")

    def test_install_artifacts(self):
        from OptiFEM.cli import run_study
        source = self.tmp / "dist"
        write_tar(source, version=offload.RUNNER_IMAGE_VERSION)
        tree = self.tmp / "tree" / offload.toolchain_name()
        make_tree(tree)
        make_tar(source, tree)
        appdata = self.tmp / "appdata"
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"OPTIFEM_APPDATA": str(appdata)}), \
                redirect_stdout(out):
            code = run_study.main(["--offload-install-artifacts", str(source)])
            self.assertEqual(code, 0, out.getvalue())
            dest = appdata / "OptiFEM" / "offload"
            for name in ("optifem-runner-%s.tar.gz" % offload.RUNNER_IMAGE_VERSION,
                         offload.toolchain_name() + ".tar.gz",
                         offload.toolchain_name() + ".json"):
                self.assertEqual((dest / name).read_bytes(), (source / name).read_bytes())
            self.assertEqual(Path(ossh.local_toolchain(environ={})["tar"]).parent, dest)
            self.assertIn("ok (sha256", out.getvalue())
            # a tar that does not match its .sha256 is refused, nothing replaced
            (source / (offload.toolchain_name() + ".tar.gz")).write_bytes(b"bad")
            code = run_study.main(["--offload-install-artifacts", str(source)])
            self.assertEqual(code, 2)
            self.assertIn("does not verify", out.getvalue())
            self.assertNotEqual((dest / (offload.toolchain_name() + ".tar.gz")).read_bytes(),
                                b"bad")
            code = run_study.main(["--offload-install-artifacts", str(self.tmp / "none")])
            self.assertEqual(code, 2)


# ------------------------------------------------------------------ package
class TestPackageFields(TempCase):
    def test_job_json_asks_for_the_slim_image_and_the_toolchain(self):
        study = copy_study(self.tmp / "study")
        built = offload.build_package(study, ["pilot"], {"mesh": {"size": 8.0, "order": 1}},
                                      out_dir=self.tmp / "out", token="tokp")
        job = built["job"]
        self.assertEqual(job["runner_image"], "optifem-runner:0.2.1")
        self.assertEqual(job["toolchain"], {"id": TID, "name": "optifem-toolchain-" + TID,
                                            "mount": "/opt/toolchain", "read_only": True})
        self.assertEqual(job["expected_toolchain"],
                         {"freecad": "1.1.4", "gmsh": "4.13.1", "ccx": "2.21"})
        import zipfile
        with zipfile.ZipFile(built["path"]) as archive:
            readme = archive.read("README.txt").decode()
        self.assertIn("/opt/toolchain:ro", readme)
        self.assertIn("verify-toolchain --full", readme)
        self.assertTrue(offload.image_needs_toolchain("optifem-runner:0.2.0"))
        self.assertFalse(offload.image_needs_toolchain("optifem-runner:0.1.1"))


# ------------------------------------------------------------------ GUI line
class TestConnectionLine(unittest.TestCase):
    def pre(self, image, toolchain, **extra):
        pre = {"host": "user@solver-host", "cores": 12, "mem_total_bytes": 31 * 1024 ** 3,
               "mem_available_bytes": 19 * 1024 ** 3, "dir_free_bytes": 113 * 1024 ** 3,
               "image": image, "toolchain": toolchain, "warnings": [], "reasons": []}
        pre.update(extra)
        return ossh.preflight_line(pre)

    def test_lines(self):
        dot = chr(0xB7)
        up_image = {"decision": "upload", "tar_bytes": 300 * 1024 ** 2}
        up_tc = {"decision": "setup", "tar_bytes": int(1.1 * 1024 ** 3)}
        line = self.pre(up_image, up_tc)
        self.assertTrue(line.startswith("user@solver-host: 12 cores, 31.0 GB RAM "
                                        "(19.0 GB free), 113.0 GB free; "), line)
        self.assertTrue(line.endswith("Will upload image 300.0 MB and toolchain 1.1 GB once"),
                        line)
        self.assertTrue(self.pre({"decision": "present"}, {"decision": "ready"})
                        .endswith("; Image ready %s toolchain ready" % dot))
        self.assertTrue(self.pre({"decision": "present"}, up_tc)
                        .endswith("; Will upload toolchain 1.1 GB once %s image ready" % dot))
        self.assertIn("Will unpack toolchain once (tar already there)",
                      self.pre({"decision": "present"},
                               dict(up_tc, remote_tar_bytes=up_tc["tar_bytes"])))
        self.assertIn("WARNING: not enough space to load the image",
                      self.pre(up_image, {"decision": "ready"},
                               warnings=["image load would be refused: x"]))
        self.assertEqual(self.pre(up_image, up_tc, reasons=["Docker is not installed"]),
                         "Docker is not installed")

    def test_gui_tooltip_names_the_toolchain(self):
        from tests.unit.test_offload_gui import _qt_available
        if not _qt_available():
            self.skipTest("PySide not available")
        from OptiFEM.gui import run_widget
        shown = {}

        class Fake:
            last_offload_test = None

            def _set_offload_test(self, text, tip=""):
                shown.update(text=text, tip=tip)
                return text
        result = {"ok": True, "line": "user@solver-host: 12 cores; Image ready %s "
                  "toolchain ready" % chr(0xB7),
                  "image": {"text": "image optifem-runner:0.2.0 present"},
                  "toolchain": {"text": "toolchain %s ready" % TID,
                                "dir": "/data/optifem/toolchain/" + TID}}
        run_widget._RunWidget._apply_test_result(Fake(), result)
        self.assertIn("toolchain ready", shown["text"])
        self.assertIn("toolchain %s ready (/data/optifem/toolchain/%s)" % (TID, TID),
                      shown["tip"])


if __name__ == "__main__":
    unittest.main()
