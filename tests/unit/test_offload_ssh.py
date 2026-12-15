"""T-240 (F-04): offload over SSH with a fake ssh/scp transport (no network,
no Docker, no solve): input checks and quoting, preflight messages, image
decision and resumable upload, launch command, offload.json, the poller's
progress mirror, Stop, re-attach after a network drop, finished while
detached, a vanished container, the CLI and the offload agent."""

import hashlib
import io
import json
import os
import shlex
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import offload, offload_ssh as ossh  # noqa: E402
from OptiFEM.cli import run_study  # noqa: E402
from tests.unit.test_offload import RunnerCase, TempCase, copy_study, SETTINGS  # noqa: E402

REMOTE = "/remote/optifem"
GIB = 1024 ** 3


def sha(data):
    return hashlib.sha256(data).hexdigest()


class FakeRemote:
    """A remote host: files below REMOTE map to a local folder; docker and the
    status script are simulated. handler(argv, stdin) -> (rc, out, err)."""

    def __init__(self, root, cores=12, mem_kb=20 * 1024 * 1024, dir_free_kb=100 * 1024 ** 2,
                 docker="29.3.0", docker_err=None, root_free_kb=50 * 1024 ** 2,
                 image_id=None, dir_ok=True):
        self.root = Path(root)
        self.cores = cores
        self.mem_kb = mem_kb
        self.dir_free_kb = dir_free_kb
        self.docker = docker
        self.docker_err = docker_err
        self.root_free_kb = root_free_kb
        self.image_id = image_id
        self.dir_ok = dir_ok
        self.container = "missing"
        self.exit_code = -1
        self.ssh_error = None
        self.commands = []
        self.runs = []
        self.stops = []
        self.removed = []
        self.loads = []
        self.uploads = []
        self.on_status = None
        self.loaded_id = "sha256:new"
        self.upload_locked = False
        # T-241: the toolchain folder (verified|absent|damaged|partial|foreign)
        self.toolchain = "verified"
        self.toolchain_id = offload.TOOLCHAIN_ID

    def local(self, remote):
        assert remote.startswith(REMOTE), remote
        return self.root / remote[len(REMOTE):].lstrip("/")

    # -- the handler
    def __call__(self, argv, stdin):
        if argv[0] == "scp":
            return self.scp(argv)
        assert argv[0] == "ssh" and "BatchMode=yes" in argv and "--" in argv, argv
        command = argv[argv.index("--") + 2]
        self.commands.append(command)
        if self.ssh_error:
            return 255, "", self.ssh_error
        words = shlex.split(command)
        if words == ["true"]:
            return 0, "", ""
        if words[:2] == ["sh", "-c"]:
            return self.script(words[2])
        if words[:2] == ["if", "command"] and "flock" in words:
            if self.upload_locked:
                return 75, "", ""
            inner = words[words.index("sh") + 2]
            words = ["cat", ">>" if ">>" in inner else ">", words[words.index("sh") + 3]
                     .rstrip(";")]
        if words[0] == "cat" and words[1] in (">", ">>"):
            path = self.local(words[2])
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(str(path), "ab" if words[1] == ">>" else "wb") as handle:
                handle.write(stdin or b"")
            self.uploads.append((words[2], words[1], len(stdin or b"")))
            return 0, "", ""
        if words[0] == "sha256sum":
            path = self.local(words[1])
            if not path.is_file():
                return 1, "", "no such file"
            return 0, "%s  %s\n" % (sha(path.read_bytes()), words[1]), ""
        if words[:2] == ["mv", "-f"]:
            os.replace(str(self.local(words[2])), str(self.local(words[3])))
            return 0, "", ""
        if words[:2] == ["rm", "-f"]:
            path = self.local(words[2])
            if path.exists():
                path.unlink()
            return 0, "", ""
        if words[0] == "docker":
            return self.docker_cmd(words)
        return 127, "", "unknown command %s" % command

    def scp(self, argv):
        source, target = argv[-2], argv[-1]
        if ":" in target and not target.startswith("/"):
            remote = target.split(":", 1)[1]
            dest = self.local(remote)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, str(dest))
            return 0, "", ""
        remote = source.split(":", 1)[1]
        path = self.local(remote)
        if not path.is_file():
            return 1, "", "scp: %s: No such file or directory" % remote
        shutil.copyfile(str(path), target)
        return 0, "", ""

    def script(self, script):
        if "echo NPROC" in script:
            lines = ["OK=1", "NPROC=%d" % self.cores, "MEMTOTAL_KB=%d" % (32 * 1024 ** 2),
                     "MEMAVAIL_KB=%d" % self.mem_kb, "REMOTE_UID=1000", "REMOTE_GID=1000",
                     "HOSTNAME=box", "DIR_OK=%d" % int(self.dir_ok),
                     "DIR_FREE_KB=%d" % self.dir_free_kb]
            if self.docker == "missing":
                lines.append("DOCKER=missing")
            elif self.docker_err:
                lines += ["DOCKER=error", "DOCKER_ERR=%s" % self.docker_err]
            else:
                lines += ["DOCKER=%s" % self.docker, "DOCKER_ROOT=/var/lib/docker",
                          "DOCKER_ROOT_FREE_KB=%d" % self.root_free_kb,
                          "IMAGE_ID=%s" % (self.image_id or "")]
            lines += self.toolchain_keys(script)
            return 0, "\n".join(lines) + "\n", ""
        if "echo SIZE" in script or "echo PART" in script:
            path = shlex.split(script.split(";")[0].split("=", 1)[1])[0]
            local = self.local(path)
            out = []
            if local.is_file():
                out.append("SIZE=%d" % local.stat().st_size)
            part = Path(str(local) + ".part")
            if part.is_file():
                out.append("PART=%d" % part.stat().st_size)
            return 0, "\n".join(out + ["OK=1"]) + "\n", ""
        if "MemAvailable" in script and "NPROC" not in script:
            return 0, "MEMAVAIL_KB=%d\n" % self.mem_kb, ""
        if ossh.STATUS_MARK in script:
            if self.on_status:
                self.on_status(self)
            return 0, self.status_output(script), ""
        return 127, "", "unknown script"

    def toolchain_keys(self, script):
        """Preflight keys of the toolchain folder (the state attribute, or the
        real folder under the fake remote once a setup has run)."""
        if "TC=" not in script:
            return []
        tc = shlex.split([line for line in script.splitlines()
                          if line.startswith("TC=")][0][3:])[0]
        lines = []
        tt = shlex.split([line for line in script.splitlines()
                          if line.startswith("TT=")][0][3:])[0]
        if self.local(tt).is_file():
            lines.append("TC_TAR_BYTES=%d" % self.local(tt).stat().st_size)
        folder = self.local(tc)
        if folder.is_dir():
            info = json.loads((folder / "TOOLCHAIN.json").read_text())
            manifest = sha((folder / "MANIFEST.sha256").read_bytes())
            lines += ["TC_DIR=1", "TC_ID=%s" % info["id"],
                      "TC_JSON_MANIFEST=%s" % info["manifest_sha256"],
                      "TC_MANIFEST=%s" % manifest]
            mark = Path(str(folder) + ".verified")
            if mark.is_file():
                lines.append("TC_MARK=%s" % mark.read_text().strip())
            return lines
        if self.toolchain == "verified":
            lines += ["TC_DIR=1", "TC_ID=%s" % self.toolchain_id, "TC_JSON_MANIFEST=m",
                      "TC_MANIFEST=m", "TC_MARK=m"]
        elif self.toolchain == "damaged":
            lines += ["TC_DIR=1", "TC_ID=%s" % self.toolchain_id, "TC_JSON_MANIFEST=m",
                      "TC_MANIFEST=x"]
        elif self.toolchain == "foreign":
            lines += ["TC_DIR=1", "TC_ID=fc0-old", "TC_JSON_MANIFEST=m", "TC_MANIFEST=m",
                      "TC_MARK=m"]
        elif self.toolchain == "partial":
            lines += ["TC_PARTIAL=1"]
        return lines

    def status_output(self, script):
        workdir = [line for line in script.splitlines() if line.startswith("W=")][0]
        workdir = shlex.split(workdir[2:])[0]
        local = self.local(workdir)
        out = ["NOW=%f" % (1000.0 + 0), "CONTAINER=%s %d" % (self.container, self.exit_code),
               "%s STATE" % ossh.STATUS_MARK]
        state = local / "offload" / "state.json"
        if state.is_file():
            out.append(state.read_text())
        out.append("%s END" % ossh.STATUS_MARK)
        for path in sorted(local.glob("work/**/campaign/progress.json")):
            out += ["%s PROGRESS %s" % (ossh.STATUS_MARK, path), path.read_text(),
                    "%s END" % ossh.STATUS_MARK]
        out += ["%s LOG" % ossh.STATUS_MARK]
        log = local / "offload" / "run.log"
        if log.is_file():
            offset = int(script.split("tail -n +")[1].split()[0]) - 1
            out += log.read_text().splitlines()[offset:]
        out.append("%s END" % ossh.STATUS_MARK)
        return "\n".join(out) + "\n"

    def docker_cmd(self, words):
        if words[1] == "run":
            self.runs.append(words)
            self.container = "running"
            self.exit_code = 0
            return 0, "c0ffee" * 10 + "\n", ""
        if words[1] == "exec":
            self.stops.append(words)
            return (0, "stop requested\n", "") if self.container == "running" else \
                (1, "", "container is not running")
        if words[1] == "rm":
            self.removed.append(words[2])
            self.container = "missing"
            return 0, words[2] + "\n", ""
        if words[1] == "load":
            self.loads.append(words)
            self.image_id = self.loaded_id
            return 0, "Loaded image\n", ""
        if words[1:3] == ["image", "inspect"]:
            return (0, "%s\n" % self.image_id, "") if self.image_id else (1, "", "no such image")
        return 127, "", "unknown docker command"


