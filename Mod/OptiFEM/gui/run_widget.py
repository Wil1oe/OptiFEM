"""Run tab widget (T-151): sections, 1 s polling, reconnect, results.

Qt is imported lazily so importing this module never requires a display; the
widget itself is exercised offscreen in the tests.
"""

import json
import logging
import subprocess
import time
from pathlib import Path

from OptiFEM.core import apply_optimum, hardware, mesh_advisor, mesh_apply, mesh_settings
from OptiFEM.core import offload, offload_slurm, paraview, report_job
from OptiFEM.core import childenv, notify, offload_ssh, stage_times
from OptiFEM.core import settings as optifem_settings
from OptiFEM.gui import overall
from OptiFEM.gui import run_tab as logic

LOG = logging.getLogger("optifem.run_tab")
# T-228: polls without a stage process and without a chain decision before
# the chain is paused with a visible reason (never a silent stop).
CHAIN_UNDECIDED_POLLS = 2

# T-217: one click unwinds every Apply optimum of the study.
RESTORE_LABEL = "Restore original parameters"
# Same warning colour as the Apply optimum dialog's note.
NOTE_STYLE = "color: #a06000;"
# T-227: an invalid threads x workers (more than the cores).
ERROR_STYLE = "color: #b00020;"
# T-234: visible Preflight rows before the list scrolls (problems first).
PREFLIGHT_ROWS = 4


def _qt():
    try:
        from PySide6 import QtCore, QtGui, QtWidgets
    except Exception:  # pragma: no cover - PySide2 hosts
        from PySide2 import QtCore, QtGui, QtWidgets
    return QtCore, QtWidgets, QtGui


class Run:
    """Factory wrapper so the Qt class is built on first use."""

    @staticmethod
    def create(parent=None, study_path=None, workdir=None, **kwargs):
        QtCore, QtWidgets, QtGui = _qt()
        return _RunWidget(QtCore, QtWidgets, parent, study_path, workdir,
                             QtGui=QtGui, **kwargs)


def _fmt(value):
    """Compact number for labels; None stays None so callers can say 'n/a'."""
    if value is None:
        return "n/a"
    try:
        return "%.6g" % float(value)
    except (TypeError, ValueError):
        return str(value)


def _make(parent, QtWidgets, title, layout):
    box = QtWidgets.QGroupBox(title)
    inner = QtWidgets.QVBoxLayout(box)
    inner.setContentsMargins(8, 6, 8, 6)
    inner.setSpacing(4)
    layout.addWidget(box)
    return box, inner


def _form(QtWidgets):
    """Compact form layout shared by the settings groups (T-234)."""
    form = QtWidgets.QFormLayout()
    form.setContentsMargins(0, 0, 0, 0)
    form.setHorizontalSpacing(8)
    form.setVerticalSpacing(4)
    form.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
    return form


def _resize_watcher(QtCore, widget, callback):
    """Call ``callback`` whenever ``widget`` is resized (folder elision)."""

    class _Watcher(QtCore.QObject):
        def eventFilter(self, obj, event):
            if event.type() == QtCore.QEvent.Resize:
                try:
                    callback()
                except Exception:  # pragma: no cover - never break layout
                    pass
            return False

    watcher = _Watcher(widget)
    widget.installEventFilter(watcher)
    return watcher


def _optimize_completeness(study_path, workdir, settings):
    """T-237: run_study.optimize_completeness for the run's samples/seed
    (imported lazily; read-only, nothing solved)."""
    from OptiFEM.cli import run_study
    return run_study.optimize_completeness(
        study_path, workdir, samples=int(settings.get("samples") or 24),
        seed=int(settings.get("seed") or 0))


def _convergence_plan(study_path, workdir, settings):
    """T-238: run_study.converge_plan for the Run tab (read-only, nothing
    solved; the real /proc/meminfo)."""
    from OptiFEM.cli import run_study
    return run_study.converge_plan(study_path, workdir,
                                   workers=int(settings.get("workers") or 1))


def _phase_plan(study, workdir, settings):
    """T-252 (F-09): run_study's optimize phase plan (DOE, infill rounds,
    verify with its elements ratio) and the mesh advisor's per-run estimate
    for the overall bar weights (read-only; nothing solved)."""
    from OptiFEM.cli import run_study
    return run_study._optimize_plan(
        study, workdir, int(settings.get("samples") or 24),
        int(settings.get("workers") or 1), settings.get("selection") or "surrogate",
        int(settings.get("min_pareto_points") or 5))


# T-252 (F-10): the toolbar command's confirmation dialog.
RUN_TO_REPORT_TITLE = "Run study to report"
NOTIFY_TIP = ("Show a desktop notification when a run started here finishes, fails, "
              "is stopped or needs you (runs shorter than %d s excepted). Saved in "
              "the OptiFEM settings." % int(notify.MIN_RUN_S))
OVERALL_TIP = ("The whole run: every planned stage (offload adds upload/setup and "
               "fetch/import) weighted by its estimated time (pilot or mesh "
               "estimate; sample counts without one). The bar below is the "
               "current stage.")


CONVERGENCE_TIP = ("Convergence: re-solve the chosen optimum and the baseline at "
                   "the study mesh size h0, h0/1.5 and h0/2.25 (study order), each "
                   "level through the memory guard; Richardson extrapolation, GCI "
                   "and verdicts in convergence.json and the report. The plan and "
                   "its cost show before it starts. Not part of Full chain.")


OFFLOAD_TIP = ("Offload: run the solving stages on another Linux machine with "
               "Docker (job package and runner image), then import the result "
               "zip here for Export and Report")


OFFLOAD_TARGET_TIP = (
    "Offload to: Local runs every stage on this computer. SSH host runs the "
    "solving stages (pilot, optimize, convergence) in Docker on another Linux "
    "machine over SSH with your own keys (never a password); progress, Stop "
    "and Resume work as for a local run, results are imported automatically "
    "and Export/Report run here. Slurm package... writes a zip for a Slurm "
    "cluster (Apptainer) to a folder you choose: copy it there and follow its "
    "README; import the result zip here")
SLURM_ITEM = "Slurm package" + chr(0x2026)
OFFLOAD_HOST_TIP = ("ssh-config alias or user@host; `ssh <host>` must work "
                    "without a password (key in ssh-agent or ~/.ssh/config)")
OFFLOAD_DIR_TIP = ("Absolute folder on a large drive of the remote; images/, "
                   "jobs/ and runs/<token>/ are created there and kept")
GUI_STAGE = {"pilot": "pilot", "optimize": "optimize", "converge": "convergence"}


def _offload_python():
    import shutil
    import sys
    return shutil.which("python3") or sys.executable


# T-248 (G-141): the FreeCAD snap cannot run ssh; when the offload agent is
# not running every SSH action prompts at once instead of waiting.
AGENT_TITLE = "Offload agent not running"
AGENT_LINE = "Offload agent not running %s start it, then Retry" % chr(0x2014)
AGENT_WHY = ("FreeCAD (a snap) cannot run ssh; the offload agent runs it for "
             "the Run tab. Start it in a terminal and keep it open:")
# G-122 (T-249): install.sh puts this launcher in the applications menu.
AGENT_LAUNCHER_NAME = "OptiFEM offload agent"
AGENT_LAUNCHER = ("or open %s%s%s from the applications menu"
                  % (chr(0x201C), AGENT_LAUNCHER_NAME, chr(0x201D)))
AGENT_WHY_TIP = ("The agent is run_study.py --offload-agent with the system "
                 "python3, outside the snap. It answers requests in %s and "
                 "writes a heartbeat there every few seconds; Ctrl-C stops it.")
AGENT_RETRY_S = 10.0
AGENT_POLL_MS = 200
AGENT_TICK_MS = 250
ELLIPSIS = chr(0x2026)


def agent_command():
    """The exact command that starts the offload agent of this installed
    add-on (shown in the dialog and copied by 'Copy command')."""
    return "python3 %s --offload-agent" % (offload.ADDON_DIR / "cli" / "run_study.py")


def default_offload_launch(study_path, run_dir, args, via_agent=None, cancelled=None,
                           on_wait=None):
    """Start a run_study.py offload command (the local poller) detached.
    Inside the FreeCAD snap ssh cannot run, so the offload agent (started
    outside the snap) launches it; else the system python3 does."""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    argv = (["--study", str(study_path)] if study_path else []) + \
        ["--workdir", str(run_dir)] + list(args)
    log = run_dir / "run.log"
    if offload_ssh.in_snap() if via_agent is None else via_agent:
        answer = offload_ssh.agent_submit(argv, kind="launch", log=log, timeout=20,
                                          cancelled=cancelled, on_wait=on_wait)
        return answer["pid"], answer.get("command") or argv
    script = offload.ADDON_DIR / "cli" / "run_study.py"
    command = [_offload_python(), str(script)] + argv
    handle = open(str(log), "ab")
    try:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=handle,
                                stderr=subprocess.STDOUT, start_new_session=True,
                                close_fds=True, env=childenv.python_env())
    finally:
        handle.close()
    return proc.pid, command


def default_offload_test(host, remote_dir, via_agent=None, cancelled=None, on_wait=None):
    """Preflight dict for Test connection (through the agent in the snap)."""
    try:
        if offload_ssh.in_snap() if via_agent is None else via_agent:
            answer = offload_ssh.agent_submit(
                ["--offload-test", "--host", host, "--remote-dir", remote_dir, "--json"],
                kind="call", timeout=90, cancelled=cancelled, on_wait=on_wait)
            try:
                return json.loads(answer.get("stdout") or "")
            except ValueError:
                text = (answer.get("stderr") or answer.get("stdout") or "").strip()
                return {"ok": False, "line": text.splitlines()[-1] if text else
                        "Test connection failed (exit %s)" % answer.get("rc")}
        transport = offload_ssh.Transport(host)
        return offload_ssh.preflight(transport, remote_dir)
    except offload.OffloadError as exc:
        return {"ok": False, "line": str(exc), "kind": getattr(exc, "kind", None),
                "agent_missing": agent_lost(exc)}


def agent_lost(error):
    """True for an SSHError meaning the agent is not running (not a timeout
    or an error the agent answered with)."""
    detail = getattr(error, "detail", None)
    return bool(getattr(error, "kind", None) == "agent" and isinstance(detail, dict)
                and detail.get("state") and not detail.get("running"))


def shutil_move(source, target):
    import shutil
    shutil.move(str(source), str(target))
    return Path(target)


