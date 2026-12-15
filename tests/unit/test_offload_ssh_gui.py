"""T-240: the Run tab's Offload to = SSH host (offscreen; fake launcher,
fake Test connection, no ssh): choice persistence, Test connection line,
Start routed to the SSH launcher, status lines, Stop, Resume, re-attach on
reopen, and the automatic import (+ Full chain export) when the poller ends."""

import json
import os
import shutil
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

from OptiFEM.core import mesh_settings, offload_ssh as ossh  # noqa: E402
from OptiFEM.core import settings as optifem_settings  # noqa: E402
from OptiFEM.gui import run_tab as logic  # noqa: E402
from tests.envguard import FakeMeminfoMixin  # noqa: E402
from tests.unit.test_offload import RunnerCase, copy_study  # noqa: E402
from tests.unit.test_offload_gui import _qt_available  # noqa: E402


def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


class TestSettingsFile(unittest.TestCase):
    def test_only_offload_keys_are_written(self):
        tmp = Path(tempfile.mkdtemp(prefix="t240-settings-"))
        try:
            path = tmp / "settings.json"
            saved = optifem_settings.save({"offload_target": "ssh", "offload_host": "h",
                                           "offload_remote_dir": "/r",
                                           "offload_password": "secret"}, path)
            self.assertEqual(sorted(saved), sorted(optifem_settings.KEYS))
            self.assertNotIn("secret", path.read_text())
            self.assertEqual(optifem_settings.load(path)["offload_target"], "ssh")
            optifem_settings.save({"offload_target": "bogus"}, path)
            self.assertEqual(optifem_settings.load(path)["offload_target"], "local")
            self.assertEqual(optifem_settings.load(tmp / "none.json"),
                             optifem_settings.DEFAULTS)
        finally:
            shutil.rmtree(str(tmp), ignore_errors=True)


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestOffloadSSHGui(FakeMeminfoMixin, RunnerCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6 import QtWidgets
        except Exception:
            from PySide2 import QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        super().setUp()
        mesh_settings.clear_override()
        self.env = mock.patch.dict(os.environ, {
            "OPTIFEM_SETTINGS_FILE": str(self.tmp / "settings.json")})
        self.env.start()
        self.widgets = []
        self.launches = []
        self.local_launches = []
        self.tests = []
        self.poller_pid = os.getpid()

    def tearDown(self):
        for widget in self.widgets:
            widget.timer.stop()
            widget.watch_timer.stop()
            widget._settings_timer.stop()
            widget.widget.deleteLater()
        self.env.stop()
        super().tearDown()

    def offload_launcher(self, study_path, run_dir, args):
        self.launches.append((study_path, Path(run_dir), list(args)))
        Path(run_dir).mkdir(parents=True, exist_ok=True)
        return self.poller_pid, ["python3", "run_study.py"] + list(args)

    def fake_tester(self, host, remote):
        self.tests.append((host, remote))
        return {"ok": True, "line": "%s: 12 cores, 31.3 GB RAM (19.0 GB free), 113.8 GB "
                "free; image will be uploaded (1.1 GB)" % host,
                "image": {"text": "image optifem-runner:0.1.1 will be uploaded"}}

    def build(self, **kwargs):
        from OptiFEM.gui import run_widget
        defaults = dict(
            status_fn=lambda workdir, runner=None: None,
            launcher=lambda *args, **kw: self.local_launches.append(args) or
            (4243, ["stub"]),
            mesh_confirm=lambda plan, advice: (True, False),
            mesh_bbox=lambda study, path: None,
            panel_refresh=lambda *args, **kw: [], cores=12,
            offload_launcher=self.offload_launcher, offload_tester=self.fake_tester)
        defaults.update(kwargs)
        widget = run_widget.Run.create(None, self.study, self.study.parent / "run",
                                       **defaults)
        self.widgets.append(widget)
        return widget

    def ssh_widget(self, **kwargs):
        widget = self.build(**kwargs)
        widget.set_offload_open(True)
        widget.offload_host_edit.setText("user@solver-host")
        widget.offload_dir_edit.setText("/data/optifem/t240")
        widget.set_offload_target("ssh")
        return widget

    # -- choice, persistence, Test connection
    def test_choice_is_persisted_without_passwords(self):
        widget = self.build()
        self.assertEqual(widget.offload_target(), "local")
        self.assertFalse(widget.offload_ssh_box.isVisibleTo(widget.widget))
        widget.set_offload_open(True)
        widget.offload_host_edit.setText("user@solver-host")
        widget.offload_dir_edit.setText("/data/optifem/t240")
        widget.set_offload_target("ssh")
        self.assertTrue(widget.offload_ssh_box.isVisibleTo(widget.widget))
        saved = json.loads((self.tmp / "settings.json").read_text())
        # T-252: the file also holds the 'notify_runs' switch (default on).
        self.assertEqual(saved, {"offload_target": "ssh",
                                 "offload_host": "user@solver-host",
                                 "offload_remote_dir": "/data/optifem/t240",
                                 "notify_runs": True})
        again = self.build()
        self.assertEqual(again.offload_target(), "ssh")
        self.assertEqual(again.offload_host_edit.text(), "user@solver-host")
        self.assertEqual(again.offload_dir_edit.text(), "/data/optifem/t240")
        self.assertNotIn("offload", json.dumps(logic.load_ui_settings(self.study))
                         .replace("offload_open", ""))

    def test_test_connection_line(self):
        widget = self.ssh_widget()
        text = widget.test_connection()
        self.assertEqual(self.tests, [("user@solver-host", "/data/optifem/t240")])
        self.assertIn("12 cores", text)
        self.assertIn("image will be uploaded", widget.offload_test_label.text())
        self.assertIn("optifem-runner:0.1.1", widget.offload_test_label.toolTip())
        widget.offload_host_edit.setText("box; rm -rf /")
        text = widget.test_connection()
        self.assertIn("not allowed", text)
        self.assertEqual(len(self.tests), 1)
        failing = self.ssh_widget(offload_tester=lambda host, remote: {
            "ok": False, "line": "cannot log in to user@solver-host without a password"})
        self.assertIn("without a password", failing.test_connection())

    # -- Start, status, finish
    def test_start_routes_to_the_ssh_launcher(self):
        widget = self.ssh_widget()
        widget.chain_check.setChecked(True)
        widget.samples_spin.setValue(6)
        pid = widget.start()
        self.assertEqual(pid, self.poller_pid)
        self.assertEqual(self.local_launches, [])
        study_path, run_dir, args = self.launches[0]
        self.assertEqual(run_dir.parent, Path(widget.workdir))
        self.assertTrue(run_dir.name.startswith("offload-"))
        for pair in (["--offload", "ssh"], ["--host", "user@solver-host"],
                     ["--remote-dir", "/data/optifem/t240"],
                     ["--offload-stages", "pilot,optimize"],
                     ["--optimize-samples", "6"]):
            index = args.index(pair[0])
            self.assertEqual(args[index:index + 2], pair)
        self.assertNotIn("--allow-memory-overcommit", args)
        self.assertEqual(widget.state, "running")
        self.assertIn("Starting on user@solver-host", widget.status_label.text())
        meta = logic.read_run_ui(widget.workdir)
        self.assertEqual(meta["offload"]["host"], "user@solver-host")
        self.assertTrue(meta["offload"]["chain"])
        self.assertFalse(widget.offload_target_combo.isEnabled())

    def test_refusals_before_launch(self):
        widget = self.ssh_widget()
        widget.mode_buttons["report"].setChecked(True)
        self.assertIsNone(widget.start())
        self.assertIn("Offload refused", widget.status_label.text())
        widget.mode_buttons["optimize"].setChecked(True)
        widget.offload_dir_edit.setText("relative")
        self.assertIsNone(widget.start())
        self.assertIn("must be absolute", widget.status_label.toolTip())
        self.assertEqual(self.launches, [])
        agentless = self.ssh_widget(offload_launcher=lambda *a: (_ for _ in ()).throw(
            ossh.SSHError("agent", ossh.agent_missing_text())))
        agentless.mode_buttons["optimize"].setChecked(True)
        self.assertIsNone(agentless.start())
        self.assertIn("--offload-agent", agentless.status_label.toolTip())

    def live_status(self, folder):
        return {"state": "running", "alive": True, "pid": self.poller_pid,
                "stage": "optimize", "phase": "doe", "done": 2, "total": 6,
                "failed": 0, "running": 2, "pending": 2, "workers": 3, "eta_s": 120.0,
                "elapsed_s": 60.0, "progress": {"stage": "optimize", "phase": "doe",
                                                "done": 2, "total": 6, "eta_s": 120.0}}

    def test_running_line_names_the_host(self):
        widget = self.ssh_widget()
        widget.mode_buttons["optimize"].setChecked(True)
        widget.status_fn = lambda workdir, runner=None: self.live_status(workdir)
        widget.start()
        folder = Path(widget.offload_run["dir"])
        record = ossh.new_record("user@solver-host", "/data/optifem/t240",
                                 widget.offload_run["token"], self.study, folder)
        record.update(state="running", connection="lost")
        ossh.write_record(folder, record)
        widget.poll()
        line = widget.status_label.text()
        self.assertTrue(line.startswith("Running on user@solver-host"), line)
        self.assertIn("connection lost", line)
        self.assertEqual(widget.state, "running")

    def finish_remote(self, widget, token):
        """The poller's work: a real result zip imported into the study folder."""
        self.job_dir = self.tmp / "remote" / token
        runner, state = self.start(self.simulate)
        runner.run_plan(state)
        from OptiFEM.core import offload
        zip_path = self.job_dir / "optifem-results-tok1.zip"
        result = offload.import_results(zip_path, study_path=self.study)
        folder = Path(widget.offload_run["dir"])
        record = ossh.new_record("user@solver-host", "/data/optifem/t240",
                                 token, self.study, folder)
        record.update(state="imported", imported={"dest": result["dest"],
                                                  "line": offload.import_text(result)})
        ossh.write_record(folder, record)
        return Path(result["dest"])

    def test_poller_end_imports_switches_folder_and_runs_local_export(self):
        widget = self.ssh_widget()
        widget.chain_check.setChecked(True)
        widget.start()
        dest = self.finish_remote(widget, "tok1")
        widget.pid = dead_pid()
        view = widget.poll()
        self.assertEqual(Path(widget.workdir), dest.resolve())
        self.assertEqual(Path(logic.load_ui_settings(self.study)["workdir"]), dest.resolve())
        self.assertIn("results imported into run-offload-tok1", widget.offload_label.text())
        # Full chain: export then report run LOCALLY in the imported folder
        self.assertEqual(len(self.local_launches), 1)
        study, run_dir, args = self.local_launches[0][:3]
        self.assertEqual(Path(run_dir), dest.resolve())
        self.assertIn("--export", args)
        self.assertEqual(widget.chain_stage, "export")
        self.assertEqual([item[0] for item in widget.chain_results], ["pilot", "optimize"])
        self.assertIsNone(widget.offload_run)
        self.assertTrue(view)

    def test_full_chain_export_repeats_the_offload_mesh_override(self):
        # T-244 (G-133): export/report of an offloaded Full chain run with the
        # mesh the remote stages solved with (offload.json mesh_override).
        widget = self.ssh_widget()
        widget.chain_check.setChecked(True)
        widget.start()
        dest = self.finish_remote(widget, "tok1")
        folder = Path(widget.offload_run["dir"])
        record = ossh.read_record(folder)
        record["mesh_override"] = {"size": 7.5, "order": 1}
        ossh.write_record(folder, record)
        widget.pid = dead_pid()
        widget.poll()
        args = self.local_launches[0][2]
        self.assertIn("--export", args)
        index = args.index("--mesh-size")
        self.assertEqual(args[index:index + 4], ["--mesh-size", "7.5", "--mesh-order", "1"])
        self.assertEqual(widget._chain_args("report", widget.settings())[-4:],
                         ["--mesh-size", "7.5", "--mesh-order", "1"])
        self.assertNotIn("--mesh-size", widget._chain_args("pilot", widget.settings()))

    def test_single_optimize_import_without_chain(self):
        widget = self.ssh_widget()
        widget.mode_buttons["optimize"].setChecked(True)
        widget.start()
        dest = self.finish_remote(widget, "tok1")
        widget.pid = dead_pid()
        widget.poll()
        self.assertEqual(Path(widget.workdir), dest.resolve())
        self.assertEqual(self.local_launches, [])
        self.assertEqual(widget.state, "finished")
        self.assertIn("Done on user@solver-host", widget.status_label.text())

    # -- Stop and Resume
    def test_stop_asks_the_poller_and_resume_continues_remotely(self):
        widget = self.ssh_widget()
        widget.mode_buttons["optimize"].setChecked(True)
        widget.start()
        folder = Path(widget.offload_run["dir"])
        record = ossh.new_record("user@solver-host", "/data/optifem/t240",
                                 widget.offload_run["token"], self.study, folder)
        record.update(state="running")
        ossh.write_record(folder, record)
        stopped = []
        widget.stopper = lambda directory, runner=None: stopped.append(directory) or (True, "")
        self.assertTrue(widget.stop())
        self.assertTrue(ossh.stop_requested(folder))
        self.assertEqual(stopped, [])  # never kills the local poller
        self.assertEqual(widget.state, "stopping")
        self.assertIn("Stopping on user@solver-host", widget.status_label.text())
        self.assertEqual(logic.read_stop_record(widget.workdir)["offload"]["dir"],
                         str(folder))
        # the poller fetched the stopped zip and ended
        record.update(state="stopped", progress={"phase": "doe", "done": 3, "total": 6})
        ossh.write_record(folder, record)
        widget.pid = dead_pid()
        widget.poll()
        self.assertEqual(widget.state, "stopped")
        self.assertIn("Stopped on user@solver-host (doe 3/6)", widget.status_label.text())
        before = len(self.launches)
        self.assertEqual(widget.resume(), self.poller_pid)
        self.assertEqual(self.launches[before][2], ["--offload-resume"])
        self.assertEqual(self.launches[before][1], folder)
        self.assertEqual(widget.state, "running")
        self.assertIn("Resuming on user@solver-host", widget.status_label.text())

    def test_stop_with_a_dead_poller_launches_one(self):
        widget = self.ssh_widget()
        widget.mode_buttons["optimize"].setChecked(True)
        widget.start()
        folder = Path(widget.offload_run["dir"])
        widget.pid = dead_pid()
        self.poller_pid = os.getpid()
        widget._stop_offload()
        self.assertEqual(self.launches[-1][2], ["--offload-stop"])
        self.assertTrue(ossh.stop_requested(folder))

    def test_killed_poller_says_so_and_reopen_reattaches(self):
        widget = self.ssh_widget()
        widget.mode_buttons["optimize"].setChecked(True)
        widget.start()
        folder = Path(widget.offload_run["dir"])
        record = ossh.new_record("user@solver-host", "/data/optifem/t240",
                                 widget.offload_run["token"], self.study, folder)
        record.update(state="running")
        ossh.write_record(folder, record)
        gone = dead_pid()
        widget.pid = gone
        widget.poll()
        self.assertEqual(widget.state, "paused")
        self.assertIn("keeps running there", widget.status_label.toolTip())
        # a new FreeCAD session: the record re-attaches the poller
        meta = logic.read_run_ui(widget.workdir)
        meta["pid"] = gone
        logic.write_run_ui(widget.workdir, meta)
        before = len(self.launches)
        again = self.build()
        self.assertEqual(self.launches[before][2], ["--offload-attach"])
        self.assertEqual(again.state, "running")
        self.assertIn("Re-attaching to the job on user@solver-host",
                      again.offload_label.text())

    def test_vanished_container_offers_resume(self):
        widget = self.ssh_widget()
        widget.mode_buttons["optimize"].setChecked(True)
        widget.start()
        folder = Path(widget.offload_run["dir"])
        record = ossh.new_record("user@solver-host", "/data/optifem/t240",
                                 widget.offload_run["token"], self.study, folder)
        record.update(state="vanished", reason="the remote container optifem-x on "
                      "user@solver-host is gone (remote state running); press "
                      "Resume to continue in the same remote folder")
        ossh.write_record(folder, record)
        widget.pid = dead_pid()
        widget.poll()
        self.assertEqual(widget.state, "failed")
        self.assertIn("press Resume", widget.status_label.toolTip())
        self.assertEqual(widget.resume(), self.poller_pid)
        self.assertEqual(self.launches[-1][2], ["--offload-resume"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