class FakeTransport(ossh.Transport):
    def __init__(self, remote, host="user@box"):
        super().__init__(host)
        self.remote = remote

    def _exec(self, argv, timeout=None, stdin=None):
        data = stdin.read() if stdin is not None else None
        return self.remote(list(argv), data)


def write_tar(folder, version="0.1.1", image_id="sha256:new", size=6 * GIB,
              payload=b"T" * 5000):
    folder.mkdir(parents=True, exist_ok=True)
    tar = folder / ("optifem-runner-%s.tar.gz" % version)
    tar.write_bytes(payload)
    (folder / (tar.name + ".sha256")).write_text("%s  %s\n" % (sha(payload), tar.name))
    (folder / ("optifem-runner-%s.versions.txt" % version)).write_text(
        "image: optifem-runner:%s\nimage_id: %s\nimage_size_bytes: %d\n"
        % (version, image_id, size))
    return tar


# ------------------------------------------------------------------ input
class TestInput(unittest.TestCase):
    def test_hosts(self):
        for good in ("solver-host", "user@solver-host", "box.lan", "u_1@10.0.0.2"):
            self.assertEqual(ossh.validate_host(good), good)
        for bad in ("", "-oProxyCommand=touch /tmp/x", "host; rm -rf /", "a b", "$(id)",
                    "`id`", "h|x", "h&x", "u@h@x", "h\nx", "h'x", "h>x"):
            with self.assertRaises(ossh.SSHError) as ctx:
                ossh.validate_host(bad)
            self.assertEqual(ctx.exception.kind, "input")

    def test_remote_dirs(self):
        self.assertEqual(ossh.validate_remote_dir("/mnt/big/optifem/"), "/mnt/big/optifem")
        for bad in ("", "relative/x", "/mnt/../etc", "/mnt/a b", "/mnt/$(id)", "/mnt;ls",
                    "/", "/mnt/`x`", "/mnt/x\ny"):
            with self.assertRaises(ossh.SSHError):
                ossh.validate_remote_dir(bad)

    def test_names_and_tags(self):
        ossh.validate_name("optifem-t240-20261118-1")
        ossh.validate_tag("optifem-runner:0.1.1")
        for bad in ("-x", "a;b", "a b"):
            with self.assertRaises(ossh.SSHError):
                ossh.validate_name(bad)
        with self.assertRaises(ossh.SSHError):
            ossh.validate_tag("optifem-runner:0.1.1;rm")

    def test_ssh_argv_and_quoting(self):
        transport = ossh.Transport("user@box")
        argv = transport.ssh_argv("true")
        self.assertEqual(argv[0], "ssh")
        self.assertIn("BatchMode=yes", argv)
        self.assertIn("ConnectTimeout=10", argv)
        self.assertEqual(argv[-3:], ["--", "user@box", "true"])
        text = ossh.quote_argv(["sha256sum", "/remote/a b;rm -rf /"])
        self.assertEqual(shlex.split(text), ["sha256sum", "/remote/a b;rm -rf /"])
        script = ossh.preflight_script("/remote/optifem", "optifem-runner:0.1.1")
        self.assertIn("R=/remote/optifem", script)
        with self.assertRaises(ossh.SSHError):
            ossh.preflight_script(ossh.validate_remote_dir("/x;y"), "t:1")


