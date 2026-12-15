"""Offload over SSH (F-04, T-240): run a T-239 job package on a remote
Docker host and follow it from this machine.

Uses the system ``ssh``/``scp`` with the operator's own ssh config, keys and
agent (``BatchMode=yes``: a password is never typed, stored or prompted for).
Every remote command is one string built with ``shlex.quote``; the host and
the remote folder are validated first (no spaces or shell metacharacters).

Steps (core.offload builds the package; this module moves and follows it):

1. preflight: ``ssh -o BatchMode=yes -o ConnectTimeout=10 host true``, Docker
   present and usable, the remote folder writable with enough free space,
   remote cores/RAM/uid, and the runner image (present, missing, different).
2. image: when the remote image is missing or its id differs from the local
   versions file, the tar goes to ``<remote dir>/images/`` (resumable; skipped
   when the same sha256 is already there) and is ``docker load``-ed, after a
   free-space check on the remote Docker root (image size + 2 GB, T-241).
3. the package goes to ``<remote dir>/jobs/`` (sha256 checked) and a detached
   container ``<prefix><token>`` runs it in ``<remote dir>/runs/<token>``.
4. a local poller (Attacher) reads the remote state every few seconds and
   mirrors the remote progress files into the local folder, so the Run tab's
   progress bar, counts and ETA work unchanged. Stop asks the remote runner to
   stop (the T-239 SIGTERM path) and fetches the stopped result zip; when the
   job is done the result zip is fetched, verified and imported
   (core.offload.import_results: a NEW run-offload-<token> folder).

T-241: the image is the SLIM runner (0.2.0); FreeCAD/gmsh/ccx are the folder
``optifem-toolchain-<id>``, kept once per remote at ``<remote dir>/toolchain/
<id>/`` and mounted read-only (offload.TOOLCHAIN_MOUNT) in every container. Preflight
reports both pieces (image present/absent, toolchain verified/present/absent/
damaged). The first launch sets up what is missing: the image tar and the
toolchain tar go to ``<remote dir>/images/`` (resumable, sha256 checked, one
writer under flock), the image is loaded, the toolchain is unpacked into
``<id>.partial``, its FULL manifest is verified (optifem-job verify-toolchain
--full in a --rm container) and only then renamed to ``<id>`` (rename(2));
``<id>.verified`` records the verified manifest sha256. A damaged or partial
folder is never mounted. Every later campaign moves only the job zip.

The local record ``offload.json`` (in the local offload folder) holds host,
remote folder, container, token, image id, package sha, times and state, so a
later session re-attaches (the container is detached: a network drop or a
killed poller never stops the remote job).

Inside the FreeCAD snap ``ssh`` cannot be executed (strict confinement) and
~/.ssh is not readable, so the Run tab hands its SSH work to the offload
agent: ``python3 run_study.py --offload-agent`` started once outside the snap
(spool folder in the OptiFEM app data; see agent_* below).

Pure Python: no FreeCAD, no Qt.
"""

import hashlib
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from OptiFEM.core import offload

RECORD = "offload.json"
RECORD_SCHEMA = "optifem/offload-ssh/v1"
STOP_REQUEST = "offload-stop.request"
DEFAULT_PREFIX = "optifem-"
POLL_S = 5.0
CONNECT_TIMEOUT_S = 10
GIB = 1024 ** 3
# T-241: a docker load needs free space on the Docker root of at least the
# image size + 2 GB (refused before any upload otherwise).
LOAD_MARGIN_BYTES = 2 * GIB
TOOLCHAIN_DIR = "toolchain"
VERIFIED_SUFFIX = ".verified"
PARTIAL_SUFFIX = ".partial"
# Remote work-folder estimate: the runner's own disk check (cli/optifem_job.py).
PER_SOLVE_BYTES = 64 * 1024 ** 2
DISK_MARGIN_BYTES = 2 * GIB
CONTAINER_WORK = "/data"
ACTIVE_STATES = ("preparing", "launched", "running", "stopping")
FINAL_STATES = ("imported", "fetched", "stopped", "failed", "refused", "vanished")
REMOTE_STAGE = {"pilot": "pilot", "optimize": "optimize", "converge": "convergence"}

_HOST_RE = re.compile(r"^(?:[A-Za-z0-9._-]{1,64}@)?[A-Za-z0-9][A-Za-z0-9._-]{0,252}$")
_DIR_RE = re.compile(r"^/[A-Za-z0-9._/+@-]*$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+$")


class SSHError(offload.OffloadError):
    """A refusal or failure with a kind: route, auth, hostkey, docker-missing,
    docker-permission, docker, disk, image, dir, remote, input."""

    def __init__(self, kind, reasons, detail=None):
        super().__init__(reasons)
        self.kind = kind
        self.detail = detail


# ------------------------------------------------------------------ input
def validate_host(host):
    """An ssh-config alias or user@host: letters, digits, '.', '_', '-' (and
    one '@'); never a leading '-', spaces or shell metacharacters."""
    text = str(host or "").strip()
    if not text:
        raise SSHError("input", "no host given (an ssh-config alias or user@host)")
    if text.startswith("-") or not _HOST_RE.match(text):
        raise SSHError("input", "host %r is not allowed: use an ssh-config alias or "
                       "user@host (letters, digits, '.', '_', '-')" % text)
    return text


def validate_remote_dir(path):
    """An absolute remote folder of safe characters, without '..'."""
    text = str(path or "").strip()
    if not text:
        raise SSHError("input", "no remote folder given (an absolute path on a "
                       "large drive, e.g. /mnt/big/optifem)")
    if not text.startswith("/"):
        raise SSHError("input", "remote folder %r must be absolute" % text)
    if not _DIR_RE.match(text) or ".." in text.split("/"):
        raise SSHError("input", "remote folder %r is not allowed: letters, digits, "
                       "'/', '.', '_', '-', '+', '@' only, no '..'" % text)
    normal = posixpath.normpath(text)
    if normal == "/":
        raise SSHError("input", "remote folder must not be /")
    return normal


def validate_name(name):
    text = str(name or "")
    if not _NAME_RE.match(text):
        raise SSHError("input", "container name %r is not allowed" % text)
    return text


def validate_tag(tag):
    text = str(tag or "")
    if not _TAG_RE.match(text):
        raise SSHError("input", "image tag %r is not allowed" % text)
    return text


def quote_argv(argv):
    return " ".join(shlex.quote(str(item)) for item in argv)


# ------------------------------------------------------------------ errors
_ROUTE = ("could not resolve", "no route to host", "connection refused",
          "timed out", "network is unreachable", "connection closed",
          "connection reset", "name or service not known", "broken pipe",
          "temporary failure in name resolution", "lost connection")
_AUTH = ("permission denied (publickey", "permission denied (", "too many "
         "authentication failures", "no supported authentication methods")


def classify(rc, err, host):
    """SSHError for a failed ssh/scp call (rc 255 = ssh itself failed)."""
    text = (err or "").strip()
    low = text.lower()
    last = text.splitlines()[-1] if text else "exit code %s" % rc
    if "host key verification failed" in low or "remote host identification" in low:
        return SSHError("hostkey", "the host key of %s is not trusted yet: run "
                        "`ssh %s` once in a terminal and accept it" % (host, host),
                        detail=text)
    if any(marker in low for marker in _AUTH):
        return SSHError("auth", "cannot log in to %s without a password: check that "
                        "`ssh %s` works without a password (key loaded in ssh-agent "
                        "or set in ~/.ssh/config)" % (host, host), detail=text)
    if any(marker in low for marker in _ROUTE):
        return SSHError("route", "cannot reach %s (%s): check the network and that "
                        "`ssh %s` works" % (host, last, host), detail=text)
    if rc == 255:
        return SSHError("route", "ssh to %s failed (%s): check that `ssh %s` works "
                        "without a password" % (host, last, host), detail=text)
    return SSHError("remote", "remote command failed on %s (exit %s): %s"
                    % (host, rc, last), detail=text)


# ------------------------------------------------------------------ transport
class Result:
    def __init__(self, rc, out="", err=""):
        self.rc = rc
        self.out = out or ""
        self.err = err or ""

    @property
    def ok(self):
        return self.rc == 0


