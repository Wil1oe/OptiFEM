#!/usr/bin/env python3
"""OptiFEM test harness.

Runs unittest discovery per category and writes test_report.json.
Works under both plain python3 (unit only) and freecadcmd (all categories).
"""
import argparse
import functools
import importlib.util
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CATEGORIES = ["unit", "integration", "golden", "acceptance"]
NEEDS_FREECAD = {"integration", "golden", "acceptance"}
# T-224: categories that mesh and solve; they must run with the real meminfo.
SOLVING_CATEGORIES = ("integration", "golden", "acceptance")
MEMINFO_ENV = ("OPTIFEM_MEMINFO", "OPTIFEM_TESTING")
PROC_MEMINFO = "/proc/meminfo"

TOOLS = {
    "freecadcmd": "freecadcmd",
    "ccx": "ccx",
    "gmsh": "gmsh",
    "pdflatex": "pdflatex",
    "paraview": "paraview",
}


# G-056 / T-214: the suite must never read or write the operator's real
# install. OPTIFEM_APPDATA is the documented plugin-root override honoured by
# core path resolution (paraview.appdata_dir/config_paths, pv_vendor,
# apply_optimum logs and backups); OPTIFEM_CONFIG_DIR/LOG_DIR/DB_PATH cover
# core/paths.py. Tool overrides from the caller's shell are scrubbed so
# discovery tests only see what a test sets itself.
ISOLATION_ENV = "OPTIFEM_APPDATA"
SCRUBBED_ENV = ("PARAVIEW_BIN", "APPDATA", "OPTIFEM_FREECAD", "OPTIFEM_CCX",
                "OPTIFEM_PDFLATEX", "OPTIFEM_LOCK_TOKEN", "OPTIFEM_PARAVIEW_URL",
                "OPTIFEM_PARAVIEW_SHA256", "OPTIFEM_TINYTEX_URL",
                "OPTIFEM_TINYTEX_BUNDLE_URL", "OPTIFEM_LIB_DIRS",
                "OPTIFEM_CHECK_BIN")


# G-135 (T-249): the machine settings file (Offload to / SSH host) and the
# offload-agent spool are operator state too. They get their own temp paths
# unless the caller already set them (the container harness does), and a
# caller value inside the operator's real OptiFEM state is replaced.
OPERATOR_STATE_ENV = ("OPTIFEM_SETTINGS_FILE", "OPTIFEM_OFFLOAD_AGENT_DIR")
ISOLATED_MARKER = "OPTIFEM_TEST_ISOLATION"
OPERATOR_STATE_DIRS = (("OptiFEM", "config"), ("OptiFEM", "offload-agent"))


def operator_appdata_roots(environ=None, home=None):
    """FreeCAD app-data roots that may hold the operator's real OptiFEM state.

    Taken from the caller's environment BEFORE isolation: an APPDATA or
    OPTIFEM_APPDATA the caller exported, SNAP_USER_COMMON, the snap common
    folder, and the user-local FreeCAD folder (core/paraview.appdata_dir)."""
    environ = os.environ if environ is None else environ
    home = home or environ.get("HOME") or os.path.expanduser("~")
    roots = []
    candidates = [environ.get("OPTIFEM_APPDATA"), environ.get("APPDATA"),
                  environ.get("SNAP_USER_COMMON"),
                  os.path.join(home, "snap", "freecad", "common"),
                  os.path.join(home, ".local", "share", "FreeCAD")]
    real_home = environ.get("SNAP_REAL_HOME")
    if real_home:
        candidates += [os.path.join(real_home, "snap", "freecad", "common"),
                       os.path.join(real_home, ".local", "share", "FreeCAD")]
    for candidate in candidates:
        if not candidate:
            continue
        path = os.path.realpath(os.path.expanduser(candidate))
        if path not in roots:
            roots.append(path)
    return roots