# ------------------------------------------------------------------ preflight
class SSHCase(TempCase):
    def setUp(self):
        super().setUp()
        self.remote = FakeRemote(self.tmp / "remote")
        self.transport = FakeTransport(self.remote)
        self.tars = self.tmp / "dist"
        self.tar = write_tar(self.tars)
        self.local = ossh.local_image("optifem-runner:0.1.1", self.tar)

    def pre(self, **kwargs):
        return ossh.preflight(self.transport, REMOTE, "optifem-runner:0.1.1",
                              self.local, **kwargs)


class TestPreflight(SSHCase):
    def test_ok_line(self):
        pre = self.pre()
        self.assertTrue(pre["ok"], pre["reasons"])
        self.assertEqual((pre["cores"], pre["uid"], pre["gid"]), (12, 1000, 1000))
        self.assertEqual(pre["image"]["decision"], "upload")
        self.assertIn("user@box: 12 cores", pre["line"])
        self.assertIn("Will upload image", pre["line"])  # T-241 wording
        self.assertEqual(pre["warnings"], [])

    def test_ssh_failures_explain_what_to_do(self):
        for err, kind, words in (
                ("user@box: Permission denied (publickey).", "auth", "without a password"),
                ("ssh: Could not resolve hostname box: Name or service not known", "route",
                 "cannot reach"),
                ("ssh: connect to host box port 22: Connection timed out", "route",
                 "cannot reach"),
                ("Host key verification failed.", "hostkey", "accept it")):
            self.remote.ssh_error = err
            with self.assertRaises(ossh.SSHError) as ctx:
                self.pre()
            self.assertEqual(ctx.exception.kind, kind)
            self.assertIn(words, str(ctx.exception))
            self.assertIn("ssh user@box", str(ctx.exception))

    def test_docker_missing_permission_disk_dir(self):
        self.remote.docker = "missing"
        pre = self.pre()
        self.assertFalse(pre["ok"])
        self.assertEqual(pre["kinds"], ["docker-missing"])
        self.assertIn("Docker is not installed", pre["line"])
        self.remote.docker = "29"
        self.remote.docker_err = ("permission denied while trying to connect to the "
                                  "Docker daemon socket at unix:///var/run/docker.sock")
        pre = self.pre()
        self.assertEqual(pre["kinds"], ["docker-permission"])
        self.assertIn("docker group", pre["line"])
        self.remote.docker_err = None
        self.remote.dir_free_kb = 1024
        job = {"stages": [{"stage": "optimize", "args": ["--optimize-samples", "24"]}]}
        pre = self.pre(job=job, package_bytes=500000)
        self.assertEqual(pre["kinds"], ["disk"])
        self.assertIn("disk full", pre["line"])
        self.remote.dir_free_kb = 100 * 1024 ** 2
        self.remote.dir_ok = False
        self.assertEqual(self.pre()["kinds"], ["dir"])

    def test_load_space_warning(self):
        self.remote.root_free_kb = 4 * 1024 ** 2
        pre = self.pre()
        self.assertTrue(pre["ok"])
        self.assertIn("not enough space to load", pre["line"])
        self.assertIn("needs 8.0 GB", pre["warnings"][0])  # T-241: image + 2 GB