class Transport:
    """ssh/scp through subprocess (tests replace _exec with a fake).

    Every call is appended to self.log as {argv, rc, seconds} (the command
    log the smokes record)."""

    def __init__(self, host, ssh="ssh", scp="scp", connect_timeout=CONNECT_TIMEOUT_S,
                 log=None):
        self.host = validate_host(host)
        self.ssh = ssh
        self.scp = scp
        self.connect_timeout = int(connect_timeout)
        self.log = log if log is not None else []

    def options(self):
        return ["-o", "BatchMode=yes", "-o", "ConnectTimeout=%d" % self.connect_timeout,
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]

    def ssh_argv(self, command):
        return [self.ssh] + self.options() + ["--", self.host, command]

    def _exec(self, argv, timeout=None, stdin=None):
        """(rc, stdout, stderr) of argv; stdin may be an open binary file."""
        try:
            proc = subprocess.run(argv, stdin=stdin if stdin is not None
                                  else subprocess.DEVNULL, capture_output=True,
                                  timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            return 255, "", "ssh: operation timed out after %s s (%s)" % (timeout, exc)
        except OSError as exc:
            return 127, "", "cannot run %s: %s" % (argv[0], exc)
        return (proc.returncode, proc.stdout.decode("utf-8", "replace"),
                proc.stderr.decode("utf-8", "replace"))

    def _call(self, argv, timeout=None, stdin=None, shown=None):
        started = time.time()
        rc, out, err = self._exec(argv, timeout=timeout, stdin=stdin)
        entry = {"argv": shown or argv, "rc": rc,
                 "seconds": round(time.time() - started, 2),
                 "err": (err or "").strip()[-400:] if rc else ""}
        self.log.append(entry)
        trace = os.environ.get("OPTIFEM_OFFLOAD_TRACE")
        if trace:
            # Command log (smokes): one JSON line per ssh/scp call.
            try:
                with open(trace, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(dict(entry, utc=offload.utc_now(),
                                                 pid=os.getpid())) + "\n")
            except OSError:
                pass
        return Result(rc, out, err)

    def run(self, command, timeout=120, check=True, stdin=None):
        """Run a remote command (a string, or an argv list that is quoted)."""
        if not isinstance(command, str):
            command = quote_argv(command)
        result = self._call(self.ssh_argv(command), timeout=timeout, stdin=stdin)
        if check and result.rc == 255:
            raise classify(result.rc, result.err, self.host)
        return result

    def sh(self, script, timeout=120, check=True):
        """A POSIX sh script on the remote (sh -c '<script>')."""
        return self.run("sh -c %s" % shlex.quote(script), timeout=timeout, check=check)

    def put(self, local, remote, timeout=None):
        argv = [self.scp, "-q"] + self.options() + ["--", str(local),
                                                     "%s:%s" % (self.host, remote)]
        result = self._call(argv, timeout=timeout)
        if result.rc != 0:
            raise classify(255 if result.rc == 1 and "lost connection" in
                           result.err.lower() else result.rc, result.err, self.host) \
                if result.rc == 255 or "connection" in result.err.lower() else \
                SSHError("remote", "copy to %s:%s failed: %s"
                         % (self.host, remote, result.err.strip() or result.rc))
        return result

    def get(self, remote, local, timeout=None):
        argv = [self.scp, "-q"] + self.options() + ["--", "%s:%s" % (self.host, remote),
                                                     str(local)]
        result = self._call(argv, timeout=timeout)
        if result.rc != 0:
            if result.rc == 255 or "connection" in result.err.lower():
                raise classify(255, result.err, self.host)
            raise SSHError("remote", "copy from %s:%s failed: %s"
                           % (self.host, remote, result.err.strip() or result.rc))
        return result

    def append_from(self, local, remote_part, offset, timeout=None):
        """Stream local[offset:] onto the remote file (resumable upload).

        The remote writer holds an flock on <part>.lock (when flock exists),
        so a writer left over from an interrupted upload can never interleave
        with this one (exit 75 = still locked)."""
        redirect = ">>" if offset else ">"
        writer = "cat %s \"$0\"" % redirect
        command = ("if command -v flock >/dev/null 2>&1; then exec flock -n -E 75 %s "
                   "sh -c %s %s; else exec sh -c %s %s; fi"
                   % (shlex.quote(remote_part + ".lock"), shlex.quote(writer),
                      shlex.quote(remote_part), shlex.quote(writer),
                      shlex.quote(remote_part)))
        with open(str(local), "rb") as handle:
            handle.seek(int(offset))
            result = self._call(self.ssh_argv(command), timeout=timeout, stdin=handle,
                                shown=self.ssh_argv(command) + ["< %s@%d" % (local, offset)])
        if result.rc == 75:
            raise SSHError("busy", "another upload to %s:%s is still writing (an "
                           "interrupted one ends within a minute); try again"
                           % (self.host, remote_part))
        if result.rc != 0:
            raise classify(result.rc if result.rc == 255 else 255, result.err, self.host) \
                if result.rc == 255 else SSHError(
                    "remote", "upload to %s:%s failed: %s" % (self.host, remote_part,
                                                              result.err.strip()))
        return result


def parse_keys(text):
    """KEY=VALUE lines -> dict (the first '=' splits)."""
    found = {}
    for line in (text or "").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            key = key.strip()
            if re.match(r"^[A-Z_]+$", key):
                found[key] = value.strip()
    return found


def _int(value, default=None):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ image (local)
def _versions_fields(path):
    fields = {}
    try:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if ":" in line and not line.startswith(" "):
                key, value = line.split(":", 1)
                fields[key.strip()] = value.strip()
    except OSError:
        return {}
    return fields


def artifacts_dir():
    """<OptiFEM app data>/OptiFEM/offload: where install puts the verified
    image and toolchain tars (G-123; outside the snap-readable Mod folder,
    readable by the offload agent on the host)."""
    from OptiFEM.core import paraview
    return paraview.appdata_dir() / "OptiFEM" / "offload"


def tar_dirs(environ=None):
    """Where the image and toolchain tars are looked up, in order (G-123):
    OPTIFEM_RUNNER_DIR when set, then <app data>/OptiFEM/offload/, then the
    repo's dist/offload/."""
    environ = os.environ if environ is None else environ
    dirs = []
    if environ.get("OPTIFEM_RUNNER_DIR"):
        dirs.append(Path(os.path.expanduser(environ["OPTIFEM_RUNNER_DIR"])))
    try:
        dirs.append(artifacts_dir())
    except Exception:
        pass
    dirs.append(offload.ADDON_DIR.parents[1] / "dist" / "offload")
    return dirs


artifact_dirs = tar_dirs


def _sha_file_value(path):
    try:
        return Path(path).read_text(encoding="utf-8").split()[0].lower()
    except (OSError, IndexError):
        return None


def local_toolchain(toolchain_id=None, tar=None, environ=None):
    """{id, name, tar, tar_bytes, tar_sha256, bytes, file_count,
    manifest_sha256, info} of the toolchain tar this machine can upload
    (values None when not found). The facts come from
    optifem-toolchain-<id>.json beside the tar (build_toolchain.sh)."""
    toolchain_id = toolchain_id or offload.TOOLCHAIN_ID
    name = offload.toolchain_name(toolchain_id)
    path = Path(tar) if tar else None
    if path is None:
        for folder in tar_dirs(environ):
            if (folder / (name + ".tar.gz")).is_file():
                path = folder / (name + ".tar.gz")
                break
    info = {"id": toolchain_id, "name": name,
            "tar": str(path) if path and path.is_file() else None, "tar_bytes": None,
            "tar_sha256": None, "bytes": None, "file_count": None,
            "manifest_sha256": None, "info": None}
    if not info["tar"]:
        return info
    info["tar_bytes"] = path.stat().st_size
    info["tar_sha256"] = _sha_file_value(str(path) + ".sha256")
    meta = path.parent / (name + ".json")
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict) and data.get("id") == toolchain_id:
        info.update(bytes=_int(data.get("bytes")), file_count=_int(data.get("file_count")),
                    manifest_sha256=data.get("manifest_sha256"), info=str(meta))
        if not info["tar_sha256"]:
            info["tar_sha256"] = ((data.get("tar") or {}).get("sha256") or "").lower() \
                or None
    return info


def local_image(tag=None, tar=None, environ=None):
    """{tag, tar, tar_bytes, tar_sha256, image_id, image_size_bytes, versions}
    of the runner image this machine can upload (values None when unknown)."""
    tag = validate_tag(tag or offload.runner_image())
    version = tag.split(":", 1)[1]
    name = "optifem-runner-%s.tar.gz" % version
    path = Path(tar) if tar else None
    if path is None:
        for folder in tar_dirs(environ):
            if (folder / name).is_file():
                path = folder / name
                break
    info = {"tag": tag, "tar": str(path) if path and path.is_file() else None,
            "tar_bytes": None, "tar_sha256": None, "image_id": None,
            "image_size_bytes": None, "versions": None}
    if not info["tar"]:
        return info
    info["tar_bytes"] = path.stat().st_size
    sums = Path(str(path) + ".sha256")
    if sums.is_file():
        try:
            info["tar_sha256"] = sums.read_text(encoding="utf-8").split()[0].lower()
        except (OSError, IndexError):
            pass
    for candidate in (path.parent / ("optifem-runner-%s.versions.txt" % version),
                      path.parent / "versions.txt"):
        fields = _versions_fields(candidate)
        if fields.get("image") == tag:
            info["image_id"] = fields.get("image_id") or None
            info["image_size_bytes"] = _int(fields.get("image_size_bytes"))
            info["versions"] = str(candidate)
            if not info["tar_sha256"] and fields.get("tar_sha256"):
                info["tar_sha256"] = fields["tar_sha256"].lower()
            break
    return info


def decide_image(remote_id, local):
    """('present'|'upload'|'missing', text) for the remote image."""
    local = local or {}
    tag = local.get("tag") or offload.runner_image()
    if remote_id and local.get("image_id") and remote_id == local["image_id"]:
        return "present", "image %s present" % tag
    if remote_id and not local.get("image_id"):
        return "present", "image %s present (no local versions file to compare)" % tag
    size = offload.human_bytes(local.get("tar_bytes") or 0)
    if remote_id:
        if local.get("tar"):
            return "upload", ("image %s differs on the remote; will be uploaded (%s)"
                              % (tag, size))
        return "missing", ("image %s differs on the remote and no local tar was found "
                           "(build it with tools/offload/build_image.sh)" % tag)
    if local.get("tar"):
        return "upload", "image %s will be uploaded (%s)" % (tag, size)
    return "missing", ("image %s is not on the remote and no local tar was found "
                       "(build it with tools/offload/build_image.sh, or set "
                       "OPTIFEM_RUNNER_DIR)" % tag)


def load_space(pre, local):
    """(ok, text): free space on the remote Docker root for a docker load."""
    size = int((local or {}).get("image_size_bytes") or 0)
    if not size:
        size = int(((local or {}).get("tar_bytes") or 0) * 4.4)
    need = size + LOAD_MARGIN_BYTES
    free = pre.get("docker_root_free_bytes")
    root = pre.get("docker_root") or "the Docker root"
    if free is None:
        return False, "free space of the remote Docker root (%s) unknown" % root
    text = ("Docker on %s keeps images in %s with %s free; loading %s (%s) needs %s "
            "(image + 2 GB)" % (pre.get("host"), root, offload.human_bytes(free),
                                (local or {}).get("tag"), offload.human_bytes(size),
                                offload.human_bytes(need)))
    return free >= need, text


# ------------------------------------------------------------------ preflight
def remote_layout(remote_dir, token=None, package_name=None, toolchain_id=None):
    remote_dir = validate_remote_dir(remote_dir)
    layout = {"root": remote_dir, "images": remote_dir + "/images",
              "jobs": remote_dir + "/jobs", "runs": remote_dir + "/runs",
              "toolchains": remote_dir + "/" + TOOLCHAIN_DIR}
    if token:
        layout["workdir"] = "%s/runs/%s" % (remote_dir, token)
        layout["container_workdir"] = "%s/runs/%s" % (CONTAINER_WORK, token)
        layout["result_zip"] = "%s/%s%s.zip" % (layout["workdir"], offload.RESULT_PREFIX,
                                                token)
    if package_name:
        layout["package"] = "%s/jobs/%s" % (remote_dir, package_name)
        layout["container_package"] = "%s/jobs/%s" % (CONTAINER_WORK, package_name)
    if toolchain_id:
        validate_name(toolchain_id)
        layout["toolchain"] = "%s/%s" % (layout["toolchains"], toolchain_id)
        layout["toolchain_tar"] = "%s/%s.tar.gz" % (layout["images"],
                                                    offload.toolchain_name(toolchain_id))
    return layout


def image_tar_name(tag):
    return "optifem-runner-%s.tar.gz" % validate_tag(tag).split(":", 1)[1]