class _RunWidget:
    def __init__(self, QtCore, QtWidgets, parent=None, study_path=None,
                 workdir=None, runner=None, launcher=None, status_fn=None,
                 QtGui=None, command_runner=None, opener=None,
                 restore_confirm=None, panel_refresh=None, mesh_confirm=None,
                 mesh_bbox=None, stopper=None, memory_info=None,
                 resume_choice=None, cores=None, study_finder=None,
                 folder_dialog=None, plan_check=None, converge_check=None,
                 package_confirm=None, package_save=None, import_dialog=None,
                 folder_confirm=None, offload_launcher=None, offload_tester=None,
                 agent_required=None, agent_probe=None, notifier=None,
                 report_confirm=None, phase_plan=None):
        self.QtCore = QtCore
        self.QtWidgets = QtWidgets
        self.QtGui = QtGui
        self.command_runner = command_runner or logic.run_cli
        self.study_path = Path(study_path) if study_path else None
        # T-236 (G-117): the workdir handed in by an entry point is only a
        # hint (rule 2 of logic.resolve_workdir); the study's saved
        # study-ui-settings.json 'workdir' wins on every open path.
        self.workdir_hint = Path(workdir) if workdir else None
        self._hint_study = self.study_path
        self._attached_study = None
        self.workdir = (logic.resolve_workdir(self.study_path, hint=self.workdir_hint)
                        if self.study_path else self.workdir_hint)
        # T-236: injectable active-study lookup (watch timer) and folder
        # picker (Browse...); defaults are the FreeCAD document and Qt.
        self.study_finder = study_finder
        self.folder_dialog = folder_dialog
        self.ignored_note = ""
        self.run_meta = None
        self.runner = runner
        self.launcher = launcher or logic.launch_detached
        self.status_fn = status_fn or logic.status_workdir
        # T-223: Stop backend (run_study.py --stop) and the memory reading
        # (callable -> {total, available}); both injectable for tests.
        self.stopper = stopper or logic.stop_workdir
        self.memory_info = memory_info
        # T-225: injectable "which stage to resume?" (stages, reason) -> stage.
        self.resume_choice = resume_choice
        # T-237 (G-118): injectable optimize completeness check
        # (study_path, workdir, settings) -> run_study.optimize_completeness().
        self.plan_check = plan_check or _optimize_completeness
        # T-238: injectable convergence plan (study_path, workdir, settings)
        # -> run_study.converge_plan() dict (tests use fakes).
        self.converge_check = converge_check or _convergence_plan
        # T-239 (F-04): injectable Offload dialogs (tests use fakes):
        # package_confirm(line) -> bool, package_save(default_path) -> path,
        # import_dialog(start_dir) -> path, folder_confirm(folder) -> bool.
        self.package_confirm = package_confirm
        self.package_save = package_save
        self.import_dialog = import_dialog
        self.folder_confirm = folder_confirm
        self.last_package = None
        self.last_import = None
        # T-240: SSH offload. offload_launcher(study_path, run_dir, args) ->
        # (pid, command) starts the local poller (run_study.py --offload ...);
        # offload_tester(host, remote_dir) -> preflight dict. Tests use fakes.
        self.offload_launcher = offload_launcher or default_offload_launch
        self.offload_tester = offload_tester
        # T-248 (G-141): in the snap every SSH action goes through the offload
        # agent; it is checked first (agent_probe() -> offload_ssh.
        # agent_status() dict) and a missing agent opens the 'Offload agent
        # not running' dialog at once. Waits for a live agent run on a thread
        # with a visible count and Cancel. Tests inject both.
        self.agent_required = (bool(agent_required) if agent_required is not None
                               else bool(offload_ssh.in_snap() and offload_launcher is None
                                         and offload_tester is None))
        self.agent_probe = agent_probe or (lambda: offload_ssh.agent_status())
        self.agent_dialog = None
        self.agent_pending = None
        self.agent_retry_deadline = None
        self.agent_job = None
        self.agent_events = []
        self.offload_run = None
        self.last_offload_test = None
        self._test_job = None
        self.converge_plan = None
        self.resume_target_info = None
        # T-227: total cores for the threads limit (injectable for tests).
        self.cores = max(1, int(cores or hardware.total_cores()))
        self.threads_note = ""
        self.active_stage = None
        self.stage_args = None
        self.stage_command = None
        self.stage_study = None
        self.stage_started = None
        self.stage_log_offset = 0
        self.stage_outcome = None
        self.resumed_record = None
        self.user_stopped = False
        self.stopped_stage = None
        self.memory_note = ""
        self.status_view = None
        self.pid = None
        self.state = "idle"
        self._signature = None
        self.refresh_count = 0
        self.run_token = None
        self.run_dir = None
        self.started_epoch = None
        self.completed = False
        self.completed_view = None
        self.pilot_cache = None
        self._ready = False
        self._building = True
        self._restoring = False
        self.busy = None
        self.report_task = None
        self.report_task_factory = report_job.ReportTask
        self.opener = opener
        # T-215: injectable for tests; defaults are the Qt dialog and the dock
        # panel refresh hook.
        self.restore_confirm = restore_confirm
        self.panel_refresh = panel_refresh
        # T-222: injectable mesh confirmation (plan, advice) -> (ok, ack) and
        # bounding-box source (study, study_path) -> bbox dict or None.
        self.mesh_confirm = mesh_confirm
        self.mesh_bbox = mesh_bbox
        # T-232: injectable design-volume source (study, study_path) ->
        # mesh_advisor.volume_basis() dict or None (tests use fakes).
        self.mesh_volumes = None
        self._mesh_volumes_cache = None
        self._mesh_volumes_key = None
        self._mesh_loaded = None
        self._mesh_bbox_cache = None
        self._mesh_calib = None
        self._mesh_history = None
        self.mesh_advice = None
        self.chain = None
        self.chain_results = []
        self.chain_stage = None
        self.chain_index = -1
        # T-229: the last finished sampling stage's final counts, shown under
        # the bar while export/report run and after the chain ends.
        self.last_phase_text = None
        self.stop_record = None
        self.undecided_polls = 0
        self._poll_decided = False
        self._poll_alive = False
        # T-252 (F-09): the overall plan of the current action (saved with
        # the run so it survives Stop/Resume and a reopen).
        self.phase_plan = phase_plan or _phase_plan
        self.overall_plan = None
        self.overall_last = 0.0
        # T-253: measured wall times of this action's sample-less stages.
        self.stage_times = {}
        self.overall_view = None
        # T-252 (F-12): notifications for runs started from this session
        # (session_started is None for a reconnected run).
        self.session_started = None
        self.notified = set()
        self.notifier = notifier or notify.Notifier(status=self._notify_status)
        # T-252 (F-10): injectable confirmation (summary dict) -> bool.
        self.report_confirm = report_confirm
        self.last_report_summary = None
        self.last_notify_skip = None
        self._build(parent)
        self._settings_timer = QtCore.QTimer()
        self._settings_timer.setSingleShot(True)
        self._settings_timer.setInterval(500)
        self._settings_timer.timeout.connect(self.save_settings)
        self._connect_settings_autosave()
        self.timer = QtCore.QTimer()
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.poll)
        self.report_timer = QtCore.QTimer()
        self.report_timer.setInterval(200)
        self.report_timer.timeout.connect(self._poll_report)
        # T-156: watch the study and its sidecars so edits in other tabs (limits,
        # parts, materials) show up here without touching a live run.
        self.watch_timer = QtCore.QTimer()
        self.watch_timer.setInterval(1000)
        self.watch_timer.timeout.connect(self.check_study_changes)
        if self.study_path:
            self.attach(self.study_path, self.workdir_hint)
        else:
            self._update_folder_row()
            self.watch_timer.start()
        # Construction is over: user edits may persist from here on (T-167).
        self._building = False

    # ---------------------------------------------------------------- layout
    def _build(self, parent):
        QW = self.QtWidgets
        self.widget = QW.QWidget(parent)
        outer = QW.QVBoxLayout(self.widget)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(6)

        # (a) preflight (T-234: a few rows, problems first, one summary line)
        box, layout = _make(self.widget, QW, "Preflight", outer)
        self.preflight_list = QW.QListWidget()
        self._cap_preflight()
        layout.addWidget(self.preflight_list)
        self.preflight_summary = QW.QLabel("No study loaded")
        self.preflight_summary.setWordWrap(True)
        layout.addWidget(self.preflight_summary)

        # (b) run: mode, full chain, joint model (T-234)
        box, layout = _make(self.widget, QW, "Run", outer)
        self.mode_group = QW.QButtonGroup(self.widget)
        grid = QW.QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(2)
        self.mode_buttons = {}
        for index, mode in enumerate(logic.MODES):
            button = QW.QRadioButton(logic.STAGE_TITLES.get(mode, mode.capitalize()))
            self.mode_group.addButton(button)
            self.mode_buttons[mode] = button
            # T-238: Convergence sits on its own row (Full chain keeps (1, 2)).
            row, column = (index // 3, index % 3) if index < 5 else (2, 0)
            grid.addWidget(button, row, column)
        self.mode_buttons["convergence"].setToolTip(CONVERGENCE_TIP)
        self.mode_buttons["pilot"].setChecked(True)
        self.chain_check = QW.QCheckBox("Full chain")
        self.chain_check.setToolTip(logic.CHAIN_TIP)
        self.chain_check.toggled.connect(self._sync_chain)
        grid.addWidget(self.chain_check, 1, 2)
        layout.addLayout(grid)
        # Joint model: compact combo, explanations in the item tooltips.
        self.joint_label = QW.QLabel("")
        self.joint_label.setWordWrap(True)
        self.joint_label.setVisible(False)
        self.strategy_combo = QW.QComboBox()
        for strategy in logic.STRATEGIES:
            self.strategy_combo.addItem(logic.STRATEGY_SHORT[strategy], strategy)
            self.strategy_combo.setItemData(
                self.strategy_combo.count() - 1, logic.STRATEGY_TIPS[strategy],
                self.QtCore.Qt.ToolTipRole)
        form = _form(QW)
        form.addRow("Joint model", self.strategy_combo)
        form.addRow(self.joint_label)
        # T-236 (G-117): the working folder, elided, full path in the tooltip.
        self.folder_label = QW.QLabel("")
        self.folder_label.setObjectName("OptiFEM_RunFolder")
        self.folder_label.setMinimumWidth(40)
        self.folder_label.setSizePolicy(QW.QSizePolicy.Ignored,
                                        QW.QSizePolicy.Preferred)
        self.folder_label.setTextInteractionFlags(
            self.QtCore.Qt.TextSelectableByMouse)
        self.folder_full = ""
        self.browse_button = QW.QPushButton("Browse" + chr(0x2026))
        self.browse_button.setToolTip(
            "Pick the working folder (saved as 'workdir' in "
            "study-ui-settings.json)")
        self.browse_button.clicked.connect(lambda *_args: self.browse_workdir())
        self.open_folder_button = QW.QPushButton("Open")
        self.open_folder_button.setToolTip("Open the working folder")
        self.open_folder_button.clicked.connect(lambda *_args: self.open_workdir())
        folder_row = QW.QHBoxLayout()
        folder_row.setSpacing(4)
        folder_row.addWidget(self.folder_label, 1)
        for button in (self.browse_button, self.open_folder_button):
            button.setMinimumWidth(
                button.fontMetrics().horizontalAdvance(button.text()) + 18)
            folder_row.addWidget(button)
        form.addRow("Folder", folder_row)
        self._folder_filter = _resize_watcher(
            self.QtCore, self.folder_label, self._elide_folder)
        layout.addLayout(form)
        self.strategy_combo.currentIndexChanged.connect(
            lambda *_args: self._strategy_changed())
        self.pilot_banner = QW.QLabel("")
        self.pilot_banner.setWordWrap(True)
        self.pilot_banner.setVisible(False)
        layout.addWidget(self.pilot_banner)

        # (c) sampling
        self.samples_spin = QW.QSpinBox(); self.samples_spin.setRange(4, 5000)
        self.samples_spin.setValue(24)
        self.workers_spin = QW.QSpinBox(); self.workers_spin.setRange(1, self.cores)
        self.workers_spin.setValue(max(1, min(4, self.cores // 2)))
        self.seed_spin = QW.QSpinBox(); self.seed_spin.setRange(0, 1_000_000)
        self.pareto_spin = QW.QSpinBox(); self.pareto_spin.setRange(1, 12)
        self.pareto_spin.setValue(5)
        self.pareto_spin.setToolTip(
            "Minimum Pareto points for surrogate selection (min_pareto_points)")
        self.seed_spin.setToolTip("Random seed of the DOE sampling")
        box, layout = _make(self.widget, QW, "Sampling", outer)
        form = _form(QW)
        form.addRow("Samples", self.samples_spin)
        self.selection_combo = QW.QComboBox()
        for value, label in (("surrogate", "Surrogate"), ("direct", "Direct")):
            self.selection_combo.addItem(label, value)
        self.selection_combo.setToolTip(logic.SELECTION_TIPS["surrogate"])
        form.addRow("Selection", self.selection_combo)
        layout.addLayout(form)
        # Sampling advisor: one line plus Apply, only with a suggestion.
        self.advisor = None
        self.advisor_label = QW.QLabel("")
        self.advisor_label.setWordWrap(True)
        self.advisor_apply = QW.QPushButton("Apply")
        self.advisor_apply.setToolTip(
            "Use the suggested samples, Pareto points and selection")
        self.advisor_apply.clicked.connect(self.apply_advisor)
        row = QW.QHBoxLayout()
        row.addWidget(self.advisor_label, 1)
        row.addWidget(self.advisor_apply)
        layout.addLayout(row)
        self.advisor_label.setVisible(False)
        self.advisor_apply.setVisible(False)
        for spin in (self.samples_spin, self.pareto_spin):
            spin.valueChanged.connect(lambda *_args: self._update_advisor())
        self.selection_combo.currentIndexChanged.connect(
            lambda *_args: self._update_advisor())

        # (d) compute: workers, threads (T-227), timeout (T-225)
        box, layout = _make(self.widget, QW, "Compute", outer)
        form = _form(QW)
        form.addRow("Workers", self.workers_spin)
        self.threads_spin = QW.QSpinBox()
        self.threads_spin.setRange(1, self.cores)
        self.threads_spin.setValue(hardware.DEFAULT_THREADS_PER_WORKER)
        self.threads_spin.setToolTip(
            "CalculiX (ccx) threads per worker: OMP_NUM_THREADS and "
            "CCX_NPROC_* for every solve. Threads x workers can not exceed the "
            "%d usable cores; leave 2 cores free for FreeCAD and the desktop. "
            "A verify run (one at a time) uses min(cores - 2, threads x "
            "workers)." % self.cores)
        self.threads_recommended_button = QW.QPushButton("Recommended")
        self.threads_recommended_button.setToolTip(
            "Use the recommended threads: max(1, floor((cores - 2) / workers))")
        self.threads_recommended_button.clicked.connect(
            lambda *_args: self.use_recommended_threads())
        self.threads_hint_label = QW.QLabel("")
        self.threads_hint_label.setWordWrap(True)
        threads_row = QW.QHBoxLayout()
        threads_row.addWidget(self.threads_spin)
        threads_row.addWidget(self.threads_recommended_button)
        threads_row.addWidget(self.threads_hint_label, 1)
        form.addRow("Threads per worker", threads_row)
        self.workers_spin.valueChanged.connect(
            lambda *_args: self._threads_edited())
        self.threads_spin.valueChanged.connect(
            lambda *_args: self._threads_edited())
        self.update_thread_limits()
        self.timeout_spin = QW.QSpinBox()
        self.timeout_spin.setRange(*logic.TIMEOUT_RANGE_MIN)
        self.timeout_spin.setSuffix(" min")
        self.timeout_spin.setValue(logic.DEFAULT_TIMEOUT_MIN)
        self.timeout_spin.setToolTip(
            "Each FEA sample is killed (S002) after this long; passed to every "
            "stage as --timeout. Default: study.solver.timeout_s, else 30 min. "
            "System suspend does not count.")
        form.addRow("Timeout per sample", self.timeout_spin)
        self.timeout_hint_label = QW.QLabel("")
        self.timeout_hint_label.setWordWrap(True)
        self.timeout_hint_label.setStyleSheet(NOTE_STYLE)
        self.timeout_hint_label.setVisible(False)
        form.addRow(self.timeout_hint_label)
        layout.addLayout(form)

        # (e) mesh (T-222)
        self._build_mesh(outer)

        # (f) advanced: collapsed by default, state persisted (T-234)
        self.advanced_button = QW.QToolButton()
        self.advanced_button.setText("Advanced")
        self.advanced_button.setCheckable(True)
        self.advanced_button.setChecked(False)
        self.advanced_button.setAutoRaise(True)
        self.advanced_button.setToolButtonStyle(self.QtCore.Qt.ToolButtonTextBesideIcon)
        self.advanced_button.setArrowType(self.QtCore.Qt.RightArrow)
        self.advanced_button.setToolTip("Seed, Pareto points, dry run, ParaView")
        outer.addWidget(self.advanced_button)
        self.advanced_box = QW.QWidget()
        form = _form(QW)
        form.setContentsMargins(18, 0, 6, 0)
        self.advanced_box.setLayout(form)
        form.addRow("Seed", self.seed_spin)
        form.addRow("Pareto points", self.pareto_spin)
        self.dry_check = QW.QCheckBox("Dry run")
        self.dry_check.setToolTip("Preflight only: check the study, solve nothing")
        form.addRow(self.dry_check)
        self.paraview_label = QW.QLabel("not checked")
        self.paraview_label.setWordWrap(True)
        form.addRow("ParaView", self.paraview_label)
        self.advanced_box.setVisible(False)
        outer.addWidget(self.advanced_box)
        self.advanced_button.toggled.connect(self._advanced_toggled)

        # (f2) offload (T-239): collapsed like Advanced, state persisted
        self.offload_button = QW.QToolButton()
        self.offload_button.setText("Offload")
        self.offload_button.setCheckable(True)
        self.offload_button.setChecked(False)
        self.offload_button.setAutoRaise(True)
        self.offload_button.setToolButtonStyle(self.QtCore.Qt.ToolButtonTextBesideIcon)
        self.offload_button.setArrowType(self.QtCore.Qt.RightArrow)
        self.offload_button.setToolTip(OFFLOAD_TIP)
        outer.addWidget(self.offload_button)
        self.offload_box = QW.QWidget()
        box_layout = QW.QVBoxLayout(self.offload_box)
        box_layout.setContentsMargins(18, 0, 6, 0)
        box_layout.setSpacing(4)
        # T-240: where the solving stages run (Local / SSH host).
        target_row = QW.QHBoxLayout()
        target_row.setSpacing(4)
        target_label = QW.QLabel("Offload to")
        target_label.setToolTip(OFFLOAD_TARGET_TIP)
        self.offload_target_combo = QW.QComboBox()
        self.offload_target_combo.addItem("Local", "local")
        self.offload_target_combo.addItem("SSH host", "ssh")
        # T-254: a one-shot action, never a saved target (Start stays Local/SSH).
        self.offload_target_combo.addItem(SLURM_ITEM, "slurm")
        self.offload_target_combo.setToolTip(OFFLOAD_TARGET_TIP)
        target_row.addWidget(target_label)
        target_row.addWidget(self.offload_target_combo)
        target_row.addStretch(1)
        box_layout.addLayout(target_row)
        self.offload_ssh_box = QW.QWidget()
        ssh_form = QW.QFormLayout(self.offload_ssh_box)
        ssh_form.setContentsMargins(0, 0, 0, 0)
        ssh_form.setVerticalSpacing(3)
        self.offload_host_edit = QW.QLineEdit()
        self.offload_host_edit.setPlaceholderText("ssh alias or user@host")
        self.offload_host_edit.setToolTip(OFFLOAD_HOST_TIP)
        self.offload_dir_edit = QW.QLineEdit()
        self.offload_dir_edit.setPlaceholderText("/mnt/big/optifem")
        self.offload_dir_edit.setToolTip(OFFLOAD_DIR_TIP)
        ssh_form.addRow("Host", self.offload_host_edit)
        ssh_form.addRow("Remote folder", self.offload_dir_edit)
        test_row = QW.QHBoxLayout()
        self.offload_test_button = QW.QPushButton("Test connection")
        self.offload_test_button.setToolTip(
            "Check ssh, Docker, the remote folder, cores, RAM, free space and the "
            "runner image and toolchain folder (set up once on the first Start); "
            "nothing is started")
        self.offload_test_button.clicked.connect(lambda *_args: self.test_connection())
        test_row.addWidget(self.offload_test_button)
        # T-248: Cancel while waiting for the offload agent's answer.
        self.offload_test_cancel = QW.QPushButton("Cancel")
        self.offload_test_cancel.setToolTip("Stop waiting for the offload agent")
        self.offload_test_cancel.clicked.connect(lambda *_args: self.agent_wait_cancel())
        self.offload_test_cancel.setVisible(False)
        test_row.addWidget(self.offload_test_cancel)
        test_row.addStretch(1)
        ssh_form.addRow(test_row)
        self.offload_test_label = QW.QLabel("")
        self.offload_test_label.setObjectName("OptiFEM_OffloadTest")
        self.offload_test_label.setWordWrap(True)
        ssh_form.addRow(self.offload_test_label)
        box_layout.addWidget(self.offload_ssh_box)
        self._load_offload_settings()
        self.offload_target_combo.currentIndexChanged.connect(
            lambda *_args: self._offload_target_changed())
        self.offload_host_edit.editingFinished.connect(self._save_offload_settings)
        self.offload_dir_edit.editingFinished.connect(self._save_offload_settings)
        row = QW.QHBoxLayout()
        row.setSpacing(4)
        self.package_button = QW.QPushButton("Export package" + chr(0x2026))
        self.package_button.setToolTip(
            "Write a job package with the solving stages of the current mode "
            "(Full chain: pilot and optimize); export and report run here after "
            "import")
        self.import_button = QW.QPushButton("Import results" + chr(0x2026))
        self.import_button.setToolTip(
            "Check a result zip and extract it into a new folder "
            "<study folder>/run-offload-<token>")
        self.package_button.clicked.connect(lambda *_args: self.export_package())
        self.import_button.clicked.connect(lambda *_args: self.import_results())
        for button in (self.package_button, self.import_button):
            button.setMinimumWidth(
                button.fontMetrics().horizontalAdvance(button.text()) + 18)
            row.addWidget(button)
        row.addStretch(1)
        box_layout.addLayout(row)
        self.offload_label = QW.QLabel("No package or import yet")
        self.offload_label.setObjectName("OptiFEM_Offload")
        self.offload_label.setWordWrap(True)
        box_layout.addWidget(self.offload_label)
        self.offload_box.setVisible(False)
        outer.addWidget(self.offload_box)
        self.offload_button.toggled.connect(self._offload_toggled)

        # (g) one info line: limits and ETA (ETA hidden when unknown)
        self.limits_label = QW.QLabel("No study")
        self.eta_sep = QW.QLabel(logic.DOT.strip())
        self.eta_label = QW.QLabel("")
        self.eta_full = ""
        self.limits_full = ""
        row = QW.QHBoxLayout()
        row.setContentsMargins(8, 0, 8, 0)
        row.addWidget(self.limits_label)
        row.addWidget(self.eta_sep)
        row.addWidget(self.eta_label)
        row.addStretch(1)
        outer.addLayout(row)
        self._set_eta("ETA: n/a (needs a passing pilot)")

        # (h) controls
        box, layout = _make(self.widget, QW, "Controls", outer)
        row = QW.QHBoxLayout()
        self.start_button = QW.QPushButton("Start")
        self.stop_button = QW.QPushButton("Stop")
        self.resume_button = QW.QPushButton("Resume")
        self.open_workdir_button = QW.QPushButton("Open workdir")
        self.open_log_button = QW.QPushButton("Open log")
        self.start_button.clicked.connect(self.start)
        self.stop_button.clicked.connect(self.stop)
        self.resume_button.clicked.connect(self.resume)
        self.open_workdir_button.clicked.connect(self.open_workdir)
        self.open_log_button.clicked.connect(self.open_log)
        self.open_workdir_button.setToolTip("Open the run directory")
        self.open_log_button.setToolTip("Open the current run.log")
        for button in (self.start_button, self.stop_button, self.resume_button,
                       self.open_workdir_button, self.open_log_button):
            # T-234: text-sized minimum (not the style's 80 px) so the row
            # fits a ~420 px dock without a horizontal scrollbar.
            button.setMinimumWidth(
                button.fontMetrics().horizontalAdvance(button.text()) + 18)
            row.addWidget(button)
        layout.addLayout(row)
        # T-252 (F-12): machine setting, saved in the OptiFEM settings file.
        self.notify_check = QW.QCheckBox("Notify when runs finish")
        self.notify_check.setObjectName("OptiFEM_NotifyRuns")
        self.notify_check.setToolTip(NOTIFY_TIP)
        self.notify_check.setChecked(self._load_notify_setting())
        self.notify_check.toggled.connect(self._save_notify_setting)
        layout.addWidget(self.notify_check)

        # (i) live status
        box, layout = _make(self.widget, QW, "Status", outer)
        self.status_label = QW.QLabel("idle")
        self.status_label.setWordWrap(True)
        self.progress = QW.QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.stage_label = QW.QLabel("")
        self.stage_label.setWordWrap(True)
        self.doe_label = QW.QLabel("DOE: not started")
        self.doe_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        # T-252 (F-09): one overall bar for the whole run, above the stage bar.
        self.overall_label = QW.QLabel("")
        self.overall_label.setObjectName("OptiFEM_OverallLabel")
        self.overall_label.setWordWrap(True)
        self.overall_label.setToolTip(OVERALL_TIP)
        self.overall_progress = QW.QProgressBar()
        self.overall_progress.setObjectName("OptiFEM_OverallBar")
        self.overall_progress.setRange(0, 1000)
        self.overall_progress.setValue(0)
        self.overall_progress.setFormat("Overall %p%")
        self.overall_progress.setToolTip(OVERALL_TIP)
        self.overall_label.setVisible(False)
        self.overall_progress.setVisible(False)
        layout.addWidget(self.overall_label)
        layout.addWidget(self.overall_progress)
        # T-252 (F-12): the last notification line (and the fallback when
        # neither a tray nor D-Bus is available).
        self.notify_label = QW.QLabel("")
        self.notify_label.setObjectName("OptiFEM_NotifyLine")
        self.notify_label.setWordWrap(True)
        self.notify_label.setVisible(False)
        # T-248: Cancel while Start/Stop/Resume wait for the offload agent.
        self.agent_wait_button = QW.QPushButton("Cancel")
        self.agent_wait_button.setToolTip("Stop waiting for the offload agent")
        self.agent_wait_button.clicked.connect(lambda *_args: self.agent_wait_cancel())
        self.agent_wait_button.setVisible(False)
        wait_row = QW.QHBoxLayout()
        wait_row.addWidget(self.agent_wait_button)
        wait_row.addStretch(1)
        layout.addLayout(wait_row)
        layout.addWidget(self.stage_label)
        layout.addWidget(self.doe_label)
        layout.addWidget(self.progress)
        layout.addWidget(self.notify_label)

        # (j) results
        box, layout = _make(self.widget, QW, "Results", outer)
        # T-222: persistent "results computed with another mesh" banner.
        self.mesh_banner = QW.QLabel("")
        self.mesh_banner.setWordWrap(True)
        self.mesh_banner.setStyleSheet(NOTE_STYLE)
        self.mesh_banner.setVisible(False)
        layout.addWidget(self.mesh_banner)
        self.results_label = QW.QLabel("No optimization artifact yet.")
        self.results_label.setWordWrap(True)
        layout.addWidget(self.results_label)
        # T-238: compact convergence verdict; the details are in the tooltip.
        self.convergence_label = QW.QLabel("")
        self.convergence_label.setObjectName("OptiFEM_Convergence")
        self.convergence_label.setWordWrap(True)
        self.convergence_label.setVisible(False)
        layout.addWidget(self.convergence_label)
        self.stale_label = QW.QLabel("")
        self.stale_label.setWordWrap(True)
        self.stale_label.setVisible(False)
        self.go_run_button = QW.QPushButton("Go to Run")
        self.go_run_button.setVisible(False)
        self.go_run_button.clicked.connect(self.go_to_run)
        row = QW.QHBoxLayout()
        row.addWidget(self.stale_label, 1)
        row.addWidget(self.go_run_button)
        layout.addLayout(row)
        self.r2_label = QW.QLabel("")
        self.r2_label.setWordWrap(True)
        layout.addWidget(self.r2_label)
        self.front_label = QW.QLabel("")
        layout.addWidget(self.front_label)
        self.export_button = QW.QPushButton("Export")
        self.report_button = QW.QPushButton("Generate report")
        self.apply_button = QW.QPushButton("Apply optimum")
        self.pvd_button = QW.QPushButton("Open PVD")
        self.export_button.clicked.connect(self.export_now)
        self.report_button.clicked.connect(self.report_now)
        self.restore_button = QW.QPushButton(RESTORE_LABEL)
        self.restore_button.clicked.connect(self.restore_study)
        self.restore_button.setEnabled(False)
        self.pvd_button.clicked.connect(self.open_pvd)
        self.apply_button.clicked.connect(self.apply_optimum_now)
        self.export_button.setToolTip("Write export/ under the workdir")
        self.report_button.setToolTip(
            "Export if the manifests are missing, render the figures, then "
            "build the PDF (LaTeX first, HTML on failure)")
        # T-234: a 3-column grid so the five buttons fit a ~420 px dock.
        grid = QW.QGridLayout()
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)
        for index, button in enumerate((self.export_button, self.report_button,
                                        self.apply_button, self.pvd_button)):
            button.setEnabled(False)
            grid.addWidget(button, index // 3, index % 3)
        grid.addWidget(self.restore_button, 1, 1, 1, 2)
        layout.addLayout(grid)
        # T-217: non-blocking note about problems in the operator's CAD
        # model (warning styling; never shown as a failure).
        self.model_note_label = QW.QLabel("")
        self.model_note_label.setWordWrap(True)
        self.model_note_label.setStyleSheet(NOTE_STYLE)
        self.model_note_label.setVisible(False)
        layout.addWidget(self.model_note_label)

        # T-179 rev 3: report worker, folder opener, figure list.
        row = QW.QHBoxLayout()
        self.report_folder_button = QW.QPushButton("Open report folder")
        self.report_cancel_button = QW.QPushButton("Cancel report")
        self.report_copy_button = QW.QPushButton("Copy path")
        self.report_folder_button.clicked.connect(self.open_report_folder)
        self.report_cancel_button.clicked.connect(self.cancel_report)
        self.report_copy_button.clicked.connect(self.copy_report_path)
        self.report_cancel_button.setEnabled(False)
        row.addWidget(self.report_folder_button)
        row.addWidget(self.report_cancel_button)
        row.addWidget(self.report_copy_button)
        layout.addLayout(row)
        self.report_progress = QW.QProgressBar()
        self.report_progress.setRange(0, 100)
        self.report_progress.setValue(0)
        self.report_stage_label = QW.QLabel("")
        self.report_stage_label.setWordWrap(True)
        self.report_path_label = QW.QLabel("")
        self.report_path_label.setTextInteractionFlags(
            self.QtCore.Qt.TextSelectableByMouse)
        self.report_path_label.setWordWrap(True)
        self.report_figures = QW.QListWidget()
        self.report_figures.setMaximumHeight(120)
        layout.addWidget(self.report_progress)
        layout.addWidget(self.report_stage_label)
        layout.addWidget(self.report_path_label)
        layout.addWidget(self.report_figures)

        # (k) failures
        box, layout = _make(self.widget, QW, "Failures", outer)
        self.failure_label = QW.QLabel("None")
        self.failure_label.setWordWrap(True)
        self.failure_log = QW.QPlainTextEdit()
        self.failure_log.setReadOnly(True)
        self.failure_log.setMaximumHeight(90)
        self.copy_button = QW.QPushButton("Copy diagnostics")
        self.copy_button.clicked.connect(self.copy_diagnostics)
        layout.addWidget(self.failure_label)
        layout.addWidget(self.failure_log)
        layout.addWidget(self.copy_button)
        self._sync_chain(self.chain_check.isChecked())
        self._update_open_buttons()
        self._refresh_paraview_status()
        self._strategy_changed()

    def _build_mesh(self, layout):
        """T-222 Mesh group, compact (T-234): size, order, three buttons,
        one estimate line (details in its tooltip) and warnings only when
        present."""
        QW = self.QtWidgets
        box, inner = _make(self.widget, QW, "Mesh", layout)
        self.mesh_size_spin = QW.QDoubleSpinBox()
        self.mesh_size_spin.setRange(0.5, 50.0)
        self.mesh_size_spin.setSingleStep(0.5)
        self.mesh_size_spin.setDecimals(2)
        self.mesh_size_spin.setSuffix(" mm")
        self.mesh_size_spin.setValue(mesh_settings.DEFAULT_SIZE_MM)
        self.mesh_size_spin.setToolTip("Global mesh size (study.json mesh.size)")
        self.mesh_order_combo = QW.QComboBox()
        for order in mesh_settings.ORDERS:
            self.mesh_order_combo.addItem(mesh_settings.ORDER_LABELS[order], order)
        self.mesh_order_combo.setToolTip(
            "Element order (study.json mesh.order): 1 linear C3D4, 2 quadratic C3D10")
        row = QW.QHBoxLayout()
        row.addWidget(QW.QLabel("Size"))
        row.addWidget(self.mesh_size_spin)
        row.addSpacing(6)
        row.addWidget(QW.QLabel("Order"))
        row.addWidget(self.mesh_order_combo, 1)
        inner.addLayout(row)
        self.mesh_recommend_button = QW.QPushButton("Recommended")
        self.mesh_recommend_button.clicked.connect(self.use_recommended_mesh)
        self.mesh_apply_button = QW.QPushButton("Apply")
        self.mesh_apply_button.setEnabled(False)
        self.mesh_apply_button.clicked.connect(self.apply_mesh_now)
        self.mesh_revert_button = QW.QPushButton("Revert")
        self.mesh_revert_button.setEnabled(False)
        self.mesh_revert_button.setToolTip(
            "Revert to the default mesh (remove the study.json mesh key)")
        self.mesh_revert_button.clicked.connect(self.revert_mesh_now)
        row = QW.QHBoxLayout()
        row.addWidget(self.mesh_recommend_button)
        row.addWidget(self.mesh_apply_button)
        row.addWidget(self.mesh_revert_button)
        row.addStretch(1)
        inner.addLayout(row)
        self.mesh_source_text = "default: %s" % mesh_settings.text(
            mesh_settings.DEFAULT_MESH)
        self.mesh_details = {}
        self.mesh_estimate_label = QW.QLabel(mesh_advisor.estimate_short(None))
        self.mesh_estimate_label.setWordWrap(True)
        self.mesh_warning_label = QW.QLabel("")
        self.mesh_warning_label.setWordWrap(True)
        self.mesh_warning_label.setStyleSheet(NOTE_STYLE)
        self.mesh_warning_label.setVisible(False)
        # T-230: visible when a sample ran another element order than asked.
        self.order_warning_label = QW.QLabel("")
        self.order_warning_label.setWordWrap(True)
        self.order_warning_label.setStyleSheet(NOTE_STYLE)
        self.order_warning_label.setVisible(False)
        for label in (self.mesh_estimate_label, self.mesh_warning_label,
                      self.order_warning_label):
            inner.addWidget(label)
        self.mesh_box = box
        self.mesh_size_spin.valueChanged.connect(
            lambda *_args: self.update_mesh_panel())
        self.mesh_order_combo.currentIndexChanged.connect(
            lambda *_args: self.update_mesh_panel())
        self.samples_spin.valueChanged.connect(
            lambda *_args: self.update_mesh_panel())
        self.workers_spin.valueChanged.connect(
            lambda *_args: self.update_mesh_panel())
        self.timeout_spin.valueChanged.connect(
            lambda *_args: self.update_timeout_hint())

    # --------------------------------------------------- compact text (T-234)
    def _cap_preflight(self):
        """Show at most PREFLIGHT_ROWS rows; the rest scroll."""
        listing = self.preflight_list
        rows = max(1, min(listing.count(), PREFLIGHT_ROWS))
        row_px = (listing.sizeHintForRow(0) if listing.count()
                  else listing.fontMetrics().height() + 4)
        listing.setMaximumHeight(rows * max(1, row_px) + 2 * listing.frameWidth() + 2)

    def _set_eta(self, text):
        """Short ETA on the info line, hidden when unknown; the full line
        (value, basis or the reason it is unknown) goes in the tooltip."""
        self.eta_full = str(text or "")
        short = logic.compact_eta(self.eta_full)
        self.eta_label.setText(short)
        self.eta_label.setToolTip(self.eta_full)
        self.eta_label.setVisible(bool(short))
        self.eta_sep.setVisible(bool(short))
        self._update_info_tips()
        return short

    def _update_info_tips(self):
        tips = [text for text in (getattr(self, "limits_full", ""),
                                  getattr(self, "eta_full", "")) if text]
        self.limits_label.setToolTip("\n".join(tips))

    def _set_banner(self, text):
        """Pilot/chain banner: paths and listings go to the tooltip."""
        text = str(text or "")
        short = logic.compact_reason(text)
        self.pilot_banner.setText(short)
        self.pilot_banner.setToolTip(text if short != text else "")
        self.pilot_banner.setVisible(bool(short))
        return short

    def strategy(self):
        return self.strategy_combo.currentData() or "detailed"

    def set_strategy(self, strategy):
        index = self.strategy_combo.findData(strategy)
        if index >= 0:
            self.strategy_combo.setCurrentIndex(index)
        return self.strategy()

    def _strategy_changed(self):
        strategy = self.strategy()
        self.strategy_combo.setToolTip(
            "%s\n%s" % (logic.STRATEGY_TIPS.get(strategy, ""), logic.STRATEGY_NOTE))
        self.refresh_joint()

    def advanced_open(self):
        return bool(self.advanced_button.isChecked())

    def set_advanced_open(self, opened):
        self.advanced_button.setChecked(bool(opened))
        self._advanced_toggled(bool(opened))
        return self.advanced_open()

    def _advanced_toggled(self, opened):
        QtCore = self.QtCore
        self.advanced_button.setArrowType(
            QtCore.Qt.DownArrow if opened else QtCore.Qt.RightArrow)
        self.advanced_box.setVisible(bool(opened))

    def offload_open(self):
        return bool(self.offload_button.isChecked())

    def set_offload_open(self, opened):
        self.offload_button.setChecked(bool(opened))
        self._offload_toggled(bool(opened))
        return self.offload_open()

    def _offload_toggled(self, opened):
        self.offload_button.setArrowType(
            self.QtCore.Qt.DownArrow if opened else self.QtCore.Qt.RightArrow)
        self.offload_box.setVisible(bool(opened))

    # ---------------------------------------------------------- offload (T-239)
    def _set_offload_status(self, text, tip=""):
        self.offload_label.setText(logic.compact_reason(text) if text else "")
        self.offload_label.setToolTip(tip or text or "")
        return text

    def _update_offload_buttons(self):
        if not hasattr(self, "package_button"):
            return
        active = self._run_active()
        has_study = bool(self.study_path and Path(self.study_path).is_file())
        self.package_button.setEnabled(has_study and not active)
        self.import_button.setEnabled(has_study and not active)
        tips = getattr(self, "_offload_tips", None)
        if tips is None:
            tips = self._offload_tips = {
                button: button.toolTip() for button in (self.package_button,
                                                        self.import_button)}
        for button, tip in tips.items():
            button.setToolTip("Not while a run is active" if active else tip)
        for widget in (self.offload_target_combo, self.offload_host_edit,
                       self.offload_dir_edit, self.offload_test_button):
            widget.setEnabled(not active)

    # ---------------------------------------------------- offload SSH (T-240)
    def offload_target(self):
        return self.offload_target_combo.currentData() or "local"

    def set_offload_target(self, target):
        index = self.offload_target_combo.findData(target)
        if index >= 0:
            self.offload_target_combo.setCurrentIndex(index)
        self._offload_target_changed()
        return self.offload_target()

    def _offload_target_changed(self):
        if self.offload_target() == "slurm":
            previous = getattr(self, "_offload_previous_target", "local")
            self.offload_target_combo.blockSignals(True)
            try:
                self.offload_target_combo.setCurrentIndex(
                    max(0, self.offload_target_combo.findData(previous)))
            finally:
                self.offload_target_combo.blockSignals(False)
            if not getattr(self, "_loading_offload", False):
                self.export_slurm_package()
            return
        self._offload_previous_target = self.offload_target()
        ssh = self.offload_target() == "ssh"
        self.offload_ssh_box.setVisible(ssh)
        if not getattr(self, "_loading_offload", False):
            self._save_offload_settings()

    def _load_offload_settings(self):
        """Offload to / Host / Remote folder from the OptiFEM settings."""
        values = optifem_settings.load()
        self._loading_offload = True
        try:
            target = values.get("offload_target")
            index = self.offload_target_combo.findData(target if target != "slurm"
                                                       else "local")
            self.offload_target_combo.setCurrentIndex(max(0, index))
            self._offload_previous_target = self.offload_target()
            self.offload_host_edit.setText(values.get("offload_host") or "")
            self.offload_dir_edit.setText(values.get("offload_remote_dir") or "")
            self.offload_ssh_box.setVisible(self.offload_target() == "ssh")
        finally:
            self._loading_offload = False
        return values

    def _save_offload_settings(self):
        """Persist the three Offload choices (never a password)."""
        if getattr(self, "_loading_offload", False):
            return None
        try:
            return optifem_settings.save({
                "offload_target": self.offload_target(),
                "offload_host": self.offload_host_edit.text().strip(),
                "offload_remote_dir": self.offload_dir_edit.text().strip()})
        except OSError as exc:
            LOG.warning("Run tab: offload settings not saved: %s", exc)
            return None

    def _offload_inputs(self):
        """(host, remote_dir) validated, or OffloadError with the reason."""
        host = offload_ssh.validate_host(self.offload_host_edit.text())
        remote = offload_ssh.validate_remote_dir(self.offload_dir_edit.text())
        return host, remote

    def _set_offload_test(self, text, tip=""):
        self.offload_test_label.setText(logic.compact_reason(text) if text else "")
        self.offload_test_label.setToolTip(tip or text or "")
        return text

    # ------------------------------------------------ offload agent (T-248)
    def _agent_status(self):
        try:
            status = dict(self.agent_probe() or {})
        except Exception as exc:  # a probe must never break the Run tab
            status = {"running": False, "state": "error",
                      "text": "%s: %s" % (type(exc).__name__, exc)}
        status.setdefault("running", False)
        return status

    def _status_line(self, text, tip=""):
        """The Status line and the Offload line (Start, Stop, Resume)."""
        self.status_label.setText(logic.compact_reason(text) if text else "")
        self.status_label.setToolTip(tip or text or "")
        self._set_offload_status(text, tip)
        return text

    def _agent_line(self, action):
        return self._set_offload_test if action == "Test connection" else self._status_line

    def agent_ready(self, action, retry):
        """True when no agent is needed or it is running; else the 'Offload
        agent not running' dialog opens at once (Retry continues the action)
        and the line says so. Never waits."""
        if not self.agent_required:
            return True
        status = self._agent_status()
        if status.get("running"):
            return True
        self._agent_missing(action, retry, status)
        return False

    def _agent_missing(self, action, retry, status=None):
        status = status or {}
        tip = "%s\n%s\n%s" % (offload_ssh.agent_missing_text(),
                               status.get("text") or "", "Action waiting: %s" % action)
        self._agent_line(action)(AGENT_LINE, tip)
        self.agent_pending = {"action": action, "retry": retry}
        self.agent_retry_deadline = None
        self.agent_events.append(("missing", action, time.time(), status.get("state")))
        LOG.info("Run tab: %s: offload agent not running (%s)", action,
                 status.get("text") or status.get("state"))
        if self.session_started and action != "Test connection":
            # T-252 (F-12): a run from this session waits for the operator.
            self._notify("needs", action, "offload agent not running for %s" % action)
        self._show_agent_dialog(action, status)
        return None

    def _build_agent_dialog(self):
        QW = self.QtWidgets
        dialog = QW.QDialog(self.widget)
        dialog.setObjectName("OptiFEM_AgentDialog")
        dialog.setWindowTitle(AGENT_TITLE)
        dialog.setModal(False)
        layout = QW.QVBoxLayout(dialog)
        why = QW.QLabel(AGENT_WHY)
        why.setWordWrap(True)
        why.setToolTip(AGENT_WHY_TIP % offload_ssh.agent_dir())
        layout.addWidget(why)
        row = QW.QHBoxLayout()
        self.agent_command_edit = QW.QLineEdit(agent_command())
        self.agent_command_edit.setReadOnly(True)
        self.agent_command_edit.setObjectName("OptiFEM_AgentCommand")
        self.agent_command_edit.setToolTip("Select it, or press Copy command")
        self.agent_command_edit.setMinimumWidth(
            min(720, self.agent_command_edit.fontMetrics().horizontalAdvance(
                agent_command()) + 24))
        self.agent_copy_button = QW.QPushButton("Copy command")
        self.agent_copy_button.clicked.connect(lambda *_args: self.agent_copy())
        row.addWidget(self.agent_command_edit, 1)
        row.addWidget(self.agent_copy_button)
        layout.addLayout(row)
        self.agent_launcher_label = QW.QLabel(AGENT_LAUNCHER)
        self.agent_launcher_label.setObjectName("OptiFEM_AgentLauncher")
        self.agent_launcher_label.setWordWrap(True)
        self.agent_launcher_label.setToolTip(
            "install.sh adds the launcher (~/.local/share/applications/"
            "optifem-offload-agent.desktop); it opens a terminal running the "
            "command above")
        layout.addWidget(self.agent_launcher_label)
        self.agent_action_label = QW.QLabel("")
        self.agent_action_label.setWordWrap(True)
        layout.addWidget(self.agent_action_label)
        self.agent_wait_label = QW.QLabel("")
        self.agent_wait_label.setWordWrap(True)
        layout.addWidget(self.agent_wait_label)
        buttons = QW.QHBoxLayout()
        buttons.addStretch(1)
        self.agent_retry_button = QW.QPushButton("Retry")
        self.agent_retry_button.setToolTip(
            "Check again and continue once the agent runs (waits up to %.0f s "
            "for it to start)" % AGENT_RETRY_S)
        self.agent_cancel_button = QW.QPushButton("Cancel")
        self.agent_cancel_button.setToolTip("Close; nothing is started")
        self.agent_retry_button.clicked.connect(lambda *_args: self.agent_retry())
        self.agent_cancel_button.clicked.connect(lambda *_args: self.agent_cancel())
        buttons.addWidget(self.agent_retry_button)
        buttons.addWidget(self.agent_cancel_button)
        layout.addLayout(buttons)
        dialog.rejected.connect(lambda *_args: self.agent_cancel())
        return dialog

    def _show_agent_dialog(self, action, status):
        if self.agent_dialog is None:
            self.agent_dialog = self._build_agent_dialog()
        self.agent_command_edit.setText(agent_command())
        self.agent_action_label.setText("Then press Retry to continue: %s." % action)
        self.agent_action_label.setToolTip(status.get("text") or "")
        self.agent_wait_label.setText("")
        self.agent_retry_button.setEnabled(True)
        self.agent_dialog.show()
        try:
            self.agent_dialog.raise_()
        except Exception:
            pass
        return self.agent_dialog

    def agent_dialog_visible(self):
        return bool(self.agent_dialog is not None and self.agent_dialog.isVisible())

    def agent_copy(self):
        """Put the agent command on the clipboard."""
        command = agent_command()
        try:
            self.QtWidgets.QApplication.clipboard().setText(command)
        except Exception as exc:
            LOG.warning("Run tab: copy failed: %s", exc)
            return None
        if self.agent_dialog is not None:
            self.agent_wait_label.setText("Command copied")
        return command

    def _agent_close(self):
        pending, self.agent_pending = self.agent_pending, None
        self.agent_retry_deadline = None
        if self.agent_dialog is not None and self.agent_dialog.isVisible():
            self._closing_agent_dialog = True
            try:
                self.agent_dialog.hide()
            finally:
                self._closing_agent_dialog = False
        return pending

    def agent_retry(self):
        """Re-check; continue the action when the agent runs, else wait up to
        AGENT_RETRY_S for its first heartbeat with a visible countdown."""
        if not self.agent_pending:
            return None
        if self._agent_status().get("running"):
            return self._agent_continue()
        self.agent_retry_deadline = time.time() + AGENT_RETRY_S
        self.agent_retry_button.setEnabled(False)
        self._agent_retry_tick()
        return False

    def _agent_retry_tick(self):
        if not self.agent_pending or self.agent_retry_deadline is None:
            return None
        if self._agent_status().get("running"):
            return self._agent_continue()
        left = self.agent_retry_deadline - time.time()
        if left <= 0:
            self.agent_retry_deadline = None
            self.agent_retry_button.setEnabled(True)
            self.agent_wait_label.setText(
                "Still not running: start it in a terminal, then Retry")
            return False
        self.agent_wait_label.setText("Waiting for the agent to start%s %d s"
                                      % (ELLIPSIS, int(left + 0.999)))
        self.QtCore.QTimer.singleShot(AGENT_TICK_MS, self._agent_retry_tick)
        return None

    def _agent_continue(self):
        pending = self._agent_close()
        if not pending:
            return None
        self.agent_events.append(("continue", pending["action"], time.time(), None))
        LOG.info("Run tab: offload agent running; continuing %s", pending["action"])
        return pending["retry"]()

    def agent_cancel(self):
        if getattr(self, "_closing_agent_dialog", False):
            return None
        pending = self._agent_close()
        if not pending:
            return None
        self.agent_events.append(("cancel", pending["action"], time.time(), None))
        self._agent_line(pending["action"])(
            "%s cancelled: offload agent not running" % pending["action"],
            offload_ssh.agent_missing_text())
        return False

    def agent_waiting(self):
        return self.agent_job is not None

    def agent_wait(self, action, work, done, retry=None):
        """Run work(cancelled, on_wait) on a thread; the line shows 'Waiting
        for the offload agent... (n s)' with Cancel; done(result, error) runs
        on the Qt thread. A stopped agent mid-wait opens the dialog."""
        import threading
        cancel = threading.Event()
        job = {"action": action, "done": done, "cancel": cancel, "box": {},
               "started": time.time(), "status": None, "retry": retry}

        def on_wait(_elapsed, status):
            job["status"] = status

        def run():
            try:
                job["box"]["result"] = work(cancel.is_set, on_wait)
            except BaseException as exc:  # handed to the Qt thread
                job["box"]["error"] = exc
        job["thread"] = threading.Thread(target=run, daemon=True,
                                         name="optifem-agent-wait")
        self.agent_job = job
        self._agent_wait_buttons(action, True)
        self._agent_wait_line(job)
        job["thread"].start()
        self.QtCore.QTimer.singleShot(AGENT_POLL_MS, self._agent_wait_tick)
        return None

    def _agent_wait_buttons(self, action, visible):
        test = action == "Test connection"
        self.offload_test_cancel.setVisible(bool(visible and test))
        self.agent_wait_button.setVisible(bool(visible and not test))
        if test:
            self.offload_test_button.setEnabled(not visible)

    def _agent_wait_line(self, job):
        elapsed = time.time() - job["started"]
        text = "Waiting for the offload agent%s (%d s)" % (ELLIPSIS, int(elapsed))
        if job["cancel"].is_set():
            text = "Cancelling%s" % ELLIPSIS
        status = job.get("status") or {}
        tip = "%s: %s" % (job["action"], offload_ssh.agent_busy_text(status) or
                          status.get("text") or "request sent to the offload agent")
        self._agent_line(job["action"])(text, tip)

    def _agent_wait_tick(self):
        job = self.agent_job
        if job is None:
            return None
        if job["thread"].is_alive():
            self._agent_wait_line(job)
            self.QtCore.QTimer.singleShot(AGENT_POLL_MS, self._agent_wait_tick)
            return None
        self.agent_job = None
        self._agent_wait_buttons(job["action"], False)
        error = job["box"].get("error")
        result = job["box"].get("result")
        kind = getattr(error, "kind", None) or (
            result.get("kind") if isinstance(result, dict) else None)
        if kind == "cancelled":
            self.agent_events.append(("cancelled", job["action"], time.time(), None))
            return self._agent_line(job["action"])("%s cancelled" % job["action"],
                                                   "Nothing was started")
        if agent_lost(error) or (isinstance(result, dict) and result.get("agent_missing")):
            # the agent stopped while we waited: prompt, Retry repeats the action
            return self._agent_missing(job["action"], job.get("retry") or (lambda: None),
                                       getattr(error, "detail", None) or
                                       self._agent_status())
        return job["done"](result, error)

    def agent_wait_cancel(self):
        """Cancel the wait: a request the agent has not taken is withdrawn;
        a Start/Resume/Stop it already took still reports its pid."""
        job = self.agent_job
        if job is None:
            return None
        job["cancel"].set()
        self._agent_wait_line(job)
        LOG.info("Run tab: %s: wait for the offload agent cancelled", job["action"])
        return True

    def test_connection(self):
        """Run the SSH preflight and show one line (details in the tooltip)."""
        if self.agent_job is not None:
            return None
        try:
            host, remote = self._offload_inputs()
        except offload.OffloadError as exc:
            return self._set_offload_test(str(exc))
        self._save_offload_settings()
        if not self.agent_ready("Test connection", self.test_connection):
            return None
        self._set_offload_test("Testing %s%s" % (host, chr(0x2026)))
        if self.offload_tester is not None:
            try:
                result = self.offload_tester(host, remote)
            except Exception as exc:
                result = {"ok": False, "line": "%s: %s" % (type(exc).__name__, exc)}
            return self._apply_test_result(result)
        if self.agent_required:
            self.agent_wait(
                "Test connection",
                lambda cancelled, on_wait: default_offload_test(
                    host, remote, via_agent=True, cancelled=cancelled, on_wait=on_wait),
                lambda result, error: self._apply_test_result(result or {
                    "ok": False, "line": "Test connection failed: %s" % error}),
                retry=self.test_connection)
            return None
        import threading
        box = {}

        def work():
            box["result"] = default_offload_test(host, remote, via_agent=False)
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        self._test_job = (thread, box)
        self.QtCore.QTimer.singleShot(200, self._check_test_job)
        return None

    def _check_test_job(self):
        if not self._test_job:
            return None
        thread, box = self._test_job
        if thread.is_alive():
            self.QtCore.QTimer.singleShot(200, self._check_test_job)
            return None
        self._test_job = None
        return self._apply_test_result(box.get("result") or {
            "ok": False, "line": "Test connection gave no answer"})

    def _apply_test_result(self, result):
        result = result or {}
        self.last_offload_test = result
        line = result.get("line") or ("Connection OK" if result.get("ok") else
                                      "Test connection failed")
        details = [line] + list(result.get("reasons") or [])[1:] + \
            list(result.get("warnings") or [])
        image = result.get("image") or {}
        if image.get("text"):
            details.append(image["text"])
        # T-241: the toolchain folder is the second piece (set up once).
        toolchain = result.get("toolchain") or {}
        if toolchain.get("text"):
            details.append("%s%s" % (toolchain["text"], " (%s)" % toolchain["dir"]
                                     if toolchain.get("dir") else ""))
        LOG.info("Run tab: offload test %s: %s", "ok" if result.get("ok") else
                 "failed", line)
        return self._set_offload_test(line, "\n".join(details))

    def _offload_host_line(self, line):
        run = self.offload_run or {}
        prefix = "Running on %s" % run.get("host")
        record = offload_ssh.read_record(run.get("dir")) if run.get("dir") else None
        if record and record.get("connection") == "lost":
            prefix += " (connection lost, retrying; the remote job keeps running)"
        return "%s%s%s" % (prefix, logic.DOT, line)

    def _write_offload_ui(self, pid, settings, command, study_path, **extra):
        payload = self._run_ui_payload(pid, settings, command, study_path,
                                       offload=self.offload_run, **extra)
        logic.write_run_ui(self.offload_run["dir"], payload)
        if self.workdir:
            logic.write_run_ui(self.workdir, payload)
        return payload

    def _agent_busy_refusal(self):
        """While a request waits for the offload agent, Start/Stop/Resume say
        so instead of sending a second one."""
        if self.agent_job is None:
            return False
        self._status_line("Waiting for the offload agent; press Cancel first",
                          "%s is waiting for the offload agent" % self.agent_job["action"])
        return True

    def _offload_launch(self, action, study_path, folder, args, on_ok, on_fail, retry):
        """The offload launcher: called directly (outside the snap, test
        fakes) or, through the agent, on a thread with the visible wait and
        Cancel (T-248). on_ok(pid, command) / on_fail(exc) run on the Qt
        thread; a vanished agent opens the dialog (Retry = retry())."""
        if self.agent_required and self.offload_launcher is default_offload_launch:
            def work(cancelled, on_wait):
                return default_offload_launch(study_path, folder, args, via_agent=True,
                                              cancelled=cancelled, on_wait=on_wait)

            def done(result, error):
                if error is not None:
                    return on_fail(error)
                return on_ok(*result)
            return self.agent_wait(action, work, done, retry=retry)
        try:
            pid, command = self.offload_launcher(study_path, folder, args)
        except Exception as exc:
            if self.agent_required and agent_lost(exc):
                return self._agent_missing(action, retry, exc.detail)
            return on_fail(exc)
        return on_ok(pid, command)

    def start_offload(self, settings):
        """Start with Offload to = SSH host: package, upload and run the
        solving stages remotely; the local poller mirrors their progress."""
        if self._agent_busy_refusal():
            return None
        try:
            host, remote = self._offload_inputs()
            source = self._converge_source(settings)
            stages = offload.check_stages(offload.stages_from_settings(settings),
                                          seeded=bool(source))
        except offload.OffloadError as exc:
            text = "Offload refused: %s" % exc
            self.status_label.setText(logic.compact_reason(text))
            self.status_label.setToolTip(text)
            self.failure_label.setText(text)
            self.state = "refused"
            return None
        self._save_offload_settings()
        if not self.agent_ready("Start", lambda: self.start_offload(settings)):
            return None
        _stages, package = self.package_settings()
        study_path = Path(self.study_path)
        strategy = package.get("strategy") or "detailed"
        if strategy != "detailed":
            study_path = Path(logic.write_strategy_study(self.study(), study_path,
                                                         strategy))
        self.workdir = self.workdir or self._resolve_workdir(self.study_path)
        try:
            self._prepare_run()
        except OSError as exc:
            self.status_label.setText("start failed: %s" % exc)
            self.state = "failed"
            return None
        token = offload.new_token()
        run_dir = Path(self.workdir) / ("offload-%s" % token)
        args = ["--offload", "ssh", "--host", host, "--remote-dir", remote,
                "--offload-stages", ",".join(stages), "--offload-token", token,
                "--optimize-samples", str(package["samples"]),
                "--optimize-seed", str(package["seed"]),
                "--selection", str(package["selection"]),
                "--timeout", str(package["timeout_s"])]
        if source:
            # T-245 (G-136): Convergence alone after an optimization in (or
            # imported into) this working folder: the package carries it and
            # the results come back here.
            args += ["--converge-source", str(source)]

        def failed(exc):
            text = "Offload not started: %s" % exc
            LOG.error("Run tab: %s", text)
            self.status_label.setText(logic.compact_reason(text))
            self.status_label.setToolTip(text)
            self.failure_label.setText(text)
            self.state = "failed"
            return None
        return self._offload_launch(
            "Start", study_path, run_dir, args,
            lambda pid, command: self._offload_started(
                pid, command, settings, study_path, run_dir, host, remote, token,
                stages, args),
            failed, lambda: self.start_offload(settings))

    def _offload_started(self, pid, command, settings, study_path, run_dir, host, remote,
                         token, stages, args):
        self.offload_run = {"dir": str(run_dir), "host": host, "remote_dir": remote,
                            "token": token, "stages": stages,
                            "chain": bool(settings.get("full_chain")),
                            "study": str(study_path)}
        self.run_dir = run_dir
        self.pid = pid
        self.state = "running"
        self.completed = False
        self.user_stopped = False
        self.stopped_stage = None
        logic.clear_stop_record(self.workdir)
        self.resumed_record = None
        self.active_stage = GUI_STAGE.get(stages[0], stages[0])
        self._note_launch(self.active_stage, args, command, study_path, 0, time.time())
        # T-252: upload/setup, the remote stages, fetch/import (+ export and
        # report here for a Full chain) in one overall bar.
        self._session_begin()
        planned = [GUI_STAGE.get(stage, stage) for stage in stages]
        if settings.get("full_chain"):
            planned += ["export", "report"]
        self._overall_begin(planned, settings, offload=True)
        self._write_offload_ui(pid, settings, command, study_path)
        self._log_line(run_dir, "offload over SSH to %s:%s (job %s): %s"
                       % (host, remote, token, " + ".join(stages)))
        text = "Starting on %s (pid %s)" % (host, pid)
        self.status_label.setText(text)
        self.status_label.setToolTip("local offload folder: %s" % run_dir)
        self._set_offload_status(text, "local offload folder: %s" % run_dir)
        LOG.info("Run tab: offload to %s:%s started (pid %s) in %s", host, remote, pid,
                 run_dir)
        self._update_folder_row()
        self.timer.start()
        return pid

    def _converge_source(self, settings):
        """T-245: the working folder a Convergence-only offload is seeded from
        (it holds optimization.json), else None."""
        if offload.stages_from_settings(settings) != ["converge"]:
            return None
        folder = self.workdir or (self._resolve_workdir(self.study_path)
                                  if self.study_path else None)
        if folder and (Path(folder) / "optimization.json").is_file():
            return str(folder)
        return None

    def _offload_pending(self):
        """(folder, run info, record) of an offload job in this working folder
        that Resume should continue, else None."""
        if not self.workdir:
            return None
        candidates = []
        if self.offload_run and self.offload_run.get("dir"):
            candidates.append(dict(self.offload_run))
        meta = self._contained_meta(self.workdir) or {}
        if isinstance(meta.get("offload"), dict):
            candidates.append(dict(meta["offload"]))
        for path in sorted(Path(self.workdir).glob("offload-*/" + offload_ssh.RECORD),
                           key=lambda item: item.stat().st_mtime, reverse=True):
            ui = logic.read_run_ui(path.parent) or {}
            info = ui.get("offload") if isinstance(ui.get("offload"), dict) else {}
            candidates.append(dict(info, dir=str(path.parent)))
        for info in candidates:
            folder = Path(info["dir"])
            if not self._inside(folder):
                continue
            record = offload_ssh.read_record(folder)
            if not record or record.get("state") in ("imported", "refused", "planned",
                                                     "fetched", "preparing"):
                continue
            info.setdefault("host", record.get("host"))
            info.setdefault("remote_dir", record.get("remote_dir"))
            info.setdefault("token", record.get("token"))
            return folder, info, record
        return None

    def resume_offload(self, pending, mode="--offload-resume"):
        folder, info, record = pending
        if self.pid and logic.pid_alive(self.pid):
            self.status_label.setText(
                "Still following the job on %s (pid %s)" % (info.get("host"), self.pid))
            return None
        if self._agent_busy_refusal():
            return None
        action = "Re-attach" if mode == "--offload-attach" else "Resume"
        if not self.agent_ready(action, lambda: self.resume_offload(pending, mode)):
            return None

        def failed(exc):
            text = "%s on %s not started: %s" % (action, info.get("host"), exc)
            self.status_label.setText(logic.compact_reason(text))
            self.status_label.setToolTip(text)
            self.failure_label.setText(text)
            return None
        return self._offload_launch(
            action, None, folder, [mode],
            lambda pid, command: self._offload_resumed(pid, command, pending, mode),
            failed, lambda: self.resume_offload(pending, mode))

    def _offload_resumed(self, pid, command, pending, mode):
        folder, info, record = pending
        self.offload_run = info
        self.run_dir = folder
        self.pid = pid
        self.state = "running"
        self.completed = False
        self.user_stopped = False
        self.stopped_stage = None
        self.resumed_record = None
        self.started_epoch = self.started_epoch or time.time()
        self.stage_started = time.time()
        stage = (record.get("progress") or {}).get("stage")
        self.active_stage = stage if stage in logic.MODES else (self.active_stage
                                                                 or "optimize")
        # T-252: continue the saved overall plan of this offload job.
        self._session_begin()
        self._overall_restore((logic.read_run_ui(folder) or {}).get("overall"),
                              overall.stage_of_record(record))
        self._write_offload_ui(pid, self.settings(), command, info.get("study"),
                               resumed=True)
        verb = "Re-attaching to" if mode == "--offload-attach" else "Resuming"
        text = "%s the job on %s (pid %s)" % (verb, info.get("host"), pid) \
            if mode == "--offload-attach" else "Resuming on %s (pid %s)" % (
                info.get("host"), pid)
        self._log_line(folder, "%s (record state %s)" % (text, record.get("state")))
        self.status_label.setText(text)
        self.status_label.setToolTip("local offload folder: %s" % folder)
        self._set_offload_status(text, "local offload folder: %s" % folder)
        LOG.info("Run tab: %s in %s", text, folder)
        self._update_folder_row()
        self.timer.start()
        return pid

    def _offload_reconnect(self):
        """Reopen (T-240): a run_ui.json naming an offload job re-attaches the
        local poller when the remote job is still active."""
        meta = self.run_meta or {}
        info = meta.get("offload")
        if not isinstance(info, dict) or not info.get("dir"):
            return None
        folder = Path(info["dir"])
        if not self._inside(folder):
            return None
        record = offload_ssh.read_record(folder)
        if not record:
            return None
        self.offload_run = dict(info)
        self.run_dir = folder
        if record.get("state") not in offload_ssh.ACTIVE_STATES:
            return None
        if self.pid and logic.pid_alive(self.pid):
            self.state = "running"
            self.timer.start()
            return self.pid
        return self.resume_offload((folder, dict(info), record), mode="--offload-attach")

    def _stop_offload(self):
        """Stop on the remote: the poller sends optifem-job stop, waits for the
        stopped result zip and fetches it; a dead poller is replaced."""
        run = self.offload_run
        folder = Path(run["dir"])
        if self._agent_busy_refusal():
            return False
        poller = bool(self.pid and logic.pid_alive(self.pid))
        # T-248: only a dead poller needs the agent (a live one reads the
        # stop request file itself).
        if not poller and not self.agent_ready("Stop", self._stop_offload):
            return False
        stage = self.active_stage or "optimize"
        self.user_stopped = True
        self.stopped_stage = stage
        record = self._write_stop_record(stage, False, None)
        record["offload"] = dict(run)
        try:
            logic.write_stop_record(self.workdir, record)
        except OSError:
            pass
        self.stop_record = record
        offload_ssh.request_stop(folder)
        if not poller:
            def failed(exc):
                text = "Stop on %s not sent: %s" % (run.get("host"), exc)
                self.status_label.setText(logic.compact_reason(text))
                self.failure_label.setText(text)
                return False

            def sent(pid, _command):
                self.pid = pid
                return self._offload_stopping(run, folder)
            result = self._offload_launch("Stop", None, folder, ["--offload-stop"], sent,
                                          failed, self._stop_offload)
            return result if self.agent_job is None else True
        return self._offload_stopping(run, folder)

    def _offload_stopping(self, run, folder):
        self.state = "stopping"
        text = ("Stopping on %s: the remote job ends and sends its results"
                % run.get("host"))
        self.status_label.setText(text)
        self._set_offload_status(text)
        LOG.info("Run tab: offload stop requested (%s)", folder)
        self.timer.start()
        return True

    def _offload_finished(self):
        """The local poller ended: act on offload.json (import -> working
        folder and, for a Full chain, local export + report)."""
        run = self.offload_run or {}
        folder = Path(run.get("dir") or ".")
        record = offload_ssh.read_record(folder) or {}
        state = record.get("state")
        host = run.get("host") or record.get("host")
        self.timer.stop()
        if state == "imported":
            # T-253: measured upload/setup and fetch/import times.
            self._record_offload_times(record, folder)
            dest = Path((record.get("imported") or {}).get("dest"))
            chain = bool(run.get("chain"))
            done = [(GUI_STAGE.get(stage, stage), "completed", None, "ok")
                    for stage in run.get("stages") or [] if stage in ("pilot", "optimize")]
            self.offload_run = None
            self.state = "finished"
            self.pid = None
            self.set_workdir(dest, persist=True)
            line = ("Done on %s; results imported into %s, now the working folder"
                    % (host, dest.name))
            self.status_label.setText(line)
            self.status_label.setToolTip((record.get("imported") or {}).get("line") or line)
            self._set_offload_status(line, str(dest))
            LOG.info("Run tab: %s (%s)", line, dest)
            if chain:
                self.chain = list(self.CHAIN_STAGES)
                self.chain_mesh_argv = offload_ssh.mesh_override_argv(record, dest)
                self.chain_index = self.CHAIN_STAGES.index("optimize")
                self.chain_results = done
                self.user_stopped = False
                self._launch_next_stage()
            else:
                stages = [GUI_STAGE.get(stage, stage) for stage in run.get("stages") or []]
                self._run_ended("finished", stages[-1] if stages else "run")
            return {"state": "completed", "final": True, "text": line}
        if state == "stopped":
            self.state = "stopped"
            text = offload_ssh.status_text(record)
            self.failure_label.setText("None")
        elif state in offload_ssh.ACTIVE_STATES:
            self.state = "paused"
            text = ("Not following the job on %s any more; it keeps running there. "
                    "Press Resume to re-attach" % host)
        else:
            self.state = "failed"
            text = offload_ssh.status_text(record) if record else \
                "Offload on %s ended without a record (see run.log)" % host
            self.failure_label.setText(text)
        self.user_stopped = False
        self.status_label.setText(logic.compact_reason(text))
        self.status_label.setToolTip("%s\nlocal offload folder: %s" % (text, folder))
        self._set_offload_status(text, str(folder))
        LOG.info("Run tab: offload ended: %s", text)
        # T-252: final overall line and the notification.
        where = (self.overall_view or {}).get("stage") or overall.stage_of_record(record)
        stage = self.active_stage or where
        self._run_ended({"stopped": "stopped", "paused": "paused"}.get(self.state, "failed"),
                        stage, overall_stage=where)
        return {"state": self.state, "final": True, "text": text}

    def package_settings(self):
        """(stages, settings) for the package: the current mode or Full
        chain, solving stages only; workers and threads sized on the remote."""
        settings = self.settings()
        stages = offload.stages_from_settings(settings)
        return stages, {"workers": offload.AUTO, "threads_per_worker": offload.AUTO,
                        "samples": int(settings["samples"]),
                        "seed": int(settings["seed"]),
                        "selection": settings.get("selection") or "surrogate",
                        "timeout_s": int(settings["timeout_min"]) * 60,
                        "strategy": settings.get("strategy") or "detailed",
                        "mode": settings.get("mode")}

    def export_package(self):
        """Build the job package, show what will run and its size, then save."""
        import tempfile
        if self._run_active():
            return self._set_offload_status("Export package: not while a run is active")
        if not self.study_path or not Path(self.study_path).is_file():
            return self._set_offload_status("Export package: no study")
        stages, settings = self.package_settings()
        study_path = Path(self.study_path)
        strategy = settings.get("strategy") or "detailed"
        if strategy != "detailed":
            study_path = Path(logic.write_strategy_study(self.study(), study_path,
                                                         strategy))
        holder = Path(tempfile.mkdtemp(prefix="optifem-package-"))
        try:
            try:
                built = offload.build_package(
                    study_path, stages, settings, out_dir=holder,
                    full_chain=bool(self.chain_check.isChecked()),
                    converge_source=self._converge_source(self.settings()))
            except offload.OffloadError as exc:
                return self._set_offload_status("Package refused: %s" % exc,
                                                "\n".join(exc.reasons))
            line = "Package runs %s %s %s" % (built["line"], logic.DOT.strip(),
                                              offload.human_bytes(built["bytes"]))
            if not self._ask_package(line):
                return self._set_offload_status("Package not saved")
            default = study_path.parent / Path(built["path"]).name
            target = self._package_target(default)
            if not target:
                return self._set_offload_status("Package not saved")
            target = Path(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil_move(built["path"], target)
        finally:
            import shutil
            shutil.rmtree(str(holder), ignore_errors=True)
        self.last_package = dict(built, path=str(target))
        LOG.info("Run tab: offload package %s (%s): %s", target,
                 built["sha256"], built["line"])
        return self._set_offload_status(
            "Package saved: %s (%s)" % (target.name, offload.human_bytes(built["bytes"])),
            "%s\n%s\nsha256 %s" % (target, built["line"], built["sha256"]))

    def export_slurm_package(self):
        """T-254: Offload to > Slurm package...: build optifem-slurm-<study>-
        <token>.zip (single mode, the current mode/chain/settings) into a
        chosen folder and show one line with its README path. No cluster
        connection here."""
        if self._run_active():
            return self._set_offload_status("Slurm package: not while a run is active")
        if not self.study_path or not Path(self.study_path).is_file():
            return self._set_offload_status("Slurm package: no study")
        stages, settings = self.package_settings()
        study_path = Path(self.study_path)
        strategy = settings.get("strategy") or "detailed"
        if strategy != "detailed":
            study_path = Path(logic.write_strategy_study(self.study(), study_path,
                                                         strategy))
        folder = self._slurm_folder(study_path.parent)
        if not folder:
            return self._set_offload_status("Slurm package not saved")
        try:
            built = offload_slurm.build_slurm_package(
                study_path, stages, settings, out=Path(folder), mode="single",
                calib_dir=self.workdir, full_chain=bool(self.chain_check.isChecked()),
                converge_source=self._converge_source(self.settings()))
        except offload.OffloadError as exc:
            return self._set_offload_status("Slurm package refused: %s" % exc,
                                            "\n".join(exc.reasons))
        self.last_package = built
        LOG.info("Run tab: Slurm package %s (%s): %s", built["path"], built["sha256"],
                 built["line"])
        return self._set_offload_status(
            "Slurm package saved: %s %s README %s" % (
                Path(built["path"]).name, logic.DOT.strip(), built["readme"]),
            "%s\n%s\n%s\nsha256 %s" % (built["path"], built["readme"], built["line"],
                                         built["sha256"]))

    def _slurm_folder(self, default):
        hook = getattr(self, "slurm_folder", None)
        if hook is not None:
            return hook(default)
        return self.QtWidgets.QFileDialog.getExistingDirectory(
            self.widget, "Folder for the Slurm package", str(default)) or None

    def _ask_package(self, line):
        if self.package_confirm is not None:
            return bool(self.package_confirm(line))
        QW = self.QtWidgets
        answer = QW.QMessageBox.question(self.widget, "Export package", line + "\n\nSave it?")
        return answer == QW.QMessageBox.Yes

    def _package_target(self, default):
        if self.package_save is not None:
            return self.package_save(default)
        path, _filter = self.QtWidgets.QFileDialog.getSaveFileName(
            self.widget, "Save job package", str(default), "Zip (*.zip)")
        return path or None

    def import_results(self):
        """Pick a result zip, import it into a new folder, offer to switch."""
        if self._run_active():
            return self._set_offload_status("Import: not while a run is active")
        start = Path(self.study_path).parent if self.study_path else Path.home()
        if self.import_dialog is not None:
            chosen = self.import_dialog(start)
        else:
            chosen, _filter = self.QtWidgets.QFileDialog.getOpenFileName(
                self.widget, "Import results", str(start), "Zip (*.zip)")
        if not chosen:
            return self._set_offload_status("Import cancelled")
        try:
            try:
                result = offload.import_results(chosen)
            except offload.OffloadError as exc:
                if not str(exc).startswith("local study not found") or not self.study_path:
                    raise
                result = offload.import_results(chosen, study_path=self.study_path)
        except offload.OffloadError as exc:
            return self._set_offload_status("Import refused: %s" % exc,
                                            "\n".join(exc.reasons))
        self.last_import = result
        dest = Path(result["dest"])
        LOG.info("Run tab: %s", result["line"])
        text = self._set_offload_status(offload.import_text(result), result["line"])
        if self._ask_folder(dest):
            self.set_workdir(dest, persist=True)
            self.status_label.setText("Working folder: %s" % self._where())
        return text

    def _ask_folder(self, dest):
        if self.folder_confirm is not None:
            return bool(self.folder_confirm(dest))
        QW = self.QtWidgets
        answer = QW.QMessageBox.question(
            self.widget, "Import results",
            "Imported into %s.\nUse it as the working folder?" % dest)
        return answer == QW.QMessageBox.Yes

    # ------------------------------------------------------------ mesh (T-222)
    def mesh_values(self):
        return {"size": round(float(self.mesh_size_spin.value()), 6),
                "order": int(self.mesh_order_combo.currentData() or 1)}

    def _document_for_study(self, study):
        try:
            import FreeCAD  # type: ignore
        except Exception:
            return None
        base = (study or {}).get("base_document")
        try:
            documents = FreeCAD.listDocuments() or {}
        except Exception:
            documents = {}
        if base and self.study_path:
            target = Path(base)
            if not target.is_absolute():
                target = Path(self.study_path).parent / target
            for doc in documents.values():
                if apply_optimum._same_path(getattr(doc, "FileName", ""), target):
                    return doc
        return None

    def _mesh_bbox(self, study):
        if self.mesh_bbox is not None:
            try:
                return self.mesh_bbox(study, self.study_path)
            except Exception:
                return None
        doc = self._document_for_study(study)
        if doc is None:
            return None
        try:
            return mesh_advisor.document_bbox(doc, study)
        except Exception:
            return None

    def _design_volumes(self, study):
        """T-232 (G-113): base and largest design in the parameter ranges
        (CAD of a hidden temporary copy, cached per parameter hash in the
        workdir), or None. Recomputed only when the parameters change."""
        try:
            key = json.dumps([(study or {}).get("parameters"),
                              (study or {}).get("parts"),
                              (study or {}).get("base_document")],
                             sort_keys=True, default=str)
        except (TypeError, ValueError):
            key = None
        if key is not None and key == self._mesh_volumes_key:
            return self._mesh_volumes_cache
        bbox = self._mesh_bbox_cache or {}
        calib = getattr(self, "_mesh_calib", None) or {}
        base = (calib.get("volume_mm3") or bbox.get("volume_mm3")
                or mesh_advisor.study_volume(study))
        result = None
        try:
            if self.mesh_volumes is not None:
                result = self.mesh_volumes(study, self.study_path)
            elif self.study_path and (study or {}).get("base_document"):
                from OptiFEM.core import runner as core_runner
                document = Path(study["base_document"])
                if not document.is_absolute():
                    document = Path(self.study_path).parent / document
                workdir = Path(self.workdir) if self.workdir else None
                result = core_runner.design_volumes(
                    study, document, [], bounds=True,
                    cache_dir=workdir if workdir and workdir.is_dir() else None,
                    base_volume=base)
        except Exception as exc:
            LOG.warning("Run tab: design volumes not evaluated: %s", exc)
            result = mesh_advisor.volume_basis(base, [], source="parameter bounds")
        self._mesh_volumes_key = key
        self._mesh_volumes_cache = result
        return result

    def load_mesh(self, force=False):
        """Prefill from study.mesh (or the default) and refresh the basis."""
        study = self.study()
        effective = mesh_settings.effective_mesh(study, use_override=False)
        key = mesh_settings.study_mesh(study)
        loaded = (mesh_settings.signature(effective), key is None)
        self._mesh_bbox_cache = self._mesh_bbox(study)
        try:
            self._mesh_calib = (mesh_advisor.calibration(self.workdir, study)
                                if self.workdir else None)
        except Exception:
            self._mesh_calib = None
        try:
            # T-230: earlier order-2 samples that ran another order.
            self._mesh_history = (mesh_advisor.order_history(self.workdir)
                                  if self.workdir else None)
        except Exception:
            self._mesh_history = None
        if force:
            self._mesh_volumes_key = None
        self._design_volumes(study)
        if force or loaded != self._mesh_loaded:
            self._mesh_loaded = loaded
            for widget in (self.mesh_size_spin, self.mesh_order_combo):
                widget.blockSignals(True)
            try:
                self.mesh_size_spin.setValue(float(effective["size"]))
                index = self.mesh_order_combo.findData(int(effective["order"]))
                if index >= 0:
                    self.mesh_order_combo.setCurrentIndex(index)
            finally:
                for widget in (self.mesh_size_spin, self.mesh_order_combo):
                    widget.blockSignals(False)
        if key is None:
            self.mesh_source_text = ("default: %s (study.json has no mesh key)"
                                     % mesh_settings.text(mesh_settings.DEFAULT_MESH))
        else:
            self.mesh_source_text = "study.json: %s" % mesh_settings.text(key)
        return self.update_mesh_panel()

    def update_mesh_panel(self):
        """Live estimate, accuracy band, warnings and button state."""
        study = self.study()
        values = self.mesh_values()
        advice = mesh_advisor.advice(
            study, size=values["size"], order=values["order"],
            bbox=self._mesh_bbox_cache, samples=self.samples_spin.value(),
            workers=self.workers_spin.value(), calib=self._mesh_calib,
            history=getattr(self, "_mesh_history", None),
            volume_info=getattr(self, "_mesh_volumes_cache", None))
        self.mesh_advice = advice
        basis = advice.get("basis") or {}
        if advice.get("recommended"):
            recommended = "Recommended: %g mm (%s)" % (advice["recommended"],
                                                       basis.get("text", ""))
            self.mesh_recommend_button.setEnabled(True)
        else:
            recommended = ("Recommended: n/a (open the model document for its "
                           "bounding box)")
            self.mesh_recommend_button.setEnabled(False)
        self.mesh_recommend_button.setToolTip(recommended)
        # T-234: one visible line; source, recommendation basis, the full
        # estimate, accuracy band and verify mesh in its tooltip.
        self.mesh_details = {
            "source": "Study mesh: %s" % self.mesh_source_text,
            "recommended": recommended,
            "estimate": "\n".join(mesh_advisor.estimate_lines(advice.get("estimate"))),
            "accuracy": advice["accuracy_band"]["text"],
            "verify": "verify: %s" % mesh_settings.text(advice["verify_mesh"])}
        self.mesh_estimate_label.setText(
            mesh_advisor.estimate_short(advice.get("estimate")))
        self.mesh_estimate_label.setToolTip("\n".join(
            self.mesh_details[key] for key in
            ("source", "recommended", "estimate", "accuracy", "verify")))
        warnings = [row["text"] for row in advice.get("warnings") or []]
        self.mesh_warning_label.setText(
            "\n".join(logic.compact_warning(text) for text in warnings))
        self.mesh_warning_label.setToolTip("\n".join(warnings))
        self.mesh_warning_label.setVisible(bool(warnings))
        effective = mesh_settings.effective_mesh(study, use_override=False)
        differs = (mesh_settings.signature(values)
                   != mesh_settings.signature(effective))
        self.mesh_apply_button.setEnabled(bool(self.study_path) and differs
                                          and not self.busy)
        self.mesh_apply_button.setToolTip(
            "Write study.json mesh = %s" % mesh_settings.text(values) if differs
            else "Values equal the study mesh (%s)" % mesh_settings.text(effective))
        has_key = mesh_settings.study_mesh(study) is not None
        self.mesh_revert_button.setEnabled(bool(self.study_path) and has_key
                                           and not self.busy)
        self.update_timeout_hint(advice)
        return advice

    # ------------------------------------------------------- timeout (T-225)
    # ------------------------------------------------------- threads (T-227)
    def update_thread_limits(self, threads=None, workers=None):
        """Spin maxima follow each other (threads <= cores / workers and
        workers <= cores / threads); the hint shows the cores in use and
        turns to the warning style above cores - 2, the error style above
        the cores (only reachable from a saved setting)."""
        threads = int(self.threads_spin.value() if threads is None else threads)
        workers = int(self.workers_spin.value() if workers is None else workers)
        check = hardware.thread_check(threads, workers, self.cores)
        if check["level"] != "error":
            for spin, top in ((self.threads_spin,
                               hardware.max_threads(workers, self.cores)),
                              (self.workers_spin,
                               hardware.max_workers_for(threads, self.cores))):
                spin.blockSignals(True)
                spin.setMaximum(max(top, spin.value()))
                spin.blockSignals(False)
        # T-234: compact 'used / cores' inline; the full hint in the tooltip.
        tip = hardware.hint_text(threads, workers, self.cores)
        text = "%d / %d cores" % (threads * workers, self.cores)
        style = {"ok": "", "warn": NOTE_STYLE, "error": ERROR_STYLE}[check["level"]]
        if check["level"] == "error":
            text = "Over the limit: %s" % check["message"]
        if self.threads_note:
            # The saved setting was over the limit: say so in the error style.
            text = "%s\n%s" % (text, self.threads_note)
            style = ERROR_STYLE
        self.threads_hint_label.setText(text)
        self.threads_hint_label.setToolTip(tip)
        self.threads_hint_label.setStyleSheet(style)
        self.thread_level = check["level"]
        return check

    def _threads_edited(self):
        # A user edit retires the 'saved setting was clamped' note.
        if not getattr(self, "_restoring", False):
            self.threads_note = ""
        return self.update_thread_limits()

    def use_recommended_threads(self):
        """threads = max(1, floor((cores - 2) / workers))."""
        value = hardware.recommended_threads(self.workers_spin.value(), self.cores)
        self.threads_note = ""
        self.threads_spin.setValue(value)
        self.update_thread_limits()
        return value

    def _restore_threads(self, settings):
        """Restore workers and threads together; an invalid pair (e.g. saved
        on a machine with more cores) is clamped and the hint says so."""
        if "workers" not in settings and "threads_per_worker" not in settings:
            return None
        workers = settings.get("workers")
        threads = settings.get("threads_per_worker")
        workers = self.workers_spin.value() if workers is None else workers
        threads = self.threads_spin.value() if threads is None else threads
        new_threads, new_workers, note = hardware.clamp_threads(
            threads, workers, self.cores)
        for spin in (self.threads_spin, self.workers_spin):
            spin.blockSignals(True)
            spin.setMaximum(self.cores)
        self.workers_spin.setValue(new_workers)
        self.threads_spin.setValue(new_threads)
        for spin in (self.threads_spin, self.workers_spin):
            spin.blockSignals(False)
        self.threads_note = note or ""
        self.update_thread_limits()
        return note

    def timeout_seconds(self):
        return int(self.timeout_spin.value()) * 60

    def update_timeout_hint(self, advice=None):
        advice = advice if advice is not None else self.mesh_advice
        text, full = logic.timeout_short(self.timeout_seconds(),
                                         (advice or {}).get("estimate"))
        self.timeout_hint_label.setText(text)
        self.timeout_hint_label.setToolTip(full)
        self.timeout_hint_label.setVisible(bool(text))
        return full

    def load_timeout_default(self, persisted=None):
        """Prefill from the persisted Run setting, else the study's
        solver.timeout_s / 60, else 30 min."""
        persisted = persisted or {}
        if persisted.get("timeout_min"):
            return int(self.timeout_spin.value())
        self._restoring = True
        try:
            self.timeout_spin.setValue(logic.default_timeout_min(self.study()))
        finally:
            self._restoring = False
        return int(self.timeout_spin.value())

    def use_recommended_mesh(self):
        advice = self.mesh_advice or self.update_mesh_panel()
        size = advice.get("recommended")
        if not size:
            return None
        self.mesh_size_spin.setValue(float(size))
        return size

    def _confirm_mesh(self, plan, advice):
        if self.mesh_confirm is not None:
            return self.mesh_confirm(plan, advice)
        from OptiFEM.ui import mesh_dialog
        return mesh_dialog.ask(self.widget, plan, advice)

    def _mesh_change(self, mesh):
        """Plan, confirm (with the re-run acknowledgement) and write."""
        if not self.study_path or self.busy:
            return None
        label = "Revert to default mesh" if mesh is None else "Apply mesh settings"
        try:
            plan = mesh_apply.plan(self.study_path, mesh, self.workdir)
        except mesh_apply.MeshApplyError as exc:
            self.failure_label.setText("%s: %s" % (label, exc))
            return None
        if plan["noop"]:
            self.status_label.setText("%s: no change" % label)
            return None
        answer = self._confirm_mesh(plan, self.mesh_advice)
        accepted, acknowledged = (answer if isinstance(answer, tuple)
                                  else (bool(answer), False))
        if not accepted:
            return None
        try:
            result = mesh_apply.apply(self.study_path, mesh, workdir=self.workdir,
                                      acknowledge=acknowledged)
        except mesh_apply.MeshApplyBlocked as exc:
            self.failure_label.setText(
                "%s refused: %s; tick the re-run acknowledgement to proceed"
                % (label, exc))
            return None
        except mesh_apply.MeshApplyError as exc:
            self.failure_label.setText("%s: %s" % (label, exc))
            return None
        self.status_label.setText(
            "Mesh now %s; backup %s; logged to %s"
            % (mesh_settings.text(result["to"]), result.get("backup"),
               result.get("log")))
        self.failure_label.setText("None")
        self._mesh_loaded = None
        self.refresh_from_disk(force=True)
        self._refresh_panels()
        return result

    def apply_mesh_now(self):
        return self._mesh_change(self.mesh_values())

    def revert_mesh_now(self):
        return self._mesh_change(None)

    def refresh_mesh_banner(self):
        study = self.study()
        stale = logic.mesh_stale(study, self.workdir,
                                 getattr(self, "study_path", None))
        self.mesh_stale_view = stale
        text = stale.get("message") or ""
        self.mesh_banner.setText(text)
        self.mesh_banner.setToolTip(
            "%s (%s)" % (stale.get("artifact"), stale.get("source"))
            if stale.get("stale") else "")
        self.mesh_banner.setVisible(bool(stale.get("stale")))
        return stale

    # ------------------------------------------------------------- behaviour
    def _refresh_paraview_status(self):
        try:
            text = paraview.status_text()
        except Exception as exc:  # pragma: no cover - defensive
            text = "ParaView: unknown (%s)" % exc
        label = getattr(self, "paraview_label", None)
        if label is not None:
            short = text.split(": ", 1)[-1] if text.startswith("ParaView:") else text
            label.setText(short.split(" (", 1)[0] or text)
            label.setToolTip(text)
        return text

    def load_study(self, study_path):
        self.study_path = Path(study_path) if study_path else None
        return self.study()

    def study(self):
        if not self.study_path or not self.study_path.is_file():
            return {}
        try:
            return json.loads(self.study_path.read_text(encoding="utf-8"))
        except ValueError:
            return {}

    def attach(self, study_path, workdir=None):
        """Attach to a study and reconnect to its run (document reopen).

        T-236 (G-117): the workdir is always re-resolved for this study by
        logic.resolve_workdir() (study-ui-settings.json 'workdir', then the
        document/entry-point workdir, then <study folder>/run) BEFORE any
        run_ui.json is read, and a run record whose run_dir lies outside the
        workdir is ignored (never reconnected, resumed or stopped)."""
        candidate = Path(study_path) if study_path else self.study_path
        if workdir:
            self.workdir_hint = Path(workdir)
            self._hint_study = candidate
        active = logic.resolve_study_path(candidate) or candidate
        previous = self._attached_study
        if active:
            self.study_path = Path(active)
        changed = (previous is None or self.study_path is None
                   or logic._real(previous) != logic._real(self.study_path))
        wanted = self._resolve_workdir(self.study_path) if self.study_path else (
            Path(workdir) if workdir else self.workdir)
        if changed or wanted != self.workdir:
            self._reset_run_state()
        self.workdir = wanted
        self._attached_study = self.study_path
        persisted = logic.load_ui_settings(self.study_path) if self.study_path else {}
        if persisted:
            self.restore_settings(persisted)
        self.load_timeout_default(persisted)
        self._load_run_meta()
        self._update_folder_row()
        self.refresh_preflight()
        self.refresh_results()
        self.poll()
        self.refresh_from_disk(force=True)
        self.refresh_gate_state()
        self._ready = True
        self.watch_timer.start()
        self._building = False
        return self.run_meta

    # ------------------------------------------------- working folder (T-236)
    def _resolve_workdir(self, study_path):
        """logic.resolve_workdir() for this study; the entry-point hint only
        counts for the study it was handed with (never another study's)."""
        hint = None
        if self.workdir_hint is not None and (
                self._hint_study is None or not study_path
                or logic._real(self._hint_study) == logic._real(study_path)):
            hint = self.workdir_hint
            self._hint_study = Path(study_path) if study_path else self._hint_study
        return logic.resolve_workdir(study_path, hint=hint)

    def _reset_run_state(self):
        """Forget the run of the previous study/folder (never carried over)."""
        self.run_meta = None
        self.run_dir = None
        self.run_token = None
        self.pid = None
        self.active_stage = None
        self.stage_args = None
        self.stage_command = None
        self.stage_study = None
        self.stage_started = None
        self.stage_log_offset = 0
        self.stage_outcome = None
        self.started_epoch = None
        self.resumed_record = None
        self.stop_record = None
        self.user_stopped = False
        self.stopped_stage = None
        self.status_view = None
        self.completed = False
        self.completed_view = None
        self.pilot_cache = None
        self.chain = None
        self.chain_stage = None
        self.chain_index = -1
        self.chain_results = []
        self.last_phase_text = None
        self.ignored_note = ""
        self.offload_run = None
        self.state = "idle"

    def _inside(self, path):
        return logic.inside_workdir(path, self.workdir)

    def _contained_run_dir(self):
        """run_dir only when it is the workdir or below it (G-117)."""
        if self.run_dir and self.workdir and self._inside(self.run_dir):
            return Path(self.run_dir)
        return None

    def _run_base(self):
        """The folder progress/status/stop read: a contained run_dir, else
        the workdir itself."""
        if not self.workdir:
            return None
        return self._contained_run_dir() or Path(self.workdir)

    def _ignored_text(self, stored):
        return ("Ignored an old run record pointing to %s (outside the working "
                "folder)." % logic.short_path(stored))

    def _contained_meta(self, directory):
        """run_ui.json of ``directory`` unless its run_dir points outside the
        workdir (then None, and the note says what was ignored)."""
        if not directory or not self._inside(directory):
            return None
        meta = logic.read_run_ui(directory)
        if not meta:
            return None
        stored = meta.get("run_dir")
        if stored and not self._inside(stored):
            note = self._ignored_text(stored)
            if note != self.ignored_note:
                LOG.warning("Run tab: %s (run_ui.json in %s; working folder %s)",
                            note, directory, self.workdir)
            self.ignored_note = note
            return None
        return meta

    def _load_run_meta(self):
        """Reconnect to the run recorded in the workdir's run_ui.json."""
        self.run_meta = self._contained_meta(self.workdir) if self.workdir else None
        if not self.run_meta:
            return None
        self.restore_settings(self.run_meta.get("settings") or {})
        self.pid = self.run_meta.get("pid")
        self.run_token = self.run_meta.get("run_token") or self.run_token
        stored = self.run_meta.get("run_dir")
        if stored and Path(stored).exists() and self._inside(stored):
            self.run_dir = Path(stored)
        self.active_stage = self.run_meta.get("stage") or None
        self.stage_args = self.run_meta.get("args")
        self.stage_started = self.run_meta.get("stage_started")
        self.stage_log_offset = int(self.run_meta.get("log_offset") or 0)
        self.state = "reconnected"
        # T-252: a reopened run shows its saved overall bar (no notifications:
        # it was not started from this session).
        self._overall_restore(self.run_meta.get("overall"))
        # T-240: an offload job in this folder re-attaches its poller.
        self._offload_reconnect()
        return self.run_meta

    def _where(self, run_dir=None):
        """Short folder name for Status lines: 'run-test' or
        'run-test/pilot-<token>'."""
        name = logic.folder_name(self.workdir)
        if run_dir and self.workdir and self._inside(run_dir):
            try:
                rel = logic._real(run_dir).relative_to(logic._real(self.workdir))
            except ValueError:
                rel = Path(".")
            if str(rel) not in ("", "."):
                return "%s/%s" % (name, rel)
        return name

    def _run_active(self):
        if self.state in ("running", "stopping") or self.chain is not None:
            return True
        return bool(self.state == "reconnected" and self.pid
                    and logic.pid_alive(self.pid))

    def _find_study(self):
        if self.study_finder is not None:
            try:
                found = self.study_finder()
            except Exception:
                found = None
        else:
            try:
                found = logic.resolve_study_path(None)
            except Exception:
                found = None
        if found is None and self.study_path and self._attached_study is None \
                and Path(self.study_path).is_file():
            found = self.study_path
        return Path(found) if found else None

    def follow_active_study(self):
        """Watch-timer hook (T-236): adopt the active study when it appears or
        changes (FreeCAD restart, New Study, another document), and follow a
        changed study-ui-settings.json 'workdir'; never while a run is live."""
        if self._run_active():
            return False
        found = self._find_study()
        if found is None:
            return False
        if self._attached_study is not None and \
                logic._real(found) == logic._real(self._attached_study):
            wanted = self._resolve_workdir(found)
            if self.workdir is None or logic._real(wanted) != logic._real(self.workdir):
                self.set_workdir(wanted, persist=False)
                return True
            return False
        self.attach(found)
        return True

    def _elide_folder(self):
        label = self.folder_label
        text = self.folder_full or "no study yet"
        width = max(40, label.width() - 4)
        label.setText(label.fontMetrics().elidedText(
            text, self.QtCore.Qt.ElideLeft, width))

    def _update_folder_row(self):
        """Folder row: elided path, full path and its source in the tooltip."""
        if not hasattr(self, "folder_label"):
            return None
        self.folder_full = str(self.workdir) if self.workdir else ""
        source = (logic.workdir_source(self.study_path)
                  if self.study_path else "no study")
        if source == "document" and self.study_path and self.workdir and \
                Path(self.workdir) == Path(self.study_path).parent / "run":
            source = "default: study folder/run"
        tip = ("Working folder: %s\nFrom: %s\nStart, Resume, Stop and progress "
               "only use runs inside this folder."
               % (self.folder_full or "none (no study yet)", source))
        if self.ignored_note:
            tip += "\n" + self.ignored_note
        self.folder_label.setToolTip(tip)
        self._elide_folder()
        active = self._run_active()
        self.browse_button.setEnabled(not active)
        self.browse_button.setToolTip(
            "Folder is locked while a run is active" if active else
            "Pick the working folder (saved as 'workdir' in study-ui-settings.json)")
        self.open_folder_button.setEnabled(bool(self.workdir))
        self._update_offload_buttons()
        return self.folder_full

    def set_workdir(self, path, persist=True):
        """Switch the working folder (Browse or a changed settings file):
        persisted to study-ui-settings.json 'workdir', status and results
        re-read for that folder. Refused while a run is active."""
        if self._run_active():
            self.status_label.setText(
                "Folder not changed: a run is active in %s" % self._where())
            return False
        self._reset_run_state()
        self.workdir = Path(path) if path else None
        if persist:
            self.save_settings()
        self._load_run_meta()
        self._update_folder_row()
        self.refresh_preflight()
        self.refresh_results()
        self.poll()
        self.refresh_from_disk(force=True)
        self.refresh_gate_state()
        LOG.info("Run tab: working folder %s", self.workdir)
        return True

    def browse_workdir(self):
        if self._run_active():
            self.status_label.setText(
                "Folder not changed: a run is active in %s" % self._where())
            return None
        current = self.workdir or (Path(self.study_path).parent
                                   if self.study_path else Path.home())
        if self.folder_dialog is not None:
            chosen = self.folder_dialog(current)
        else:
            chosen = self.QtWidgets.QFileDialog.getExistingDirectory(
                self.widget, "Working folder", str(current))
        if not chosen:
            return None
        self.set_workdir(Path(chosen), persist=True)
        self.status_label.setText("Working folder: %s" % self._where())
        return self.workdir

    # ------------------------------------------------------- auto-refresh (T-156)
    def watch_paths(self):
        """Study file plus the sidecars other tabs write."""
        paths = []
        if self.study_path:
            paths.append(Path(self.study_path))
            base = Path(self.study_path).parent
            study = self.study()
            materials = study.get("materials_file")
            paths.append(base / (materials or "materials.csv"))
            paths.extend(sorted(base.glob("study-ui-*.json")))
            paths.append(base / "contacts.json")
        if self.workdir:
            paths.append(Path(self.workdir) / "status.json")
            paths.append(Path(self.workdir) / "run.json")
            # T-222: the mesh banner follows the result artifacts.
            paths.append(Path(self.workdir) / "optimization.json")
            paths.append(Path(self.workdir) / "summary.json")
        return paths

    def signature(self):
        """Cheap change token: (path, mtime, size) for every watched file."""
        token = []
        for path in self.watch_paths():
            try:
                stat = path.stat()
            except OSError:
                token.append((str(path), None, None))
                continue
            token.append((str(path), stat.st_mtime_ns, stat.st_size))
        return tuple(token)

    def check_study_changes(self):
        """QTimer hook: one refresh per change, nothing at all when idle.
        T-236: first follow the active study and its saved working folder."""
        if self.follow_active_study():
            return True
        if self.signature() == self._signature:
            return False
        return self.refresh_from_disk()

    def refresh_from_disk(self, force=False):
        """Rebuild preflight/limits/joint from disk; keep a live run intact."""
        signature = self.signature()
        if not force and signature == self._signature:
            return False
        self._signature = signature
        self.refresh_count += 1
        self.refresh_preflight()
        self.refresh_limits()
        self.refresh_joint()
        self.load_mesh()
        if self.state != "running":
            self.refresh_results()
        return True

    def refresh_limits(self):
        study = self.study()
        try:
            from OptiFEM.gui import constraints_panel
            limits = (study.get("optimization") or {}).get("limits") or {}
            disp, stress = constraints_panel.read_limits(study)
            source = constraints_panel.stress_source(study)
        except Exception:  # pragma: no cover - limits module unavailable
            disp = stress = None
            source = None
        if disp is None and stress is None and not limits:
            self.limits_label.setText("No limits set")
            self.limits_full = "Limits: none set (Constraints tab)"
            self._update_info_tips()
            return None
        scoring = {}
        try:
            scoring = constraints_panel.read_scoring(study)
        except Exception:  # pragma: no cover - limits module unavailable
            scoring = {}
        if scoring.get("limit") == "per_part_fos":
            # T-247 (B-007): per-part limits (yield / FOS) on the stress measure.
            measure = dict(constraints_panel.MEASURE_ITEMS).get(scoring.get("measure"),
                                                                 "stress")
            self.limits_label.setText("Limits %s mm%syield / FOS %s"
                                      % (_fmt(disp), logic.DOT, _fmt(scoring.get("fos"))))
            text = ("Limits: %s mm; stress per part: %s <= yield / FOS %s (Constraints "
                    "tab)" % (_fmt(disp), measure.lower(), _fmt(scoring.get("fos"))))
            self.limits_full = text
            self._update_info_tips()
            return disp, stress
        self.limits_label.setText("Limits %s mm%s%s MPa"
                                  % (_fmt(disp), logic.DOT, _fmt(stress)))
        text = "Limits: %s mm, %s MPa" % (_fmt(disp), _fmt(stress))
        if source:
            text += " (yield %s, FoS %s)" % (source.get("material"), source.get("fos"))
        if scoring.get("measure") not in (None, "raw"):
            text += "; stress measure: %s" % dict(constraints_panel.MEASURE_ITEMS).get(
                scoring["measure"], scoring["measure"]).lower()
        self.limits_full = text
        self._update_info_tips()
        return disp, stress

    def refresh_joint(self):
        study = self.study()
        model = logic.joint_model(study)
        pairs = len((study.get("contacts") or {}).get("pairs") or [])
        self.joint_label.setText(
            "Joint model: %s%s%d contact pair(s)" % (model, logic.DOT, pairs))
        self.joint_label.setToolTip(
            "The study's own joint model and contact pairs; the combo picks "
            "the model this run uses.")
        # T-234: only when informative: the study differs from the chosen
        # joint model, or a detailed run has no contact pair.
        self.joint_label.setVisible(model != self.strategy()
                                    or (pairs == 0 and self.strategy() == "detailed"))
        return model

    def restore_settings(self, settings):
        self._restoring = True
        try:
            self._restore_settings(settings)
        finally:
            self._restoring = False

    def _restore_settings(self, settings):
        mapping = {"samples": self.samples_spin,
                   "seed": self.seed_spin, "min_pareto_points": self.pareto_spin,
                   "timeout_min": self.timeout_spin}
        self._restore_threads(settings)
        selection = str(settings.get("selection") or "surrogate")
        index = self.selection_combo.findData(selection)
        if index >= 0:
            self.selection_combo.setCurrentIndex(index)
        for key, widget in mapping.items():
            if key in settings and settings[key] is not None:
                widget.setValue(int(settings[key]))
        mode = str(settings.get("mode") or "pilot")
        if mode in self.mode_buttons:
            self.mode_buttons[mode].setChecked(True)
        strategy = str(settings.get("strategy") or "detailed")
        if strategy in logic.STRATEGIES:
            self.set_strategy(strategy)
        if "advanced_open" in settings:
            # T-234: the Advanced section's open/collapsed state.
            self.set_advanced_open(bool(settings.get("advanced_open")))
        if "offload_open" in settings:
            # T-239: the Offload section's open/collapsed state.
            self.set_offload_open(bool(settings.get("offload_open")))
        if "full_chain" in settings:
            # T-164: restore the Run full flag without an extra save.
            self.chain_check.blockSignals(True)
            self.chain_check.setChecked(bool(settings.get("full_chain")))
            self.chain_check.blockSignals(False)
            self._sync_chain(self.chain_check.isChecked())

    def settings(self):
        QW = self.QtWidgets
        mode = "pilot"
        for key, button in self.mode_buttons.items():
            if button.isChecked():
                mode = key
        strategy = self.strategy()
        if self.chain_check.isChecked():
            mode = "full"
        return {"mode": mode, "samples": self.samples_spin.value(),
                "selection": self.selection_combo.currentData() or "surrogate",
                "workers": self.workers_spin.value(), "seed": self.seed_spin.value(),
                "threads_per_worker": int(self.threads_spin.value()),
                "min_pareto_points": self.pareto_spin.value(),
                "strategy": strategy,
                "full_chain": self.chain_check.isChecked(),
                "timeout_min": int(self.timeout_spin.value()),
                "dry_run": self.dry_check.isChecked()}

    def refresh_gate_state(self):
        """Single entry point for gate enablement (T-164).

        Used by pilot completion, the Run full toggle, attach and tab show, so
        Campaign/Optimize enable without the user toggling anything.
        """
        self.refresh_preflight()
        allowed = self._apply_pilot_gate()
        self._update_open_buttons()
        return allowed

    def _connect_settings_autosave(self):
        """Auto-save settings on change with a 500 ms debounce (T-165)."""
        for widget in (self.samples_spin, self.workers_spin, self.seed_spin,
                       self.pareto_spin, self.timeout_spin, self.threads_spin):
            widget.valueChanged.connect(lambda *_args: self._schedule_settings())
        self.selection_combo.currentIndexChanged.connect(
            lambda *_args: self._schedule_settings())
        for button in self.mode_buttons.values():
            button.toggled.connect(lambda *_args: self._schedule_settings())
        self.strategy_combo.currentIndexChanged.connect(
            lambda *_args: self._schedule_settings())
        self.advanced_button.toggled.connect(
            lambda *_args: self._schedule_settings())
        self.offload_button.toggled.connect(
            lambda *_args: self._schedule_settings())

    def _schedule_settings(self):
        # T-167: user edits always schedule; only construction/restore is skipped.
        if getattr(self, "_restoring", False):
            return
        self._settings_timer.start()

    def flush_settings(self):
        """Write pending settings now (debounce elapsed or FreeCAD closing)."""
        if self._settings_timer.isActive():
            self._settings_timer.stop()
        return self.save_settings()

    def save_settings(self):
        """Persist the Run-tab settings against the active study (T-167)."""
        if getattr(self, "_restoring", False) or getattr(self, "_building", False):
            return None
        path = logic.resolve_study_path(self.study_path)
        if path is None:
            return None
        if self._attached_study is None or \
                logic._real(path) != logic._real(self._attached_study):
            # T-236: a study found only now keeps its saved working folder;
            # never write another study's (or no) workdir over it.
            if self.study_path is None or \
                    logic._real(path) != logic._real(self.study_path) or \
                    self.workdir is None:
                self.workdir = self._resolve_workdir(path)
        self.study_path = path
        settings = self.settings()
        settings["workdir"] = str(self.workdir) if self.workdir else None
        settings["advanced_open"] = self.advanced_open()
        settings["offload_open"] = self.offload_open()
        return logic.save_ui_settings(path, settings)

    def _sync_chain(self, checked=False):
        """Run full owns the mode: Pilot/Campaign/Optimize are chain-driven."""
        QW = self.QtWidgets
        note = ("Driven by Full chain; uncheck it to pick a single mode.")
        for key, button in self.mode_buttons.items():
            button.setEnabled(not checked)
            button.setToolTip(note if checked else
                              (CONVERGENCE_TIP if key == "convergence" else ""))
        if checked:
            self.samples_spin.setValue(max(self.samples_spin.value(), 24))
            self.workers_spin.setValue(max(1, self.workers_spin.value()))
        else:
            if not any(button.isChecked() for button in self.mode_buttons.values()):
                self.mode_buttons["pilot"].setChecked(True)
        self.save_settings()
        self.refresh_gate_state()

    # ------------------------------------------------------- open/what buttons
    def _default_open(self, path):
        QtGui = self.QtGui
        QW = self.QtWidgets
        if QtGui is None:
            return False
        try:
            return bool(QtGui.QDesktopServices.openUrl(
                QtGui.QUrl.fromLocalFile(str(path))))
        except Exception:
            return False

    def _path_dialog(self, title, path):
        """Fallback when the desktop cannot open a path: show it and copy it."""
        QW = self.QtWidgets
        box = QW.QMessageBox(self.widget)
        box.setWindowTitle("OptiFEM")
        box.setText("%s\n\n%s" % (title, path))
        copy = box.addButton("Copy path", QW.QMessageBox.ActionRole)
        box.addButton(QW.QMessageBox.Ok)
        for method in ("exec", "exec_"):
            if hasattr(box, method):
                getattr(box, method)()
                break
        if box.clickedButton() is copy:
            QW.QApplication.clipboard().setText(str(path))
        return str(path)

    def _open_path(self, path, title):
        path = Path(path)
        if getattr(self, "opener", None) and self.opener(path):
            return True
        self._path_dialog(title, path)
        return False

    def open_workdir(self):
        if not self.workdir:
            self.status_label.setText("No work directory yet")
            return False
        try:
            Path(self.workdir).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.failure_label.setText("Cannot create workdir: %s" % exc)
            return False
        return self._open_path(self.workdir, "Work directory")

    def open_log(self):
        base = self._run_base()
        path = (base / "run.log") if base else None
        if path is None or not path.is_file():
            self.status_label.setText(
                "No run.log yet" + (" (%s)" % path if path else ""))
            if path is not None:
                self._path_dialog("No run.log yet", path)
            return False
        return self._open_path(path, "Run log")

    def open_pvd(self):
        path = (Path(self.workdir) / "export" / "optimum.pvd") if self.workdir else None
        if path is None or not path.is_file():
            self.failure_label.setText("No export/optimum.pvd yet; run Export first.")
            return False
        return self._open_path(path, "ParaView collection")

    def open_optimum(self):
        if not self.workdir:
            return False
        for candidate in ("export/optimum.json", "export/model_optimum.FCStd",
                          "optimum.json"):
            path = Path(self.workdir) / candidate
            if path.is_file():
                return self._open_path(path, "Optimum")
        self.failure_label.setText("No optimum artifact yet")
        return False

    def _results_ready(self):
        view = getattr(self, "results_view", None)
        return bool(view.get("can_export")) if isinstance(view, dict) else False

    # ---------------------------------------------------------- apply optimum
    def _optimization(self):
        return logic.load_optimization(self.workdir) if self.workdir else None

    def _active_document(self):
        try:
            import FreeCAD  # type: ignore
            return FreeCAD.ActiveDocument
        except Exception:
            return None

    def _offer_save(self, doc):
        if doc is None or not getattr(doc, "Modified", False):
            return False
        QW = self.QtWidgets
        box = QW.QMessageBox(self.widget)
        box.setWindowTitle("Save document")
        box.setText("The model changed. Save the document now?")
        box.setStandardButtons(QW.QMessageBox.Save | QW.QMessageBox.No)
        if box.exec() != QW.QMessageBox.Save:
            return False
        try:
            doc.save()
            apply_optimum.log_event("document saved: %s"
                                    % getattr(doc, "FileName", ""))
            return True
        except Exception as exc:
            self.failure_label.setText("Save document: %s" % exc)
            apply_optimum.log_event("document save failed: %s" % exc)
            return False

    def _apply_reasons(self):
        if not self.study_path or not self.workdir:
            return ["no study or work directory"]
        optimization = self._optimization()
        if optimization is None:
            return ["no optimization.json"]
        try:
            study = json.loads(Path(self.study_path).read_text(encoding="utf-8"))
        except Exception as exc:
            return ["cannot read study: %s" % exc]
        return apply_optimum.guard(self.study_path, study, optimization,
                                   self.workdir)

    def _restorable_entry(self):
        """Newest restorable Apply of THIS study (T-215), else None."""
        if not self.study_path:
            return None
        try:
            return apply_optimum.restorable(self.study_path)
        except Exception:
            return None

    def _has_backups(self):
        return self._restorable_entry() is not None

    def _update_restore_button(self):
        summary = None
        if self.study_path:
            try:
                summary = apply_optimum.restore_summary(self.study_path)
            except Exception:
                summary = None
        entry = summary["entry"] if summary else None
        self.restore_button.setEnabled(entry is not None)
        if entry is None:
            self.restore_button.setToolTip(
                "Nothing to restore: this study has no Apply optimum to undo")
        else:
            self.restore_button.setToolTip(
                "Put study.json and the model back to the values before the "
                "first Apply optimum (undoes %s since %s; newest optimum %s)"
                % (apply_optimum.applies_text(summary["count"]),
                   summary.get("first_applied_at") or "unknown time",
                   summary.get("optimum_id") or "n/a"))
        return entry

    def _show_model_note(self, result, action):
        """T-217: show/log pre-existing CAD problems; returns the text."""
        text = (result or {}).get("model_note")
        self.model_note_label.setText(text or "")
        self.model_note_label.setVisible(bool(text))
        if text:
            apply_optimum.log_event("%s shown: %s" % (action, text))
        return text

    def apply_optimum_now(self):
        if self.busy:
            return False
        reasons = self._apply_reasons()
        if reasons:
            apply_optimum.log_event("dialog refused: " + "; ".join(reasons))
            self.failure_label.setText("Apply optimum: " + "; ".join(reasons))
            return False
        optimization = self._optimization()
        try:
            study = json.loads(Path(self.study_path).read_text(encoding="utf-8"))
            rows = apply_optimum.preview(study, optimization)
        except Exception as exc:
            apply_optimum.log_event("preview failed: %s" % exc)
            self.failure_label.setText("Apply optimum: %s" % exc)
            return False
        doc = self._active_document()
        handler = apply_optimum.ApplyHandler(self.study_path, optimization,
                                             doc=doc)
        from OptiFEM.ui import apply_optimum_dialog
        result = apply_optimum_dialog.ask(self.widget, rows, handler)
        if result is None:
            return False
        self._show_model_note(result, "apply")
        model = result.get("model") or {}
        if model.get("ok") is False:
            self.failure_label.setText(
                "study written, model NOT updated: %s"
                % (model.get("reason") or "binding failure"))
        elif model.get("ok") is None:
            self.failure_label.setText(
                "study updated; model not changed: %s"
                % (model.get("reason") or "no document"))
        else:
            self.status_label.setText(
                "Applied %d parameter(s); model updated; backup %s"
                % (len(result["parameters"]), result["backup"]))
            self.failure_label.setText("None")
        if model.get("ok") is not False:
            self._offer_save(doc)
        self.refresh_results()
        return True

    def _confirm_restore(self, plan):
        if self.restore_confirm is not None:
            return bool(self.restore_confirm(plan))
        from OptiFEM.ui import restore_dialog
        return restore_dialog.confirm(self.widget, plan)

    def _refresh_panels(self):
        hook = self.panel_refresh
        if hook is None:
            from OptiFEM.gui import panel_refresh
            hook = panel_refresh.refresh_open_panels
        try:
            return hook(self.study_path, skip=self)
        except Exception as exc:
            apply_optimum.log_event("panel refresh failed: %s" % exc)
            return []

    def restore_study(self):
        """T-217: Restore original parameters: unwind every Apply optimum of
        this study (study + model) in one transaction."""
        if not self.study_path or self.busy:
            return False
        try:
            plan = apply_optimum.restore_plan(self.study_path)
        except Exception as exc:
            self.failure_label.setText("%s: %s" % (RESTORE_LABEL, exc))
            self._update_restore_button()
            return False
        if not self._confirm_restore(plan):
            return False
        try:
            result = apply_optimum.restore(self.study_path,
                                           force=bool(plan.get("study_drift")))
        except Exception as exc:
            self.failure_label.setText("%s: %s" % (RESTORE_LABEL, exc))
            self.refresh_results()
            return False
        model = result.get("model") or {}
        self.status_label.setText(result["message"])
        self._show_model_note(result, "restore")
        if model.get("ok") is True:
            self.failure_label.setText("None")
        else:
            self.failure_label.setText(
                "model not restored: %s" % (model.get("reason") or "no document"))
        self.refresh_from_disk(force=True)
        self.refresh_results()
        self._refresh_panels()
        if model.get("ok") is True:
            self._offer_save(self._restored_document(result))
        return True

    def _restored_document(self, result):
        info = result.get("document") or {}
        try:
            import FreeCAD  # type: ignore
            documents = FreeCAD.listDocuments() or {}
        except Exception:
            return self._active_document()
        for doc in documents.values():
            if info.get("file") and getattr(doc, "FileName", "") and \
                    apply_optimum._same_path(doc.FileName, info["file"]):
                return doc
        return documents.get(info.get("name")) or None

    def go_to_run(self):
        button = self.mode_buttons.get("campaign")
        if button is not None:
            button.setChecked(True)
        self.start_button.setFocus()
        return True

    def _set_busy(self, label):
        self.busy = label
        busy = label is not None
        for button in (self.export_button, self.report_button):
            button.setEnabled(not busy and self._results_ready())
        self.report_cancel_button.setEnabled(busy and label == "Report")
        if busy:
            self.status_label.setText("%s: running..." % label)

    def _run_action(self, label, args, out_dir):
        if self.busy:
            return False
        if not self.study_path or not self.workdir:
            self.failure_label.setText("%s: no study or work directory" % label)
            return False
        self._set_busy(label)
        try:
            ok, out, err, command = self.command_runner(
                self.study_path, self.workdir, args, self.runner)
        except Exception as exc:  # pragma: no cover - defensive
            ok, out, err, command = False, "", "%s: %s" % (type(exc).__name__, exc), []
        finally:
            self._set_busy(None)
        target = Path(self.workdir) / out_dir
        if ok:
            self.status_label.setText("%s done: %s" % (label, target))
            self.failure_label.setText("None")
            self.failure_log.setPlainText("")
            return True
        detail = (err or out or "unknown error").strip().splitlines()
        self.status_label.setText("%s failed" % label)
        self.failure_label.setText("%s failed: %s" % (label, detail[-1] if detail else "unknown"))
        self.failure_log.setPlainText(
            "command: %s\n%s\n%s" % (" ".join(str(item) for item in command), out, err))
        return False

    def export_now(self):
        return self._run_action("Export", ["--export"], "export")

    # ------------------------------------------------------- report job
    def report_dirs(self):
        if not self.workdir:
            return []
        return [Path(self.workdir) / "export" / "report",
                Path(self.workdir) / "report"]

    def report_dir(self):
        for path in self.report_dirs():
            if path.is_dir():
                return path
        return self.report_dirs()[0]

    def report_now(self):
        """Start the shared job in a worker thread; return immediately."""
        if self.busy:
            return False
        if not self.study_path or not self.workdir:
            self.failure_label.setText("Report: no study or work directory")
            return False
        stale = report_job.mesh_stale(self.study_path, self.workdir)
        if stale.get("stale"):
            # T-222: never report results computed with another mesh.
            self.failure_label.setText("Report refused: %s" % stale["message"])
            return False
        self._set_busy("Report")
        self.report_stage_label.setText("Report: starting...")
        self.report_path_label.setText("")
        self.report_progress.setValue(0)
        self.report_figures.clear()
        task = self.report_task_factory(study_path=self.study_path,
                                           workdir=self.workdir)
        self.report_task = task
        task.start()
        self.report_timer.start()
        self._poll_report()
        return True

    def _report_percent(self, stage):
        return {"export": 15, "figures": 35, "paraview": 45, "render": 60,
                "latex": 85, "html": 90, "done": 100}.get(stage, 5)

    def _poll_report(self):
        task = getattr(self, "report_task", None)
        if task is None:
            return None
        snapshot = task.snapshot()
        state = snapshot["state"]
        if state == "running":
            stage = snapshot.get("stage") or ""
            label = report_job.STAGE_LABELS.get(stage, stage)
            message = snapshot.get("message") or ""
            self.report_stage_label.setText(
                ("%s: %s" % (label, message)).strip().rstrip(":"))
            self.report_progress.setValue(self._report_percent(stage))
            return snapshot
        self.report_timer.stop()
        self.report_progress.setValue(100 if state == "done" else 0)
        self._set_busy(None)
        if state == "done":
            result = snapshot.get("result") or {}
            self.report_progress.setValue(100)
            self.report_path_label.setText(result.get("path") or "")
            text = "Report: %s (%s), %d figure(s)" % (
                result.get("path") or result.get("report_dir") or "written",
                result.get("backend") or "?", result.get("figure_count") or 0)
            if result.get("latex_reason"):
                text += "\nLaTeX fallback: " + str(result["latex_reason"])
            warnings = result.get("warnings") or []
            unavailable = [w for w in warnings if str(w).startswith(
                "ParaView unavailable inside FreeCAD:")]
            if unavailable:
                text = unavailable[0] + "\n" + text
            if warnings:
                text += "\nWarnings: " + "; ".join(warnings[:3])
            self.report_stage_label.setText(text)
            self._fill_report_figures(result.get("figures"))
            self._refresh_paraview_status()
            self.failure_label.setText("None")
            produced = result.get("path")
            if produced and Path(produced).is_file():
                self._open_path(produced, "Report")
            self.refresh_results()
        elif state == "cancelled":
            self.report_stage_label.setText(
                "Report cancelled; renderer stopped, FreeCAD kept running.")
        else:
            self.report_stage_label.setText("Report failed")
            self.failure_label.setText(snapshot.get("error") or "report failed")
            self.failure_log.setPlainText(str(snapshot.get("error") or ""))
        return snapshot

    def cancel_report(self):
        task = getattr(self, "report_task", None)
        if task is None or not task.running:
            return False
        task.cancel()
        self.report_stage_label.setText("Cancelling: stopping the renderer child...")
        return True

    def _fill_report_figures(self, entries=None):
        if entries is None:
            entries = report_job.figure_entries(self.report_dir())
        self.report_figures.clear()
        for item in entries:
            self.report_figures.addItem("%s  |  %s  |  %s" % (
                item.get("name", ""), item.get("backend", ""),
                item.get("variant", "")))
        return len(entries)

    def _open_with_file_manager(self, directory):
        commands = ("xdg-open", "open", "explorer")
        for name in commands:
            try:
                subprocess.Popen([name, str(directory)],
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
                return True
            except (OSError, ValueError):
                continue
        return False

    def open_report_folder(self):
        directory = self.report_dir()
        if not directory.is_dir():
            self.failure_label.setText(
                "No report folder yet; generate the report first.")
            return False
        # Always show the path: a snap portal can swallow openUrl silently.
        self.report_path_label.setText(str(directory))
        opened = self._default_open(directory)
        if not opened:
            opened = self._open_with_file_manager(directory)
        if not opened:
            self.failure_label.setText(
                "Could not open the report folder; the path is shown and can "
                "be copied with 'Copy path'.")
        return bool(opened)

    def copy_report_path(self):
        path = self.report_path_label.text().strip()
        if not path:
            path = str(self.report_dir())
            self.report_path_label.setText(path)
        try:
            self.QtWidgets.QApplication.clipboard().setText(path)
        except Exception:
            return False
        return True

    def refresh_preflight(self):
        QW = self.QtWidgets
        study = self.study()
        run_dir = self._run_base()
        rows = logic.preflight(study, self.study_path, self.workdir,
                               disk_free=self._disk_free(),
                               per_run_bytes=getattr(self, "per_run_bytes", None),
                               versions=logic.recorded_versions(run_dir))
        self.preflight_list.clear()
        errors = sum(1 for row in rows if row["level"] == "error")
        warns = sum(1 for row in rows if row["level"] == "warn")
        # T-234: problems first, so the capped list shows them.
        rank = {"error": 0, "warn": 1, "ok": 2}
        for row in sorted(rows, key=lambda row: rank.get(row["level"], 3)):
            mark = {"ok": "OK ", "warn": "WARN ", "error": "FIX "}[row["level"]]
            text = mark + row["text"]
            if row["fix"]:
                text += " - " + row["fix"]
            self.preflight_list.addItem(text)
            self.preflight_list.item(self.preflight_list.count() - 1).setToolTip(text)
        self._cap_preflight()
        blocked = logic.preflight_blocks(rows)
        if blocked:
            summary = "%d error(s): Start is blocked" % errors
        elif warns:
            summary = "Preflight clear%s%d warning(s)" % (logic.DOT, warns)
        else:
            summary = "Preflight clear%s%d checks OK" % (logic.DOT, len(rows))
        self.preflight_summary.setText(summary)
        self.start_button.setEnabled(not blocked)
        self._apply_pilot_gate()
        self.advisor = logic.sampling_advisor(study)
        self._update_advisor()
        return rows

    def _update_advisor(self):
        """T-234: one suggestion line plus Apply, shown only when the
        advisor suggests something the settings lack (or warns)."""
        advisor = getattr(self, "advisor", None)
        pending = logic.advisor_pending(
            advisor, self.samples_spin.value(), self.pareto_spin.value(),
            self.selection_combo.currentData() or "surrogate")
        lines = [logic.advisor_short(advisor)] if pending else []
        if advisor and advisor.get("warning"):
            lines.append(advisor["warning"][0].upper() + advisor["warning"][1:])
        self.advisor_label.setText("\n".join(lines))
        self.advisor_label.setToolTip(logic.advisor_full(advisor))
        self.advisor_label.setVisible(bool(lines))
        self.advisor_apply.setVisible(pending)
        return pending

    def _disk_free(self):
        try:
            return logic.shutil.disk_usage(str(self.workdir or self.study_path.parent)).free
        except Exception:
            return None

    def _apply_pilot_gate(self):
        # T-161: never run the result search while the pilot is still running.
        live = self.pid if (self.state == "running" and self.pid
                            and logic.pid_alive(self.pid)) else None
        if live:
            self.pilot_wall_s = None
            self._set_banner("pilot running (pid %s)" % live)
            if not self.chain_check.isChecked():
                for mode in ("campaign", "optimize"):
                    self.mode_buttons[mode].setEnabled(False)
            self.pareto_spin.setEnabled(False)
            self._set_eta("ETA: n/a (pilot running)")
            return False
        cached = self.pilot_cache
        if cached and (not self.run_token or cached.get("token") == self.run_token):
            # T-163: the completion view already found this pilot; reuse it.
            self.pilot_wall_s = cached["wall_s"]
            self._set_banner(
                "Pilot passed (%s) from %s"
                % (logic.format_duration(cached["wall_s"]), cached["path"]))
            for mode in ("campaign", "optimize"):
                if not self.chain_check.isChecked():
                    self.mode_buttons[mode].setEnabled(True)
            self.pareto_spin.setEnabled(True)
            settings = self.settings()
            eta = logic.eta_campaign(cached["wall_s"], settings["samples"],
                                     settings["workers"])
            if eta:
                self._set_eta(
                    "ETA: %s (pilot %s, %d samples, %d workers, x1.10)"
                    % (logic.format_duration(eta),
                       logic.format_duration(cached["wall_s"]),
                       settings["samples"], settings["workers"]))
            return True
        # T-159 addendum 2 / T-161: the gate and ETA resolve THIS run's pilot
        # by token/run_dir, so a pilot in run/pilot-<token>/ still unlocks them.
        allowed, wall, reason = logic.pilot_gate(
            self.workdir, run_dir=self._contained_run_dir(), token=self.run_token)
        self.pilot_wall_s = wall
        self._set_banner(reason)
        for mode in ("campaign", "optimize"):
            if not self.chain_check.isChecked():
                self.mode_buttons[mode].setEnabled(allowed)
        self.pareto_spin.setEnabled(allowed)
        settings = self.settings()
        if allowed and wall:
            eta = logic.eta_campaign(wall, settings["samples"], settings["workers"])
            if eta:
                self._set_eta(
                    "ETA: %s (pilot %s, %d samples, %d workers, x1.10)"
                    % (logic.format_duration(eta), logic.format_duration(wall),
                       settings["samples"], settings["workers"]))
        else:
            self._set_eta("ETA: n/a (needs a passing pilot)")
        return allowed

    def apply_advisor(self):
        advisor = getattr(self, "advisor", None) or logic.sampling_advisor(self.study())
        self.pareto_spin.setValue(int(advisor["min_pareto_points"]))
        self.samples_spin.setValue(int(advisor["samples"][0]))
        recommend = advisor.get("recommend_selection")
        if recommend:
            index = self.selection_combo.findData(recommend)
            if index >= 0:
                self.selection_combo.setCurrentIndex(index)
        self._update_advisor()
        return advisor

    def refresh_convergence(self, optimization=None):
        """T-238: the compact convergence line under the results."""
        try:
            view = logic.convergence_view(self.workdir, optimization)
        except Exception as exc:  # never break Results on a bad file
            view = {"available": True, "line": "Convergence: unreadable (%s)" % exc,
                    "tooltip": ""}
        self.convergence_label.setText(view.get("line") or "")
        self.convergence_label.setToolTip(view.get("tooltip") or "")
        self.convergence_label.setVisible(bool(view.get("available")))
        return view

    def refresh_results(self):
        self.refresh_mesh_banner()
        optimization = logic.load_optimization(self.workdir) if self.workdir else None
        self.refresh_convergence(optimization)
        if optimization is not None and self.run_token:
            # T-162: a previous run's optimization.json must not satisfy this
            # run. Only artifacts written after the launch count.
            path = Path(self.workdir) / "optimization.json"
            try:
                started = float(getattr(self, "started_epoch", 0.0) or 0.0)
                if started and path.stat().st_mtime < started:
                    optimization = None
            except OSError:
                pass
        manifest = None
        if self.workdir:
            for base in (self._run_base(), Path(self.workdir)):
                candidate = base / "export" / "export_manifest.json"
                if candidate.is_file():
                    manifest = candidate
                    break
        view = logic.results_view(optimization)
        self.results_view = view
        if not view.get("available"):
            if manifest is not None:
                self.results_label.setText("exported: %s" % manifest.parent)
            elif self.completed:
                # T-163: say exactly which artifact is missing.
                self.results_label.setText(
                    "no result at %s"
                    % ((Path(self.workdir) / "optimization.json")
                       if self.workdir else "the work directory"))
            self.r2_label.setText("")
            self.front_label.setText("")
            for button in (self.export_button, self.report_button, self.apply_button,
                           self.pvd_button):
                button.setEnabled(False)
            reasons = self._apply_reasons()
            self.apply_button.setToolTip(
                "Apply disabled: " + "; ".join(reasons or ["no result"]))
            self._update_restore_button()
            stale = (apply_optimum.is_stale(self.study_path)
                     if self.study_path else False)
            self.stale_label.setText("Study changed — re-run campaign"
                                     if stale else "")
            self.stale_label.setVisible(stale)
            self.go_run_button.setVisible(stale)
            return view
        chosen = view["chosen"]
        if chosen.get("stress_limit_mpa") is not None:
            # T-247: the governing part's measure against its own limit.
            self.results_label.setText(
                "%s | %s | mass %.6g kg, %s %.4g / %.4g MPa, disp %.4g mm"
                % (view["status"], view["text"], chosen.get("mass_kg") or 0.0,
                   chosen.get("governing_part") or "stress",
                   chosen.get("stress_mpa") or 0.0, chosen.get("stress_limit_mpa") or 0.0,
                   chosen.get("max_displacement_mm") or 0.0))
        else:
            self.results_label.setText(
                "%s | %s | mass %.6g kg, stress %.4g MPa, disp %.4g mm"
                % (view["status"], view["text"], chosen.get("mass_kg") or 0.0,
                   chosen.get("max_stress_mpa") or 0.0,
                   chosen.get("max_displacement_mm") or 0.0))
        if view["selection_mode"] == "direct":
            count = view.get("feasible_count")
            self.r2_label.setText(
                "selection direct" + (" - %s feasible row(s)" % count
                                      if count is not None else "")
                + " (no surrogate, R2 gate not used)")
        else:
            self.r2_label.setText(" | ".join(
                "%s R2 %.3f %s" % (name, value, "pass" if ok else "FAIL")
                for name, value, ok in view["r2"]) or "no holdout metrics")
        self.front_label.setText(
            "front %d (%d distinct)%s | selection %s"
            % (view["front"], view["distinct"],
               " - degenerate front" if view["degenerate"] else "",
               view["selection_mode"]))
        enabled = view["can_export"]
        for button in (self.export_button, self.report_button):
            button.setEnabled(enabled)
        reasons = self._apply_reasons()
        self.apply_button.setEnabled(not reasons)
        self.apply_button.setToolTip(
            "Apply the optimum to the study" if not reasons
            else "Apply disabled: " + "; ".join(reasons))
        self._update_restore_button()
        stale = (apply_optimum.is_stale(self.study_path)
                 if self.study_path else False)
        self.stale_label.setText("Study changed — re-run campaign"
                                 if stale else "")
        self.stale_label.setVisible(stale)
        self.go_run_button.setVisible(stale)
        self.pvd_button.setEnabled(bool(enabled and self.workdir
                                        and (self.workdir / "export" / "optimum.pvd").is_file()))
        return view

    # ---------------------------------------------------------------- actions
    def start(self):
        QW = self.QtWidgets
        # T-236: Start runs in the study's resolved working folder.
        self.follow_active_study()
        if not self.workdir and self.study_path:
            self.workdir = self._resolve_workdir(self.study_path)
            self._update_folder_row()
        # Start is an explicit user action: it clears a previous Stop.
        self.user_stopped = False
        self.stopped_stage = None
        rows = self.refresh_preflight()
        if logic.preflight_blocks(rows):
            self.status_label.setText("Start blocked by preflight errors")
            return None
        # T-157: a duplicate Start (or a refresh racing the button) must never
        # launch a second run into a live workdir.
        live = logic.active_run(self.workdir)
        if live or (self.state == "running" and self.pid and logic.pid_alive(self.pid)):
            self.status_label.setText(
                "A run is already active in %s (pid %s); stop it first."
                % (self.workdir, live or self.pid))
            return None
        settings = self.settings()
        if settings["dry_run"]:
            self.status_label.setText("Dry run: preflight clear, nothing launched")
            return None
        self.offload_run = None
        if self.offload_target() == "ssh":
            # T-240: the solving stages run on the SSH host.
            return self.start_offload(settings)
        if settings.get("full_chain"):
            return self.start_chain()
        if self.mode_buttons["campaign"].isChecked() or self.mode_buttons["optimize"].isChecked():
            allowed, _wall, reason = logic.pilot_gate(
                self.workdir, run_dir=self._contained_run_dir(), token=self.run_token)
            if not allowed:
                self._set_banner(reason)
                return None
        study_path = self.study_path
        strategy = settings.get("strategy") or "detailed"
        if strategy != "detailed" and study_path:
            # The derived copy carries the joint strategy; the selection goes
            # into whichever file this run uses (master or derived copy).
            study_path = logic.write_strategy_study(self.study(), study_path, strategy)
        if study_path and Path(study_path).is_file():
            selection = settings.get("selection") or "surrogate"
            logic.write_selection(study_path, selection)
            self.selection_used = selection
        allowed, settings = self._memory_gate(settings.get("mode"), settings)
        if not allowed:
            return None
        if settings.get("mode") == "convergence" and not self._convergence_gate(
                study_path, settings):
            return None
        args = self._args(settings)
        self.workdir = self.workdir or self._resolve_workdir(self.study_path
                                                             or study_path)
        try:
            self._prepare_run()
            self._select_run_dir(settings.get("mode"))
        except OSError as exc:
            self.stage_label.setText("")
            self.status_label.setText("start failed: %s" % exc)
            self.progress.setValue(0)
            self.state = "failed"
            return None
        stage_args = list(args)
        args = args + ["--force"]
        offset, launched = logic.log_size(self.run_dir), time.time()
        try:
            pid, command = self.launcher(study_path, self.run_dir, args, self.runner)
        except Exception as exc:  # launcher missing, workdir unwritable, ...
            # T-159: a failed launch is a start failure at 0%, never a stale
            # summary from the previous run.
            self.completed = False
            self.completed_view = None
            self.state = "failed"
            self.progress.setValue(0)
            self.status_label.setText("start failed: %s: %s" % (type(exc).__name__, exc))
            self.failure_label.setText("start failed: %s" % exc)
            return None
        self.pid = pid
        self.state = "running"
        self.stage_label.setText("")
        # T-225: a new Start retires the previous stop record.
        logic.clear_stop_record(self.workdir)
        self.resumed_record = None
        self._note_launch(settings["mode"], stage_args, command, study_path,
                          offset, launched)
        # T-252: a run from this session (notifications) with its overall plan.
        self._session_begin()
        self._overall_begin([settings["mode"]], settings)
        logic.write_run_ui(self.run_dir, self._run_ui_payload(pid, settings, command,
                                                              study_path))
        self.status_label.setText("starting in %s (pid %s)%s"
                                  % (self._where(self.run_dir), pid,
                                     self._memory_suffix()))
        self._log_memory(self.run_dir)
        self.timer.start()
        return pid

    # ------------------------------------------------------------ memory (T-223)
    def _memory_reading(self):
        if self.memory_info is None:
            return None
        try:
            return self.memory_info() if callable(self.memory_info) else self.memory_info
        except Exception:
            return None

    def memory_plan(self, stage, workers):
        """mesh_advisor.launch_plan() for a launch of `stage` with `workers`."""
        study = self.study()
        calib = None
        if self.workdir:
            try:
                calib = mesh_advisor.calibration(self.workdir, study)
            except Exception:
                calib = None
        # T-231: without a run the open model's volume still gives the guard
        # an element estimate (never a blind admission).
        bbox = getattr(self, "_mesh_bbox_cache", None)
        if bbox is None and not (calib or {}).get("volume_mm3"):
            bbox = self._mesh_bbox(study)
        # T-232: the largest design in the ranges sizes one run.
        volumes = self._design_volumes(study)
        return mesh_advisor.launch_plan(
            study, workers, include_verify=(stage == "optimize"),
            info=self._memory_reading(), calib=calib,
            volume_mm3=(bbox or {}).get("volume_mm3"), volume_info=volumes)

    def _memory_gate(self, stage, settings):
        """(allowed, settings): reduce workers to fit, or refuse; never a
        silent bypass (the GUI has no overcommit switch)."""
        self.memory_note = ""
        if stage not in ("pilot", "campaign", "optimize"):
            return True, settings
        workers = 1 if stage == "pilot" else int(settings.get("workers") or 1)
        try:
            plan = self.memory_plan(stage, workers)
        except Exception as exc:  # never block a run on an advisor bug
            self.memory_note = "memory check unavailable: %s" % exc
            return True, settings
        self.last_memory_plan = plan
        if plan.get("refuse"):
            text = "Start refused (memory): %s" % plan["message"]
            self.status_label.setText(text)
            self.failure_label.setText(text)
            self.state = "refused"
            return False, settings
        if plan.get("reduced"):
            settings = dict(settings, workers=int(plan["workers"]))
            self.memory_note = plan["message"]
        elif plan.get("probe") and plan.get("message"):
            # T-231: no measured basis: the run starts with a 1-worker probe.
            self.memory_note = plan["message"]
        return True, settings

    def _convergence_gate(self, study_path, settings):
        """T-238: the convergence plan (levels, guard decision per level, cost)
        before launching; a refused plan does not start. The CLI runs the
        same plan and guard again when it starts."""
        self.converge_plan = None
        try:
            plan = self.converge_check(study_path, self.workdir, settings)
        except SystemExit as exc:
            text = str(exc.code if exc.code is not None else exc)
            self.status_label.setText(text.replace("convergence: ", "Convergence: "))
            self.failure_label.setText(text)
            self.state = "refused"
            return False
        except Exception as exc:  # the CLI still checks; never block on a bug
            self.memory_note = "convergence plan unavailable: %s" % exc
            return True
        self.converge_plan = plan
        text = logic.convergence_cost_text(plan)
        if plan.get("refuse"):
            self.status_label.setText(text)
            self.status_label.setToolTip(plan.get("message") or "")
            self.failure_label.setText(text)
            self.state = "refused"
            return False
        self.memory_note = text
        self.status_label.setText(text)
        self.status_label.setToolTip("\n".join(
            "%s %g mm: ~%s per run, %s"
            % (level["label"], level["size"], level["memory_text"], level["decision"])
            for level in plan.get("levels") or []))
        return True

    def show_order_warning(self, warning):
        """T-230: 'order 2 requested; N of M samples ran order 1: <reason>'."""
        text = ("WARNING mesh: %s" % warning) if warning else ""
        if text != self.order_warning_label.text() and text:
            LOG.warning("Run tab %s", text)
        self.order_warning_label.setText(text)
        self.order_warning_label.setVisible(bool(text))
        return text

    def _memory_suffix(self):
        return (" - %s" % self.memory_note) if self.memory_note else ""

    def _log_line(self, run_dir, line):
        """One 'optifem-gui:' line in the run folder's run.log."""
        try:
            with open(Path(run_dir) / "run.log", "a", encoding="utf-8") as handle:
                handle.write("optifem-gui: %s\n" % line)
        except (OSError, TypeError):
            pass

    def _log_memory(self, run_dir):
        if not self.memory_note or not run_dir:
            return
        try:
            with open(Path(run_dir) / "run.log", "a", encoding="utf-8") as handle:
                handle.write("optifem-gui: memory: %s\n" % self.memory_note)
        except OSError:
            pass

    # ------------------------------------------------------------ full chain
    CHAIN_STAGES = ("pilot", "optimize", "export", "report")

    def _stage_args(self, stage, settings):
        """run_study argv of one stage; every stage carries --timeout (T-225),
        every solving stage --threads-per-worker (T-227)."""
        threads = str(int(settings.get("threads_per_worker")
                          or self.threads_spin.value() or 1))
        if stage == "pilot":
            args = ["--samples", "1", "--workers", "1",
                    "--threads-per-worker", threads]
        elif stage == "campaign":
            args = ["--samples", str(settings["samples"]),
                    "--workers", str(settings["workers"]),
                    "--threads-per-worker", threads]
        elif stage == "optimize":
            args = ["--optimize", "--optimize-samples", str(settings["samples"]),
                    "--optimize-workers", str(settings["workers"]),
                    "--optimize-seed", str(settings["seed"]),
                    "--threads-per-worker", threads]
        elif stage == "export":
            args = ["--export"]
        elif stage == "report":
            args = ["--report"]
        elif stage == "convergence":
            # T-238: optimum + baseline, so at most 2 runs at a time.
            args = ["--converge", "--workers",
                    str(max(1, min(2, int(settings.get("workers") or 1)))),
                    "--threads-per-worker", threads]
        else:
            raise ValueError("no run_study stage for mode %r" % stage)
        minutes = settings.get("timeout_min") or self.timeout_spin.value()
        return logic.with_timeout(args, int(minutes) * 60)

    def _chain_args(self, stage, settings):
        args = self._stage_args(stage, settings)
        # T-244 (G-133): after an offloaded Full chain, export and report run
        # with the mesh override the remote stages solved with (offload.json).
        extra = list(getattr(self, "chain_mesh_argv", None) or [])
        if extra and stage in ("export", "report"):
            args = list(args) + extra
        return args

    def start_chain(self):
        """pilot -> campaign -> optimize -> export -> report, one stage at a time."""
        self.user_stopped = False
        self._prepare_run()
        logic.clear_stop_record(self.workdir)
        self.resumed_record = None
        self.chain = list(self.CHAIN_STAGES)
        self.chain_results = []
        self.chain_mesh_argv = []
        self.chain_index = -1
        self.last_phase_text = None
        # T-252: the whole chain is one overall bar; notifications for it.
        self._session_begin()
        self._overall_begin(list(self.CHAIN_STAGES), self.settings())
        return self._launch_next_stage()

    def _launch_next_stage(self):
        settings = self.settings()
        if self.chain is None or self.user_stopped:
            # T-223: Stop is final for the whole chain.
            return None
        if self.chain_index + 1 >= len(self.CHAIN_STAGES):
            label = {"completed": "ok", "failed": "failed"}.get
            text = "chain complete: " + ", ".join(
                "%s %s" % (name, label(state, state))
                for name, state, _code, _verdict in self.chain_results)
            LOG.info("Run tab chain: %s", text)
            self.stage_label.setText(text)
            self.chain_stage = None
            self.chain = None
            self.state = "finished"
            self.timer.stop()
            self._run_ended("finished", "full")
            return None
        self.chain_index += 1
        stage = self.CHAIN_STAGES[self.chain_index]
        allowed, settings = self._memory_gate(stage, settings)
        if not allowed:
            self.chain_results.append((stage, "refused", "memory", "memory"))
            LOG.warning("Run tab chain: stopped at %s: %s", stage,
                        self.status_label.text())
            self.stage_label.setText("chain stopped at %s: %s"
                                     % (stage, self.status_label.text()))
            self.chain = None
            self.chain_stage = None
            self.timer.stop()
            self._run_ended("refused", stage)
            return None
        self.chain_stage = stage
        self._set_banner("")
        self._select_run_dir(stage)
        study_path = self.study_path
        strategy = settings.get("strategy") or "detailed"
        if strategy != "detailed" and study_path:
            study_path = logic.write_strategy_study(self.study(), study_path, strategy)
        if study_path and Path(study_path).is_file():
            logic.write_selection(study_path,
                                  settings.get("selection") or "surrogate")
        stage_args = self._chain_args(stage, settings)
        args = stage_args + ["--force"]
        offset, launched = logic.log_size(self.run_dir), time.time()
        self.stage_started = launched
        try:
            pid, command = self.launcher(study_path, self.run_dir, args, self.runner)
        except Exception as exc:
            # T-228: the stage, the exception, and a clean end of the chain.
            text = "start failed: %s: %s: %s" % (stage, type(exc).__name__, exc)
            LOG.error("Run tab chain: %s", text)
            self.chain_results.append((stage, "failed", "launch", text))
            self.status_label.setText(text)
            self.failure_label.setText(text)
            self.stage_label.setText("chain stopped at %s: %s" % (stage, text))
            self.progress.setValue(0)
            self.state = "failed"
            self.completed = False
            self.chain = None
            self.chain_stage = None
            self.timer.stop()
            self._run_ended("failed", stage)
            return None
        LOG.info("Run tab chain: launched stage %d/%d %s (pid %s) in %s: %s",
                 self.chain_index + 1, len(self.CHAIN_STAGES), stage, pid,
                 self.run_dir, " ".join(stage_args))
        self.pid = pid
        self.state = "running"
        self.completed = False
        self._note_launch(stage, stage_args, command, study_path, offset, launched)
        self._overall_update(stage)
        self.progress.setValue(0)
        self.status_label.setText("starting stage %s in %s%s"
                                  % (stage, self._where(self.run_dir),
                                     self._memory_suffix()))
        self._log_memory(self.run_dir)
        self.stage_label.setText(
            "Stage %d/%d: %s (pid %s)" % (self.chain_index + 1,
                                          len(self.CHAIN_STAGES), stage, pid))
        logic.write_run_ui(self.run_dir, self._run_ui_payload(pid, settings, command,
                                                              study_path))
        self.timer.start()
        return pid

    def _note_launch(self, stage, args, command, study_path, offset, started):
        """Remember exactly what this stage ran (T-225: Stop records it)."""
        self.active_stage = stage
        self.stage_args = logic.strip_flags(args)
        self.stage_command = [str(item) for item in (command or [])]
        self.stage_study = str(study_path) if study_path else None
        self.stage_log_offset = int(offset or 0)
        self.stage_started = started
        self.stage_outcome = None

    def _run_ui_payload(self, pid, settings, command, study_path, **extra):
        payload = {"pid": pid, "mode": self.active_stage, "stage": self.active_stage,
                   "settings": settings, "command": command,
                   "args": self.stage_args, "study": str(study_path),
                   "run_token": self.run_token,
                   "run_dir": str(self.run_dir) if self.run_dir else None,
                   "started_epoch": self.started_epoch,
                   "stage_started": self.stage_started,
                   "log_offset": self.stage_log_offset,
                   "chain_active": self.chain is not None,
                   "chain_index": self.chain_index if self.chain is not None else None,
                   # T-252 (F-09): the overall plan survives Stop/Resume/reopen.
                   "overall": self.overall_record(),
                   # T-253: measured wall times of the finished sample-less stages.
                   "stage_times": dict(self.stage_times or {})}
        payload.update(extra)
        return payload

    def _select_run_dir(self, mode):
        """T-159: a pilot gets run/pilot-<token> so it can never report an
        existing campaign's rows at 0.0 s."""
        base = Path(self.workdir) if self.workdir else None
        if base is None:
            self.run_dir = None
            return None
        if str(mode or "").lower() == "pilot" and self.run_token:
            self.run_dir = base / ("pilot-%s" % self.run_token)
            self.run_dir.mkdir(parents=True, exist_ok=True)
        else:
            self.run_dir = base
        return self.run_dir

    def _cache_pilot(self, view, run_dir):
        """Remember the pilot result the completion view already found (T-163)."""
        wall = (view or {}).get("wall_s")
        if wall is None:
            summary = logic._read_json(Path(run_dir) / "summary.json") or {}
            wall = summary.get("wall_time")
        if wall is None:
            return None
        self.pilot_cache = {"wall_s": float(wall), "token": self.run_token,
                            "path": str(Path(run_dir) / "summary.json")}
        return self.pilot_cache

    def _prepare_run(self):
        """New run: fresh token, previous summary archived, progress reset."""
        self.run_token = logic.run_token(self.workdir)
        self.started_epoch = time.time()
        self.stage_started = self.started_epoch
        self.workdir = Path(self.workdir) if self.workdir else None
        if self.workdir:
            self.workdir.mkdir(parents=True, exist_ok=True)
            logic.archive_run_state(self.workdir, self.run_token)
        self.completed = False
        self.completed_view = None
        self.pilot_cache = None
        self.chain = None
        self.progress.setValue(0)
        self.status_label.setText("starting")
        self.stage_label.setText("")
        self.failure_label.setText("None")
        self.failure_log.setPlainText("")

    def _args(self, settings):
        """Single-mode argv. 'full' never falls through to --report (G-106):
        the chain launches its stages itself."""
        return self._stage_args(settings["mode"], settings)

    # ------------------------------------------------------------- stop (T-223)
    def _stop_dirs(self):
        """run_dir and workdir; T-236: only folders inside the workdir."""
        dirs = []
        for directory in (self._contained_run_dir(), self.workdir):
            if directory and Path(directory) not in dirs:
                dirs.append(Path(directory))
        return dirs

    def _live_pids(self):
        """pids still alive for this run (run_ui/lock/manifest of every dir);
        a run_ui.json pointing outside the workdir is ignored (T-236)."""
        pids = set()
        for directory in self._stop_dirs():
            meta = self._contained_meta(directory) or {}
            for pid in (meta.get("pid"), logic.active_run(directory)):
                if pid and logic.pid_alive(pid):
                    pids.add(int(pid))
        if self.pid and logic.pid_alive(self.pid):
            pids.add(int(self.pid))
        return sorted(pids)

    def _stop_counts(self):
        view = self.status_view or {}
        done, total = int(view.get("done") or 0), int(view.get("total") or 0)
        if not total:
            # T-226: the stage's progress file (its own planned samples),
            # never the whole accumulated store.
            run_dir = self._run_base()
            counts = logic.progress_counts(run_dir)
            if counts:
                done, total = counts["done"], counts["total"]
        return done, total

    def _stopped_text(self):
        done, total = self._stop_counts()
        return ("Stopped by user: %s, %d done / %d total; no further stages will run"
                % (self.stopped_stage or "run", done, total))

    def stop(self):
        """Final for the whole Run-tab action: cancel the chain, stop the run
        in run_dir AND workdir, never launch another stage.

        T-225: the stop record (workdir/campaign/stopped.json, and run_ui.json
        of the run_dir) says exactly what was stopped, so Resume continues it.
        """
        if not self.workdir:
            return False
        if self.offload_run is not None and self.state in (
                "running", "stopping", "reconnected"):
            return self._stop_offload()
        stage = self.chain_stage or (
            self.CHAIN_STAGES[self.chain_index]
            if self.chain and 0 <= self.chain_index < len(self.CHAIN_STAGES) else None)
        stage = stage or self.active_stage or self.settings().get("mode") or "run"
        chain_active = self.chain is not None
        chain_index = self.chain_index if chain_active else None
        previous = self.stop_record if self.user_stopped else None
        if not chain_active and previous and previous.get("chain_active"):
            # T-228: a second Stop (operator 2026-11-13 pressed it twice)
            # must not overwrite the chain stop record with chain_active False,
            # or Resume would no longer continue the chain.
            chain_active = True
            chain_index = previous.get("chain_index")
            stage = previous.get("stage") or stage
        self.user_stopped = True
        self.stopped_stage = stage
        if self.chain is not None:
            self.chain_results.append((stage, "stopped", None, "stopped by user"))
        LOG.info("Run tab: stopped by user at %s (chain %s)", stage,
                 "active" if chain_active else "inactive")
        self.stop_record = self._write_stop_record(stage, chain_active, chain_index)
        self.chain = None
        self.chain_stage = None
        self.chain_index = -1
        results = []
        for directory in self._stop_dirs():
            try:
                results.append(self.stopper(directory, self.runner))
            except Exception as exc:
                results.append((False, "%s: %s" % (type(exc).__name__, exc)))
        ok = all(item[0] for item in results) if results else False
        self.stop_messages = [item[1] for item in results]
        alive = self._live_pids()
        if alive:
            # Keep polling until nothing is alive; poll() never advances.
            self.state = "stopping"
            self.status_label.setText(self._stopped_text()
                                      + " (waiting for pid %s)" % ", ".join(map(str, alive)))
        else:
            self.timer.stop()
            self.state = "stopped" if ok else "stop-failed"
            self.status_label.setText(self._stopped_text())
        self.stage_label.setText("chain stopped by user at %s" % stage)
        # T-252: the overall bar keeps its place ('stopped at ...').
        self._run_ended("stopped", stage)
        if not ok:
            self.failure_label.setText("stop: %s" % "; ".join(
                str(text) for text in self.stop_messages if text))
        return ok

    def _write_stop_record(self, stage, chain_active, chain_index):
        """What was stopped: stage, run_dir, exact args/command, chain state."""
        run_dir = self._run_base()
        meta = logic.read_run_ui(run_dir) or {}
        args = self.stage_args
        if not args:
            args = meta.get("args") or logic.args_from_command(meta.get("command"))
        record = {
            "stage": stage if stage in logic.MODES else None,
            "run_dir": str(run_dir), "workdir": str(self.workdir),
            "args": logic.strip_flags(args or []),
            "command": self.stage_command or meta.get("command"),
            "study": self.stage_study or meta.get("study")
            or (str(self.study_path) if self.study_path else None),
            "chain_active": bool(chain_active), "chain_index": chain_index,
            "chain_stages": list(self.CHAIN_STAGES),
            "chain_results": [list(item) for item in self.chain_results
                              if item[1] != "stopped"] if chain_active else [],
            "settings": self.settings(), "run_token": self.run_token,
            "started_epoch": self.started_epoch,
            "stage_started": self.stage_started, "pid": self.pid,
            "stopped_epoch": time.time(),
            "overall": self.overall_record(),
        }
        try:
            logic.write_stop_record(self.workdir, record)
            if meta:
                logic.write_run_ui(run_dir, dict(meta, stopped=record))
        except OSError as exc:
            self.failure_label.setText("stop record not written: %s" % exc)
        return record

    # ----------------------------------------------------------- resume (T-225)
    def _record_from_run_ui(self, meta, directory):
        """A resume record from a run_ui.json (no stop record, e.g. a crash).
        stage None means ambiguous (e.g. mode 'full' with --report)."""
        stage = meta.get("stage") or meta.get("mode")
        args = meta.get("args") or logic.args_from_command(meta.get("command"))
        args = logic.strip_flags(args or [])
        if stage not in logic.MODES or (
                args and logic.stage_of_args(args) != logic.CLI_STAGE.get(stage)):
            stage = None
        settings = meta.get("settings") or {}
        chain_active = meta.get("chain_active")
        if chain_active is None:
            chain_active = bool(settings.get("full_chain"))
        return {"stage": stage, "run_dir": meta.get("run_dir") or str(directory),
                "args": args, "command": meta.get("command"),
                "study": meta.get("study"), "chain_active": bool(chain_active),
                "chain_results": [], "settings": settings,
                "run_token": meta.get("run_token"),
                "started_epoch": meta.get("started_epoch"),
                "source": "run_ui.json in %s" % directory}

    def _record_for_stage(self, stage, base=None):
        """Resume record for a stage the user picked."""
        base = dict(base or {})
        settings = dict(self.settings(), mode=stage)
        run_dir = Path(self.workdir)
        if stage == "pilot":
            current = self._contained_run_dir()
            if current is not None and current.name.startswith("pilot-"):
                run_dir = current
            else:
                pilots = sorted(Path(self.workdir).glob("pilot-*"),
                                key=lambda path: path.stat().st_mtime)
                if pilots:
                    run_dir = pilots[-1]
                else:
                    return None
        base.update({"stage": stage, "run_dir": str(run_dir),
                     "args": self._stage_args(stage, settings),
                     "study": base.get("study") or (str(self.study_path)
                                                    if self.study_path else None),
                     "settings": settings,
                     "chain_active": bool(base.get("chain_active",
                                                   settings.get("full_chain")))})
        if stage == "pilot" and run_dir.name.startswith("pilot-"):
            base["run_token"] = run_dir.name[len("pilot-"):]
        return base

    def _ask_resume_stage(self, reason):
        stages = list(logic.MODES)
        if self.resume_choice is not None:
            return self.resume_choice(stages, reason)
        QW = self.QtWidgets
        item, ok = QW.QInputDialog.getItem(
            self.widget, "Resume",
            "%s\nWhich stage should Resume continue?" % reason, stages, 0, False)
        return str(item) if ok and item else None

    def resume_plan(self):
        """The stage Resume relaunches: the stop record, else run_ui.json of
        run_dir, then the workdir; asks when still ambiguous (never falls
        through to --report).

        T-236 (G-117): only records whose run_dir (and workdir) are the
        working folder or inside it count; others are ignored and named in
        one line."""
        notes = []
        where = self._where()
        self.resume_target_info = None
        record = logic.read_stop_record(self.workdir)
        if record is not None:
            outside = [value for value in (record.get("run_dir"), record.get("workdir"))
                       if value and not self._inside(value)]
            if outside:
                notes.append(self._ignored_text(outside[0]))
                LOG.warning("Run tab: %s (stop record %s)", notes[-1],
                            logic.stop_record_path(self.workdir))
                record = None
            else:
                record = dict(record, source="stop record %s"
                              % logic.stop_record_path(self.workdir))
        if record is None:
            for directory in self._stop_dirs():
                self.ignored_note = ""
                meta = self._contained_meta(directory)
                if self.ignored_note and self.ignored_note not in notes:
                    notes.append(self.ignored_note)
                if meta:
                    record = self._record_from_run_ui(meta, directory)
                    break
        self.ignored_note = " ".join(notes)
        self._update_folder_row()
        if record is not None and record.get("run_dir") and \
                not self._inside(record["run_dir"]):
            notes.append(self._ignored_text(record["run_dir"]))
            self.ignored_note = " ".join(notes)
            record = None
        if record is None or not record.get("stage") or not record.get("args"):
            reason = (("Nothing to resume in %s." % where if self.ignored_note else
                       "Nothing to resume in %s: no stop record and no run_ui.json."
                       % where) if record is None else
                      "The last run in %s does not say which stage to resume (%s)."
                      % (where, " ".join(record.get("args") or [])
                         or record.get("source")))
            if self.ignored_note:
                reason = "%s %s" % (self.ignored_note, reason)
            stage = self._ask_resume_stage(reason)
            if not stage:
                self.status_label.setText("Resume cancelled: %s" % reason)
                return None
            record = self._record_for_stage(stage, record)
            if record is None:
                self.status_label.setText(
                    "Resume: no pilot folder to continue in %s" % where)
                return None
        return self._step_back(record)

    def _step_back(self, record):
        """T-237 (G-118): resume the earliest chain stage with unfinished or
        incomplete work (optimize before export, export before report), with
        the T-235 completeness rules; read-only. A full chain continues from
        there; a single Export/Report whose earlier work is incomplete is not
        launched (None, one actionable line). When the check cannot decide
        the recorded stage is kept and the line says so."""
        self.resume_target_info = None
        stage = record.get("stage")
        if stage not in ("export", "report") or not self.workdir:
            return record
        settings = dict(self.settings())
        settings.update(record.get("settings") or {})
        study = record.get("study") or (str(self.study_path) if self.study_path
                                        else None)

        def check(workdir):
            if not study:
                raise ValueError("no study to check")
            return self.plan_check(study, workdir, settings)

        target = logic.resume_target(stage, self.workdir, check)
        where = self._where()
        chain = bool(record.get("chain_active"))
        if target["error"]:
            target["line"] = logic.resume_target_line(target, where)
            LOG.warning("Run tab: %s (%s)", target["line"], target["error"])
            self.resume_target_info = target
            return record
        if target["stage"] == stage:
            return record
        if not chain:
            ui = self.settings()
            if ui.get("full_chain"):
                chain = True
            elif ui.get("mode") != target["stage"]:
                line = logic.resume_blocked_line(target)
                LOG.info("Run tab: %s (%s in %s)", line, target["reason"], self.workdir)
                self.status_label.setText(line)
                self.stage_label.setText("")
                return None
        target["chain"] = chain
        target["line"] = logic.resume_target_line(target, where)
        new_stage = target["stage"]
        index = self.CHAIN_STAGES.index(new_stage)
        earlier = self.CHAIN_STAGES[:index]
        stage_settings = dict(settings, mode="full" if chain else new_stage,
                              full_chain=chain)
        updated = dict(record)
        updated.update({
            "stage": new_stage, "run_dir": str(self.workdir),
            "args": self._stage_args(new_stage, stage_settings),
            "command": None, "chain_active": chain,
            "chain_index": index if chain else None,
            "chain_results": [list(item) for item in record.get("chain_results") or []
                              if item and item[0] in earlier] if chain else [],
            "settings": stage_settings, "stepped_back_from": stage,
            "source": "%s; stepped back from %s: %s" % (
                record.get("source") or "resume record", stage, target["reason"])})
        LOG.info("Run tab: %s", target["line"])
        self.resume_target_info = target
        return updated

    @staticmethod
    def _workers_in(args):
        for flag in ("--optimize-workers", "--workers"):
            if flag in args and args.index(flag) + 1 < len(args):
                try:
                    return flag, int(args[args.index(flag) + 1])
                except ValueError:
                    return flag, None
        return None, None

    def resume(self):
        """Relaunch exactly the stopped stage with --resume in its own run_dir
        (a pilot in its pilot-<token> folder), then continue the chain."""
        if not self.workdir:
            return None
        pending = self._offload_pending()
        if pending is not None:
            # T-240: re-attach, fetch, or resume in the same remote folder.
            return self.resume_offload(pending)
        alive = self._live_pids()
        if alive:
            self.status_label.setText(
                "A run is still active (pid %s); stop it or wait before Resume."
                % ", ".join(map(str, alive)))
            return None
        record = self.resume_plan()
        if record is None:
            return None
        stage = record["stage"]
        run_dir = Path(record.get("run_dir") or self.workdir)
        if not self._inside(run_dir):
            # T-236: never launch a stage outside the working folder.
            self.status_label.setText(
                "Resume refused: %s is outside the working folder %s"
                % (logic.short_path(run_dir), self._where()))
            return None
        args = logic.strip_flags(record.get("args") or [])
        flag, workers = self._workers_in(args)
        gate_settings = dict(self.settings(), workers=workers or 1)
        allowed, gate_settings = self._memory_gate(stage, gate_settings)
        if not allowed:
            self.stage_label.setText("Resume refused at %s in %s: %s"
                                     % (stage, self._where(), self.status_label.text()))
            return None
        if flag and workers and int(gate_settings["workers"]) != workers:
            args = logic.set_flag_value(args, flag, gate_settings["workers"])
        study_path = record.get("study") or self.study_path
        if stage == "convergence" and not self._convergence_gate(
                study_path, gate_settings):
            self.stage_label.setText("Resume refused at %s in %s: %s"
                                     % (stage, self._where(), self.status_label.text()))
            return None
        self.user_stopped = False
        self.stopped_stage = None
        self.run_dir = run_dir
        self.run_token = record.get("run_token") or self.run_token
        self.started_epoch = record.get("started_epoch") or time.time()
        if record.get("chain_active") and stage in self.CHAIN_STAGES:
            self.chain = list(self.CHAIN_STAGES)
            self.chain_index = self.CHAIN_STAGES.index(stage)
            self.chain_stage = stage
            self.chain_results = [tuple(item) for item in
                                  record.get("chain_results") or []]
        else:
            self.chain = None
            self.chain_stage = None
            self.chain_index = -1
        launch_args = args + ["--resume"]
        offset, launched = logic.log_size(run_dir), time.time()
        try:
            pid, command = self.launcher(study_path, run_dir, launch_args, self.runner)
        except Exception as exc:
            self.chain = None
            self.chain_stage = None
            self.state = "failed"
            self.status_label.setText("resume failed: %s: %s" % (type(exc).__name__, exc))
            self.failure_label.setText("resume failed: %s" % exc)
            return None
        self.pid = pid
        self.state = "running"
        self.completed = False
        self.completed_view = None
        self.resumed_record = record
        self._note_launch(stage, args, command, study_path, offset, launched)
        # T-252: Resume continues the overall bar of the stopped run.
        self._session_begin()
        saved = record.get("overall") or (logic.read_run_ui(run_dir) or {}).get("overall")
        if not self._overall_restore(saved, stage) or stage not in self.overall_plan["stages"]:
            stages = list(self.CHAIN_STAGES) if self.chain is not None else [stage]
            self._overall_begin(stages, record.get("settings") or self.settings())
            self._overall_update(stage)
        logic.write_run_ui(run_dir, self._run_ui_payload(
            pid, record.get("settings") or self.settings(), command, study_path,
            resumed=True, resumed_from=record.get("source")))
        text = "resuming %s in %s (pid %s)%s" % (
            stage, self._where(run_dir), pid, self._memory_suffix())
        target = self.resume_target_info
        if target and target.get("line"):
            # T-237: one line says why this stage (stepped back, or the
            # check could not decide).
            text = "%s%s%s" % (target["line"], logic.DOT + "pid %s" % pid,
                               self._memory_suffix())
            self._log_line(run_dir, target["line"])
        if self.ignored_note:
            text += logic.DOT + self.ignored_note
        self.status_label.setText(text)
        self.status_label.setToolTip("run folder: %s" % run_dir)
        self._log_memory(run_dir)
        if self.chain is not None:
            self.stage_label.setText(
                "Stage %d/%d: %s resumed (pid %s)"
                % (self.chain_index + 1, len(self.CHAIN_STAGES), stage, pid))
        self.timer.start()
        return pid

    def poll(self):
        """One 1 s status poll. T-228: a stage whose process is gone with any
        terminal state always gets a decision (advance the chain or finish);
        a chain that cannot decide is paused with a visible reason."""
        self._poll_decided = False
        self._poll_alive = False
        try:
            view = self._poll_once()
        except Exception as exc:
            LOG.exception("Run tab poll failed")
            # The stage's last known view (e.g. 'completed') names the state
            # the chain could not act on.
            view = dict(self.status_view or {"state": "unknown"},
                        error="poll failed: %s: %s" % (type(exc).__name__, exc))
        self._watch_chain(view)
        return view

    def _watch_chain(self, view):
        """Defence in depth (T-228): an active chain with no live stage
        process that made no decision for more than CHAIN_UNDECIDED_POLLS
        polls is paused, logged and shown; Resume stays usable."""
        if (self.chain is None or self.user_stopped or self._poll_alive
                or self._poll_decided):
            self.undecided_polls = 0
            return False
        self.undecided_polls += 1
        if self.undecided_polls <= CHAIN_UNDECIDED_POLLS:
            return False
        stage = self.chain_stage or (self.CHAIN_STAGES[self.chain_index]
                                     if 0 <= self.chain_index < len(self.CHAIN_STAGES)
                                     else "run")
        state = (view or {}).get("state") or "unknown"
        text = ("chain paused: could not decide next step after %s (state %s); "
                "press Resume to continue" % (stage, state))
        LOG.warning("Run tab %s; view=%s", text, (view or {}).get("text"))
        self.chain_results.append((stage, "paused", None, text))
        self.stage_label.setText(text)
        self.status_label.setText(text)
        self.failure_label.setText(text)
        self.chain = None
        self.chain_stage = None
        self.state = "paused"
        self.timer.stop()
        self.undecided_polls = 0
        self._run_ended("paused", stage)
        return True

    def _poll_once(self):
        if not self.workdir:
            return None
        if self.offload_run is not None and not (self.pid and logic.pid_alive(self.pid)):
            # T-240: the local poller ended (done, stopped, failed or killed).
            return self._offload_finished()
        if self.user_stopped and self.offload_run is not None:
            text = ("Stopping on %s: waiting for the remote job and its results "
                    "(pid %s)" % (self.offload_run.get("host"), self.pid))
            self.status_label.setText(text)
            return {"state": "stopping", "final": False, "text": text}
        if self.user_stopped:
            # T-223: after Stop nothing advances; stop polling once every
            # process is gone.
            alive = self._live_pids()
            text = self._stopped_text()
            if alive:
                text += " (waiting for pid %s)" % ", ".join(map(str, alive))
            else:
                self.timer.stop()
                self.state = "stopped"
            self.status_label.setText(text)
            return {"state": "stopped", "final": not alive, "text": text}
        run_dir = self._run_base()
        meta = (self._contained_meta(run_dir) or self._contained_meta(self.workdir)
                or {})
        pid = meta.get("pid") or self.pid
        alive = logic.pid_alive(pid) if pid else False
        payload = self.status_fn(run_dir, self.runner) if self.status_fn else None
        view = logic.status_view(payload or {}, self.workdir)
        self._poll_alive = bool(alive or logic.payload_alive(payload))
        # Previous artifacts were archived on Start, so no mtime filter is
        # needed (coarse filesystems made a time cutoff unreliable).
        since = None
        finished = logic.stage_finished(view["state"], alive, payload)
        if self.offload_run is not None:
            # T-240: the poller decides the end (offload.json), and the
            # mirrored remote stage names the stage shown.
            finished = False
            remote_stage = (payload or {}).get("stage")
            if remote_stage in ("pilot", "optimize", "convergence"):
                self.active_stage = remote_stage
        if finished:
            # T-157/T-158: the process is gone, so status.json may be a stale
            # preflight snapshot. Trust summary.json and the variant results
            # written by THIS run (older artifacts are filtered by token time).
            # T-228 (G-109): this includes state 'done' (T-226 progress file),
            # so a finished chain stage always reaches the decision below.
            final = logic.final_view(run_dir, payload, since=since)
            view = dict(view, state=final["state"], text=final["text"],
                        done=final["done"], total=final["total"],
                        failed=final["failed"], final=True,
                        wall_s=final.get("wall_s"), log=final.get("log"),
                        failure_code=final.get("failure_code"),
                        hint=final.get("hint"))
            counts = logic.stage_counts(payload)
            if counts:
                # T-226: this stage's own counts (progress file), never the
                # variant results of every run below the workdir.
                view.update(counts)
        stage = self.chain_stage or (self.chain[self.chain_index]
                                     if self.chain and self.chain_index >= 0 else None)
        if stage is None:
            stage = self.active_stage or self.settings().get("mode")
        if finished:
            # T-225: refused / result-less stages are never 'complete'.
            view = self._honest_view(stage, run_dir, view)
            view = dict(view, mesh_orders=final.get("mesh_orders"),
                        order_warning=final.get("order_warning") or "")
        else:
            orders = logic.order_view(payload=payload, results=[])
            view = dict(view, mesh_orders=orders,
                        order_warning=(orders or {}).get("warning") or "")
        self.show_order_warning(view.get("order_warning"))
        self.status_view = view
        finals = logic.TERMINAL_STATES
        if view.get("final") and view["state"] in finals:
            # T-158: a finished run keeps its result and the bar at 100% until
            # the next Start resets it.
            self.completed = view["state"] == "completed"
            self.completed_view = view
        if view.get("final") and view["state"] in finals:
            elapsed = view.get("wall_s")
        else:
            elapsed = (time.time() - float(self.started_epoch)) if self.started_epoch else None
        line = logic.status_line(stage, view, elapsed,
                                 chain=bool(self.chain), log=view.get("log"),
                                 folder=self._where())
        if not alive and not view.get("final"):
            line += " (process gone)"
        if self.offload_run is not None:
            line = self._offload_host_line(line)
        self.status_label.setText(line)
        self.status_label.setToolTip(
            "stage: %s\n%s\nlog: %s" % (stage or "single run",
                                         logic.doe_progress(payload, run_dir)["text"],
                                         run_dir / "run.log"))
        total = view["total"] or 0
        done = view["done"] or 0
        live = alive and not view.get("final") and not logic.is_terminal(view["state"])
        display = None
        if live:
            display = logic.progress_display(
                stage, payload, self.chain_index if self.chain is not None else None,
                len(self.CHAIN_STAGES) if self.chain is not None else None,
                elapsed)
        if display is not None and (payload or {}).get("progress") is None \
                and stage not in ("export", "report") and total:
            display = None  # legacy payload with counts: keep the plain bar
        if display is not None:
            if display["busy"]:
                self.progress.setRange(0, 0)
            else:
                self.progress.setRange(0, 100)
                self.progress.setValue(display["value"])
        else:
            self.progress.setRange(0, 100)
            if total:
                self.progress.setValue(100 if view.get("final") and view["state"] in
                                       ("completed", "failed") else int(100 * done / total))
            elif self.completed:
                self.progress.setValue(100)
        self.refresh_results()
        failures = view.get("failed") or 0
        rows = logic.failure_rows(run_dir) if failures else []
        if view.get("final") and view["state"] in ("refused", "failed") \
                and view.get("reason"):
            title, _hint = logic.failure_text(view.get("failure_code") or "X005")
            self.failure_label.setText("%s: %s" % (title, view["reason"]))
            self.failure_log.setPlainText(
                "stage: %s\nrun_dir: %s\nreason: %s\nlog: %s"
                % (stage, run_dir, view["reason"], run_dir / "run.log"))
        elif failures:
            if rows:
                detail = "; ".join("%s: %s" % (row["code"], row["message"])
                                   for row in rows[:6])
                if len(rows) > 6:
                    detail += " (+%d more)" % (len(rows) - 6)
                self.failure_label.setText("%d failed - %s" % (failures, detail))
                self.failure_log.setPlainText(
                    "\n".join("%s | %s" % (row["code"], row["message"])
                              for row in rows))
            else:
                code = (view.get("failure_code") or (payload or {}).get("failure_code")
                        or "unknown")
                title, hint = logic.failure_text(code)
                self.failure_label.setText("%s: %s" % (title, hint or ""))
        elif not view.get("final") or view["state"] == "completed":
            self.failure_label.setText("None")
        self._update_eta(meta)
        if display is not None:
            # T-226: the live line: stage, phase counts, workers, time left.
            self.doe_label.setText(display["label"])
            # T-233: which finished samples were reused and which ignored.
            self.doe_label.setToolTip(display.get("reuse") or "")
            if display.get("eta"):
                self._set_eta(display["eta"])
            elif stage in ("export", "report"):
                self._set_eta("Time remaining: n/a (%s has no sample "
                                       "count; elapsed %s)"
                                       % (stage, logic.format_duration(elapsed)))
        elif stage == "optimize":
            progress = logic.optimize_progress(payload, run_dir)
            text = progress["text"]
            if view.get("final"):
                # T-229: the finished optimize's own phase counts.
                text = logic.finished_phases_text(stage, payload) or text
                self.last_phase_text = text
            self.doe_label.setText(text)
            if not view.get("final") and not alive:
                self.status_label.setText(
                    "%s: %s" % (progress["text"],
                                logic.format_duration(elapsed)))
        elif stage in ("export", "report"):
            # T-229 (G-110): export/report have no samples; keep the last
            # sampling stage's final counts, or hide the line - never
            # 'DOE: not started' under a finished chain.
            self.doe_label.setText(self.last_phase_text or "")
        else:
            text = logic.doe_progress(payload, run_dir)["text"]
            if view.get("final"):
                text = logic.finished_phases_text(stage, payload) or text
                self.last_phase_text = text
            self.doe_label.setText(text)
        label_text = self.doe_label.text()
        self.doe_label.setVisible(bool(label_text) and (
            label_text != logic.DOE_NOT_STARTED or not view.get("final")))
        self.stage_label.setVisible(False)
        if not finished:
            # T-252 (F-09): the whole run's position (offload: offload.json).
            self._overall_poll(stage, payload)
        self._update_open_buttons()
        if (view.get("final") and view.get("state") == "completed"
                and stage == "pilot"):
            self._cache_pilot(view, run_dir)
            # T-164: re-apply the gate in the completion callback itself.
            self.refresh_gate_state()
        if finished:
            if self.state == "running" and view.get("state") == "completed":
                # T-253: a stage launched here and seen finishing live.
                self._record_stage_time(stage)
            # T-163: populate Results on the first pass, after the stage's
            # artifacts (optimization.json / export_manifest.json) landed.
            self.refresh_results()
            if self.chain is not None and self.chain_index >= 0:
                LOG.info("Run tab chain: stage %s finished in %s (%s, status %s)",
                         stage, run_dir, view.get("state"),
                         (payload or {}).get("state"))
                self._advance_chain(view)
            else:
                # T-252: only a run that was live ends here (later polls of a
                # finished run never notify again).
                ended = self.state in ("running", "reconnected")
                self.timer.stop()
                self.state = "finished"
                outcome = view.get("state")
                if ended:
                    self._run_ended("finished" if outcome == "completed" else
                                    "stopped" if outcome == "stopped" else "failed",
                                    stage)
            self._poll_decided = True
        return view

    def _honest_view(self, stage, run_dir, view):
        """Merge logic.stage_outcome() into a final view (T-225, G-107)."""
        if not stage or stage not in logic.MODES:
            return view
        try:
            outcome = logic.stage_outcome(stage, run_dir, self.workdir,
                                          since=self.stage_started,
                                          log_offset=self.stage_log_offset)
        except Exception as exc:  # pragma: no cover - defensive
            outcome = {"state": "failed", "reason": "outcome unreadable: %s" % exc,
                       "code": "X005"}
        self.stage_outcome = outcome
        view = dict(view)
        if outcome["state"] == "completed":
            view.pop("reason", None)
            if stage in ("optimize", "export", "report", "convergence") and \
                    view.get("state") not in ("completed", "failed"):
                view.update(state="completed", final=True,
                            text="%s complete: %s" % (stage, outcome["artifact"]))
            record = self.resumed_record
            if record and record.get("stage") == stage:
                # The resumed stage finished: its stop record is spent.
                logic.clear_stop_record(self.workdir)
                self.resumed_record = None
            return view
        if outcome.get("source") != "exit" and view.get("state") != "completed":
            # No explicit record and the view is already not 'complete'
            # (failed rows with their codes, or 'no result written'): keep it.
            return view
        view.update(state=outcome["state"], final=True, reason=outcome["reason"],
                    failure_code=outcome.get("code") or view.get("failure_code"),
                    text="%s %s: %s" % (stage, outcome["state"], logic.reason_text(
                        stage, outcome["state"], outcome["reason"])))
        return view

    def _advance_chain(self, view):
        """Record a finished chain stage and launch the next one (or stop)."""
        if self.user_stopped or self.chain is None:
            # A poll already in flight when Stop was pressed: never advance.
            return None
        stage = self.CHAIN_STAGES[self.chain_index]
        state = view.get("state")
        code = view.get("failure_code")
        threshold = logic.min_success_fraction(self.study())
        keep, verdict = logic.chain_verdict(view, threshold)
        self.chain_results.append((stage, state, code, verdict))
        if not keep:
            title, hint = logic.failure_text(code or "unknown")
            self.stage_label.setText("chain stopped at %s in %s: %s"
                                     % (stage, self._where(), verdict))
            self._set_banner("%s (%s)" % (verdict, title))
            self.failure_label.setText("%s: %s" % (title, view.get("reason")
                                                   or hint or ""))
            self.chain = None
            self.chain_stage = None
            self.timer.stop()
            self.state = "finished"
            self._run_ended("failed", stage)
            return None
        self.timer.stop()
        pid = self._launch_next_stage()
        if verdict != "ok":
            # Tolerated failure fraction: keep going, but say so (T-228: after
            # the launch, which clears the banner, so the warning stays).
            self._set_banner(
                "%s %s (min_success_fraction %.2f)" % (stage, verdict, threshold))
        return pid

    # ------------------------------------------------------ overall (T-252)
    def _remember_stage_time(self, stage, seconds, run_dir=None):
        """T-253: one measured stage time into the machine store and this
        action's run record (run_ui.json 'stage_times' and 'overall')."""
        try:
            row = stage_times.record(stage, seconds, study=self.study_path,
                                     run_dir=run_dir, token=self.run_token)
        except Exception as exc:  # measuring must never break a run
            LOG.info("Run tab: stage time not recorded (%s): %s", stage, exc)
            return None
        if not row:
            return None
        self.stage_times[stage] = row["seconds"]
        LOG.info("Run tab: %s took %s (recorded)", stage,
                 logic.format_duration(row["seconds"]))
        directory = Path(run_dir) if run_dir else self.run_dir
        try:
            meta = logic.read_run_ui(directory) if directory else None
            if isinstance(meta, dict):
                logic.write_run_ui(directory, dict(meta, stage_times=dict(self.stage_times),
                                                   overall=self.overall_record()))
        except Exception as exc:
            LOG.info("Run tab: run record not updated with %s time: %s", stage, exc)
        return row

    def _record_stage_time(self, stage, now=None):
        """Export/report wall time: launch to the poll that saw it complete."""
        if stage not in ("export", "report") or not self.stage_started:
            return None
        seconds = (time.time() if now is None else float(now)) - float(self.stage_started)
        return self._remember_stage_time(stage, seconds, self.run_dir)

    def _record_offload_times(self, record, folder):
        rows = []
        try:
            measured = stage_times.offload_times(record)
        except Exception:
            measured = {}
        for stage in ("setup", "fetch"):
            if stage in measured:
                rows.append(self._remember_stage_time(stage, measured[stage], folder))
        return rows

    def _per_sample_s(self, prior=None):
        """(seconds, source) of one sample for the overall weights: a passing
        pilot's wall time, else the mesh advisor's estimate, else None."""
        wall = None
        try:
            wall = logic.pilot_wall(self.workdir) if self.workdir else None
        except Exception:
            wall = None
        if wall:
            return float(wall), "pilot %s" % logic.format_duration(wall)
        estimate = prior
        if not estimate:
            try:
                estimate = mesh_advisor.run_time_estimate(self.study(), self.workdir)
            except Exception:
                estimate = None
        if estimate and estimate.get("time_per_run_s"):
            return float(estimate["time_per_run_s"]), (estimate.get("source")
                                                       or "mesh estimate")
        return None, "sample counts (no pilot or mesh estimate yet)"

    def overall_plan_for(self, stages, settings, offload=False):
        """overall.build_plan() for these stages and Run-tab settings."""
        settings = dict(settings or {})
        phases, prior = None, None
        if "optimize" in stages:
            try:
                phases, prior = self.phase_plan(self.study(), self.workdir, settings)
            except Exception as exc:  # weights fall back; never block a run
                LOG.info("Run tab: optimize phase plan unavailable: %s", exc)
        per, source = self._per_sample_s(prior)
        conv_s = conv_runs = None
        if "convergence" in stages and isinstance(self.converge_plan, dict):
            conv_s = self.converge_plan.get("total_s")
            levels = self.converge_plan.get("levels") or []
            conv_runs = 2 * len(levels) if levels else None
        try:
            # T-253: measured export/report/setup/fetch times (study median,
            # else machine median, else the fixed defaults).
            measured = stage_times.estimates(self.study_path)
        except Exception as exc:  # weights fall back; never block a run
            LOG.info("Run tab: measured stage times unavailable: %s", exc)
            measured = None
        return overall.build_plan(
            stages, samples=settings.get("samples") or 24,
            workers=settings.get("workers") or 1, per_sample_s=per, phases=phases,
            convergence_s=conv_s, convergence_runs=conv_runs, offload=offload,
            source=source, stage_s=measured)

    def _overall_begin(self, stages, settings, offload=False):
        try:
            plan = self.overall_plan_for(stages, settings, offload)
        except Exception as exc:
            LOG.warning("Run tab: overall plan failed (%s); counting samples", exc)
            plan = overall.build_plan(stages, settings.get("samples") or 24,
                                      settings.get("workers") or 1, offload=offload,
                                      source="sample counts")
        self.overall_plan = plan
        self.overall_last = 0.0
        self.overall_view = None
        self.stage_times = {}
        first = plan["stages"][0] if plan.get("stages") else None
        self._overall_update(first)
        return plan

    def _overall_restore(self, saved, stage=None):
        """Continue a saved overall plan (stop record / run_ui.json), or keep
        the current one; returns the plan or None."""
        saved = saved or {}
        plan = saved.get("plan") if isinstance(saved, dict) else None
        if overall.valid_plan(plan):
            self.overall_plan = plan
            self.overall_last = float(saved.get("last") or 0.0)
            if isinstance(saved.get("stage_times"), dict):
                self.stage_times = dict(saved["stage_times"])
        if not overall.valid_plan(self.overall_plan):
            return None
        if stage:
            self._overall_update(stage)
        return self.overall_plan

    def overall_record(self):
        """What is saved with the run: the plan and the last fraction."""
        if not overall.valid_plan(self.overall_plan):
            return None
        return {"plan": self.overall_plan, "last": round(self.overall_last, 4),
                "text": (self.overall_view or {}).get("text"),
                "stage_times": dict(self.stage_times or {})}

    def _overall_update(self, stage, payload=None, state="running"):
        """Show the overall bar for `stage` (live payload when running);
        state finished/stopped/failed/paused/refused ends the line."""
        plan = self.overall_plan
        if not overall.valid_plan(plan):
            self.overall_label.setVisible(False)
            self.overall_progress.setVisible(False)
            return None
        if state == "finished":
            pos = overall.position(plan, stage, finished=True)
        else:
            if stage not in plan["stages"]:
                # e.g. Stop before any stage report: keep the shown stage.
                stage = (self.overall_view or {}).get("stage")
                if stage not in plan["stages"]:
                    return self.overall_view
            stage_elapsed = (time.time() - float(self.stage_started)
                             if self.stage_started else None)
            pos = overall.position(plan, stage, payload, stage_elapsed)
        fraction = max(self.overall_last, float(pos["fraction"] or 0.0))
        pos = dict(pos, fraction=fraction)
        self.overall_last = fraction
        elapsed = (time.time() - float(self.started_epoch)) if self.started_epoch else None
        eta = overall.eta_seconds(plan, pos, payload, elapsed) if state == "running" \
            else None
        text = overall.overall_text(pos, eta, state)
        self.overall_progress.setRange(0, 1000)
        self.overall_progress.setValue(int(round(1000 * fraction)))
        self.overall_label.setText(text)
        measured = "; ".join("%s %s (%s)" % (overall.STAGE_LABELS.get(stage, stage),
                                             logic.format_duration(seconds),
                                             (plan.get("stage_sources") or {}).get(stage))
                             for stage, seconds in (plan.get("stage_s") or {}).items())
        self.overall_label.setToolTip("%s\nweights: %s (%s)%s" % (
            OVERALL_TIP, plan.get("basis"), plan.get("source") or "plan",
            ("\n" + measured) if measured and plan.get("basis") == "time" else ""))
        self.overall_label.setVisible(True)
        self.overall_progress.setVisible(True)
        self.overall_view = {"fraction": fraction, "text": text, "stage": pos.get("stage"),
                             "index": pos.get("index"), "count": pos.get("count"),
                             "eta_s": eta, "state": state}
        return self.overall_view

    def _overall_poll(self, stage, payload):
        """The live overall position during a poll (offload: from offload.json)."""
        if not overall.valid_plan(self.overall_plan):
            return None
        if self.offload_run is not None:
            record = offload_ssh.read_record(Path(self.offload_run.get("dir") or ".")) or {}
            name = overall.stage_of_record(record)
            remote = (payload or {}).get("stage")
            if name == "setup" and remote in ("pilot", "optimize", "convergence") \
                    and (payload or {}).get("progress"):
                name = remote
            return self._overall_update(name, payload)
        return self._overall_update(stage, payload)

    # ------------------------------------------------- notifications (T-252)
    def _load_notify_setting(self):
        try:
            return bool(optifem_settings.load().get("notify_runs", True))
        except Exception:
            return True

    def _save_notify_setting(self, checked=None):
        if self._building:
            return None
        try:
            return optifem_settings.save({"notify_runs": bool(self.notify_check.isChecked())})
        except OSError as exc:
            LOG.warning("Run tab: notify setting not saved: %s", exc)
            return None

    def _notify_status(self, text):
        """Fallback: the line only (no tray, no D-Bus)."""
        self.notify_label.setText("%s (no desktop notification service)" % text)
        self.notify_label.setVisible(True)

    def _session_begin(self):
        """A run launched from this FreeCAD session (Start, Resume, Run study
        to report); a reconnect does not count."""
        self.session_started = time.time()
        self.notified = set()

    def _notify(self, kind, stage=None, detail=None):
        """One desktop notification for this run (deduplicated); returns the
        Notifier entry, or None with the reason in last_notify_skip."""
        text = notify.message_text(kind, stage, detail)
        enabled = bool(self.notify_check.isChecked())
        allowed, reason = notify.should_notify(enabled, self.session_started)
        key = (self.session_started, kind, text)
        if not allowed or key in self.notified:
            self.last_notify_skip = reason if not allowed else "already notified"
            LOG.info("Run tab: no notification (%s): %s", self.last_notify_skip, text)
            return None
        self.notified.add(key)
        entry = self.notifier.notify(text, kind=kind)
        LOG.info("Run tab: notification via %s: %s (%s)", entry.get("route"), text,
                 entry.get("detail"))
        if entry.get("route") != "status":
            self.notify_label.setText("Notified: %s" % text)
            self.notify_label.setVisible(True)
        return entry

    def _finished_detail(self):
        try:
            return notify.results_bits(logic.load_optimization(self.workdir)
                                       if self.workdir else None)
        except Exception:
            return ""

    def _run_ended(self, kind, stage, overall_stage=None):
        """The end of a run started here: final overall line + notification.
        kind: finished | failed | refused | stopped | paused."""
        state = {"failed": "failed", "refused": "refused", "stopped": "stopped",
                 "paused": "paused", "finished": "finished"}[kind]
        self._overall_update(overall_stage or stage, state=state)
        self._save_overall()
        if kind == "finished":
            what = "full" if stage == "full" else stage
            return self._notify("finished", what, self._finished_detail())
        if kind == "stopped":
            return self._notify("stopped", stage)
        if kind == "paused":
            return self._notify("needs", stage, "run paused at %s" % stage)
        return self._notify("failed", stage)

    def _save_overall(self):
        """Keep the overall record in run_ui.json of the run folder."""
        record = self.overall_record()
        directory = self._run_base()
        if not record or not directory:
            return None
        meta = logic.read_run_ui(directory)
        if not isinstance(meta, dict):
            return None
        try:
            logic.write_run_ui(directory, dict(meta, overall=record))
        except OSError:
            return None
        return record

    # ---------------------------------------- Run study to report (T-252)
    def run_plan_summary(self):
        """The plan/cost summary the 'Run study to report' dialog shows:
        stages, mesh, samples, workers, memory guard decision, target and
        estimated time. Nothing is changed or launched."""
        settings = self.settings()
        study = self.study()
        stages = list(self.CHAIN_STAGES)
        target = self.offload_target()
        try:
            mesh = mesh_settings.effective_mesh(study)
            mesh_text = "%g mm, order %d" % (float(mesh["size"]), int(mesh["order"]))
        except Exception as exc:
            mesh_text = "unknown (%s)" % exc
        refuse = False
        if target == "ssh":
            host, remote = (self.offload_host_edit.text().strip(),
                            self.offload_dir_edit.text().strip())
            where = "SSH host %s:%s" % (host or "?", remote or "?")
            guard = ("checked on %s when the remote job starts (workers and threads "
                     "sized there); export and report run here" % (host or "the host"))
        else:
            where = "this computer"
            try:
                plan = self.memory_plan("optimize", int(settings.get("workers") or 1))
            except Exception as exc:
                plan = {"message": "memory check unavailable: %s" % exc}
            refuse = bool(plan.get("refuse"))
            guard = plan.get("message") or "admitted"
            if refuse:
                guard = "refuses: %s" % guard
            elif plan.get("reduced"):
                guard = "admits with %s worker(s): %s" % (plan.get("workers"), guard)
            elif not plan.get("message"):
                guard = "admitted"
        try:
            oplan = self.overall_plan_for(stages, settings, offload=(target == "ssh"))
        except Exception:
            oplan = None
        if oplan and oplan.get("total_s"):
            estimate = "%s (%s)" % (overall.hms(oplan["total_s"]), oplan.get("source"))
        else:
            estimate = "n/a (%s)" % ((oplan or {}).get("source")
                                     or "no pilot or mesh estimate yet")
        rows = [("Stages", " → ".join(overall.STAGE_LABELS.get(stage, stage) for stage in
                                            (oplan or {}).get("stages") or stages)),
                ("Mesh", mesh_text),
                ("Samples", "%d (selection %s, Pareto points %d)" % (
                    int(settings["samples"]), settings.get("selection"),
                    int(settings.get("min_pareto_points") or 0))),
                ("Workers", "%d × %d thread(s)" % (
                    int(settings["workers"]), int(settings.get("threads_per_worker") or 1))),
                ("Memory guard", guard),
                ("Runs on", where),
                ("Estimated time", estimate),
                ("Working folder", str(self.workdir or "not set"))]
        return {"rows": rows, "refuse": refuse, "guard": guard, "target": target,
                "estimate": estimate, "stages": (oplan or {}).get("stages") or stages,
                "plan": oplan, "settings": settings}

    def summary_text(self, summary):
        return "\n".join("%s: %s" % (name, value) for name, value in summary["rows"])

    def _confirm_run_to_report(self, summary):
        if self.report_confirm is not None:
            return bool(self.report_confirm(summary))
        QW = self.QtWidgets
        box = QW.QMessageBox(self.widget)
        box.setWindowTitle(RUN_TO_REPORT_TITLE)
        box.setIcon(QW.QMessageBox.Question)
        box.setText("Run the whole study: pilot → optimize → export → report?")
        box.setInformativeText(self.summary_text(summary))
        start = box.addButton("Start", QW.QMessageBox.AcceptRole)
        box.addButton(QW.QMessageBox.Cancel)
        box.setDefaultButton(start)
        box.exec()
        return box.clickedButton() is start

    def readiness_lines(self):
        """The existing actionable lines that keep 'Run study to report'
        from starting (empty when ready)."""
        lines = []
        if not self.study_path:
            lines.append("No study loaded - Create or open a study.")
            return lines
        live = logic.active_run(self.workdir) if self.workdir else None
        if live or (self.state == "running" and self.pid and logic.pid_alive(self.pid)) \
                or self.agent_job is not None:
            lines.append("A run is already active in %s (pid %s); stop it first."
                         % (self._where(), live or self.pid or "agent request"))
            return lines
        rows = self.refresh_preflight()
        for row in rows:
            if row.get("level") == "error":
                lines.append(row["text"] + (" - " + row["fix"] if row.get("fix") else ""))
        if self.dry_check.isChecked():
            lines.append("Dry run is on - clear Advanced > Dry run to run the study.")
        return lines

    def run_study_to_report(self):
        """T-252 (F-10): select Full chain, show the plan/cost summary, start
        after the operator confirms. Never bypasses the memory guard and never
        changes the study; returns {started, refused, summary, pid}."""
        self.follow_active_study()
        result = {"started": False, "refused": [], "summary": None, "pid": None,
                  "cancelled": False}
        lines = self.readiness_lines()
        if lines:
            text = "Run study to report refused: %s" % lines[0]
            if len(lines) > 1:
                text += " (+%d more)" % (len(lines) - 1)
            self.status_label.setText(logic.compact_reason(text))
            self.status_label.setToolTip("\n".join(lines))
            LOG.info("Run tab: %s", "; ".join(lines))
            result["refused"] = lines
            return result
        previous = self.chain_check.isChecked()
        if not previous:
            self.chain_check.setChecked(True)
        summary = self.run_plan_summary()
        self.last_report_summary = summary
        result["summary"] = summary
        if summary["refuse"]:
            text = "Run study to report refused (memory): %s" % summary["guard"]
            self.status_label.setText(logic.compact_reason(text))
            self.status_label.setToolTip(text)
            self.failure_label.setText(text)
            if not previous:
                self.chain_check.setChecked(False)
            result["refused"] = [text]
            return result
        if not self._confirm_run_to_report(summary):
            if not previous:
                self.chain_check.setChecked(False)
            self.status_label.setText("Run study to report cancelled")
            result["cancelled"] = True
            return result
        LOG.info("Run tab: Run study to report confirmed: %s",
                 "; ".join("%s %s" % row for row in summary["rows"]))
        pid = self.start()
        result["pid"] = pid
        result["started"] = bool(pid) or self.agent_job is not None
        return result

    def _update_eta(self, meta):
        settings = self.settings()
        self._set_eta(
            logic.eta_line(self.workdir, settings["samples"], settings["workers"],
                           run_dir=self._contained_run_dir(), token=self.run_token))

    def _update_open_buttons(self):
        run_dir = self._run_base()
        has_workdir = bool(run_dir and run_dir.is_dir())
        has_log = bool(has_workdir and (run_dir / "run.log").is_file())
        self.open_workdir_button.setEnabled(has_workdir)
        self.open_log_button.setEnabled(has_log)
        self.open_workdir_button.setToolTip(
            "Open the run directory" if has_workdir
            else "No run directory yet; Start a run first.")
        self.open_log_button.setToolTip(
            "Open the current run.log" if has_log
            else "No run.log yet; Start a run first.")
        self._update_folder_row()

    def copy_diagnostics(self):
        QW = self.QtWidgets
        command = " ".join(["runner/optifem-run", "run_study.py",
                            "--study", str(self.study_path or "<study>"),
                            "--workdir", str(self.workdir or "<workdir>"),
                            "--status", "--json"])
        text = ("OptiFEM run diagnostics\n"
                "command: %s\nstate: %s\npid: %s\nworkdir: %s\n"
                % (command, self.state, self.pid, self.workdir))
        try:
            QW.QApplication.clipboard().setText(text)
        except Exception:
            pass
        self.failure_log.setPlainText(text)
        return text


__all__ = ["Run", "_RunWidget"]
