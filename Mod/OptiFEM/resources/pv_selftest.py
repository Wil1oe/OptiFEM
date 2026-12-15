"""T-191: run pvbatch --selftest inside FreeCAD, safely.

Executed through freecad.cmd -c "import os, runpy; runpy.run_path(os.environ['OPTIFEM_PROBE'])"
so the -c body stays tiny. Never signals a process group, never hard-exits.
"""

import json
import os
import subprocess
import sys
import time


def tail(path, lines=40):
    try:
        with open(path, "r", errors="replace") as handle:
            data = handle.read().splitlines()
    except OSError:
        return ""
    return "\n".join(data[-lines:])


binary = os.environ["OPTIFEM_CHECK_BIN"]
lib = os.environ["OPTIFEM_LIB"]
script = os.environ["OPTIFEM_SCRIPT"]
out_path = os.environ["OPTIFEM_OUT"]
err_path = os.environ["OPTIFEM_ERR"]
result_path = os.environ.get("OPTIFEM_RESULT", "")
timeout = float(os.environ.get("OPTIFEM_TIMEOUT", "180"))

env = {
    "HOME": os.environ.get("HOME", ""),
    "PATH": os.environ.get("PATH", ""),
    "LD_LIBRARY_PATH": lib,
    "QT_QPA_PLATFORM": "offscreen",
    "LIBGL_ALWAYS_SOFTWARE": "1",
}
command = [binary, "--force-offscreen-rendering", script, "--selftest"]
start = time.monotonic()
code = None
timed_out = False
with open(out_path, "w", encoding="utf-8") as out_handle, \
        open(err_path, "w", encoding="utf-8") as err_handle:
    process = subprocess.Popen(command, env=env, start_new_session=True,
                               stdout=out_handle, stderr=err_handle)
    while time.monotonic() - start < timeout:
        code = process.poll()
        if code is not None:
            break
        time.sleep(0.05)
    if code is None:
        timed_out = True
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except Exception:
            pass

stdout = ""
try:
    with open(out_path, "r", errors="replace") as handle:
        stdout = handle.read()
except OSError:
    pass
stderr_text = tail(err_path, 40)
ok = (not timed_out) and code == 0 and "SELFTEST_OK" in stdout
reason = ""
if not ok:
    import re
    match = re.search(r"error while loading shared libraries: ([^:]+):", stderr_text)
    if match:
        reason = match.group(1)
    else:
        reason = "timeout" if timed_out else "SELFTEST_OK not observed"
payload = {
    "ok": ok,
    "rc": None if timed_out else code,
    "timed_out": timed_out,
    "reason": reason,
    "stdout_tail": "\n".join(stdout.splitlines()[-40:]),
    "stderr_tail": stderr_text,
    "env": ["HOME", "PATH", "LD_LIBRARY_PATH", "QT_QPA_PLATFORM",
            "LIBGL_ALWAYS_SOFTWARE"],
    "verified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "command": " ".join(command),
}
if result_path:
    with open(result_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
print("RC=%s" % ("timeout" if timed_out else code))
print("STDOUT_TAIL:")
print(payload["stdout_tail"])
print("STDERR_TAIL:")
print(payload["stderr_tail"])
sys.stdout.flush()
sys.stderr.flush()
sys.exit(0 if ok else 1)