def preflight_script(remote_dir, tag, toolchain_id=None, toolchain_dir=None):
    """The one remote sh script of preflight (KEY=VALUE lines). With a
    toolchain id it also reports the toolchain folder (default <remote
    dir>/toolchain/<id>, or toolchain_dir) and the tars already in images/."""
    lines = [
        "R=%s" % shlex.quote(remote_dir),
        "T=%s" % shlex.quote(tag),
        "echo OK=1",
        "echo NPROC=$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN)",
        "awk '/^MemTotal:/{print \"MEMTOTAL_KB=\"$2} /^MemAvailable:/{print "
        "\"MEMAVAIL_KB=\"$2}' /proc/meminfo",
        "echo REMOTE_UID=$(id -u)",
        "echo REMOTE_GID=$(id -g)",
        "echo HOSTNAME=$(hostname 2>/dev/null)",
        "if mkdir -p \"$R/images\" \"$R/jobs\" \"$R/runs\" \"$R/%s\" 2>/dev/null && "
        "[ -w \"$R\" ]; then echo DIR_OK=1; else echo DIR_OK=0; fi" % TOOLCHAIN_DIR,
        "echo DIR_FREE_KB=$(df -Pk \"$R\" 2>/dev/null | awk 'NR==2{print $4}')",
        "IT=\"$R/images/%s\"" % image_tar_name(tag),
        "[ -f \"$IT\" ] && echo IMG_TAR_BYTES=$(stat -c %s \"$IT\")"]
    if toolchain_id:
        layout = remote_layout(remote_dir, toolchain_id=toolchain_id)
        folder = validate_remote_dir(toolchain_dir) if toolchain_dir else layout["toolchain"]
        lines += [
            "TC=%s" % shlex.quote(folder),
            "TT=%s" % shlex.quote(layout["toolchain_tar"]),
            "[ -f \"$TT\" ] && echo TC_TAR_BYTES=$(stat -c %s \"$TT\")",
            "[ -d \"$TC\" ] && echo TC_DIR=1",
            "[ -d \"$TC%s\" ] && echo TC_PARTIAL=1" % PARTIAL_SUFFIX,
            "if [ -f \"$TC/TOOLCHAIN.json\" ]; then",
            "  echo TC_ID=$(sed -n 's/^ *\"id\": *\"\\([^\"]*\\)\".*/\\1/p' "
            "\"$TC/TOOLCHAIN.json\" | head -1)",
            "  echo TC_JSON_MANIFEST=$(sed -n 's/^ *\"manifest_sha256\": *\"\\([0-9a-f]*\\)\""
            ".*/\\1/p' \"$TC/TOOLCHAIN.json\" | head -1)",
            "fi",
            "[ -f \"$TC/MANIFEST.sha256\" ] && echo TC_MANIFEST=$(sha256sum "
            "\"$TC/MANIFEST.sha256\" | cut -d' ' -f1)",
            "[ -f \"$TC%s\" ] && echo TC_MARK=$(head -c 64 \"$TC%s\")"
            % (VERIFIED_SUFFIX, VERIFIED_SUFFIX)]
    lines += [
        "if ! command -v docker >/dev/null 2>&1; then echo DOCKER=missing; else",
        "  V=$(docker version -f '{{.Server.Version}}' 2>&1); RC=$?",
        "  if [ $RC -ne 0 ]; then echo DOCKER=error; "
        "echo DOCKER_ERR=$(printf '%s' \"$V\" | tr '\\n' ' ' | cut -c1-400); else",
        "    echo DOCKER=$V",
        "    D=$(docker info -f '{{.DockerRootDir}}' 2>/dev/null); echo DOCKER_ROOT=$D",
        "    echo DOCKER_ROOT_FREE_KB=$(df -Pk \"$D\" 2>/dev/null | awk 'NR==2{print $4}')",
        "    echo IMAGE_ID=$(docker image inspect -f '{{.Id}}' \"$T\" 2>/dev/null)",
        "  fi",
        "fi"]
    return "\n".join(lines)


def toolchain_state(keys, toolchain_id, custom=False):
    """(state, text) of the remote toolchain folder from the preflight keys:
    verified (complete, its full manifest checked at setup), present (custom
    folder with the right id, not set up by OptiFEM), damaged, absent."""
    if keys.get("TC_DIR") != "1":
        return "absent", ("no toolchain folder" + (" (an interrupted setup left a "
                                                    ".partial folder)"
                                                    if keys.get("TC_PARTIAL") == "1" else ""))
    got = keys.get("TC_ID")
    if not got:
        return "damaged", "TOOLCHAIN.json is missing"
    if got != toolchain_id:
        return "damaged", "it is %s, the image needs %s" % (got, toolchain_id)
    manifest = keys.get("TC_MANIFEST")
    if not manifest or manifest != keys.get("TC_JSON_MANIFEST"):
        return "damaged", "MANIFEST.sha256 is missing or does not match TOOLCHAIN.json"
    if keys.get("TC_MARK") == manifest:
        return "verified", "toolchain %s verified" % toolchain_id
    if custom:
        return "present", "toolchain %s present (checked by the runner at start)" \
            % toolchain_id
    return "damaged", "not verified (an interrupted setup?)"


def decide_toolchain(state, local, custom_dir=None, tar_bytes_remote=None):
    """('ready'|'setup'|'missing', text) for the remote toolchain."""
    local = local or {}
    toolchain_id = local.get("id") or offload.TOOLCHAIN_ID
    if state in ("verified", "present"):
        return "ready", "toolchain %s ready" % toolchain_id
    if custom_dir:
        return "missing", ("toolchain folder %s is %s; a custom folder is never set up "
                           "automatically" % (custom_dir, state))
    if not local.get("tar"):
        return "missing", ("toolchain %s is %s on the remote and no local toolchain tar "
                           "was found (build it with tools/offload/build_toolchain.sh, or "
                           "install it with run_study.py --offload-install-artifacts "
                           "<dir>)" % (toolchain_id, state))
    if tar_bytes_remote and tar_bytes_remote == local.get("tar_bytes"):
        return "setup", "toolchain %s will be unpacked once (tar already uploaded)" \
            % toolchain_id
    return "setup", "toolchain %s will be uploaded once (%s)" % (
        toolchain_id, offload.human_bytes(local.get("tar_bytes") or 0))


def workdir_estimate(job, package_bytes):
    """Remote work-folder bytes, as the runner's own disk check projects."""
    solves = 0
    for item in (job or {}).get("stages") or []:
        args = item.get("args") or []
        if item.get("stage") == "pilot":
            solves += 1
        elif item.get("stage") == "optimize":
            samples = _int(args[args.index("--optimize-samples") + 1], 24) \
                if "--optimize-samples" in args else 24
            solves += int(samples * 1.5) + 8
        else:
            solves += 8
    return int(package_bytes or 0) * 4 + solves * PER_SOLVE_BYTES + DISK_MARGIN_BYTES


def preflight(transport, remote_dir, tag=None, local=None, job=None, package_bytes=0,
              toolchain=None, toolchain_dir=None):
    """Check the remote; returns a dict with ok, reasons (and kinds), cores,
    RAM, uid/gid, free space, docker, image and toolchain decisions and one
    short line. Connection failures raise SSHError (route/auth/hostkey).
    toolchain: the local toolchain dict (local_toolchain()); toolchain_dir: a
    remote folder to mount instead of <remote dir>/toolchain/<id> (never set
    up automatically)."""
    remote_dir = validate_remote_dir(remote_dir)
    tag = validate_tag(tag or offload.runner_image())
    local = local if local is not None else local_image(tag)
    needs = offload.image_needs_toolchain(tag)
    if needs and toolchain is None:
        toolchain = local_toolchain()
    toolchain_id = (toolchain or {}).get("id") if needs else None
    if toolchain_dir:
        toolchain_dir = validate_remote_dir(toolchain_dir)
    probe = transport.run("true", timeout=transport.connect_timeout + 20)
    if probe.rc != 0:
        raise classify(probe.rc, probe.err, transport.host)
    result = transport.sh(preflight_script(remote_dir, tag, toolchain_id, toolchain_dir),
                          timeout=90)
    keys = parse_keys(result.out)
    if keys.get("OK") != "1":
        raise SSHError("remote", "remote checks did not run on %s: %s"
                       % (transport.host, (result.err or result.out).strip()[-300:]))
    pre = {"host": transport.host, "hostname": keys.get("HOSTNAME"),
           "remote_dir": remote_dir, "tag": tag,
           "cores": _int(keys.get("NPROC")),
           "mem_total_bytes": (_int(keys.get("MEMTOTAL_KB"), 0) or 0) * 1024 or None,
           "mem_available_bytes": (_int(keys.get("MEMAVAIL_KB"), 0) or 0) * 1024 or None,
           "uid": _int(keys.get("REMOTE_UID")), "gid": _int(keys.get("REMOTE_GID")),
           "dir_ok": keys.get("DIR_OK") == "1",
           "dir_free_bytes": (_int(keys.get("DIR_FREE_KB"), None) or 0) * 1024
           if keys.get("DIR_FREE_KB") else None,
           "docker": keys.get("DOCKER"), "docker_error": keys.get("DOCKER_ERR"),
           "docker_root": keys.get("DOCKER_ROOT") or None,
           "docker_root_free_bytes": (_int(keys.get("DOCKER_ROOT_FREE_KB"), 0) or 0) * 1024
           if keys.get("DOCKER_ROOT_FREE_KB") else None,
           "image_id": keys.get("IMAGE_ID") or None, "local": local,
           "reasons": [], "kinds": [], "warnings": []}
    def refuse(kind, text):
        pre["reasons"].append(text)
        pre["kinds"].append(kind)
    if pre["docker"] == "missing":
        refuse("docker-missing", "Docker is not installed on %s (no `docker` command)"
               % transport.host)
    elif pre["docker"] == "error":
        err = (pre["docker_error"] or "").lower()
        if "permission denied" in err:
            refuse("docker-permission", "user cannot use Docker on %s (permission denied "
                   "on the Docker socket): add the user to the docker group"
                   % transport.host)
        else:
            refuse("docker", "Docker does not answer on %s: %s"
                   % (transport.host, pre["docker_error"] or "no detail"))
    if not pre["dir_ok"]:
        refuse("dir", "remote folder %s is not writable on %s" % (remote_dir,
                                                                    transport.host))
    decision, text = decide_image(pre["image_id"], local)
    pre["image"] = {"decision": decision, "text": text, "remote_id": pre["image_id"],
                    "local_id": local.get("image_id"), "tar": local.get("tar"),
                    "tar_bytes": local.get("tar_bytes"),
                    "remote_tar_bytes": _int(keys.get("IMG_TAR_BYTES"))}
    if decision == "upload" and local.get("tar_bytes") and \
            pre["image"]["remote_tar_bytes"] == local.get("tar_bytes"):
        pre["image"]["text"] = "image %s will be loaded once (tar already uploaded)" % tag
    if needs:
        layout = remote_layout(remote_dir, toolchain_id=toolchain_id)
        state, detail = toolchain_state(keys, toolchain_id, custom=bool(toolchain_dir))
        tc_decision, tc_text = decide_toolchain(state, toolchain, toolchain_dir,
                                                _int(keys.get("TC_TAR_BYTES")))
        pre["toolchain"] = {"id": toolchain_id, "state": state, "detail": detail,
                            "decision": tc_decision, "text": tc_text,
                            "dir": toolchain_dir or layout["toolchain"],
                            "custom": bool(toolchain_dir),
                            "partial": keys.get("TC_PARTIAL") == "1",
                            "tar": (toolchain or {}).get("tar"),
                            "tar_bytes": (toolchain or {}).get("tar_bytes"),
                            "remote_tar_bytes": _int(keys.get("TC_TAR_BYTES")),
                            "bytes": (toolchain or {}).get("bytes")}
        if state == "damaged":
            pre["warnings"].append("toolchain folder %s on %s is damaged (%s)%s"
                                   % (pre["toolchain"]["dir"], transport.host, detail,
                                      "; it is set up again at Start"
                                      if tc_decision == "setup" else ""))
    else:
        pre["toolchain"] = {"id": None, "state": "inside", "decision": "none",
                            "text": "toolchain inside image %s" % tag}
    need = workdir_estimate(job, package_bytes) if job else DISK_MARGIN_BYTES
    if pre["toolchain"].get("decision") == "setup":
        tc = pre["toolchain"]
        need += int(tc.get("bytes") or (tc.get("tar_bytes") or 0) * 3)
        if tc.get("remote_tar_bytes") != tc.get("tar_bytes"):
            need += int(tc.get("tar_bytes") or 0)
    if decision == "upload" and pre["image"]["remote_tar_bytes"] != local.get("tar_bytes"):
        need += int(local.get("tar_bytes") or 0)
    pre["dir_need_bytes"] = need
    if pre["dir_free_bytes"] is not None and pre["dir_free_bytes"] < need:
        refuse("disk", "disk full: %s free in %s on %s, the job needs ~%s"
               % (offload.human_bytes(pre["dir_free_bytes"]), remote_dir,
                  transport.host, offload.human_bytes(need)))
    if decision == "missing" and not pre["kinds"]:
        refuse("image", text)
    if pre["toolchain"].get("decision") == "missing" and not pre["kinds"]:
        refuse("toolchain", pre["toolchain"]["text"])
    if decision == "upload":
        ok, space = load_space(pre, local)
        pre["image"]["load_space"] = space
        if not ok:
            pre["warnings"].append("image load would be refused: %s" % space)
    pre["ok"] = not pre["reasons"]
    pre["line"] = preflight_line(pre)
    return pre