def operator_state_dirs(environ=None, home=None):
    """<root>/OptiFEM/config and <root>/OptiFEM/offload-agent of every root."""
    dirs = []
    for root in operator_appdata_roots(environ, home):
        for parts in OPERATOR_STATE_DIRS:
            path = os.path.join(root, *parts)
            if path not in dirs:
                dirs.append(path)
    return dirs


def inside_any(path, dirs):
    """True when path is one of dirs or below one of them."""
    if not path:
        return False
    try:
        path = os.path.realpath(os.path.expanduser(str(path)))
    except (TypeError, ValueError):
        return False
    for directory in dirs:
        if path == directory or path.startswith(directory.rstrip(os.sep) + os.sep):
            return True
    return False


class OperatorStateAudit:
    """Audit hook (sys.addaudithook) recording every file access of a test
    inside the operator's real OptiFEM state (G-135 guard). Installed once by
    the __main__ run; violations fail the category with the test named."""

    EVENTS = ("open", "os.mkdir", "os.rename", "os.remove", "os.rmdir",
              "os.listdir", "os.scandir", "shutil.rmtree", "shutil.copyfile")

    def __init__(self, dirs):
        self.dirs = [os.path.realpath(path) for path in dirs]
        self.current = None
        self.violations = []

    def __call__(self, event, args):
        if event not in self.EVENTS or not args:
            return
        for value in args[:2]:
            if isinstance(value, bytes):
                value = value.decode("utf-8", "replace")
            if isinstance(value, os.PathLike):
                value = os.fspath(value)
            if isinstance(value, str) and inside_any(value, self.dirs):
                self.violations.append({"test": self.current or "(outside a test)",
                                        "event": event, "path": value})
                return

    def take(self):
        found, self.violations = self.violations, []
        return found


# G-130 (T-249): the offload image's 0.2.0 freecadcmd wrapper exports
# PYTHONHOME (and PREFIX/PATH_TO_FREECAD_LIBDIR) for the AppImage Python.
# The suite's own children (install.sh helpers, stub workers, host python3
# probes) are system python3s that die with "No module named 'encodings'"
# when they inherit it. Inside FreeCAD the harness drops them (FreeCAD finds
# its own home; a wrapper sets them again for FreeCAD children). This
# replaces the external PYTHONHOME shim T-243..T-248 needed.
FREECAD_LIB_ENV = ("PREFIX", "PATH_TO_FREECAD_LIBDIR")


def _under(path, root):
    path = os.path.abspath(str(path))
    root = os.path.abspath(str(root))
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def scrub_freecad_python_env(environ=None, inside_freecad=None):
    """Drop FreeCAD's interpreter variables for the suite's children; returns
    the removed names. Only inside FreeCAD (a plain python3 run is left as
    the caller set it)."""
    environ = os.environ if environ is None else environ
    if inside_freecad is None:
        inside_freecad = "FreeCAD" in sys.modules or freecad_available()
    if not inside_freecad:
        return []
    removed = []
    home = environ.pop("PYTHONHOME", None)
    if home is not None:
        removed.append("PYTHONHOME")
    listed = environ.get("OPTIFEM_FREECAD_ENV", "").replace(",", " ").split()
    for name in FREECAD_LIB_ENV + tuple(listed):
        if name == "PYTHONPATH" or name not in environ:
            continue
        if name in listed or (home and (_under(environ[name], home)
                                        or _under(home, environ[name]))):
            environ.pop(name)
            removed.append(name)
    return removed


