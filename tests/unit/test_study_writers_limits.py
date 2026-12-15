"""T-211 (G-063): no study writer may drop optimization.limits or selection.

The operator study ended up with "optimization": {} although the Constraints
tab had saved limits. Writers that cannot read the study on disk used to fall
back to rebuilding it from the form (empty_study -> optimization {}), the
legacy core.study.save dropped optimization.selection and couplings, and the
Constraints/Run-tab writers truncated the file in place.
"""

import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import apply_optimum  # noqa: E402
from OptiFEM.core import study as study_mod  # noqa: E402
from OptiFEM.gui import constraints_panel  # noqa: E402
from OptiFEM.gui import run_tab  # noqa: E402
from OptiFEM.ui import model  # noqa: E402

LIMITS = {"max_displacement_mm": 3.75, "max_stress_mpa": 22.5}


def operator_like_study():
    """Shape of the operator study: couplings null, an unknown key, no limits."""
    data = study_mod.empty_study("optifem-test-1", "test-1.FCStd")
    data["parameters"] = [
        {"id": "FuzzyTolerance", "type": "continuous", "unit": "mm",
         "fixed": True, "fixed_reason": "no range", "min": None, "max": None,
         "binding": {"kind": "property", "object": "Pad",
                     "property": "FuzzyTolerance"}},
        {"id": "Bamboo_OD", "label": "Bamboo_OD", "type": "continuous",
         "unit": "mm", "min": 45.0, "max": 90.0, "value": 60.0,
         "binding": {"kind": "property", "object": "Body",
                     "property": "Length"}},
    ]
    data["parts"] = [{"name": "Body", "material": "Bamboo_Moso"}]
    data["couplings"] = None
    data["x_operator_note"] = {"keep": True}
    data["optimization"] = {}
    return data


def opt(path):
    return json.loads(Path(path).read_text(encoding="utf-8")).get("optimization")