def pieces_text(pre):
    """The image/toolchain part of the Test connection line, e.g. 'image
    ready · toolchain ready' or 'will upload image 0.3 GB and toolchain 1.1 GB
    once'."""
    dot = " %s " % chr(0x00B7)
    image = pre.get("image") or {}
    tc = pre.get("toolchain") or {}
    uploads, ready, other = [], [], []
    if image.get("decision") == "present":
        ready.append("image ready")
    elif image.get("decision") == "upload":
        if image.get("remote_tar_bytes") and \
                image.get("remote_tar_bytes") == image.get("tar_bytes"):
            other.append("will load image once (tar already there)")
        else:
            uploads.append("image %s" % offload.human_bytes(image.get("tar_bytes") or 0))
    elif image.get("decision") == "missing":
        other.append("image missing")
    decision = tc.get("decision")
    if decision == "ready":
        ready.append("toolchain ready")
    elif decision == "setup":
        if tc.get("remote_tar_bytes") and tc.get("remote_tar_bytes") == tc.get("tar_bytes"):
            other.append("will unpack toolchain once (tar already there)")
        else:
            uploads.append("toolchain %s" % offload.human_bytes(tc.get("tar_bytes") or 0))
    elif decision == "missing":
        other.append("toolchain %s" % (tc.get("state") or "missing"))
    parts = []
    if uploads:
        parts.append("will upload %s once" % " and ".join(uploads))
    parts += other
    parts += ready
    text = dot.join(parts)
    return text[:1].upper() + text[1:]


def preflight_line(pre):
    """One short line for the Run tab (T-234 wording)."""
    if pre.get("reasons"):
        return pre["reasons"][0]
    parts = []
    if pre.get("cores"):
        parts.append("%d cores" % pre["cores"])
    if pre.get("mem_total_bytes"):
        parts.append("%s RAM (%s free)" % (offload.human_bytes(pre["mem_total_bytes"]),
                                            offload.human_bytes(
                                                pre.get("mem_available_bytes") or 0)))
    if pre.get("dir_free_bytes") is not None:
        parts.append("%s free" % offload.human_bytes(pre["dir_free_bytes"]))
    text = "%s: %s" % (pre.get("host"), ", ".join(parts))
    pieces = pieces_text(pre)
    if pieces:
        text += "; " + pieces
    if any(item.startswith("image load would be refused") for item in
           pre.get("warnings") or []):
        text += "; WARNING: not enough space to load the image"
    return text


def memory_limit(mem_available_bytes):
    """--memory as T-239 documents: MemAvailable minus max(1 GB, 10 %)."""
    available = float(mem_available_bytes or 0) / GIB
    headroom = max(1.0, available * 0.1)
    value = int(available - headroom)
    if value < 2:
        raise SSHError("memory", "only %.1f GB free memory on the remote; an offload "
                       "run needs at least 3 GB" % available)
    return "%dg" % value


# ------------------------------------------------------------------ uploads
def remote_sha256(transport, path):
    result = transport.run(["sha256sum", path], timeout=600, check=True)
    if result.rc != 0:
        return None
    return (result.out.split() or [None])[0]


def remote_sizes(transport, path):
    script = ("p=%s; [ -f \"$p\" ] && echo SIZE=$(stat -c %%s \"$p\"); "
              "[ -f \"$p.part\" ] && echo PART=$(stat -c %%s \"$p.part\"); echo OK=1"
              % shlex.quote(path))
    keys = parse_keys(transport.sh(script, timeout=60).out)
    return _int(keys.get("SIZE")), _int(keys.get("PART"))


def upload_resumable(transport, local, remote, sha256=None, on_line=None):
    """Upload local to remote via remote.part: skipped when the same sha256 is
    already there, continued from the .part size after an interruption.
    Returns {action: skipped|uploaded|resumed, bytes, offset}."""
    local = Path(local)
    size = local.stat().st_size
    sha256 = sha256 or sha256_file(local)
    have, part = remote_sizes(transport, remote)
    say = on_line or (lambda _text: None)
    if have == size and remote_sha256(transport, remote) == sha256:
        say("upload skipped: %s already on %s (same sha256)" % (local.name, transport.host))
        return {"action": "skipped", "bytes": 0, "offset": size}
    offset = part if part and 0 < part <= size else 0
    if offset:
        # Resume only onto a verified prefix (an interrupted or interleaved
        # write must not survive into the image file).
        if remote_sha256(transport, remote + ".part") != sha256_prefix(local, offset):
            say("partial upload on %s does not match the local tar; starting again"
                % transport.host)
            offset = 0
    say("uploading %s to %s:%s (%s%s)" % (
        local.name, transport.host, remote, offload.human_bytes(size - offset),
        ", resuming at %s" % offload.human_bytes(offset) if offset else ""))
    if offset < size:
        transport.append_from(local, remote + ".part", offset, timeout=None)
    got = remote_sha256(transport, remote + ".part")
    if got != sha256:
        transport.run(["rm", "-f", remote + ".part"], timeout=60, check=False)
        raise SSHError("image", "upload of %s to %s did not verify (sha256 %s, expected %s)"
                       % (local.name, transport.host, got, sha256))
    transport.run(["mv", "-f", remote + ".part", remote], timeout=60)
    transport.run(["rm", "-f", remote + ".part.lock"], timeout=60, check=False)
    return {"action": "resumed" if offset else "uploaded", "bytes": size - offset,
            "offset": offset}


def put_verified(transport, local, remote, sha256=None):
    """scp local to remote (via .part) and check its sha256 there."""
    sha256 = sha256 or sha256_file(local)
    transport.put(local, remote + ".part")
    got = remote_sha256(transport, remote + ".part")
    if got != sha256:
        raise SSHError("remote", "copy of %s to %s did not verify (sha256 %s, expected %s)"
                       % (Path(local).name, transport.host, got, sha256))
    transport.run(["mv", "-f", remote + ".part", remote], timeout=60)
    return sha256


def fetch_verified(transport, remote, local, sha256=None):
    """scp remote to local (via .part), verify sha256 when known."""
    local = Path(local)
    local.parent.mkdir(parents=True, exist_ok=True)
    temp = local.with_name(local.name + ".part")
    transport.get(remote, temp)
    got = sha256_file(temp)
    if sha256 and got != sha256:
        temp.unlink()
        raise SSHError("remote", "%s fetched from %s does not verify (sha256 %s, "
                       "expected %s)" % (local.name, transport.host, got, sha256))
    os.replace(str(temp), str(local))
    return got


def sha256_file(path):
    return offload.sha256_file(path)


def sha256_prefix(path, size):
    """sha256 of the first size bytes of path."""
    digest = hashlib.sha256()
    left = int(size)
    with open(str(path), "rb") as handle:
        while left > 0:
            chunk = handle.read(min(1 << 20, left))
            if not chunk:
                break
            digest.update(chunk)
            left -= len(chunk)
    return digest.hexdigest()


def ensure_image(transport, pre, local=None, on_line=None, upload_only=False):
    """Make the runner image usable on the remote (see module doc). Returns
    {decision, upload, loaded, image_id}. Refuses (SSHError kind disk) before
    any upload when the remote Docker root lacks image size + 2 GB."""
    say = on_line or (lambda _text: None)
    local = local or pre.get("local") or local_image(pre.get("tag"))
    decision, text = decide_image(pre.get("image_id"), local)
    outcome = {"decision": decision, "text": text, "upload": None, "loaded": False,
               "image_id": pre.get("image_id")}
    if decision == "present" and not upload_only:
        return outcome
    if decision == "missing" or not local.get("tar"):
        raise SSHError("image", text)
    ok, space = load_space(pre, local)
    outcome["load_space"] = space
    if not ok and not upload_only:
        raise SSHError("disk", "image load refused: %s. Free space there (or move "
                       "Docker's data root), then press Start again; nothing was "
                       "uploaded or loaded" % space)
    layout = remote_layout(pre["remote_dir"])
    remote = "%s/%s" % (layout["images"], Path(local["tar"]).name)
    outcome["remote_tar"] = remote
    outcome["upload"] = upload_resumable(transport, local["tar"], remote,
                                         local.get("tar_sha256"), on_line=say)
    if upload_only:
        outcome["load_refused"] = None if ok else space
        return outcome
    say("loading %s on %s (docker load)" % (local["tag"], transport.host))
    result = transport.run(["docker", "load", "-i", remote], timeout=3600, check=True)
    if result.rc != 0:
        raise SSHError("image", "docker load failed on %s: %s"
                       % (transport.host, (result.err or result.out).strip()[-400:]))
    check = transport.run(["docker", "image", "inspect", "-f", "{{.Id}}", local["tag"]],
                          timeout=60)
    loaded = check.out.strip() or None
    if check.rc != 0 or not loaded:
        raise SSHError("image", "image %s not found on %s after docker load"
                       % (local["tag"], transport.host))
    if local.get("image_id") and loaded != local["image_id"]:
        raise SSHError("image", "image %s loaded on %s has id %s, expected %s"
                       % (local["tag"], transport.host, loaded, local["image_id"]))
    outcome.update(loaded=True, image_id=loaded)
    say("image %s loaded on %s (%s)" % (local["tag"], transport.host, loaded[:19]))
    return outcome


def toolchain_setup_script(remote_dir, toolchain_id, tar, tag, uid, gid, name):
    """The remote sh script of the toolchain setup (run under flock on
    <remote dir>/toolchain/.setup.lock, one writer): unpack into
    <id>.partial, verify the FULL manifest inside the slim image (--rm
    container, read-only mount, no network), then rename to <id> and write
    <id>.verified. A failed unpack or verify removes the .partial folder; a
    damaged <id> folder is moved aside (<id>.damaged-<UTC>), never mounted."""
    layout = remote_layout(remote_dir, toolchain_id=toolchain_id)
    return "\n".join([
        "set -u",
        "D=%s" % shlex.quote(layout["toolchains"]),
        "ID=%s" % shlex.quote(validate_name(toolchain_id)),
        "TAR=%s" % shlex.quote(tar),
        "IMG=%s" % shlex.quote(validate_tag(tag)),
        "N=%s" % shlex.quote(validate_name(name)),
        "U=%s" % shlex.quote("%d:%d" % (int(uid), int(gid))),
        "cd \"$D\" || { echo STEP=cd; exit 3; }",
        "P=\"$ID%s\"" % PARTIAL_SUFFIX,
        "rm -rf -- \"$P\"",
        "mkdir -- \"$P\" || { echo STEP=mkdir; exit 3; }",
        "echo STEP=unpack",
        "if ! E=$(tar -xzf \"$TAR\" -C \"$P\" --strip-components=1 --no-same-owner 2>&1); "
        "then echo ERR=$(printf '%s' \"$E\" | tail -n 1 | cut -c1-300); rm -rf -- \"$P\"; "
        "exit 4; fi",
        "echo UNPACKED=1",
        "echo STEP=verify",
        "O=$(docker run --rm --name \"$N\" --user \"$U\" --network none "
        "-v \"$D/$P:%s:ro\" \"$IMG\" verify-toolchain --full 2>&1); RC=$?"
        % offload.TOOLCHAIN_MOUNT,
        "echo VERIFY_RC=$RC",
        "echo VERIFY_LINE=$(printf '%s' \"$O\" | tail -n 1 | cut -c1-400)",
        "if [ $RC -ne 0 ]; then rm -rf -- \"$P\"; exit 5; fi",
        "find \"$P\" -type f -exec chmod a-w {} +",
        "echo STEP=rename",
        "rm -f -- \"$ID%s\"" % VERIFIED_SUFFIX,
        "if [ -e \"$ID\" ]; then A=\"$ID.damaged-$(date -u +%Y%m%dT%H%M%SZ)\"; "
        "mv -T -- \"$ID\" \"$A\" && echo MOVED_ASIDE=$A; fi",
        "mv -T -- \"$P\" \"$ID\" || exit 6",
        "echo RENAMED=1",
        "sha256sum \"$ID/MANIFEST.sha256\" | cut -d' ' -f1 > \"$ID%s.tmp\" && "
        "mv -f -- \"$ID%s.tmp\" \"$ID%s\"" % (VERIFIED_SUFFIX, VERIFIED_SUFFIX,
                                            VERIFIED_SUFFIX),
        "echo MARK=$(cat \"$ID%s\")" % VERIFIED_SUFFIX,
        "echo SETUP_OK=1"])