# ------------------------------------------------------------------ image
class TestImage(SSHCase):
    def test_decisions(self):
        self.assertEqual(ossh.decide_image("sha256:new", self.local)[0], "present")
        self.assertEqual(ossh.decide_image("sha256:old", self.local)[0], "upload")
        self.assertEqual(ossh.decide_image(None, self.local)[0], "upload")
        self.assertEqual(ossh.decide_image("sha256:x", dict(self.local, image_id=None))[0],
                         "present")
        missing = ossh.local_image("optifem-runner:9.9.9", environ={
            "OPTIFEM_RUNNER_DIR": str(self.tmp / "none")})
        self.assertIsNone(missing["tar"])
        self.assertEqual(ossh.decide_image(None, missing)[0], "missing")
        self.assertEqual(ossh.decide_image("sha256:old", dict(self.local, tar=None))[0],
                         "missing")

    def test_local_image_reads_versions_and_sha(self):
        self.assertEqual(self.local["image_id"], "sha256:new")
        self.assertEqual(self.local["image_size_bytes"], 6 * GIB)
        self.assertEqual(self.local["tar_sha256"], sha(b"T" * 5000))
        found = ossh.local_image("optifem-runner:0.1.1",
                                 environ={"OPTIFEM_RUNNER_DIR": str(self.tars)})
        self.assertEqual(found["tar"], str(self.tar))

    def test_upload_and_load(self):
        pre = self.pre()
        outcome = ossh.ensure_image(self.transport, pre, self.local)
        self.assertTrue(outcome["loaded"])
        self.assertEqual(outcome["upload"]["action"], "uploaded")
        self.assertEqual(self.remote.local(REMOTE + "/images/" + self.tar.name).read_bytes(),
                         self.tar.read_bytes())
        self.assertEqual(self.remote.loads[0][:3], ["docker", "load", "-i"])
        # same sha already there: skipped, not sent again
        self.remote.image_id = "sha256:old"
        pre = self.pre()
        before = len(self.remote.uploads)
        outcome = ossh.ensure_image(self.transport, pre, self.local)
        self.assertEqual(outcome["upload"]["action"], "skipped")
        self.assertEqual(len(self.remote.uploads), before)
        # present: nothing at all
        pre = self.pre()
        self.assertEqual(ossh.ensure_image(self.transport, pre, self.local)["decision"],
                         "present")

    def test_resumes_a_partial_upload(self):
        part = self.remote.local(REMOTE + "/images/" + self.tar.name + ".part")
        part.parent.mkdir(parents=True)
        part.write_bytes(b"T" * 1200)
        result = ossh.upload_resumable(self.transport, self.tar,
                                       REMOTE + "/images/" + self.tar.name)
        self.assertEqual(result, {"action": "resumed", "bytes": 3800, "offset": 1200})
        self.assertEqual(self.remote.uploads[-1][1:], (">>", 3800))

    def test_a_part_that_is_not_a_prefix_restarts_from_zero(self):
        part = self.remote.local(REMOTE + "/images/" + self.tar.name + ".part")
        part.parent.mkdir(parents=True)
        part.write_bytes(b"X" * 1200)  # interleaved / foreign bytes
        result = ossh.upload_resumable(self.transport, self.tar,
                                       REMOTE + "/images/" + self.tar.name)
        self.assertEqual(result, {"action": "uploaded", "bytes": 5000, "offset": 0})
        self.assertEqual(self.remote.uploads[-1][1:], (">", 5000))
        self.assertEqual(self.remote.local(REMOTE + "/images/" + self.tar.name)
                         .read_bytes(), self.tar.read_bytes())

    def test_a_writer_still_holding_the_lock_is_reported(self):
        self.remote.upload_locked = True
        with self.assertRaises(ossh.SSHError) as ctx:
            ossh.upload_resumable(self.transport, self.tar,
                                  REMOTE + "/images/" + self.tar.name)
        self.assertEqual(ctx.exception.kind, "busy")
        self.assertIn("still writing", str(ctx.exception))

    def test_bad_upload_is_refused(self):
        part = self.remote.local(REMOTE + "/images/" + self.tar.name + ".part")
        part.parent.mkdir(parents=True)
        part.write_bytes(b"T" * 1200)  # a good prefix, but the write corrupts
        real = self.remote.__call__

        def corrupting(argv, stdin):
            return real(argv, stdin.replace(b"T", b"Z", 1) if stdin else stdin)
        self.transport.remote = corrupting
        with self.assertRaises(ossh.SSHError) as ctx:
            ossh.upload_resumable(self.transport, self.tar,
                                  REMOTE + "/images/" + self.tar.name)
        self.assertIn("did not verify", str(ctx.exception))
        self.assertFalse(part.exists())

    def test_load_refused_before_upload_when_docker_root_is_full(self):
        self.remote.root_free_kb = 4 * 1024 ** 2
        pre = self.pre()
        with self.assertRaises(ossh.SSHError) as ctx:
            ossh.ensure_image(self.transport, pre, self.local)
        self.assertEqual(ctx.exception.kind, "disk")
        self.assertIn("image load refused", str(ctx.exception))
        self.assertIn("/var/lib/docker", str(ctx.exception))
        self.assertEqual(self.remote.uploads, [])
        self.assertEqual(self.remote.loads, [])
        # upload only: the tar goes to images/, nothing is loaded
        outcome = ossh.ensure_image(self.transport, pre, self.local, upload_only=True)
        self.assertEqual(outcome["upload"]["action"], "uploaded")
        self.assertTrue(outcome["load_refused"])
        self.assertEqual(self.remote.loads, [])


# ------------------------------------------------------------------ launch
class TestLaunch(SSHCase):
    def test_memory_limit(self):
        self.assertEqual(ossh.memory_limit(20 * GIB), "18g")
        self.assertEqual(ossh.memory_limit(5 * GIB), "4g")
        with self.assertRaises(ossh.SSHError):
            ossh.memory_limit(2 * GIB)

    def test_launch_command_and_record(self):
        study, built = self.package()
        folder = self.tmp / "local"
        record = ossh.new_record("user@box", REMOTE, "tok1", study, folder,
                                 prefix="optifem-t240-", local=self.local)
        ossh.write_record(folder, record)
        pre = self.pre()
        ossh.launch(self.transport, record, built["path"], pre, folder)
        argv = self.remote.runs[0]
        self.assertEqual(argv[:4], ["docker", "run", "-d", "--name"])
        self.assertEqual(argv[4], "optifem-t240-tok1")
        self.assertEqual(argv[argv.index("--user") + 1], "1000:1000")
        self.assertEqual(argv[argv.index("--memory") + 1], "18g")
        self.assertEqual(argv[argv.index("-v") + 1], REMOTE + ":/data")
        self.assertIn(offload.runner_image(), argv)  # T-241: slim image (0.2.1, T-256)
        self.assertEqual(argv[-4:], ["run", "/data/jobs/" + Path(built["path"]).name,
                                     "--workdir", "/data/runs/tok1"])
        self.assertNotIn("--rm", argv)
        self.assertNotIn("--allow-memory-overcommit", argv)
        uploaded = self.remote.local(REMOTE + "/jobs/" + Path(built["path"]).name)
        self.assertEqual(uploaded.read_bytes(), Path(built["path"]).read_bytes())
        saved = ossh.read_record(folder)
        self.assertEqual(saved["state"], "launched")
        self.assertEqual(saved["container"], "optifem-t240-tok1")
        self.assertEqual(saved["package"]["sha256"], built["sha256"])
        self.assertEqual(saved["remote_workdir"], REMOTE + "/runs/tok1")
        self.assertEqual(saved["image"]["id"], "sha256:new")
        self.assertEqual(saved["events"][-1]["event"], "launched")
        resume = ossh.docker_run_argv(saved, "8g", resume=True)
        self.assertEqual(resume[-3:], ["resume", "--workdir", "/data/runs/tok1"])

    def test_record_roundtrip_and_status_text(self):
        folder = self.tmp / "rec"
        record = ossh.new_record("user@box", REMOTE, "tok9", None, folder)
        self.assertEqual(record["container"], "optifem-tok9")
        ossh.event(record, "x", {"a": 1})
        ossh.write_record(folder, record)
        again = ossh.read_record(folder)
        self.assertEqual(again["token"], "tok9")
        self.assertEqual(again["events"][0]["event"], "x")
        self.assertIsNone(ossh.read_record(self.tmp / "nothing"))
        again.update(state="running", progress={"phase": "doe", "done": 2, "total": 6})
        self.assertEqual(ossh.status_text(again), "Running on user@box (doe 2/6)")
        again["connection"] = "lost"
        self.assertIn("connection lost", ossh.status_text(again))