def isolate_environment(environ=None, base=None):
    """Point every OptiFEM user path at a fresh temp dir; return its root.

    Called once per run, before any test module (and so any OptiFEM module)
    is imported. Production code is unaffected: it only changes behaviour
    when these variables are set.
    """
    environ = os.environ if environ is None else environ
    protected = operator_state_dirs(environ)
    root = tempfile.mkdtemp(prefix="optifem-tests-", dir=base)
    appdata = os.path.join(root, "appdata")
    config = os.path.join(root, "config")
    for path in (appdata, config):
        os.makedirs(path, exist_ok=True)
    for key in SCRUBBED_ENV:
        environ.pop(key, None)
    environ[ISOLATION_ENV] = appdata
    environ["OPTIFEM_CONFIG_DIR"] = config
    environ["OPTIFEM_LOG_DIR"] = os.path.join(config, "logs")
    environ["OPTIFEM_DB_PATH"] = os.path.join(config, "optifem.db")
    defaults = {"OPTIFEM_SETTINGS_FILE": os.path.join(config, "settings.json"),
                "OPTIFEM_OFFLOAD_AGENT_DIR": os.path.join(root, "offload-agent")}
    for key in OPERATOR_STATE_ENV:
        value = environ.get(key)
        if value and inside_any(value, protected):
            print("run_tests: %s=%s is inside the operator's OptiFEM state; "
                  "using %s" % (key, value, defaults[key]), file=sys.stderr)
            value = None
        environ[key] = value or defaults[key]
    environ[ISOLATED_MARKER] = root
    scrub_freecad_python_env(environ)
    # T-224 (G-104): no global fake meminfo. Solving categories must see the
    # real /proc/meminfo so the memory guard protects the machine; unit tests
    # that need a deterministic reading scope one themselves
    # (tests/envguard.fake_meminfo). A caller's leaked override is dropped.
    for key in MEMINFO_ENV:
        environ.pop(key, None)
    return root


def meminfo_violation(category, environ=None):
    """Why `category` must not start, or None (T-224 guard of the guard).

    A solving category may only start when OPTIFEM_MEMINFO is unset or names
    /proc/meminfo, so the memory guard sees the machine's real memory.
    """
    if category not in SOLVING_CATEGORIES:
        return None
    environ = os.environ if environ is None else environ
    path = environ.get("OPTIFEM_MEMINFO")
    if not path or os.path.abspath(path) == PROC_MEMINFO:
        return None
    return ("OPTIFEM_MEMINFO=%s is set before the solving category %r: the memory "
            "guard would not see the real %s; refusing to run" % (path, category,
                                                                   PROC_MEMINFO))


def _guard_skips_module():
    try:
        from tests import envguard
    except Exception:  # pragma: no cover - the tests package is always here
        return None
    return envguard


def _wrap_setup(function, envguard):
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except BaseException as exc:
            skip = envguard.skip_for_guard(exc)
            if skip is not None:
                raise skip from None
            if isinstance(exc, SystemExit):
                # Any other SystemExit in setUpClass would end the whole run.
                raise RuntimeError("SystemExit in test setup: %s" % (exc.code,)) from None
            raise
    wrapper._optifem_guard_wrapped = True
    return wrapper


def guard_setups(suite, envguard=None):
    """G-137: every setUp/setUpClass of the suite's test classes turns a
    memory-guard refusal into the 'memory guard refused: ...' SKIP and any
    other SystemExit into an error (unittest lets a SystemExit escape
    setUpClass and stop the run). Returns the number of classes wrapped."""
    envguard = envguard or _guard_skips_module()
    if envguard is None:
        return 0
    classes = []

    def walk(item):
        if isinstance(item, unittest.TestSuite):
            for child in item:
                walk(child)
        elif isinstance(item, unittest.TestCase) and type(item) not in classes:
            classes.append(type(item))
    walk(suite)
    for klass in classes:
        if "_optifem_guard_wrapped" in vars(klass):
            continue
        klass.setUpClass = classmethod(_wrap_setup(klass.setUpClass.__func__, envguard))
        setup = klass.setUp
        if not getattr(setup, "_optifem_guard_wrapped", False):
            klass.setUp = _wrap_setup(setup, envguard)
        klass._optifem_guard_wrapped = True
    return len(classes)


def guard_skip_count(skipped, envguard=None):
    envguard = envguard or _guard_skips_module()
    if envguard is None:
        return 0
    return sum(1 for _test, reason in skipped if envguard.is_memory_guard_skip(reason))


def prerequisites():
    return {name: bool(shutil.which(cmd)) for name, cmd in TOOLS.items()}