def ensure_toolchain(transport, pre, toolchain=None, prefix=DEFAULT_PREFIX, on_line=None):
    """Make the toolchain folder usable on the remote (module doc, T-241):
    nothing when it is ready; else upload the tar (resumable, sha256 checked,
    skipped when already there), unpack, verify the full manifest and rename
    atomically. Needs the image loaded (the verifier runs in it). Returns
    {decision, upload, setup, dir}."""
    say = on_line or (lambda _text: None)
    tc = pre.get("toolchain") or {}
    outcome = {"decision": tc.get("decision"), "upload": None, "setup": None,
               "dir": tc.get("dir"), "id": tc.get("id")}
    if tc.get("decision") in ("ready", "none", None):
        return outcome
    if tc.get("decision") == "missing":
        raise SSHError("toolchain", tc.get("text") or "toolchain missing")
    toolchain = toolchain or local_toolchain(tc.get("id"))
    if not toolchain.get("tar"):
        raise SSHError("toolchain", "no local toolchain tar for %s" % tc.get("id"))
    layout = remote_layout(pre["remote_dir"], toolchain_id=tc["id"])
    outcome["upload"] = upload_resumable(transport, toolchain["tar"],
                                         layout["toolchain_tar"],
                                         toolchain.get("tar_sha256"), on_line=say)
    name = validate_name("%sverify-%s" % (prefix, uuid.uuid4().hex[:8]))
    script = toolchain_setup_script(pre["remote_dir"], tc["id"], layout["toolchain_tar"],
                                    pre["tag"], pre["uid"], pre["gid"], name)
    lock = layout["toolchains"] + "/.setup.lock"
    command = ("if command -v flock >/dev/null 2>&1; then exec flock -n -E 75 %s sh -c %s; "
               "else exec sh -c %s; fi" % (shlex.quote(lock), shlex.quote(script),
                                           shlex.quote(script)))
    say("setting up toolchain %s on %s: unpack, verify the full manifest, rename"
        % (tc["id"], transport.host))
    result = transport.run(command, timeout=3600, check=True)
    keys = parse_keys(result.out)
    outcome["setup"] = {"rc": result.rc, "unpacked": keys.get("UNPACKED") == "1",
                        "verify_rc": _int(keys.get("VERIFY_RC")),
                        "verify_line": keys.get("VERIFY_LINE"),
                        "moved_aside": keys.get("MOVED_ASIDE"),
                        "renamed": keys.get("RENAMED") == "1", "mark": keys.get("MARK"),
                        "verifier": name}
    if result.rc == 75:
        raise SSHError("busy", "another toolchain setup on %s is still running; try again"
                       % transport.host)
    if keys.get("SETUP_OK") != "1":
        step = keys.get("STEP") or "setup"
        detail = keys.get("VERIFY_LINE") if step == "verify" else (
            keys.get("ERR") or (result.err or result.out).strip()[-300:])
        raise SSHError("toolchain", "toolchain %s setup on %s failed at %s: %s; the "
                       "partial folder was removed, nothing is mounted"
                       % (tc["id"], transport.host, step, detail or "exit %s" % result.rc))
    say("toolchain %s ready on %s: %s (%s)" % (tc["id"], transport.host, layout["toolchain"],
                                              keys.get("VERIFY_LINE") or "verified"))
    outcome["decision"] = "ready"
    return outcome


# ------------------------------------------------------------------ record
def record_path(folder):
    return Path(folder) / RECORD


def read_record(folder):
    try:
        data = json.loads(record_path(folder).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("schema") == RECORD_SCHEMA \
        else None


def mesh_override(size=None, order=None):
    """T-244 (G-133): the --mesh-size/--mesh-order override of an offload
    job as stored in offload.json ({"size": mm, "order": 1|2}; only the
    keys that were given), or None."""
    override = {}
    if size is not None:
        override["size"] = float(size)
    if order is not None:
        override["order"] = int(order)
    return override or None


def record_mesh_override(record, dest=None):
    """The mesh override the solving stages of an offload job ran with:
    offload.json 'mesh_override', else (records written before T-244) the
    job's settings.mesh in <dest>/offload/job.json. None when the job used
    the study mesh."""
    override = (record or {}).get("mesh_override")
    if not override and dest:
        try:
            job = json.loads((Path(dest) / "offload" / "job.json")
                             .read_text(encoding="utf-8"))
            mesh = ((job.get("settings") or {}).get("mesh")) or {}
            override = mesh_override(mesh.get("size"), mesh.get("order"))
        except (OSError, ValueError, AttributeError, TypeError):
            override = None
    if not isinstance(override, dict):
        return None
    return mesh_override(override.get("size"), override.get("order"))


def mesh_override_argv(record, dest=None):
    """run_study.py flags that repeat the job's mesh override for the local
    export/report steps (CLI chain and Run-tab Full chain), [] if none."""
    override = record_mesh_override(record, dest) or {}
    argv = []
    if override.get("size") is not None:
        argv += ["--mesh-size", repr(float(override["size"]))]
    if override.get("order") is not None:
        argv += ["--mesh-order", str(int(override["order"]))]
    return argv


def write_record(folder, record):
    record["updated_utc"] = offload.utc_now()
    path = record_path(folder)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(".%s.%d.tmp" % (path.name, os.getpid()))
    temp.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(str(temp), str(path))
    return record


def event(record, name, detail=None):
    record.setdefault("events", []).append(
        {"utc": offload.utc_now(), "event": name, "detail": detail})
    record["events"] = record["events"][-200:]
    return record


def new_record(host, remote_dir, token, study, folder, prefix=DEFAULT_PREFIX,
               tag=None, local=None, toolchain_id=None, toolchain_dir=None):
    """The offload.json record. T-241: 'toolchain' {id, dir, mount} names the
    remote toolchain folder every container of this job mounts read-only
    (None for the 0.1.x images that carry their toolchain)."""
    layout = remote_layout(remote_dir, token)
    tag = tag or offload.runner_image()
    toolchain = None
    if offload.image_needs_toolchain(tag):
        toolchain_id = toolchain_id or offload.TOOLCHAIN_ID
        folder_tc = validate_remote_dir(toolchain_dir) if toolchain_dir else \
            remote_layout(remote_dir, toolchain_id=toolchain_id)["toolchain"]
        toolchain = {"id": toolchain_id, "dir": folder_tc,
                     "mount": offload.TOOLCHAIN_MOUNT, "custom": bool(toolchain_dir)}
    return {"schema": RECORD_SCHEMA, "host": validate_host(host), "toolchain": toolchain,
            "remote_dir": layout["root"], "token": token,
            "container": validate_name("%s%s" % (prefix, token)), "prefix": prefix,
            "image": {"tag": tag, "id": (local or {}).get("image_id")},
            "remote_workdir": layout["workdir"], "result_zip_remote": layout["result_zip"],
            "study": str(study) if study else None, "folder": str(folder),
            "state": "preparing", "attempts": 0, "created_utc": offload.utc_now(),
            "events": []}


def request_stop(folder):
    """Ask the local poller to stop the remote job (the Run tab's Stop)."""
    path = Path(folder) / STOP_REQUEST
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"epoch": time.time(), "pid": os.getpid()}) + "\n",
                    encoding="utf-8")
    return path


def stop_requested(folder):
    return (Path(folder) / STOP_REQUEST).is_file()


def clear_stop_request(folder):
    try:
        (Path(folder) / STOP_REQUEST).unlink()
    except OSError:
        pass


# ------------------------------------------------------------------ launch
def toolchain_mount(record):
    """['-v', '<toolchain dir>:<TOOLCHAIN_MOUNT>:ro'] of a record (T-241), else
    [] (0.1.x images carry their toolchain)."""
    toolchain = (record or {}).get("toolchain") or {}
    if not toolchain.get("dir"):
        return []
    return ["-v", "%s:%s:ro" % (validate_remote_dir(toolchain["dir"]),
                                offload.TOOLCHAIN_MOUNT)]


def host_label(record):
    """The remote's name for measurement records (T-245): the host of the
    record without the user ('user@solver-host' -> 'solver-host')."""
    host = str((record or {}).get("host") or "").rsplit("@", 1)[-1]
    return host if host and _HOST_RE.match(host) else None


def host_label_env(record):
    """['-e', 'OPTIFEM_HOST_LABEL=<host>'] for the job container, else []."""
    label = host_label(record)
    return ["-e", "OPTIFEM_HOST_LABEL=%s" % label] if label else []


def docker_run_argv(record, memory, resume=False):
    """docker run -d argv of the job container (never --rm: the exit code and
    logs stay readable until the job is imported)."""
    tag = validate_tag(record["image"]["tag"])
    layout = remote_layout(record["remote_dir"], record["token"],
                           (record.get("package") or {}).get("name"))
    argv = ["docker", "run", "-d", "--name", validate_name(record["container"]),
            "--user", "%d:%d" % (int(record["uid"]), int(record["gid"])),
            "--memory", str(memory), "--stop-timeout", "60",
            "--label", "org.optifem.token=%s" % record["token"],
            "-v", "%s:%s" % (layout["root"], CONTAINER_WORK)]
    argv += host_label_env(record)
    argv += toolchain_mount(record) + [tag]
    if resume:
        argv += ["resume", "--workdir", layout["container_workdir"]]
    else:
        argv += ["run", layout["container_package"], "--workdir",
                 layout["container_workdir"]]
    return argv


