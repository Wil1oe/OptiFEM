"""T-248 (G-141): the offload agent check before every SSH action of the Run
tab, the 'Offload agent not running' dialog (exact command, Copy, Retry with
a countdown, Cancel), the visible wait with Cancel for a live agent, and the
agent heartbeat written from its own thread (a long request never makes a
live agent look dead).

Hermetic: temporary agent folder (OPTIFEM_OFFLOAD_AGENT_DIR) and settings
file (OPTIFEM_SETTINGS_FILE); in-process agents with fake callers; no ssh,
nothing solved. The GUI part runs offscreen where PySide is available (the
FreeCAD snap)."""

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import mesh_settings, offload, offload_ssh as ossh  # noqa: E402
from tests.envguard import FakeMeminfoMixin  # noqa: E402
from tests.unit.test_offload import RunnerCase, TempCase  # noqa: E402
from tests.unit.test_offload_gui import _qt_available  # noqa: E402


def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def write_beat(directory, age=0.0, pid=None, **extra):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"pid": os.getpid() if pid is None else pid,
               "heartbeat_epoch": time.time() - age}
    payload.update(extra)
    (directory / "agent.json").write_text(json.dumps(payload))
    return payload


class FakeAgent:
    """A heartbeat writer that never answers (a live agent busy elsewhere);
    stop() lets the heartbeat go stale with a dead pid."""

    def __init__(self, directory, beat=0.1):
        self.directory = Path(directory)
        self.beat = beat
        self.halt = threading.Event()
        (self.directory / "requests").mkdir(parents=True, exist_ok=True)
        (self.directory / "responses").mkdir(parents=True, exist_ok=True)
        write_beat(self.directory)
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        while not self.halt.wait(self.beat):
            write_beat(self.directory, busy={"id": "1-x", "kind": "call",
                                             "mode": "--offload-test",
                                             "since_epoch": time.time() - 5})

    def stop(self):
        self.halt.set()
        self.thread.join(2)
        write_beat(self.directory, age=60, pid=dead_pid())


class _Quit(Exception):
    pass