# ------------------------------------------------------------------ poller
class AttachCase(RunnerCase):
    """A real job folder (T-239 runner with a simulated stage) under the fake
    remote; the poller follows it through the fake transport."""

    def setUp(self):
        super().setUp()
        self.remote = FakeRemote(self.tmp / "remote")
        self.transport = FakeTransport(self.remote)
        self.job_dir = self.tmp / "remote" / "runs" / "tok1"
        self.folder = self.tmp / "study" / "run" / "offload-tok1"
        self.record = ossh.new_record("user@box", REMOTE, "tok1", self.study, self.folder)
        self.record.update(state="running", uid=1000, gid=1000,
                           package={"name": Path(self.built["path"]).name})
        ossh.write_record(self.folder, self.record)
        self.lines = []
        self.stages = []

    def attacher(self, **kwargs):
        def on_stage(stage):
            self.stages.append(stage)
            return "local-%s" % stage
        return ossh.Attacher(self.transport, self.folder, on_stage=on_stage,
                             on_line=self.lines.append, sleep=lambda _s: None,
                             study_path=self.study, **kwargs)

    def finish_job(self, launcher=None):
        runner, state = self.start(launcher or self.simulate)
        runner.run_plan(state)
        self.remote.container = "exited"
        self.remote.exit_code = 0


def progress_payload(root, store, done, total, state="running", stage="optimize",
                     phase="doe", now=990.0):
    return {"schema": "optifem/progress/v1", "stage": stage, "phase": phase,
            "store": store, "root": root, "token": "remote-token", "pid": 77,
            "boot_id": "remote-boot", "mesh": {"size": 8.0, "order": 1}, "workers": 3,
            "plan": [{"id": "doe", "phase": "doe", "total": total, "workers": 3,
                      "scale": 1.0}], "plan_id": "doe",
            "total": total, "done": done, "failed": 0, "skipped": 0,
            "running": 1, "pending": total - done - 1, "reused": 0, "state": state,
            "sample_times": [30.0, 32.0, 31.0], "started_epoch": now - 100,
            "updated_epoch": now, "heartbeat_mono": 5.0, "last_event_mono": 5.0,
            "running_mono": [4.0], "hashes": ["a", "b"]}


class TestMirror(AttachCase):
    def test_remote_progress_drives_the_local_status(self):
        work = self.job_dir / "work"
        state = {"state": "running", "stages": [
            {"stage": "pilot", "run_dir": "pilot-tok1", "state": "done"},
            {"stage": "optimize", "run_dir": ".", "state": "running"}]}
        (self.job_dir / "offload").mkdir(parents=True)
        (self.job_dir / "offload" / "state.json").write_text(json.dumps(state))
        (self.job_dir / "offload" / "run.log").write_text("line one\nline two\n")
        doe = work / "doe" / "campaign"
        doe.mkdir(parents=True)
        (doe / "progress.json").write_text(json.dumps(progress_payload(
            "/data/runs/tok1/work", "/data/runs/tok1/work/doe", 3, 6)))
        pilot = work / "pilot-tok1" / "campaign"
        pilot.mkdir(parents=True)
        (pilot / "progress.json").write_text(json.dumps(progress_payload(
            "/data/runs/tok1/work/pilot-tok1", "/data/runs/tok1/work/pilot-tok1", 1, 1,
            state="finished", stage="campaign", phase="campaign")))
        self.remote.container = "running"
        status = ossh.remote_status(self.transport, self.record)
        self.assertEqual(status["container"]["status"], "running")
        self.assertEqual(len(status["progress"]), 2)
        self.assertEqual(status["log"], ["line one", "line two"])
        run_study._record_stage(self.folder, "optimize", ["--offload-attach"])
        token = run_study._STAGE["token"]
        summary = ossh.mirror_progress(status, self.record, self.folder, token, os.getpid(),
                                       now=5000.0)
        self.assertEqual(summary["stage"], "optimize")
        self.assertEqual((summary["done"], summary["total"]), (3, 6))
        mirrored = json.loads((self.folder / "doe" / "campaign" / "progress.json")
                              .read_text())
        self.assertEqual(mirrored["root"], str(self.folder))
        self.assertEqual(mirrored["token"], token)
        self.assertEqual(mirrored["pid"], os.getpid())
        self.assertEqual(mirrored["updated_epoch"], 4990.0)  # shifted to local clock
        self.assertIsNone(mirrored["boot_id"])
        self.assertFalse((self.folder / "pilot-tok1").exists())  # not the current stage
        # run_study --status reads the mirror like a local optimize
        with mock.patch.object(run_study.time, "time", return_value=5001.0):
            payload = run_study._status_payload(self.folder)
        self.assertEqual(payload["state"], "running")
        self.assertEqual((payload["done"], payload["total"]), (3, 6))
        self.assertIsNotNone(payload["eta_s"])
        self.assertEqual(payload["workers"], 3)