def launch(transport, record, package, pre, folder, on_line=None):
    """Upload the package (sha256 checked) and start the detached container.
    Updates and writes the record (state launched)."""
    say = on_line or (lambda _text: None)
    package = Path(package)
    layout = remote_layout(record["remote_dir"], record["token"], package.name)
    sha = sha256_file(package)
    record["package"] = {"name": package.name, "sha256": sha,
                         "bytes": package.stat().st_size, "local": str(package),
                         "remote": layout["package"]}
    record["uid"], record["gid"] = pre.get("uid"), pre.get("gid")
    if record["uid"] is None or record["gid"] is None:
        raise SSHError("remote", "remote uid/gid unknown on %s" % transport.host)
    say("copying %s to %s:%s" % (package.name, transport.host, layout["package"]))
    put_verified(transport, package, layout["package"], sha)
    memory = memory_limit(pre.get("mem_available_bytes"))
    record["memory"] = memory
    argv = docker_run_argv(record, memory)
    record["docker_run"] = argv
    result = transport.run(argv, timeout=120)
    if result.rc != 0:
        text = (result.err or result.out).strip()
        if "is already in use" in text:
            raise SSHError("remote", "a container named %s already exists on %s"
                           % (record["container"], transport.host), detail=text)
        raise SSHError("docker", "docker run failed on %s: %s"
                       % (transport.host, text[-400:]), detail=text)
    record["container_id"] = result.out.strip()[:64]
    record["state"] = "launched"
    record["attempts"] = int(record.get("attempts") or 0) + 1
    record["started_utc"] = offload.utc_now()
    event(record, "launched", {"container": record["container"], "memory": memory,
                               "workdir": layout["workdir"]})
    write_record(folder, record)
    say("running on %s: container %s, %s, memory %s"
        % (transport.host, record["container"], layout["workdir"], memory))
    return record


def resume_remote(transport, record, folder, on_line=None):
    """Resume in the SAME remote workdir: re-attach when the container still
    runs, fetch when it already finished, else start `resume` again."""
    say = on_line or (lambda _text: None)
    status = remote_status(transport, record)
    container = status["container"]["status"]
    state = (status.get("state") or {}).get("state")
    if container in ("running", "created", "restarting"):
        event(record, "reattach", {"container": container})
        record["state"] = "running"
        write_record(folder, record)
        say("re-attached to %s on %s (still running)" % (record["container"],
                                                          transport.host))
        return "attached"
    if state == "completed":
        say("the remote job already finished; fetching its results")
        return "finished"
    if not status.get("state"):
        raise SSHError("remote", "nothing to resume on %s: %s has no state.json"
                       % (transport.host, record["remote_workdir"]))
    if container != "missing":
        transport.run(["docker", "rm", validate_name(record["container"])], timeout=60,
                      check=True)
        event(record, "container-removed", {"before": "resume"})
    keys = parse_keys(transport.sh("awk '/^MemAvailable:/{print \"MEMAVAIL_KB=\"$2}' "
                                   "/proc/meminfo", timeout=60).out)
    memory = memory_limit((_int(keys.get("MEMAVAIL_KB"), 0) or 0) * 1024)
    record["memory"] = memory
    argv = docker_run_argv(record, memory, resume=True)
    result = transport.run(argv, timeout=120)
    if result.rc != 0:
        raise SSHError("docker", "docker run (resume) failed on %s: %s"
                       % (transport.host, (result.err or result.out).strip()[-400:]))
    record["container_id"] = result.out.strip()[:64]
    record["attempts"] = int(record.get("attempts") or 0) + 1
    record["state"] = "running"
    clear_stop_request(folder)
    event(record, "resumed", {"memory": memory, "from_state": state,
                              "attempt": record["attempts"]})
    write_record(folder, record)
    say("resumed on %s in the same folder %s (attempt %d)"
        % (transport.host, record["remote_workdir"], record["attempts"]))
    return "resumed"


def send_stop(transport, record):
    """optifem-job stop inside the job container (the runner ends the stage,
    writes the stop record and the stopped result zip). False when the
    container is not running."""
    layout = remote_layout(record["remote_dir"], record["token"])
    result = transport.run(["docker", "exec", validate_name(record["container"]),
                            "optifem-job", "stop", "--workdir",
                            layout["container_workdir"]], timeout=120)
    return result.rc == 0


# ------------------------------------------------------------------ status
STATUS_MARK = "@@OPTIFEM@@"


def status_script(record, log_offset=0):
    layout = remote_layout(record["remote_dir"], record["token"])
    mark = STATUS_MARK
    return "\n".join([
        "W=%s" % shlex.quote(layout["workdir"]),
        "C=%s" % shlex.quote(validate_name(record["container"])),
        "echo NOW=$(date +%s.%N)",
        "S=$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' \"$C\" 2>/dev/null)"
        " || S='missing -1'",
        "echo CONTAINER=$S",
        "echo %s STATE" % mark,
        "cat \"$W/offload/state.json\" 2>/dev/null",
        "echo",
        "echo %s END" % mark,
        "for f in $(find \"$W/work\" -maxdepth 6 -path '*/campaign/progress.json' "
        "2>/dev/null); do",
        "  echo %s PROGRESS $f" % mark,
        "  cat \"$f\" 2>/dev/null; echo",
        "  echo %s END" % mark,
        "done",
        "echo %s LOG" % mark,
        "tail -n +%d \"$W/offload/run.log\" 2>/dev/null | head -n 200" % (int(log_offset) + 1),
        "echo %s END" % mark])


def parse_status(text):
    """{now, container {status, exit_code}, state, progress [{path, payload}],
    log [lines]} from the status script output."""
    head, _sep, rest = (text or "").partition(STATUS_MARK)
    keys = parse_keys(head)
    container = (keys.get("CONTAINER") or "missing -1").split()
    payload = {"now": float(keys.get("NOW") or 0) or None,
               "container": {"status": container[0] if container else "missing",
                             "exit_code": _int(container[1]) if len(container) > 1
                             else None},
               "state": None, "progress": [], "log": []}
    blocks = (STATUS_MARK + rest).split(STATUS_MARK)[1:]
    for block in blocks:
        title, _nl, body = block.partition("\n")
        title = title.strip()
        if title == "END" or not title:
            continue
        if title == "STATE":
            try:
                payload["state"] = json.loads(body.strip()) if body.strip() else None
            except ValueError:
                payload["state"] = None
        elif title.startswith("PROGRESS "):
            try:
                data = json.loads(body.strip())
            except ValueError:
                continue
            if isinstance(data, dict):
                payload["progress"].append({"path": title[len("PROGRESS "):].strip(),
                                            "payload": data})
        elif title == "LOG":
            payload["log"] = [line for line in body.splitlines() if line.strip()]
    return payload


def remote_status(transport, record, log_offset=0):
    result = transport.sh(status_script(record, log_offset), timeout=90)
    if result.rc != 0 and not result.out:
        raise classify(result.rc if result.rc == 255 else 255, result.err,
                       transport.host) if result.rc == 255 else SSHError(
            "remote", "status failed on %s: %s" % (transport.host, result.err.strip()))
    return parse_status(result.out)


def current_stage(state):
    """(index, stage item) of the running stage, else the last started one."""
    stages = (state or {}).get("stages") or []
    for index, item in enumerate(stages):
        if item.get("state") in ("running", "stopping"):
            return index, item
    started = [(index, item) for index, item in enumerate(stages)
               if item.get("state") not in (None, "pending")]
    return started[-1] if started else (None, None)


def mirror_progress(status, record, folder, local_token, pid, now=None):
    """Write the remote progress files of the current stage into folder as
    the local progress files of this poller (root = folder, token = the
    local stage token, pid = the poller, clocks shifted to this machine).
    Returns {stage, files, done, total, failed, phase}."""
    folder = Path(folder)
    now = time.time() if now is None else float(now)
    offset = now - float(status.get("now") or now)
    _index, item = current_stage(status.get("state"))
    if item is None:
        return {"stage": None, "files": []}
    layout = remote_layout(record["remote_dir"], record["token"])
    run_dir = item.get("run_dir") or "."
    root = posixpath.normpath("%s/work/%s" % (layout["container_workdir"], run_dir))
    written = []
    summary = {"stage": REMOTE_STAGE.get(item.get("stage"), item.get("stage")),
               "files": written, "done": 0, "total": 0, "failed": 0, "phase": None}
    newest = None
    from OptiFEM.core import runner as core_runner
    for entry in status.get("progress") or []:
        data = dict(entry["payload"])
        if posixpath.normpath(str(data.get("root") or "")) != root:
            continue
        store = posixpath.normpath(str(data.get("store") or root))
        relative = posixpath.relpath(store, root)
        if relative.startswith(".."):
            continue
        local_store = folder if relative == "." else folder / relative
        for key in ("started_epoch", "updated_epoch"):
            if data.get(key) is not None:
                data[key] = float(data[key]) + offset
        data.update({"root": str(folder), "store": str(local_store),
                     "token": local_token, "pid": int(pid), "boot_id": None,
                     "running_mono": [], "remote": {"host": record.get("host"),
                                                    "store": store,
                                                    "pid": entry["payload"].get("pid")}})
        data.pop("path", None)
        core_runner.write_json_atomic(core_runner.progress_path(local_store), data)
        written.append(str(core_runner.progress_path(local_store)))
        if newest is None or float(data.get("started_epoch") or 0) >= float(
                newest.get("started_epoch") or 0):
            newest = data
    if newest is not None:
        summary.update(done=int(newest.get("done") or 0),
                       total=int(newest.get("total") or 0),
                       failed=int(newest.get("failed") or 0), phase=newest.get("phase"))
    return summary


