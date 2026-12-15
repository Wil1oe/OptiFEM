"""T-252 (F-12): desktop notifications when a run started here ends.

Host part: core/notify.py routing (tray available / D-Bus only / neither),
the 60 s threshold, message texts, the 'notify_runs' setting in the isolated
settings file. Qt part (offscreen, fake launcher and fake notifier): the Run
tab notifies on finish, failure, stop and 'needs you', never for a short run,
a reconnected run or with the setting off.
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import notify  # noqa: E402
from OptiFEM.core import settings as optifem_settings  # noqa: E402
from tests.unit.test_chain_advance import ChainCase, _qt_available  # noqa: E402


class Recorder:
    def __init__(self, ok=True):
        self.ok = ok
        self.calls = []

    def __call__(self, text):
        self.calls.append(text)
        return self.ok, "recorded"


class TestRouting(unittest.TestCase):
    def test_tray_when_available(self):
        tray, dbus, status = Recorder(), Recorder(), []
        notifier = notify.Notifier(tray_check=lambda: True, tray_show=tray, dbus=dbus,
                                   status=status.append, log_path="")
        entry = notifier.notify("OptiFEM: x finished", kind="finished")
        self.assertEqual((entry["route"], entry["ok"]), ("tray", True))
        self.assertEqual((tray.calls, dbus.calls, status), (["OptiFEM: x finished"], [], []))

    def test_dbus_when_no_tray(self):
        tray, dbus, status = Recorder(), Recorder(), []
        notifier = notify.Notifier(tray_check=lambda: False, tray_show=tray, dbus=dbus,
                                   status=status.append, log_path="")
        entry = notifier.notify("line")
        self.assertEqual(entry["route"], "dbus")
        self.assertEqual((tray.calls, dbus.calls, status), ([], ["line"], []))

    def test_status_line_only_when_neither(self):
        tray, dbus, status = Recorder(), Recorder(ok=False), []
        notifier = notify.Notifier(tray_check=lambda: False, tray_show=tray, dbus=dbus,
                                   status=status.append, log_path="")
        entry = notifier.notify("line")
        self.assertEqual((entry["route"], entry["ok"]), ("status", False))
        self.assertEqual(status, ["line"])

    def test_failing_tray_falls_through_to_dbus(self):
        dbus = Recorder()

        def broken(text):
            raise RuntimeError("no tray")
        notifier = notify.Notifier(tray_check=lambda: True, tray_show=broken, dbus=dbus,
                                   log_path="")
        self.assertEqual(notifier.notify("line")["route"], "dbus")
        self.assertEqual(dbus.calls, ["line"])

    def test_call_log_file(self):
        tmp = Path(tempfile.mkdtemp(prefix="t252-notify-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        log = tmp / "calls.jsonl"
        notifier = notify.Notifier(tray_check=lambda: False, dbus=Recorder(),
                                   log_path=str(log))
        notifier.notify("one", kind="failed")
        notifier.notify("two", kind="finished")
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([(row["kind"], row["route"], row["text"]) for row in rows],
                         [("failed", "dbus", "one"), ("finished", "dbus", "two")])

    def test_dbus_send_never_raises_without_qtdbus(self):
        with mock.patch.dict(sys.modules, {"PySide6": None, "PySide2": None}):
            ok, detail = notify.dbus_send("line")
        self.assertFalse(ok)
        self.assertIn("QtDBus unavailable", detail)


class TestThresholdAndTexts(unittest.TestCase):
    def test_sixty_second_threshold(self):
        now = 1_000_000.0
        self.assertEqual(notify.should_notify(True, now - 59, now)[0], False)
        self.assertIn("shorter than 60 s", notify.should_notify(True, now - 59, now)[1])
        self.assertTrue(notify.should_notify(True, now - 60, now)[0])
        self.assertEqual(notify.should_notify(False, now - 600, now),
                         (False, "setting off"))
        self.assertEqual(notify.should_notify(True, None, now)[1],
                         "not started from this FreeCAD session")

    def test_message_texts(self):
        self.assertEqual(notify.message_text("finished", "optimize",
                                             "5 feasible, best 4.85 kg"),
                         "OptiFEM: optimization finished — 5 feasible, best 4.85 kg")
        self.assertEqual(notify.message_text("failed", "export"),
                         "OptiFEM: run failed — export (see Run tab)")
        self.assertEqual(notify.message_text("stopped", "optimize"),
                         "OptiFEM: run stopped — optimize (Resume continues)")
        self.assertEqual(notify.message_text("needs", "Resume",
                                             "offload agent not running for Resume"),
                         "OptiFEM: needs you — offload agent not running for "
                         "Resume (see Run tab)")
        self.assertEqual(notify.message_text("finished", "full", "report ready"),
                         "OptiFEM: run to report finished — report ready")
        for kind in notify.KINDS:
            self.assertNotIn("\n", notify.message_text(kind, "pilot", "a\nb"))
        with self.assertRaises(ValueError):
            notify.message_text("bogus")

    def test_results_bits(self):
        self.assertEqual(notify.results_bits({"feasible_count": 5,
                                              "chosen": {"mass_kg": 4.8512}}),
                         "5 feasible, best 4.85 kg")
        self.assertEqual(notify.results_bits({"status": "no_feasible_design",
                                              "feasible_count": 0}),
                         "0 feasible, no feasible design")
        self.assertEqual(notify.results_bits(None), "")


class TestSetting(unittest.TestCase):
    def test_default_on_and_persisted_in_the_isolated_file(self):
        from tests import run_tests
        home = os.environ.get("SNAP_REAL_HOME") or os.path.expanduser("~")
        operator = run_tests.operator_state_dirs({"HOME": home}, home)
        if os.environ.get("OPTIFEM_TEST_ISOLATION"):
            # run_tests points OPTIFEM_SETTINGS_FILE away from the operator's file
            self.assertFalse(run_tests.inside_any(str(optifem_settings.settings_path()),
                                                  operator))
        tmp = Path(tempfile.mkdtemp(prefix="t252-settings-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        target = tmp / "settings.json"
        self.assertTrue(optifem_settings.load(target)["notify_runs"])
        optifem_settings.save({"notify_runs": False}, target)
        self.assertIs(optifem_settings.load(target)["notify_runs"], False)
        self.assertIs(json.loads(target.read_text())["notify_runs"], False)
        optifem_settings.save({"offload_host": "h"}, target)
        self.assertIs(optifem_settings.load(target)["notify_runs"], False,
                      "saving the offload keys keeps the notify choice")
        optifem_settings.save({"notify_runs": "on"}, target)
        self.assertIs(optifem_settings.load(target)["notify_runs"], True)


# ------------------------------------------------------------ GUI (Qt)
@unittest.skipUnless(_qt_available(), "PySide not available")
class TestWidgetNotifications(ChainCase):
    def setUp(self):
        self.settings_file = Path(tempfile.mkdtemp(prefix="t252-nset-")) / "settings.json"
        self.env = mock.patch.dict(os.environ,
                                   {"OPTIFEM_SETTINGS_FILE": str(self.settings_file)})
        self.env.start()
        super().setUp()
        self.dbus = Recorder()
        self.notifier = notify.Notifier(tray_check=lambda: False, dbus=self.dbus,
                                        log_path="")
        self.widget.notifier = self.notifier
        self.widget.phase_plan = lambda study, workdir, settings: (None, None)

    def tearDown(self):
        super().tearDown()
        self.env.stop()
        shutil.rmtree(str(self.settings_file.parent), ignore_errors=True)

    def age(self, seconds=120):
        self.widget.session_started = time.time() - seconds

    def run_chain(self, age=120):
        widget = self.widget
        widget.start()
        self.age(age)
        for stage in ("pilot", "optimize", "export", "report"):
            self.finish(stage)
            if stage == "optimize":
                (self.workdir / "optimization.json").write_text(json.dumps(
                    {"status": "passed", "feasible_count": 5,
                     "chosen": {"mass_kg": 4.85}}))
            widget.poll()

    def test_checkbox_default_on_and_saved(self):
        widget = self.widget
        self.assertTrue(widget.notify_check.isChecked())
        self.assertEqual(widget.notify_check.text(), "Notify when runs finish")
        widget.notify_check.setChecked(False)
        self.assertIs(json.loads(self.settings_file.read_text())["notify_runs"], False)
        widget.notify_check.setChecked(True)
        self.assertIs(optifem_settings.load(self.settings_file)["notify_runs"], True)

    def test_finished_chain_notifies_once(self):
        self.run_chain()
        self.assertEqual(self.dbus.calls,
                         ["OptiFEM: run to report finished — 5 feasible, best 4.85 kg"])
        self.assertIn("Notified: OptiFEM: run to report finished",
                      self.widget.notify_label.text())
        self.widget.poll()
        self.assertEqual(len(self.dbus.calls), 1)

    def test_short_run_is_not_notified(self):
        self.run_chain(age=10)
        self.assertEqual(self.dbus.calls, [])
        self.assertIn("shorter than 60 s", self.widget.last_notify_skip)

    def test_setting_off_is_not_notified(self):
        self.widget.notify_check.setChecked(False)
        self.run_chain()
        self.assertEqual(self.dbus.calls, [])
        self.assertEqual(self.widget.last_notify_skip, "setting off")

    def test_failure_notifies_with_the_stage(self):
        self.fail_launch = "export"
        widget = self.widget
        widget.start()
        self.age()
        for stage in ("pilot", "optimize"):
            self.finish(stage)
            widget.poll()
        self.assertEqual(self.dbus.calls,
                         ["OptiFEM: run failed — export (see Run tab)"])

    def test_stop_notifies(self):
        widget = self.widget
        widget.start()
        self.age()
        self.finish("pilot")
        widget.poll()
        widget.stop()
        self.assertEqual(self.dbus.calls,
                         ["OptiFEM: run stopped — optimize (Resume continues)"])

    def test_reconnected_run_is_not_notified(self):
        widget = self.widget
        widget.start()
        widget.session_started = None  # e.g. FreeCAD reopened: not started here
        for stage in ("pilot", "optimize", "export", "report"):
            self.finish(stage)
            widget.poll()
        self.assertEqual(self.dbus.calls, [])

    def test_no_service_falls_back_to_the_status_line(self):
        self.notifier.dbus = Recorder(ok=False)
        self.notifier.status = self.widget._notify_status
        self.run_chain()
        self.assertIn("(no desktop notification service)", self.widget.notify_label.text())
        self.assertEqual(self.notifier.calls[-1]["route"], "status")

    def test_agent_missing_during_a_run_needs_the_operator(self):
        widget = self.widget
        widget.start()
        self.age()
        widget._show_agent_dialog = lambda action, status: None
        widget._agent_missing("Resume", lambda: None, {"state": "stale"})
        self.assertEqual(self.dbus.calls,
                         ["OptiFEM: needs you — offload agent not running for "
                          "Resume (see Run tab)"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