def canon(value):
    return json.dumps(value, sort_keys=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t211-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.path = self.tmp / "study.json"
        self.path.write_text(json.dumps(operator_like_study(), indent=2) + "\n",
                             encoding="utf-8")

    def form(self):
        """A rebuilt study (empty optimization) carrying the file's parameters."""
        form = study_mod.empty_study("optifem-test-1", "test-1.FCStd")
        form["parameters"] = json.loads(
            self.path.read_text(encoding="utf-8"))["parameters"]
        return form

    def study_tab_save(self):
        """The Study tab path: load into the controller, then Save study."""
        controller = model.StudyController()
        params = model.ParametersController()
        parts = model.PartsController()
        loads = model.LoadController()
        controller.load(str(self.path), params, parts, loads)
        return controller.save(str(self.path), params.to_study(),
                               parts.to_study(), loads.to_study())


class TestReproduction(Base):
    """Fail on the pre-T-211 code: the loss of limits/selection."""

    def _tear(self):
        # What an interrupted truncate-then-write (Path.write_text) leaves.
        data = self.path.read_bytes()
        self.path.write_bytes(data[:len(data) // 2])
        return self.path.read_bytes()

    def test_study_tab_save_never_rebuilds_over_an_unreadable_study(self):
        constraints_panel.write_limits(self.path, 3.75, 22.5)
        run_tab.write_selection(self.path, "direct")
        torn = self._tear()
        # StudyError is a ValueError; other suites may reload core.study.
        with self.assertRaisesRegex(ValueError, "cannot be read"):
            self.study_tab_save_on_torn()
        # The file is left as it was: never replaced by optimization {}.
        self.assertEqual(self.path.read_bytes(), torn)

    def study_tab_save_on_torn(self):
        controller = model.StudyController()
        controller.state = model.StudyState(name="optifem-test-1",
                                            base_document="test-1.FCStd",
                                            path=str(self.path))
        controller.save(str(self.path), [], [], [])

    def test_core_study_save_never_rebuilds_over_an_unreadable_study(self):
        constraints_panel.write_limits(self.path, 3.75, 22.5)
        torn = self._tear()
        # StudyError is a ValueError; other suites may reload core.study.
        with self.assertRaisesRegex(ValueError, "cannot be read"):
            study_mod.save(self.path, operator_like_study())
        self.assertEqual(self.path.read_bytes(), torn)

    def test_core_study_save_keeps_selection_couplings_and_unknown_keys(self):
        constraints_panel.write_limits(self.path, 3.75, 22.5)
        run_tab.write_selection(self.path, "direct")
        form = study_mod.empty_study("optifem-test-1", "test-1.FCStd")
        form["parameters"] = operator_like_study()["parameters"]
        study_mod.save(self.path, form)
        stored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(stored["optimization"].get("limits"), LIMITS)
        self.assertEqual(stored["optimization"].get("selection"), "direct")
        self.assertIn("couplings", stored)
        self.assertIsNone(stored["couplings"])
        self.assertEqual(stored.get("x_operator_note"), {"keep": True})

    def test_constraints_and_run_tab_writers_replace_atomically(self):
        for write in (lambda: constraints_panel.write_limits(self.path, 3.75, 22.5),
                      lambda: run_tab.write_selection(self.path, "direct")):
            with mock.patch("os.replace", wraps=os.replace) as replace:
                write()
            targets = [Path(call.args[1]) for call in replace.call_args_list]
            self.assertIn(self.path, targets)
        leftovers = [p.name for p in self.tmp.iterdir() if p.name != "study.json"]
        self.assertEqual(leftovers, [])

    def test_failed_selection_write_leaves_the_study_intact(self):
        constraints_panel.write_limits(self.path, 3.75, 22.5)
        before = self.path.read_bytes()
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                run_tab.write_selection(self.path, "direct")
        self.assertEqual(self.path.read_bytes(), before)


class TestRoundTripEveryWriter(Base):
    """(b) limits and selection stay byte-equal through every writer."""

    def test_round_trip(self):
        constraints_panel.write_limits(self.path, 3.75, 22.5)
        run_tab.write_selection(self.path, "direct")
        want_limits = canon(opt(self.path)["limits"])
        want_selection = opt(self.path)["selection"]

        def check(path, label):
            current = opt(path)
            self.assertEqual(canon(current.get("limits")), want_limits, label)
            self.assertEqual(current.get("selection"), want_selection, label)
            stored = json.loads(Path(path).read_text(encoding="utf-8"))
            self.assertIn("couplings", stored, label)
            self.assertIsNone(stored["couplings"], label)
            self.assertEqual(stored.get("x_operator_note"), {"keep": True}, label)

        check(self.path, "constraints + selection")
        self.study_tab_save()
        check(self.path, "Study tab save (save_merged)")
        study_mod.save(self.path, self.form())
        check(self.path, "core.study.save")
        run_tab.write_selection(self.path, "direct")
        check(self.path, "write_selection")
        constraints_panel.write_limits(self.path, 3.75, 22.5)
        check(self.path, "write_limits (same values)")
        derived = run_tab.write_strategy_study(
            json.loads(self.path.read_text(encoding="utf-8")), self.path, "tie")
        check(derived, "write_strategy_study (derived copy)")
        check(self.path, "master after write_strategy_study")
        optimization = {
            "schema": "optifem/optimization/v1", "status": "passed",
            "study": str(self.path),
            "chosen": {"id": "opt-1", "values": {"Bamboo_OD": 61.0}},
            "study_sha256": apply_optimum.sha256_file(self.path),
        }
        apply_optimum.apply(self.path, optimization,
                            appdata=self.tmp / "appdata",
                            backup_directory=self.tmp / "backups")
        check(self.path, "apply_optimum.apply")
        self.assertEqual(
            json.loads(self.path.read_text())["parameters"][1]["value"], 61.0)
        apply_optimum.restore(self.path, appdata=self.tmp / "appdata",
                              backup_directory=self.tmp / "backups")
        check(self.path, "apply_optimum.restore")
        self.study_tab_save()
        check(self.path, "Study tab save after restore")


class TestEmptyOptimizationThenConstraints(Base):
    """(c) optimization {} + Constraints save -> limits; Study save keeps them."""

    def test_constraints_then_study_save(self):
        self.assertEqual(opt(self.path), {})
        constraints_panel.write_limits(self.path, 3.75, 22.5)
        self.assertEqual(opt(self.path)["limits"], LIMITS)
        self.study_tab_save()
        self.assertEqual(opt(self.path)["limits"], LIMITS)
        study_mod.save(self.path, self.form())
        self.assertEqual(opt(self.path)["limits"], LIMITS)

    def test_fixed_parameters_stay_skipped(self):
        constraints_panel.write_limits(self.path, 3.75, 22.5)
        before = copy.deepcopy(
            json.loads(self.path.read_text())["parameters"][0])
        self.study_tab_save()
        after = json.loads(self.path.read_text())["parameters"][0]
        self.assertEqual(after, before)
        self.assertNotIn("value", after)


if __name__ == "__main__":
    unittest.main()