# ------------------------------------------------------------------ attach
class Attacher:
    """The local poller: follows the remote job until it ends, then fetches
    (and imports, when complete) its result zip. Exit codes: 0 imported,
    1 failed, 2 refused or import refused, 3 stopped, 4 container vanished."""

    def __init__(self, transport, folder, on_stage=None, on_line=None,
                 sleep=time.sleep, clock=time.time, poll_s=POLL_S, importer=None,
                 study_path=None, stop_now=False, max_lost_s=None, remove_after=True):
        self.t = transport
        self.folder = Path(folder)
        self.on_stage = on_stage or (lambda stage: uuid.uuid4().hex)
        self.on_line = on_line or (lambda text: print(text, flush=True))
        self.sleep = sleep
        self.clock = clock
        self.poll_s = float(poll_s)
        self.importer = importer or offload.import_results
        self.study_path = study_path
        self.stop_now = bool(stop_now)
        self.max_lost_s = max_lost_s
        self.remove_after = remove_after
        self.stage = None
        self.token = None
        self.log_offset = 0
        self.stop_sent = False

    def say(self, text):
        self.on_line("optifem-offload: %s" % text)

    def _local_log(self, lines):
        if not lines:
            return
        try:
            with open(str(self.folder / "run.log"), "a", encoding="utf-8") as handle:
                for line in lines:
                    handle.write("remote: %s\n" % line)
        except OSError:
            pass

    def run(self):
        record = read_record(self.folder)
        if record is None:
            raise SSHError("input", "no offload record (%s) in %s" % (RECORD, self.folder))
        self.log_offset = int(record.get("remote_log_lines") or 0)
        lost_since = None
        backoff = self.poll_s
        while True:
            if (self.stop_now or stop_requested(self.folder)) and not self.stop_sent:
                try:
                    sent = send_stop(self.t, record)
                    self.stop_sent = True
                    record["state"] = "stopping"
                    event(record, "stop-sent", {"container_running": sent})
                    write_record(self.folder, record)
                    self.say("stop sent to %s on %s; waiting for the stopped results"
                             % (record["container"], self.t.host))
                except SSHError as exc:
                    self.say("stop not sent yet (%s); retrying" % exc)
            try:
                status = remote_status(self.t, record, self.log_offset)
            except SSHError as exc:
                if exc.kind not in ("route", "remote"):
                    raise
                now = self.clock()
                lost_since = lost_since or now
                if record.get("connection") != "lost":
                    record["connection"] = "lost"
                    event(record, "connection-lost", str(exc))
                    write_record(self.folder, record)
                    self.say("connection to %s lost (%s); retrying - the remote job "
                             "keeps running" % (self.t.host, exc))
                if self.max_lost_s is not None and now - lost_since > self.max_lost_s:
                    record["state"] = record.get("state") or "running"
                    write_record(self.folder, record)
                    self.say("giving up after %.0f s without a connection; press "
                             "Resume to re-attach" % (now - lost_since))
                    return 5, record
                self.sleep(min(60.0, backoff))
                backoff = min(60.0, backoff * 2)
                continue
            backoff = self.poll_s
            if lost_since is not None or record.get("connection") == "lost":
                record["connection"] = "ok"
                event(record, "connection-back", None)
                self.say("connection to %s is back" % self.t.host)
                lost_since = None
            if status["log"]:
                self._local_log(status["log"])
                self.log_offset += len(status["log"])
                record["remote_log_lines"] = self.log_offset
            _index, item = current_stage(status.get("state"))
            stage = REMOTE_STAGE.get((item or {}).get("stage")) if item else None
            if stage and stage != self.stage:
                self.stage = stage
                self.token = self.on_stage(stage)
                self.say("remote stage %s" % stage)
            if self.token:
                summary = mirror_progress(status, record, self.folder, self.token,
                                          os.getpid(), now=self.clock())
                record["progress"] = {key: summary.get(key) for key in
                                      ("stage", "phase", "done", "total", "failed")}
            container = status["container"]["status"]
            remote_state = status.get("state") or {}
            record["remote_state"] = remote_state.get("state")
            if container in ("running", "created", "restarting", "paused"):
                wanted = "stopping" if self.stop_sent else "running"
                if record.get("state") != wanted:
                    record["state"] = wanted
                    event(record, wanted, None)
                write_record(self.folder, record)
                self._wait()
                continue
            return self.finish(record, status)

    def _wait(self):
        """Sleep one poll interval, but wake within 0.5 s for a Stop request
        (the Run tab's Stop reaches the remote runner without a poll delay)."""
        if self.stop_sent or self.stop_now:
            return self.sleep(self.poll_s)
        waited, step = 0.0, min(0.5, self.poll_s)
        while waited < self.poll_s:
            if stop_requested(self.folder):
                return None
            self.sleep(step)
            waited += step
        return None

    # -- the end of the remote job
    def _refused_at_start(self, record):
        """(2, record) when the container's entry point refused to start
        (e.g. a damaged toolchain): state refused, the container removed."""
        try:
            line = container_refusal(self.t, record["container"])
        except SSHError:
            return None
        if not line:
            return None
        record["state"] = "refused"
        record["reason"] = line
        event(record, "refused", line)
        removed = self.t.run(["docker", "rm", validate_name(record["container"])],
                             timeout=60, check=False)
        event(record, "container-removed", {"rc": removed.rc, "after": "refused"})
        write_record(self.folder, record)
        self.say("the remote job did not start on %s: %s" % (self.t.host, line))
        return 2, record

    def finish(self, record, status):
        state = status.get("state") or {}
        outcome = state.get("state")
        container = status["container"]
        record["container_exit"] = container
        record["finished_utc"] = offload.utc_now()
        zip_info = state.get("result_zip") or {}
        if outcome == "completed" and zip_info:
            local = self.folder / "results" / Path(record["result_zip_remote"]).name
            self.say("remote job completed; fetching %s" % local.name)
            fetch_verified(self.t, record["result_zip_remote"], local, zip_info.get("sha256"))
            record["result"] = {"zip": str(local), "sha256": zip_info.get("sha256"),
                                "bytes": zip_info.get("bytes")}
            record["state"] = "fetched"
            event(record, "fetched", record["result"])
            write_record(self.folder, record)
            try:
                result = self.importer(local, study_path=self.study_path or record.get("study"))
            except offload.OffloadError as exc:
                record["reason"] = "import refused: %s" % exc
                event(record, "import-refused", str(exc))
                write_record(self.folder, record)
                self.say("import refused: %s (the result zip is kept: %s)" % (exc, local))
                return 2, record
            record["state"] = "imported"
            record["imported"] = {"dest": result["dest"], "utc": result.get("imported_utc"),
                                  "line": offload.import_text(result)}
            event(record, "imported", result["dest"])
            write_record(self.folder, record)
            self.say("%s; folder %s" % (offload.import_text(result), result["dest"]))
            if self.remove_after and container.get("status") not in ("missing",):
                removed = self.t.run(["docker", "rm", validate_name(record["container"])],
                                     timeout=60, check=False)
                event(record, "container-removed", {"rc": removed.rc})
                write_record(self.folder, record)
            return 0, record
        if outcome in ("stopped", "failed", "refused") and zip_info:
            attempt = int(record.get("attempts") or 1)
            name = "%s%s.%s-%d.zip" % (offload.RESULT_PREFIX, record["token"], outcome,
                                       attempt)
            local = self.folder / "results" / name
            try:
                fetch_verified(self.t, record["result_zip_remote"], local,
                               zip_info.get("sha256"))
                record.setdefault("partial_results", []).append(
                    {"zip": str(local), "sha256": zip_info.get("sha256"),
                     "state": outcome, "attempt": attempt})
            except SSHError as exc:
                self.say("could not fetch the %s result zip: %s" % (outcome, exc))
            record["state"] = outcome
            record["reason"] = state.get("reason")
            event(record, outcome, state.get("reason"))
            write_record(self.folder, record)
            counts = record.get("progress") or {}
            self.say("remote job %s (%s); result zip fetched: %s%s" % (
                outcome, state.get("reason") or "no reason", local.name,
                "; press Resume to continue on %s" % self.t.host
                if outcome == "stopped" else ""))
            if counts.get("total"):
                self.say("%s: %s/%s done" % (counts.get("phase") or counts.get("stage"),
                                             counts.get("done"), counts.get("total")))
            return {"stopped": 3, "refused": 2}.get(outcome, 1), record
        if not state and container.get("status") not in ("missing",):
            refused = self._refused_at_start(record)
            if refused:
                return refused
        if container.get("status") == "missing":
            text = ("the remote container %s on %s is gone (remote state %s); press "
                    "Resume to continue in the same remote folder"
                    % (record["container"], self.t.host, outcome or "unknown"))
        else:
            text = ("the remote container %s on %s ended without a result (exit code "
                    "%s, remote state %s); press Resume to continue in the same "
                    "remote folder" % (record["container"], self.t.host,
                                       container.get("exit_code"), outcome or "unknown"))
        record["state"] = "vanished"
        record["reason"] = text
        event(record, "vanished", text)
        write_record(self.folder, record)
        self.say(text)
        return 4, record


def container_refusal(transport, name):
    """The 'optifem-job: refused: ...' line a container printed when its entry
    point refused to start (T-241: no, a foreign or a damaged toolchain), else
    None."""
    result = transport.sh("docker logs --tail 20 %s 2>&1" % shlex.quote(validate_name(name)),
                          timeout=60, check=False)
    for line in reversed((result.out or "").splitlines()):
        if "optifem-job: refused:" in line or line.startswith("freecadcmd: no FreeCAD"):
            return line.strip()
    return None


def status_text(record):
    """One line for --offload-status and the Run tab."""
    if not record:
        return "no offload record"
    progress = record.get("progress") or {}
    counts = ""
    if progress.get("total"):
        counts = " (%s %s/%s)" % (progress.get("phase") or progress.get("stage"),
                                  progress.get("done"), progress.get("total"))
    state = record.get("state")
    host = record.get("host")
    if state in ("launched", "running"):
        text = "Running on %s%s" % (host, counts)
        if record.get("connection") == "lost":
            text += "; connection lost, retrying"
        return text
    if state == "stopping":
        return "Stopping on %s%s" % (host, counts)
    if state == "imported":
        return "Done on %s; imported into %s" % (
            host, Path((record.get("imported") or {}).get("dest") or "?").name)
    if state == "stopped":
        return "Stopped on %s%s; press Resume to continue there" % (host, counts)
    if state == "vanished":
        return record.get("reason") or "remote container gone; press Resume"
    if state in ("failed", "refused", "fetched"):
        return "Offload %s on %s: %s" % (state, host, record.get("reason") or "see run.log")
    return "Offload %s on %s" % (state, host)


# ------------------------------------------------------------------ agent
AGENT_DIR = "offload-agent"
AGENT_BEAT_S = 2.0
AGENT_STALE_S = 15.0
AGENT_MODES = ("--offload", "--offload-attach", "--offload-resume", "--offload-stop",
               "--offload-status", "--offload-test", "--offload-upload-image")
AGENT_FLAGS = frozenset(AGENT_MODES + (
    "--study", "--workdir", "--host", "--remote-dir", "--offload-stages",
    "--optimize-samples", "--optimize-seed", "--selection", "--timeout", "--mesh-size",
    "--mesh-order", "--offload-workers", "--offload-threads", "--offload-token",
    "--offload-prefix", "--offload-image", "--offload-image-tar", "--json",
    "--converge-levels", "--converge-ratio", "--converge-targets", "--plan-only",
    "--offload-toolchain-dir", "--offload-toolchain-tar"))


def agent_dir(environ=None):
    environ = os.environ if environ is None else environ
    if environ.get("OPTIFEM_OFFLOAD_AGENT_DIR"):
        return Path(os.path.expanduser(environ["OPTIFEM_OFFLOAD_AGENT_DIR"]))
    from OptiFEM.core import paraview
    return paraview.appdata_dir() / "OptiFEM" / AGENT_DIR


def in_snap(environ=None):
    environ = os.environ if environ is None else environ
    return bool(environ.get("SNAP") or environ.get("SNAP_NAME"))


def _pid_running(pid):
    """True/False when the pid can be checked, None when it cannot (no pid,
    or a confined process that may not signal it): unknown is not dead."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return None
    return True


def _read_agent_json(path):
    """agent.json, retried once: an agent older than T-248 wrote it in place,
    so a read can catch it half written."""
    for attempt in range(2):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            if attempt:
                return None
            time.sleep(0.05)
    return None


def agent_status(directory=None, now=None):
    """T-248: is the offload agent running? Fresh heartbeat AND (where it can
    be checked) a live pid; a clean stop is marked in agent.json.
    -> {running, state (missing|stopped|stale|exited|running), text, pid,
    age_s, busy (the request it is working on, or None), busy_s, dir, info}."""
    directory = Path(directory or agent_dir())
    now = time.time() if now is None else now
    status = {"running": False, "state": "missing", "pid": None, "age_s": None,
              "busy": None, "busy_s": None, "dir": str(directory), "info": None,
              "text": "no agent has run here (%s)" % directory}
    info = _read_agent_json(directory / "agent.json")
    if not isinstance(info, dict):
        return status
    try:
        age = now - float(info.get("heartbeat_epoch") or 0)
    except (TypeError, ValueError):
        age = float("inf")
    info["age_s"] = round(age, 1)
    status.update(info=info, pid=info.get("pid"), age_s=info["age_s"])
    busy = info.get("busy") if isinstance(info.get("busy"), dict) else None
    if info.get("stopped"):
        status.update(state="stopped", text="the agent was stopped at %s"
                      % (info.get("stopped_utc") or "?"))
    elif age > AGENT_STALE_S:
        status.update(state="stale", text="last agent heartbeat %.0f s ago" % age)
    elif _pid_running(info.get("pid")) is False:
        status.update(state="exited", text="agent pid %s has exited" % info.get("pid"))
    else:
        status.update(running=True, state="running", busy=busy,
                      text="agent pid %s, heartbeat %.0f s ago" % (info.get("pid"), age))
        if busy:
            try:
                status["busy_s"] = round(now - float(busy.get("since_epoch") or now), 1)
            except (TypeError, ValueError):
                status["busy_s"] = None
    return status


def agent_alive(directory=None, now=None):
    """(alive, info) from the agent's heartbeat file (and pid, T-248)."""
    status = agent_status(directory, now=now)
    return status["running"], status["info"]