class SlowAgent:
    """A real agent_serve loop whose 'call' blocks until released; stop()
    quits it like Ctrl-C (agent.json marked stopped)."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.release = threading.Event()
        self.quit = threading.Event()
        self.calls = []
        self.launched = []
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        deadline = time.time() + 5
        while not (self.directory / "agent.json").is_file() and time.time() < deadline:
            time.sleep(0.02)

    def caller(self, argv):
        self.calls.append(list(argv))
        self.release.wait(30)
        return mock.Mock(returncode=0, stdout=json.dumps(
            {"ok": True, "line": "h: 12 cores, 31.3 GB RAM"}), stderr="")

    def launcher(self, argv, log):
        self.launched.append(list(argv))
        return mock.Mock(pid=os.getpid(), poll=lambda: None)

    def nap(self, seconds):
        if self.quit.is_set():
            raise _Quit()
        time.sleep(min(seconds, 0.05))

    def serve(self):
        try:
            ossh.agent_serve(self.directory, caller=self.caller, launcher=self.launcher,
                             on_line=lambda text: None, sleep=self.nap)
        except _Quit:
            pass

    def stop(self):
        self.release.set()
        self.quit.set()
        self.thread.join(5)


FAST = {"AGENT_BEAT_S": 0.1, "AGENT_STALE_S": 0.6}


def fast_agent():
    return mock.patch.multiple(ossh, **FAST)


# ------------------------------------------------------------------ core
class TestAgentStatus(TempCase):
    def test_missing_stale_exited_stopped_running(self):
        directory = self.tmp / "agent"
        self.assertEqual(ossh.agent_status(directory)["state"], "missing")
        write_beat(directory, age=3600, pid=os.getpid())
        status = ossh.agent_status(directory)
        self.assertEqual((status["running"], status["state"]), (False, "stale"))
        write_beat(directory, age=1, pid=dead_pid())
        status = ossh.agent_status(directory)
        self.assertEqual((status["running"], status["state"]), (False, "exited"))
        write_beat(directory, age=1, stopped=True, stopped_utc="2026-12-01T00:00:00Z")
        self.assertEqual(ossh.agent_status(directory)["state"], "stopped")
        write_beat(directory, age=1, busy={"id": "9-a", "kind": "call",
                                           "mode": "--offload-test",
                                           "since_epoch": time.time() - 7})
        status = ossh.agent_status(directory)
        self.assertTrue(status["running"])
        self.assertEqual(status["busy"]["id"], "9-a")
        self.assertIn("busy with call --offload-test for 7 s", ossh.agent_busy_text(status))
        self.assertEqual(ossh.agent_alive(directory)[0], True)
        (directory / "agent.json").write_text("{half")
        self.assertEqual(ossh.agent_status(directory)["running"], False)

    def test_a_just_stopped_agent_is_not_running(self):
        # the T-248 reproduction: heartbeat 3 s old, pid gone -> before the
        # fix this looked alive for 15 s and Test connection waited 90 s
        directory = self.tmp / "agent"
        write_beat(directory, age=3, pid=dead_pid())
        started = time.time()
        with self.assertRaises(ossh.SSHError) as ctx:
            ossh.agent_submit(["--offload-test"], kind="call", directory=directory)
        self.assertLess(time.time() - started, 1.0)
        self.assertEqual(ctx.exception.kind, "agent")
        self.assertEqual(ctx.exception.detail["state"], "exited")


class TestAgentHeartbeat(TempCase):
    def test_long_call_keeps_heartbeat_fresh_and_names_the_request(self):
        directory = self.tmp / "agent"
        with fast_agent():
            agent = SlowAgent(directory)
            box = {}
            thread = threading.Thread(target=lambda: box.update(answer=ossh.agent_submit(
                ["--offload-test", "--host", "h", "--remote-dir", "/r", "--json"],
                kind="call", directory=directory, timeout=20)), daemon=True)
            thread.start()
            deadline = time.time() + 5
            while not agent.calls and time.time() < deadline:
                time.sleep(0.02)
            time.sleep(3 * FAST["AGENT_STALE_S"])  # several stale windows
            status = ossh.agent_status(directory)
            self.assertTrue(status["running"], status)
            self.assertEqual(status["busy"]["kind"], "call")
            self.assertEqual(status["busy"]["mode"], "--offload-test")
            self.assertRegex(status["busy"]["id"], r"^[0-9]+-[0-9a-f]{8}$")
            agent.release.set()
            thread.join(5)
            self.assertEqual(json.loads(box["answer"]["stdout"])["ok"], True)
            info = json.loads((directory / "agent.json").read_text())
            self.assertIsNone(info["busy"])
            self.assertFalse(info.get("stopped"))
            agent.stop()
        self.assertEqual(ossh.agent_status(directory)["state"], "stopped")
        self.assertEqual(list(directory.glob(".*tmp")), [])

    def test_ctrl_c_marks_the_agent_stopped(self):
        directory = self.tmp / "agent"

        def interrupt(_seconds):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            ossh.agent_serve(directory, sleep=interrupt, on_line=lambda text: None,
                             beat_thread=False)
        status = ossh.agent_status(directory)
        self.assertEqual((status["running"], status["state"]), (False, "stopped"))

    def test_uncollected_answers_are_pruned(self):
        directory = self.tmp / "agent"
        (directory / "responses").mkdir(parents=True)
        old = directory / "responses" / "1-old.json"
        old.write_text("{}")
        os.utime(str(old), (time.time() - 7200, time.time() - 7200))
        fresh = directory / "responses" / "2-new.json"
        fresh.write_text("{}")
        ossh.agent_serve(directory, once=True, on_line=lambda text: None)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())


class TestAgentSubmitWait(TempCase):
    def test_stale_heartbeat_mid_wait_ends_the_wait(self):
        directory = self.tmp / "agent"
        with fast_agent():
            agent = FakeAgent(directory)
            timer = threading.Timer(0.5, agent.stop)
            timer.start()
            started = time.time()
            with self.assertRaises(ossh.SSHError) as ctx:
                ossh.agent_submit(["--offload-test"], kind="call", directory=directory,
                                  timeout=30)
            took = time.time() - started
        self.assertEqual(ctx.exception.kind, "agent")
        self.assertIn("--offload-agent", str(ctx.exception))
        self.assertLess(took, 2.0)
        self.assertEqual(list((directory / "requests").glob("*.json")), [])

    def test_cancel_withdraws_a_queued_request(self):
        directory = self.tmp / "agent"
        with fast_agent():
            agent = FakeAgent(directory)
            flag = threading.Event()
            threading.Timer(0.3, flag.set).start()
            seen = []
            with self.assertRaises(ossh.SSHError) as ctx:
                ossh.agent_submit(["--workdir", "/w", "--offload-attach"], kind="launch",
                                  directory=directory, cancelled=flag.is_set,
                                  on_wait=lambda elapsed, status: seen.append(status))
            agent.stop()
        self.assertEqual(ctx.exception.kind, "cancelled")
        self.assertEqual(list((directory / "requests").glob("*.json")), [])
        self.assertTrue(seen and seen[-1]["busy"]["mode"] == "--offload-test")

    def test_timeout_is_not_a_missing_agent(self):
        directory = self.tmp / "agent"
        with fast_agent():
            agent = FakeAgent(directory)
            with self.assertRaises(ossh.SSHError) as ctx:
                ossh.agent_submit(["--offload-test"], kind="call", directory=directory,
                                  timeout=0.5)
            agent.stop()
        self.assertTrue(ctx.exception.detail.get("timeout"))
        self.assertIn("did not answer", str(ctx.exception))


# ------------------------------------------------------------------ GUI
@unittest.skipUnless(_qt_available(), "PySide not available")
class TestAgentPromptGui(FakeMeminfoMixin, RunnerCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6 import QtWidgets
        except Exception:
            from PySide2 import QtWidgets
        cls.QtWidgets = QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        super().setUp()
        mesh_settings.clear_override()
        self.agent_dir = self.tmp / "agent"
        self.env = mock.patch.dict(os.environ, {
            "OPTIFEM_SETTINGS_FILE": str(self.tmp / "settings.json"),
            "OPTIFEM_OFFLOAD_AGENT_DIR": str(self.agent_dir)})
        self.env.start()
        self.widgets = []
        self.launches = []
        self.tests = []
        self.agents = []

    def tearDown(self):
        for agent in self.agents:
            agent.stop()
        for widget in self.widgets:
            widget.timer.stop()
            widget.watch_timer.stop()
            widget._settings_timer.stop()
            if widget.agent_dialog is not None:
                widget.agent_dialog.hide()
            widget.widget.deleteLater()
        self.app.processEvents()
        self.env.stop()
        super().tearDown()

    def launcher(self, study_path, run_dir, args):
        self.launches.append((study_path, Path(run_dir), list(args)))
        Path(run_dir).mkdir(parents=True, exist_ok=True)
        return os.getpid(), ["python3", "run_study.py"] + list(args)

    def fake_tester(self, host, remote):
        self.tests.append((host, remote))
        return {"ok": True, "line": "%s: 12 cores" % host}

    def build(self, **kwargs):
        from OptiFEM.gui import run_widget
        defaults = dict(
            status_fn=lambda workdir, runner=None: None,
            launcher=lambda *args, **kw: (4243, ["stub"]),
            mesh_confirm=lambda plan, advice: (True, False),
            mesh_bbox=lambda study, path: None,
            panel_refresh=lambda *args, **kw: [], cores=12,
            offload_launcher=self.launcher, offload_tester=self.fake_tester,
            agent_required=True)
        defaults.update(kwargs)
        widget = run_widget.Run.create(None, self.study, self.study.parent / "run",
                                       **defaults)
        self.widgets.append(widget)
        widget.set_offload_open(True)
        widget.offload_host_edit.setText("user@solver-host")
        widget.offload_dir_edit.setText("/data/optifem/t248")
        widget.set_offload_target("ssh")
        widget.mode_buttons["optimize"].setChecked(True)
        return widget

    def pump(self, until, limit=5.0):
        started = time.time()
        while time.time() - started < limit:
            self.app.processEvents()
            if until():
                return time.time() - started
            time.sleep(0.02)
        self.app.processEvents()
        return None

    def assert_dialog(self, widget, action, line_label, started):
        from OptiFEM.gui import run_widget
        self.assertTrue(widget.agent_dialog_visible())
        self.assertLess(time.time() - started, 1.0)
        self.assertEqual(widget.agent_dialog.windowTitle(), "Offload agent not running")
        self.assertFalse(widget.agent_dialog.isModal())
        self.assertEqual(widget.agent_command_edit.text(), run_widget.agent_command())
        self.assertTrue(widget.agent_command_edit.isReadOnly())
        self.assertIn(action, widget.agent_action_label.text())
        self.assertEqual(line_label.text(), run_widget.AGENT_LINE)
        self.assertIn("--offload-agent", line_label.toolTip())

    # -- no agent: the dialog at once for every SSH action
    def test_command_is_the_installed_run_study(self):
        from OptiFEM.gui import run_widget
        script = Path(run_widget.__file__).resolve().parents[1] / "cli" / "run_study.py"
        self.assertEqual(run_widget.agent_command(), "python3 %s --offload-agent" % script)
        self.assertEqual(Path(offload.ADDON_DIR).resolve(), script.parents[1])

    def test_no_agent_test_connection(self):
        widget = self.build(offload_tester=None)
        started = time.time()
        self.assertIsNone(widget.test_connection())
        self.assert_dialog(widget, "Test connection", widget.offload_test_label, started)
        self.assertIsNone(widget.agent_job)

    def test_dialog_names_the_applications_menu_launcher(self):
        # T-249 (G-122): install.sh adds "OptiFEM offload agent" to the menu.
        from OptiFEM.gui import run_widget
        widget = self.build(offload_tester=None)
        widget.test_connection()
        self.assertTrue(widget.agent_dialog_visible())
        label = widget.agent_launcher_label
        self.assertEqual(label.text(), run_widget.AGENT_LAUNCHER)
        self.assertIn("or open \u201cOptiFEM offload agent\u201d from the applications menu",
                      label.text())
        self.assertIn("optifem-offload-agent.desktop", label.toolTip())
        self.assertIn("OptiFEM offload agent", ossh.agent_missing_text())

    def test_no_agent_start(self):
        widget = self.build()
        started = time.time()
        self.assertIsNone(widget.start())
        self.assert_dialog(widget, "Start", widget.status_label, started)
        self.assertEqual(self.launches, [])
        self.assertNotEqual(widget.state, "running")

    def test_no_agent_stop_with_a_dead_poller(self):
        widget = self.build(agent_probe=lambda: {"running": True})
        widget.start()
        self.assertEqual(widget.state, "running")
        folder = Path(widget.offload_run["dir"])
        widget.pid = dead_pid()
        widget.agent_probe = lambda: ossh.agent_status()
        before = len(self.launches)
        started = time.time()
        self.assertFalse(widget.stop())
        self.assert_dialog(widget, "Stop", widget.status_label, started)
        self.assertEqual(len(self.launches), before)
        self.assertFalse(ossh.stop_requested(folder))
        # the agent starts: Retry sends the stop
        write_beat(self.agent_dir)
        widget.agent_retry()
        self.assertFalse(widget.agent_dialog_visible())
        self.assertEqual(self.launches[-1][2], ["--offload-stop"])
        self.assertTrue(ossh.stop_requested(folder))
        self.assertEqual(widget.state, "stopping")

    def test_no_agent_resume_and_reattach(self):
        widget = self.build(agent_probe=lambda: {"running": True})
        widget.start()
        folder = Path(widget.offload_run["dir"])
        record = ossh.new_record("user@solver-host", "/data/optifem/t248",
                                 widget.offload_run["token"], self.study, folder)
        record.update(state="stopped")
        ossh.write_record(folder, record)
        widget.pid = dead_pid()
        widget.state = "stopped"
        widget.agent_probe = lambda: ossh.agent_status()
        before = len(self.launches)
        started = time.time()
        self.assertIsNone(widget.resume())
        self.assert_dialog(widget, "Resume", widget.status_label, started)
        self.assertEqual(len(self.launches), before)
        widget.agent_cancel()
        pending = (folder, dict(widget.offload_run), record)
        started = time.time()
        self.assertIsNone(widget.resume_offload(pending, mode="--offload-attach"))
        self.assert_dialog(widget, "Re-attach", widget.status_label, started)

    def test_stale_agent_json_is_not_running(self):
        write_beat(self.agent_dir, age=120, pid=dead_pid())
        widget = self.build()
        widget.test_connection()
        self.assertTrue(widget.agent_dialog_visible())
        self.assertEqual(self.tests, [])
        write_beat(self.agent_dir, age=2, pid=dead_pid())  # just stopped
        widget.agent_cancel()
        widget.test_connection()
        self.assertTrue(widget.agent_dialog_visible())

    # -- dialog buttons
    def test_copy_puts_the_command_on_the_clipboard(self):
        from OptiFEM.gui import run_widget
        widget = self.build()
        widget.test_connection()
        self.assertEqual(widget.agent_copy(), run_widget.agent_command())
        self.assertEqual(self.QtWidgets.QApplication.clipboard().text(),
                         run_widget.agent_command())
        self.assertEqual(widget.agent_wait_label.text(), "Command copied")

    def test_retry_continues_when_the_agent_runs(self):
        widget = self.build()
        widget.test_connection()
        self.assertEqual(self.tests, [])
        write_beat(self.agent_dir)
        widget.agent_retry()
        self.assertFalse(widget.agent_dialog_visible())
        self.assertEqual(len(self.tests), 1)
        self.assertIn("12 cores", widget.offload_test_label.text())

    def test_retry_waits_for_the_first_heartbeat_with_a_countdown(self):
        widget = self.build()
        widget.start()
        self.assertEqual(self.launches, [])
        widget.agent_retry()
        self.assertIn("Waiting for the agent to start", widget.agent_wait_label.text())
        self.assertIn("10 s", widget.agent_wait_label.text())
        self.assertFalse(widget.agent_retry_button.isEnabled())
        threading.Timer(0.6, lambda: write_beat(self.agent_dir)).start()
        took = self.pump(lambda: bool(self.launches), limit=5)
        self.assertIsNotNone(took)
        self.assertFalse(widget.agent_dialog_visible())
        self.assertEqual(widget.state, "running")
        self.assertIn("Starting on user@solver-host", widget.status_label.text())

    def test_retry_gives_up_after_the_countdown(self):
        from OptiFEM.gui import run_widget
        widget = self.build()
        widget.test_connection()
        with mock.patch.object(run_widget, "AGENT_RETRY_S", 0.4):
            widget.agent_retry()
            self.pump(lambda: widget.agent_retry_button.isEnabled(), limit=3)
        self.assertIn("Still not running", widget.agent_wait_label.text())
        self.assertTrue(widget.agent_dialog_visible())
        self.assertEqual(self.tests, [])

    def test_cancel_closes_and_says_so(self):
        widget = self.build()
        widget.test_connection()
        widget.agent_cancel()
        self.assertFalse(widget.agent_dialog_visible())
        self.assertIn("Test connection cancelled", widget.offload_test_label.text())
        self.assertEqual(self.tests, [])
        widget.agent_retry()  # nothing pending any more
        self.assertEqual(self.tests, [])

    # -- a live agent: visible wait, Cancel, stale mid-wait
    def test_busy_agent_shows_the_wait_and_cancel_works(self):
        with fast_agent():
            agent = SlowAgent(self.agent_dir)
            self.agents.append(agent)
            widget = self.build(offload_tester=None)
            widget.test_connection()
            self.assertIsNotNone(widget.agent_job)
            self.assertFalse(widget.agent_dialog_visible())
            self.assertTrue(widget.offload_test_cancel.isVisibleTo(widget.widget))
            self.pump(lambda: bool(agent.calls), limit=5)
            self.pump(lambda: False, limit=3 * FAST["AGENT_STALE_S"])
            self.assertTrue(ossh.agent_status()["running"])
            self.assertIsNotNone(widget.agent_job)
            self.assertFalse(widget.agent_dialog_visible())
            self.assertRegex(widget.offload_test_label.text(),
                             r"^Waiting for the offload agent… \(\d+ s\)$")
            self.assertIn("busy with call --offload-test",
                          widget.offload_test_label.toolTip())
            widget.agent_wait_cancel()
            took = self.pump(lambda: widget.agent_job is None, limit=2)
            self.assertIsNotNone(took)
            self.assertLess(took, 1.0)
            self.assertEqual(widget.offload_test_label.text(), "Test connection cancelled")
            self.assertFalse(widget.offload_test_cancel.isVisibleTo(widget.widget))
            self.assertTrue(widget.offload_test_button.isEnabled())

    def test_live_agent_answers_through_the_wait(self):
        with fast_agent():
            agent = SlowAgent(self.agent_dir)
            self.agents.append(agent)
            agent.release.set()
            widget = self.build(offload_tester=None)
            widget.test_connection()
            self.pump(lambda: widget.agent_job is None, limit=5)
        self.assertEqual(agent.calls[0][0], "--offload-test")
        self.assertIn("12 cores", widget.offload_test_label.text())

    def test_start_through_a_live_agent(self):
        from OptiFEM.gui import run_widget
        with fast_agent():
            agent = SlowAgent(self.agent_dir)
            self.agents.append(agent)
            widget = self.build(offload_launcher=None)
            self.assertIs(widget.offload_launcher, run_widget.default_offload_launch)
            widget.start()
            self.assertIsNotNone(widget.agent_job)
            self.assertTrue(widget.agent_wait_button.isVisibleTo(widget.widget))
            self.assertIn("Waiting for the offload agent", widget.status_label.text())
            # a second Start while waiting is refused, not queued
            widget.start()
            self.assertIn("press Cancel first", widget.status_label.text())
            self.pump(lambda: widget.agent_job is None, limit=5)
        self.assertEqual(widget.state, "running")
        self.assertIn("--offload", agent.launched[0])
        self.assertIn("Starting on user@solver-host", widget.status_label.text())
        widget.timer.stop()

    def test_heartbeat_stale_mid_wait_opens_the_dialog(self):
        with fast_agent():
            agent = FakeAgent(self.agent_dir)
            widget = self.build(offload_tester=None)
            widget.test_connection()
            self.assertIsNotNone(widget.agent_job)
            self.pump(lambda: False, limit=0.4)
            agent.stop()
            stopped = time.time()
            took = self.pump(widget.agent_dialog_visible, limit=3)
        self.assertIsNotNone(took)
        self.assertLess(time.time() - stopped, 1.5)
        self.assertIsNone(widget.agent_job)
        self.assertIn("Test connection", widget.agent_action_label.text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