def freecad_available():
    return importlib.util.find_spec("FreeCAD") is not None


def discover(category):
    path = os.path.join(ROOT, "tests", category)
    if not os.path.isdir(path):
        return unittest.TestSuite()
    return unittest.defaultTestLoader.discover(
        path, pattern="test_*.py", top_level_dir=ROOT
    )


def category_status(tests, failures, errors, skipped=0):
    """Zero discovered tests is EMPTY; all-skipped is SKIP; never falsely pass."""
    if tests == 0:
        return "empty"
    if failures or errors:
        return "fail"
    if skipped == tests:
        return "skip"
    return "pass"


class _PerTestTimeoutResult(unittest.TextTestResult):
    """Bound every test so the suite can never hang forever."""

    timeout = 0
    audit = None

    def __init__(self, stream=None, descriptions=True, verbosity=1, timeout=0,
                 audit=None):
        super().__init__(stream, descriptions, verbosity)
        self.timeout = timeout
        self.audit = audit

    def startTest(self, test):
        if self.audit is not None:
            self.audit.current = test.id()
        super().startTest(test)
        if self.timeout and hasattr(signal, "SIGALRM"):
            signal.setitimer(signal.ITIMER_REAL, self.timeout)

    def stopTest(self, test):
        if self.timeout and hasattr(signal, "SIGALRM"):
            signal.setitimer(signal.ITIMER_REAL, 0)
        super().stopTest(test)


def _timeout_handler(signum, frame):
    raise TimeoutError("per-test timeout exceeded")


def main(argv=None, audit=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--unit", action="store_true")
    parser.add_argument("--integration", action="store_true")
    parser.add_argument("--golden", action="store_true")
    parser.add_argument("--acceptance", action="store_true")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--timeout-per-test", type=float, default=600.0,
                        help="seconds before a single test is aborted (0 disables)")
    args = parser.parse_args(argv)

    selected = []
    if args.all or not any([args.unit, args.integration, args.golden, args.acceptance]):
        selected = CATEGORIES
    else:
        if args.unit:
            selected.append("unit")
        if args.integration:
            selected.append("integration")
        if args.golden:
            selected.append("golden")
        if args.acceptance:
            selected.append("acceptance")

    prereq = prerequisites()
    prereq["FreeCAD_module"] = freecad_available()
    report = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "python": sys.executable,
        "categories": {},
        "prerequisites": prereq,
        "manual_required": [],
        "isolation": {key: os.environ.get(key, "") for key in
                      (ISOLATION_ENV,) + OPERATOR_STATE_ENV},
    }

    total_failures = 0
    total_errors = 0
    total_empty = 0
    if args.timeout_per_test and hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, _timeout_handler)
    result_factory = functools.partial(_PerTestTimeoutResult,
                                       timeout=args.timeout_per_test, audit=audit)
    total_guard_skips = 0

    for category in selected:
        violation = meminfo_violation(category)
        if violation:
            print("run_tests: %s" % violation, file=sys.stderr, flush=True)
            report["categories"][category] = {
                "status": "fail", "discovered": 0, "tests": 0, "failures": 0,
                "errors": 1, "skipped": 0, "duration_s": 0, "reason": violation}
            total_errors += 1
            break
        # Discovery is authoritative: categories are never pre-blocked, so a
        # host without FreeCAD reports SKIP with the test's named reason instead
        # of a silent zero-test pass.
        suite = discover(category)
        guard_setups(suite)
        discovered = suite.countTestCases()
        start = time.time()
        result = unittest.TextTestRunner(verbosity=2, resultclass=result_factory).run(suite)
        duration = round(time.time() - start, 3)
        failures = len(result.failures)
        errors = len(result.errors)
        skipped = len(result.skipped)
        guard_skipped = guard_skip_count(result.skipped)
        total_guard_skips += guard_skipped
        violations = audit.take() if audit is not None else []
        if violations:
            for item in violations:
                print("run_tests: OPERATOR STATE touched by %(test)s: %(event)s %(path)s"
                      % item, file=sys.stderr, flush=True)
            errors += len({item["test"] for item in violations})
        status = category_status(result.testsRun, failures, errors, skipped)
        if discovered == 0:
            status = "empty"
            total_empty += 1
        total_failures += failures
        total_errors += errors
        entry = {
            "status": status,
            "discovered": discovered,
            "tests": result.testsRun,
            "failures": failures,
            "errors": errors,
            "skipped": skipped,
            "skipped_memory_guard": guard_skipped,
            "duration_s": duration,
        }
        if violations:
            entry["operator_state_violations"] = violations[:50]
        if status == "skip":
            reasons = []
            for _test, message in result.skipped:
                text = str(message).strip()
                if text and text not in reasons:
                    reasons.append(text)
            entry["reason"] = "; ".join(reasons)[:300]
        report["categories"][category] = entry

    report["skipped_memory_guard"] = total_guard_skips
    with open(os.path.join(ROOT, "test_report.json"), "w") as handle:
        json.dump(report, handle, indent=2)
        handle.write("\n")
        # G-142 (T-252): the report is on disk before any teardown can crash.
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            pass

    if args.json:
        print(json.dumps(report, indent=2))
        print("run_tests: skipped (memory guard): %d" % total_guard_skips,
              file=sys.stderr, flush=True)
    else:
        for category, data in report["categories"].items():
            print("%s: %s (discovered %d, ran %d, %d fail, %d err, %d skip, %s s)"
                  % (category, data["status"], data.get("discovered", 0), data["tests"],
                     data["failures"], data["errors"], data["skipped"],
                     data.get("duration_s", 0)))
            if data.get("skipped_memory_guard"):
                print("%s: skipped (memory guard): %d"
                      % (category, data["skipped_memory_guard"]))
            if data["status"] == "empty":
                print("%s: NO TESTS DISCOVERED" % category)
            if data["status"] == "skip":
                print("%s: SKIP - %s" % (category, data.get("reason", "all tests skipped")))
        print("skipped (memory guard): %d" % total_guard_skips)

    return 0 if total_failures == 0 and total_errors == 0 and total_empty == 0 else 1