def agent_busy_text(status):
    """'busy with --offload-test for 12 s' from agent_status(), else ''."""
    busy = (status or {}).get("busy") or {}
    if not busy:
        return ""
    text = "busy with %s %s" % (busy.get("kind") or "request", busy.get("mode") or "")
    if (status or {}).get("busy_s") is not None:
        text += " for %.0f s" % status["busy_s"]
    return "%s (request %s)" % (text.replace("  ", " "), busy.get("id"))


AGENT_MISSING = ("Start the offload agent first (the FreeCAD snap cannot run ssh): "
                 "in a terminal run  python3 %s --offload-agent  (or open "
                 "\u201cOptiFEM offload agent\u201d from the applications menu)")


def agent_missing_text():
    return AGENT_MISSING % (offload.ADDON_DIR / "cli" / "run_study.py")


def check_agent_argv(argv):
    """Refuse anything but the offload subcommands of run_study.py."""
    argv = [str(item) for item in argv or []]
    if not argv or not any(item in AGENT_MODES for item in argv):
        raise SSHError("input", "agent request is not an offload command")
    for item in argv:
        if item.startswith("-") and item.split("=", 1)[0] not in AGENT_FLAGS:
            raise SSHError("input", "agent request has a flag that is not allowed: %s"
                           % item)
        if "\n" in item or "\0" in item:
            raise SSHError("input", "agent request has a control character")
    return argv


def agent_submit(argv, kind="launch", log=None, directory=None, timeout=20.0,
                 sleep=time.sleep, clock=time.time, cancelled=None, on_wait=None):
    """Hand a run_study offload command to the agent and wait for its answer:
    launch -> {pid, command}; call -> {rc, stdout, stderr}.

    T-248: while waiting the agent is re-checked on every poll; if it stops
    (stale heartbeat, exited pid, clean stop) the wait ends with
    SSHError('agent'). cancelled() -> True withdraws a request the agent has
    not picked up yet (SSHError('cancelled')); a 'call' is abandoned even
    when picked up, a picked-up 'launch' is waited for (its poller runs).
    on_wait(elapsed_s, agent_status) is called on every poll."""
    directory = Path(directory or agent_dir())
    status = agent_status(directory)
    if not status["running"]:
        raise SSHError("agent", agent_missing_text(), detail=status)
    argv = check_agent_argv(argv)
    ident = "%d-%s" % (int(clock() * 1000), uuid.uuid4().hex[:8])
    request = {"id": ident, "kind": kind, "argv": argv, "log": str(log) if log else None,
               "utc": offload.utc_now()}
    folder = directory / "requests"
    folder.mkdir(parents=True, exist_ok=True)
    temp = folder / (".%s.tmp" % ident)
    temp.write_text(json.dumps(request), encoding="utf-8")
    queued = folder / ("%s.json" % ident)
    os.replace(str(temp), str(queued))
    answer = directory / "responses" / ("%s.json" % ident)
    started = clock()
    deadline = started + float(timeout)

    def withdraw():
        try:
            queued.unlink()
            return True
        except OSError:
            return False

    while clock() < deadline:
        if answer.is_file():
            try:
                data = json.loads(answer.read_text(encoding="utf-8"))
            except ValueError:
                sleep(0.1)
                continue
            try:
                answer.unlink()
            except OSError:
                pass
            if data.get("error"):
                raise SSHError("agent", data["error"])
            return data
        if cancelled is not None and cancelled():
            if withdraw() or kind == "call":
                raise SSHError("cancelled", "cancelled while waiting for the offload agent")
            cancelled = None  # a launch the agent already took: wait for its pid
        status = agent_status(directory)
        if not status["running"]:
            withdraw()
            raise SSHError("agent", agent_missing_text(), detail=status)
        if on_wait is not None:
            on_wait(clock() - started, status)
        sleep(0.2)
    withdraw()
    raise SSHError("agent", "the offload agent did not answer within %.0f s" % timeout,
                   detail={"timeout": True})


def _agent_launch(script, argv, log):
    log_path = Path(log) if log else None
    handle = open(str(log_path), "ab") if log_path else subprocess.DEVNULL
    try:
        if log_path:
            log_path.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen([sys.executable, str(script)] + list(argv),
                                stdin=subprocess.DEVNULL, stdout=handle,
                                stderr=subprocess.STDOUT, start_new_session=True,
                                close_fds=True)
    finally:
        if log_path:
            handle.close()
    return proc


def _write_json_atomic(path, payload):
    temp = path.with_name(".%s.%d.tmp" % (path.name, threading.get_ident()))
    temp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(str(temp), str(path))


class AgentHeartbeat:
    """T-248: agent.json written every AGENT_BEAT_S from its own thread, so a
    long request (Test connection over ssh, up to minutes) never makes a live
    agent look dead; it names the request the agent is working on."""

    def __init__(self, directory, script):
        self.path = Path(directory) / "agent.json"
        self.base = {"pid": os.getpid(), "python": sys.executable, "script": str(script),
                     "started_utc": offload.utc_now()}
        self.busy = None
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None

    def beat(self, **extra):
        with self.lock:
            payload = dict(self.base, heartbeat_epoch=time.time(),
                           heartbeat_utc=offload.utc_now(), busy=self.busy, **extra)
            try:
                _write_json_atomic(self.path, payload)
            except OSError:
                pass
            return payload

    def set_busy(self, request=None):
        with self.lock:
            self.busy = request
        return self.beat()

    def _run(self):
        while not self.stop_event.wait(AGENT_BEAT_S):
            self.beat()

    def start(self):
        self.beat()
        self.thread = threading.Thread(target=self._run, name="optifem-agent-heartbeat",
                                       daemon=True)
        self.thread.start()
        return self

    def stop(self, stopped=False):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=AGENT_BEAT_S + 1)
        if stopped:
            self.busy = None
            self.beat(stopped=True, stopped_utc=offload.utc_now())


def _agent_mode(argv):
    return next((item for item in argv or [] if item in AGENT_MODES), None)


def _prune_responses(directory, max_age_s=3600.0):
    """Answers nobody collected (a cancelled wait) are removed after an hour."""
    cutoff = time.time() - max_age_s
    for path in (directory / "responses").glob("*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass


def agent_serve(directory=None, once=False, sleep=time.sleep, script=None,
                launcher=None, caller=None, on_line=None, max_loops=None,
                beat_thread=True):
    """The agent loop (host python3, outside the snap): heartbeat (T-248: from
    its own thread, naming the current request), then run each request:
    'launch' starts run_study.py detached (log appended to the request's log),
    'call' runs it and returns its output. Quitting (Ctrl-C) marks agent.json
    stopped so the Run tab says so at once."""
    directory = Path(directory or agent_dir())
    script = Path(script or offload.ADDON_DIR / "cli" / "run_study.py")
    say = on_line or (lambda text: print(text, flush=True))
    launcher = launcher or (lambda argv, log: _agent_launch(script, argv, log))
    caller = caller or (lambda argv: subprocess.run(
        [sys.executable, str(script)] + list(argv), capture_output=True, text=True,
        timeout=600, stdin=subprocess.DEVNULL))
    (directory / "requests").mkdir(parents=True, exist_ok=True)
    (directory / "responses").mkdir(parents=True, exist_ok=True)
    heart = AgentHeartbeat(directory, script)
    if beat_thread:
        heart.start()
    else:
        heart.beat()
    children = []
    loops = 0
    say("optifem-offload agent: serving %s (pid %d); Ctrl-C to quit"
        % (directory, os.getpid()))
    finished = False
    try:
        while True:
            heart.beat()
            children = [child for child in children if child.poll() is None]
            for path in sorted((directory / "requests").glob("*.json")):
                try:
                    request = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                finally:
                    try:
                        path.unlink()
                    except OSError:
                        pass
                ident = str(request.get("id") or path.stem)
                if not re.match(r"^[A-Za-z0-9-]+$", ident):
                    continue
                answer = {"id": ident}
                heart.set_busy({"id": ident, "kind": request.get("kind") or "launch",
                                "mode": _agent_mode(request.get("argv")),
                                "since_epoch": time.time(), "since_utc": offload.utc_now()})
                try:
                    argv = check_agent_argv(request.get("argv"))
                    if request.get("kind") == "call":
                        done = caller(argv)
                        answer.update(rc=done.returncode, stdout=done.stdout,
                                      stderr=done.stderr[-4000:])
                    else:
                        child = launcher(argv, request.get("log"))
                        children.append(child)
                        answer.update(pid=child.pid, command=[sys.executable, str(script)]
                                      + argv)
                    say("optifem-offload agent: %s %s -> %s" % (
                        request.get("kind"), " ".join(argv[:4]),
                        answer.get("pid") or "rc %s" % answer.get("rc")))
                except Exception as exc:  # answer every request
                    answer["error"] = "%s: %s" % (type(exc).__name__, exc)
                finally:
                    heart.set_busy(None)
                out = directory / "responses" / ("%s.json" % ident)
                _write_json_atomic(out, answer)
            _prune_responses(directory)
            loops += 1
            if once or (max_loops is not None and loops >= max_loops):
                finished = True
                return loops
            sleep(AGENT_BEAT_S if not children else 0.5)
    finally:
        # A test's once/max_loops run leaves the agent looking alive; a real
        # quit (Ctrl-C, an error) marks it stopped.
        heart.stop(stopped=not finished)


__all__ = ["SSHError", "Transport", "Result", "validate_host", "validate_remote_dir",
           "validate_name", "validate_tag", "classify", "preflight", "preflight_line",
           "local_image", "decide_image", "load_space", "ensure_image",
           "local_toolchain", "toolchain_state", "decide_toolchain", "ensure_toolchain",
           "toolchain_setup_script", "toolchain_mount", "container_refusal",
           "pieces_text", "tar_dirs", "artifact_dirs", "artifacts_dir",
           "upload_resumable", "put_verified", "fetch_verified", "remote_layout",
           "workdir_estimate", "memory_limit", "docker_run_argv", "launch",
           "resume_remote", "send_stop", "remote_status", "parse_status",
           "mirror_progress", "current_stage", "Attacher", "read_record",
           "write_record", "new_record", "event", "mesh_override",
           "record_mesh_override", "mesh_override_argv", "request_stop", "stop_requested",
           "clear_stop_request", "status_text", "agent_dir", "agent_alive",
           "agent_status", "agent_busy_text", "AgentHeartbeat",
           "agent_submit", "agent_serve", "check_agent_argv", "in_snap",
           "agent_missing_text", "RECORD", "STOP_REQUEST", "DEFAULT_PREFIX",
           "ACTIVE_STATES", "FINAL_STATES"]