class TestAttach(AttachCase):
    def test_finished_while_detached_is_fetched_and_imported(self):
        self.finish_job()
        code, record = self.attacher().run()
        self.assertEqual(code, 0, self.lines)
        dest = self.study.parent / "run-offload-tok1"
        self.assertEqual(record["state"], "imported")
        self.assertEqual(Path(record["imported"]["dest"]), dest.resolve())
        self.assertTrue((dest / "optimization.json").is_file())
        self.assertTrue(Path(record["result"]["zip"]).is_file())
        self.assertEqual(self.remote.removed, ["optifem-tok1"])
        self.assertTrue(self.job_dir.is_dir())  # the remote workdir is kept
        self.assertIn("remote: optifem-job:", (self.folder / "run.log").read_text())
        self.assertEqual(ossh.read_record(self.folder)["state"], "imported")

    def test_progress_then_completion(self):
        polls = {"n": 0}

        def on_status(remote):
            polls["n"] += 1
            if polls["n"] == 1:
                (self.job_dir / "offload").mkdir(parents=True, exist_ok=True)
                (self.job_dir / "offload" / "state.json").write_text(json.dumps(
                    {"state": "running", "stages": [{"stage": "pilot",
                                                     "run_dir": "pilot-tok1",
                                                     "state": "running"}]}))
                remote.container = "running"
            elif polls["n"] == 2:
                shutil.rmtree(str(self.job_dir))
                self.finish_job()
        self.remote.on_status = on_status
        record = ossh.read_record(self.folder)
        record["state"] = "launched"
        ossh.write_record(self.folder, record)
        code, record = self.attacher().run()
        self.assertEqual(code, 0, self.lines)
        self.assertEqual(self.stages[0], "pilot")
        self.assertIn("running", [item["event"] for item in record["events"]])

    def test_stop_request_sends_stop_and_fetches_the_stopped_zip(self):
        def launcher(command, run_dir):
            if "--optimize" not in command:
                return self.simulate(command, run_dir)
            from tests.unit.test_offload import FakeProcess
            return FakeProcess(polls=1000)
        runner, state = self.start(launcher)
        polls = {"n": 0}

        def on_status(remote):
            polls["n"] += 1
            if polls["n"] == 1:
                remote.container = "running"
            elif remote.stops and remote.container == "running":
                runner.signalled = True
                runner.run_plan(state)
                remote.container = "exited"
                remote.exit_code = 3
        self.remote.on_status = on_status
        ossh.request_stop(self.folder)
        code, record = self.attacher().run()
        self.assertEqual(code, 3, self.lines)
        self.assertEqual(self.remote.stops[0][:3], ["docker", "exec", "optifem-tok1"])
        self.assertEqual(self.remote.stops[0][3:], ["optifem-job", "stop", "--workdir",
                                                    "/data/runs/tok1"])
        self.assertEqual(record["state"], "stopped")
        partial = record["partial_results"][0]
        self.assertTrue(Path(partial["zip"]).is_file())
        self.assertIn(".stopped-1.zip", partial["zip"])
        self.assertTrue(any("press Resume" in line for line in self.lines))
        self.assertEqual(self.remote.removed, [])

    def test_network_drop_then_reattach_without_a_new_container(self):
        (self.job_dir / "offload").mkdir(parents=True)
        (self.job_dir / "offload" / "state.json").write_text(json.dumps(
            {"state": "running", "stages": [{"stage": "optimize", "run_dir": ".",
                                             "state": "running"}]}))
        self.remote.container = "running"
        self.remote.ssh_error = "ssh: connect to host box port 22: No route to host"
        clock = {"t": 0.0}

        def sleep(seconds):
            clock["t"] += seconds
        attacher = ossh.Attacher(self.transport, self.folder, on_line=self.lines.append,
                                 sleep=sleep, clock=lambda: clock["t"], max_lost_s=100)
        code, record = attacher.run()
        self.assertEqual(code, 5)
        self.assertEqual(record["connection"], "lost")
        self.assertTrue(any("keeps running" in line for line in self.lines))
        self.assertEqual(self.remote.runs, [])  # never touched the container
        # the poller is gone (killed); Resume re-attaches to the running container
        self.remote.ssh_error = None
        outcome = ossh.resume_remote(self.transport, ossh.read_record(self.folder),
                                     self.folder)
        self.assertEqual(outcome, "attached")
        self.assertEqual(self.remote.runs, [])
        self.assertEqual(self.remote.removed, [])

    def test_resume_of_a_stopped_job_reruns_in_the_same_folder(self):
        (self.job_dir / "offload").mkdir(parents=True)
        (self.job_dir / "offload" / "state.json").write_text(json.dumps(
            {"state": "stopped", "stages": []}))
        self.remote.container = "exited"
        record = ossh.read_record(self.folder)
        ossh.request_stop(self.folder)
        outcome = ossh.resume_remote(self.transport, record, self.folder)
        self.assertEqual(outcome, "resumed")
        self.assertEqual(self.remote.removed, ["optifem-tok1"])
        argv = self.remote.runs[0]
        self.assertEqual(argv[-3:], ["resume", "--workdir", "/data/runs/tok1"])
        self.assertEqual(argv[argv.index("--name") + 1], "optifem-tok1")
        self.assertFalse(ossh.stop_requested(self.folder))
        self.assertEqual(ossh.read_record(self.folder)["state"], "running")

    def test_resume_when_finished_fetches(self):
        self.finish_job()
        record = ossh.read_record(self.folder)
        self.assertEqual(ossh.resume_remote(self.transport, record, self.folder), "finished")
        self.assertEqual(self.remote.runs, [])

    def test_vanished_container_says_so_and_offers_resume(self):
        (self.job_dir / "offload").mkdir(parents=True)
        (self.job_dir / "offload" / "state.json").write_text(json.dumps(
            {"state": "running", "stages": [{"stage": "optimize", "run_dir": ".",
                                             "state": "running"}]}))
        self.remote.container = "missing"
        code, record = self.attacher().run()
        self.assertEqual(code, 4)
        self.assertEqual(record["state"], "vanished")
        self.assertIn("is gone", record["reason"])
        self.assertIn("press Resume", record["reason"])

    def test_changed_study_refuses_the_import_but_keeps_the_zip(self):
        self.finish_job()
        study = json.loads(self.study.read_text())
        study["name"] = "changed"
        self.study.write_text(json.dumps(study))
        code, record = self.attacher().run()
        self.assertEqual(code, 2)
        self.assertEqual(record["state"], "fetched")
        self.assertIn("import refused", record["reason"])
        self.assertTrue(Path(record["result"]["zip"]).is_file())