# G-142 (T-252): freecadcmd can crash in Qt/FreeCAD teardown (offscreen
# SIGSEGV) after every category passed, so the process exit code was 1 (or
# 139) instead of the suite's result. Under FreeCAD the harness flushes and
# leaves with os._exit(code) before that teardown runs. OPTIFEM_TESTS_HARD_EXIT
# forces it on (1) or off (0) for the exit-code tests.
HARD_EXIT_ENV = "OPTIFEM_TESTS_HARD_EXIT"


def hard_exit_wanted(environ=None, modules=None):
    """True when run_tests must end with os._exit (under FreeCAD/freecadcmd)."""
    environ = os.environ if environ is None else environ
    modules = sys.modules if modules is None else modules
    forced = environ.get(HARD_EXIT_ENV)
    if forced in ("0", "1"):
        return forced == "1"
    if "FreeCAD" in modules or "FreeCADGui" in modules:
        return True
    name = os.path.basename(sys.executable or "").lower()
    return name.startswith("freecad")


def finish(code, environ=None, modules=None, exit_now=None):
    """Flush stdout/stderr, then exit with code: os._exit under FreeCAD (no
    Qt/FreeCAD teardown), sys.exit otherwise."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    if hard_exit_wanted(environ, modules):
        (exit_now or os._exit)(int(code))
        return int(code)
    sys.exit(code)


if __name__ == "__main__":
    _PROTECTED = operator_state_dirs()
    _ISOLATION_ROOT = isolate_environment()
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    _AUDIT = OperatorStateAudit(_PROTECTED)
    sys.addaudithook(_AUDIT)
    try:
        _CODE = main(audit=_AUDIT)
    finally:
        shutil.rmtree(_ISOLATION_ROOT, ignore_errors=True)
    finish(_CODE)