# ------------------------------------------------------------------ CLI
class TestCli(AttachCase):
    def run_cli(self, argv):
        # The live modules (another suite may have re-imported them): the
        # fake transport must replace the Transport run_study will use.
        import importlib
        live_ssh = importlib.import_module("OptiFEM.core.offload_ssh")
        live_cli = importlib.import_module("OptiFEM.cli.run_study")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(live_ssh, "Transport", lambda host, **kw: self.transport), \
                mock.patch.object(ossh, "Transport", lambda host, **kw: self.transport), \
                redirect_stdout(out), redirect_stderr(err):
            code = live_cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_offload_test_line_and_refusals(self):
        # T-241: hermetic (it relied on a 0.1.1 tar in dist/offload): image there
        self.remote.image_id = "sha256:new"
        code, out, _err = self.run_cli(["--offload-test", "--host", "user@box",
                                        "--remote-dir", REMOTE])
        self.assertEqual(code, 0)
        self.assertIn("user@box: 12 cores", out)
        self.remote.docker = "missing"
        code, out, _err = self.run_cli(["--offload-test", "--host", "user@box",
                                        "--remote-dir", REMOTE])
        self.assertEqual(code, 2)
        self.assertIn("Docker is not installed", out)
        code, _out, err = self.run_cli(["--offload-test", "--host", "box;id",
                                        "--remote-dir", REMOTE])
        self.assertEqual(code, 2)
        self.assertIn("not allowed", err)

    def test_launch_follow_import_then_local_stages(self):
        tars = self.tmp / "dist2"
        write_tar(tars, image_id="sha256:new")
        self.remote.image_id = "sha256:new"
        study = copy_study(self.tmp / "s2")
        folder = self.tmp / "s2" / "run" / "offload-tok2"

        def on_status(remote):
            if not remote.runs:
                return
            job_dir = self.tmp / "remote" / "runs" / "tok2"
            if not (job_dir / "optifem-results-tok2.zip").is_file():
                # the remote container ran the package it was given
                package = remote.local(REMOTE + "/jobs/" + Path(
                    remote.runs[-1][-3]).name)
                self.job_dir = job_dir
                built = {"path": str(package), "sha256": offload.sha256_file(package),
                         "bytes": package.stat().st_size}
                self.built = built
                runner, state = self.start(self.simulate)
                runner.run_plan(state)
                remote.container = "exited"
        self.remote.on_status = on_status
        local_calls = []
        import importlib
        live_cli = importlib.import_module("OptiFEM.cli.run_study")
        local_meshes = []

        def fake_local(s, d, a, say, record=None):
            local_calls.append((s, d))
            local_meshes.append(live_cli._offload_local_mesh_argv(a, record, d))
            return 0
        with mock.patch.object(live_cli, "_offload_local_stages", fake_local):
            code, out, err = self.run_cli([
                "--study", str(study), "--workdir", str(folder), "--offload", "ssh",
                "--host", "user@box", "--remote-dir", REMOTE, "--offload-stages",
                "pilot,optimize", "--optimize-samples", "6", "--selection", "direct",
                "--offload-token", "tok2", "--offload-prefix", "optifem-t240-",
                "--offload-image-tar", str(tars / "optifem-runner-0.1.1.tar.gz"),
                "--mesh-size", "7.5", "--mesh-order", "1",
                "--export", "--report"])
        self.assertEqual(code, 0, out + err)
        record = ossh.read_record(folder)
        self.assertEqual(record["state"], "imported")
        self.assertEqual(record["container"], "optifem-t240-tok2")
        self.assertEqual(record["local_stages"], ["export", "report"])
        dest = study.parent / "run-offload-tok2"
        self.assertTrue(dest.is_dir())
        self.assertEqual(local_calls, [(str(study.resolve()), str(dest.resolve()))])
        # T-244 (G-133): the override is kept in offload.json and job.json and
        # handed to the local export/report.
        self.assertEqual(record["mesh_override"], {"size": 7.5, "order": 1})
        job = json.loads((dest / "offload" / "job.json").read_text())
        self.assertEqual(job["settings"]["mesh"], {"size": 7.5, "order": 1})
        self.assertEqual(local_meshes, [["--mesh-size", "7.5", "--mesh-order", "1"]])
        self.assertIn("; Image ready", out)  # T-241 wording
        self.assertEqual(self.remote.loads, [])
        self.assertFalse((folder / "campaign" / "exit.json").exists())
        # a second launch into the same folder is refused while it is active
        record["state"] = "running"
        ossh.write_record(folder, record)
        code, _out, err = self.run_cli([
            "--study", str(study), "--workdir", str(folder), "--offload", "ssh",
            "--host", "user@box", "--remote-dir", REMOTE])
        self.assertEqual(code, 2)
        self.assertIn("--offload-attach", err)

    def test_local_stages_run_export_then_report(self):
        calls = []
        args = mock.Mock(export=True, report=True, report_backend="auto")
        with mock.patch.object(run_study.subprocess, "call",
                               lambda argv, cwd=None: calls.append(argv) or 0), \
                mock.patch.object(run_study, "_inside_freecad", lambda: False):
            code = run_study._offload_local_stages("/s/study.json", "/s/run-offload-x",
                                                   args, lambda text: None)
        self.assertEqual(code, 0)
        self.assertEqual([argv[-1] if argv[-1] != "auto" else argv[-3] for argv in calls],
                         ["--export", "--report"])
        self.assertIn("/s/run-offload-x", calls[0])

    def local_stage_calls(self, args, record=None, dest="/s/run-offload-x"):
        calls, lines = [], []
        with mock.patch.object(run_study.subprocess, "call",
                               lambda argv, cwd=None: calls.append(argv) or 0), \
                mock.patch.object(run_study, "_inside_freecad", lambda: False):
            code = run_study._offload_local_stages("/s/study.json", dest, args,
                                                   lines.append, record=record)
        self.assertEqual(code, 0)
        return calls, lines

    def test_local_stages_repeat_the_job_mesh_override(self):
        # T-244 (G-133): offload.json mesh_override -> both local stages.
        args = mock.Mock(export=True, report=True, report_backend=None,
                         mesh_size=None, mesh_order=None)
        record = {"mesh_override": {"size": 7.5, "order": 1}}
        calls, lines = self.local_stage_calls(args, record)
        self.assertEqual(len(calls), 2)
        for argv, stage in zip(calls, ("--export", "--report")):
            self.assertIn(stage, argv)
            index = argv.index("--mesh-size")
            self.assertEqual(argv[index:index + 4],
                             ["--mesh-size", "7.5", "--mesh-order", "1"])
        self.assertTrue(any("mesh override" in line for line in lines))

    def test_local_stages_flags_given_now_win_over_the_record(self):
        args = mock.Mock(export=True, report=False, report_backend=None,
                         mesh_size=6.0, mesh_order=None)
        calls, _lines = self.local_stage_calls(
            args, {"mesh_override": {"size": 7.5, "order": 1}})
        argv = calls[0]
        self.assertEqual(argv[argv.index("--mesh-size") + 1], "6.0")
        self.assertEqual(argv[argv.index("--mesh-order") + 1], "1")

    def test_local_stages_read_an_older_record_from_job_json(self):
        dest = self.tmp / "run-offload-old"
        (dest / "offload").mkdir(parents=True)
        (dest / "offload" / "job.json").write_text(json.dumps(
            {"settings": {"mesh": {"size": 7.5, "order": None}}}))
        args = mock.Mock(export=False, report=True, report_backend=None,
                         mesh_size=None, mesh_order=None)
        calls, _lines = self.local_stage_calls(args, {"state": "imported"}, str(dest))
        argv = calls[0]
        self.assertEqual(argv[argv.index("--mesh-size") + 1], "7.5")
        self.assertNotIn("--mesh-order", argv)

    def test_local_stages_without_override_use_the_study_mesh(self):
        args = mock.Mock(export=True, report=True, report_backend=None,
                         mesh_size=None, mesh_order=None)
        calls, _lines = self.local_stage_calls(args, {"mesh_override": None})
        for argv in calls:
            self.assertNotIn("--mesh-size", argv)
            self.assertNotIn("--mesh-order", argv)

    def test_refused_launch_records_the_reason(self):
        self.remote.docker = "missing"
        study = copy_study(self.tmp / "s3")
        folder = self.tmp / "s3" / "off"
        code, _out, err = self.run_cli([
            "--study", str(study), "--workdir", str(folder), "--offload", "ssh",
            "--host", "user@box", "--remote-dir", REMOTE, "--offload-token", "tok3"])
        self.assertEqual(code, 2)
        self.assertIn("Docker is not installed", err)
        record = ossh.read_record(folder)
        self.assertEqual(record["state"], "refused")
        exit_record = json.loads((folder / "campaign" / "exit.json").read_text())
        self.assertEqual(exit_record["state"], "refused")

    def test_stop_and_status_commands(self):
        self.finish_job()
        code, out, _err = self.run_cli(["--workdir", str(self.folder), "--offload-status"])
        self.assertEqual(code, 0)
        self.assertIn("remote: container optifem-tok1 exited", out)
        code, out, err = self.run_cli(["--workdir", str(self.folder), "--offload-attach"])
        self.assertEqual(code, 0, out + err)
        code, out, _err = self.run_cli(["--workdir", str(self.tmp / "none"),
                                        "--offload-attach"])
        self.assertEqual(code, 2)


# ------------------------------------------------------------------ agent
class TestAgent(TempCase):
    def test_only_offload_commands_pass(self):
        ossh.check_agent_argv(["--workdir", "/x", "--offload-attach"])
        ossh.check_agent_argv(["--study", "/s", "--workdir", "/w", "--offload", "ssh",
                               "--host", "h", "--remote-dir", "/r"])
        for bad in ([], ["--workdir", "/x"], ["--offload-attach", "--allow-memory-overcommit"],
                    ["--offload-test", "--stub-script", "x"], ["--offload-attach", "a\nb"]):
            with self.assertRaises(ossh.SSHError):
                ossh.check_agent_argv(bad)

    def test_submit_without_agent_explains(self):
        with self.assertRaises(ossh.SSHError) as ctx:
            ossh.agent_submit(["--offload-test"], directory=self.tmp / "agent")
        self.assertIn("--offload-agent", str(ctx.exception))
        self.assertIn("snap", str(ctx.exception))

    def test_serve_launches_and_calls(self):
        directory = self.tmp / "agent"
        launched = []

        class Child:
            pid = 999

            def poll(self):
                return 0

        def launcher(argv, log):
            launched.append((argv, log))
            return Child()

        def caller(argv):
            return mock.Mock(returncode=0, stdout="line\n", stderr="")
        ossh.agent_serve(directory, once=True, launcher=launcher, caller=caller,
                         on_line=lambda text: None)
        self.assertTrue(ossh.agent_alive(directory)[0])
        requests = directory / "requests"
        (requests / "1-a.json").write_text(json.dumps(
            {"id": "1-a", "kind": "launch", "argv": ["--workdir", "/w", "--offload-attach"],
             "log": str(self.tmp / "run.log")}))
        (requests / "2-b.json").write_text(json.dumps(
            {"id": "2-b", "kind": "call", "argv": ["--offload-test", "--host", "h",
                                                   "--remote-dir", "/r", "--json"]}))
        (requests / "3-c.json").write_text(json.dumps(
            {"id": "3-c", "kind": "launch", "argv": ["--samples", "1"]}))
        ossh.agent_serve(directory, once=True, launcher=launcher, caller=caller,
                         on_line=lambda text: None)
        answers = {path.stem: json.loads(path.read_text())
                   for path in (directory / "responses").glob("*.json")}
        self.assertEqual(answers["1-a"]["pid"], 999)
        self.assertEqual(launched[0][0], ["--workdir", "/w", "--offload-attach"])
        self.assertEqual(answers["2-b"]["stdout"], "line\n")
        self.assertIn("not an offload command", answers["3-c"]["error"])
        self.assertEqual(list(requests.glob("*.json")), [])

    def test_submit_round_trip(self):
        directory = self.tmp / "agent"
        ossh.agent_serve(directory, once=True, on_line=lambda text: None,
                         launcher=lambda argv, log: mock.Mock(pid=5, poll=lambda: None))

        def sleep(_seconds):
            ossh.agent_serve(directory, once=True, on_line=lambda text: None,
                             launcher=lambda argv, log: mock.Mock(pid=5,
                                                                  poll=lambda: None))
        answer = ossh.agent_submit(["--workdir", "/w", "--offload-attach"],
                                   directory=directory, sleep=sleep, timeout=5)
        self.assertEqual(answer["pid"], 5)


if __name__ == "__main__":
    unittest.main()
