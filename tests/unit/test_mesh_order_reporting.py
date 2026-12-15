"""T-230 (G-100): requested vs actual element order is never silent.

core.mesh records requested/actual order, fallback reason and every attempt;
the result -> summary -> --status progress -> results.csv -> report chain and
the Run tab helpers carry it; the Mesh panel hints at earlier order-2
fallbacks and at the order-2 + contacts limitation.
"""

import contextlib
import importlib.util
import io
import json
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

from OptiFEM.core import deck, mesh as mesh_mod, mesh_advisor, report  # noqa: E402
from OptiFEM.gui import run_tab  # noqa: E402

_spec = importlib.util.spec_from_file_location("run_study_t230", ROOT / "run_study.py")
run_study = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_study)

WARNING = ("order 2 requested; 1 of 2 samples ran order 1: high-order Jacobian")


def tiny_mesh():
    nodes = {i: deck.Node(i, float(i), 0.0, 0.0) for i in range(1, 5)}
    return deck.Mesh(nodes, {1: deck.Element(1, "C3D4", (1, 2, 3, 4))})


def result(actual, requested=2, reason=None, legacy=False):
    mesh = {"nodes": 10, "elements": 5, "mesh_order": actual,
            "fallback_reason": reason if reason is not None else
            ("high-order Jacobian" if actual != requested else "")}
    if not legacy:
        mesh["mesh_order_requested"] = requested
    return {"status": "ok", "mesh": mesh, "mesh_order": actual,
            "fallback_reason": mesh["fallback_reason"],
            "results": {"max_stress_mpa": 1.0, "max_displacement_mm": 0.1}}


class TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t230-order-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class FakeProc:
    returncode = 0
    stdout = ""
    stderr = ""


class TestMeshSingle(TempCase):
    def run_single(self, failures):
        calls = []

        def fake_run(command, cwd, **_kwargs):
            geo = Path(cwd) / command[1]
            calls.append(geo.read_text())
            (Path(cwd) / "Pad.msh").write_text("x")
            return FakeProc()

        checks = iter(failures)

        def fake_check(_mesh, _size=None):
            failure = next(checks)
            if failure:
                raise mesh_mod.MeshError(failure)

        part = mock.Mock()
        obj = mock.Mock()
        obj.Name = "Pad"
        with mock.patch.object(mesh_mod.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(mesh_mod, "parse_msh", return_value=tiny_mesh()), \
                mock.patch.object(mesh_mod, "check_quality", side_effect=fake_check):
            mesh_data, info = mesh_mod._mesh_single(part, "gmsh", obj, self.tmp, "Pad",
                                                    8.0, 2)
        return info, calls

    def test_order2_success_records_order_and_options(self):
        info, calls = self.run_single([None])
        self.assertEqual(info["order"], 2)
        self.assertEqual(info["fallback_reason"], "")
        self.assertIn("Mesh.ElementOrder = 2;", info["options"])
        self.assertIn("Mesh.HighOrderOptimize = 2;", info["options"])
        self.assertEqual(len(calls), 1)
        self.assertEqual([a["ok"] for a in info["attempts"]], [True])

    def test_order2_never_falls_back_to_order1(self):
        # T-246 (G-138) replaced the T-230 order-1 fallback: an inverted
        # curved part is re-meshed straight-sided at order 2 (the T-230
        # check_quality is not the order-2 gate any more).
        failure = "nonpositive high-order Jacobian in element 7 (C3D10), determinant -1"
        bad = {"elements": 1, "inverted": 1, "min_scaled_jacobian": -0.2,
               "worst_element": 7, "min_sicn": 0.5, "points": 15}
        good = dict(bad, inverted=0, min_scaled_jacobian=1.0)
        qualities = iter([bad, good])
        with mock.patch.object(mesh_mod, "c3d10_quality",
                               side_effect=lambda _mesh: next(qualities)):
            info, calls = self.run_single([failure, None])
        self.assertEqual(info["order"], 2)
        self.assertAlmostEqual(info["size"], 8.0)
        self.assertEqual(info["fallback_reason"], "")
        self.assertEqual(info["high_order"], "straight-sided")
        self.assertEqual(info["note"], mesh_mod.STRAIGHT_NOTE)
        self.assertEqual([(a["order"], a["ok"]) for a in info["attempts"]],
                         [(2, False), (2, True)])
        self.assertIn("C3D10 elements inverted", info["attempts"][0]["error"])
        self.assertEqual(len(calls), 2)
        self.assertIn("Mesh.SecondOrderLinear = 1;", calls[1])

    def test_aggregate_metadata_carries_requested_and_actual(self):
        ok = {"order": 2, "size": 8.0, "fallback_reason": "", "fallback_detail": "",
              "options": ["Mesh.ElementOrder = 2;"],
              "attempts": [{"order": 2, "size": 8.0, "options": [], "ok": True,
                            "error": ""}]}
        fell = {"order": 1, "size": 7.2, "fallback_reason": "high-order Jacobian",
                "fallback_detail": "det -1",
                "options": ["Mesh.ElementOrder = 1;"],
                "attempts": [{"order": 2, "size": 8.0, "options": [], "ok": False,
                              "error": "det -1"},
                             {"order": 1, "size": 7.2, "options": [], "ok": True,
                              "error": ""}]}
        report_ = mesh_mod._aggregate(tiny_mesh(), "out", {"A": ok, "B": fell}, 8.0, 2)
        meta = report_.result_metadata()
        self.assertEqual(meta["mesh_order"], 1)
        self.assertEqual(meta["mesh_order_requested"], 2)
        self.assertEqual(meta["fallback_reason"], "high-order Jacobian")
        self.assertEqual(meta["fallback_detail"], "B: det -1")
        self.assertEqual(meta["part_orders"], {"A": 2, "B": 1})
        self.assertEqual(meta["mesh_size_requested"], 8.0)
        self.assertEqual(meta["mesh_size"], 7.2)
        self.assertEqual(len(meta["mesh_attempts"]), 3)
        self.assertIn("order 2 requested; meshed order 1", report_.messages[0])


class TestOutcome(TempCase):
    def test_warning_text(self):
        outcome = mesh_advisor.order_outcome([result(2), result(1)])
        self.assertEqual(outcome["warning"], WARNING)
        self.assertEqual(outcome["by_order"], {"1": 1, "2": 1})
        self.assertEqual(outcome["requested"], 2)

    def test_no_warning_when_order_matches(self):
        outcome = mesh_advisor.order_outcome([result(2), result(2)])
        self.assertEqual(outcome["warning"], "")
        self.assertEqual(outcome["text"], "order 2 (2 samples)")

    def test_legacy_results_infer_the_request_from_the_reason(self):
        outcome = mesh_advisor.order_outcome([result(1, legacy=True),
                                              result(1, 1, "", legacy=True)])
        self.assertEqual(outcome["mismatched"], 1)
        self.assertIn("order 2 requested", outcome["warning"])

    def test_failed_results_are_ignored(self):
        self.assertIsNone(mesh_advisor.order_outcome([{"status": "failed"}]))

    def test_history_and_panel_warnings(self):
        variant = self.tmp / "history" / "x" / "variants" / "abc" / "run"
        variant.mkdir(parents=True)
        (variant / "result.json").write_text(json.dumps(result(1)))
        history = mesh_advisor.order_history(self.tmp)
        self.assertIn("order 2 requested; 1 of 1 samples ran order 1", history["warning"])
        rows = mesh_advisor.order_warnings({}, 1, history)
        self.assertEqual([row["key"] for row in rows], ["order2-history"])
        study = {"contacts": {"pairs": [{"a": "A", "b": "B"}]}}
        rows = mesh_advisor.order_warnings(study, 2, None)
        # T-231 (G-111): order 2 runs with contacts; the row is now the
        # memory hint, not a limitation.
        self.assertEqual([row["key"] for row in rows], ["order2-contacts-memory"])
        self.assertIn("available", rows[0]["text"])
        self.assertIn("memory-heavy", rows[0]["text"])
        self.assertNotIn("does not support", rows[0]["text"])
        self.assertNotIn("use order 1", rows[0]["text"])
        self.assertEqual(mesh_advisor.order_warnings(study, 1, None), [])

    def test_advice_lists_order_rows(self):
        study = {"parameters": [], "contacts": {"pairs": [{"a": "A", "b": "B"}]}}
        advice = mesh_advisor.advice(study, size=8.0, order=2, free_ram=8 * 1024 ** 3,
                                     total_ram=16 * 1024 ** 3)
        self.assertIn("order2-contacts-memory",
                      [row["key"] for row in advice["warnings"]])


class TestRunStudyChain(TempCase):
    def make_store(self):
        store = self.tmp / "run"
        hashes = []
        for index, payload in enumerate((result(2), result(1))):
            value = ("%016d" % index) + "ffff"
            hashes.append(value)
            run = store / "variants" / value[:16] / "run"
            run.mkdir(parents=True)
            (run / "result.json").write_text(json.dumps(payload))
        return store, hashes

    def test_status_orders_from_progress_items(self):
        store, hashes = self.make_store()
        outcome = run_study._orders_of([{"store": str(store), "hashes": hashes}])
        self.assertEqual(outcome["warning"], WARNING)

    def test_summary_orders_and_warning_print(self):
        store, _hashes = self.make_store()
        summary = {"variants": [{"result_path": str(path)} for path in
                                sorted(store.glob("variants/*/run/result.json"))]}
        outcome = run_study._summary_orders(summary)
        stream = io.StringIO()
        with contextlib.redirect_stderr(stream):
            run_study._warn_orders(outcome)
        self.assertIn("WARNING mesh: " + WARNING, stream.getvalue())

    def test_results_csv_columns_and_row(self):
        constraints = [{"name": "displacement", "unit": "mm", "limit": 1.0},
                       {"name": "stress", "unit": "MPa", "limit": 10.0}]
        dispatch = {"objectives": []}
        names = [c["name"] for c in run_study._export_columns({}, dispatch, constraints)]
        self.assertEqual(names[names.index("mesh_elements") + 1:names.index("fallback_reason")],
                         ["mesh_order_requested", "mesh_order"])
        row = {"values": {}, "result": result(1), "status": "done", "run_key": "k",
               "run_id": 1, "batch": "doe", "failure_code": None, "reason": None,
               "param_hash": "h", "wall_time": 1.0, "result_path": "r"}
        with mock.patch.object(run_study, "_mass_from_values", return_value=0.0):
            record = run_study._export_row({}, row, dispatch, constraints)
        self.assertEqual(record["mesh_order_requested"], 2)
        self.assertEqual(record["mesh_order"], 1)
        self.assertEqual(record["fallback_reason"], "high-order Jacobian")

    def test_report_mesh_section(self):
        rows = [{"status": "done", "mesh_order_requested": "2", "mesh_order": "2",
                 "fallback_reason": ""},
                {"status": "done", "mesh_order_requested": "2", "mesh_order": "1",
                 "fallback_reason": "high-order Jacobian"},
                {"status": "failed", "mesh_order": ""}]
        lines = report.mesh_order_lines(rows, {"mesh": {"size": 8, "order": 2},
                                               "mesh_source": "study"})
        text = " ".join(lines)
        self.assertIn("Study mesh: 8 mm, order 2", text)
        self.assertIn("requested: 2; actual: order 1 x 1, order 2 x 1", text)
        self.assertIn("WARNING: " + WARNING, text)
        ok = report.mesh_order_lines(rows[:1], {})
        self.assertIn("Every solved sample ran the requested order.", ok)


class TestRunPanelHelpers(TempCase):
    def test_final_view_carries_the_warning(self):
        for index, payload in enumerate((result(2), result(1))):
            run = self.tmp / "variants" / ("v%d" % index) / "run"
            run.mkdir(parents=True)
            (run / "result.json").write_text(json.dumps(payload))
        (self.tmp / "summary.json").write_text(json.dumps({"completed": 2, "samples": 2}))
        view = run_tab.final_view(self.tmp, {})
        self.assertEqual(view["state"], "completed")
        self.assertEqual(view["order_warning"], WARNING)
        self.assertIn("WARNING " + WARNING, view["text"])
        line = run_tab.status_line("pilot", view)
        self.assertIn("order 1/2 (2 requested)", line)

    def test_progress_line_shows_the_actual_order(self):
        orders = mesh_advisor.order_outcome([result(2), result(2)])
        payload = {"progress": {"total": 4, "done": 2, "workers": 2,
                                "phase": "campaign"}, "mesh_orders": orders}
        display = run_tab.progress_display("campaign", payload)
        self.assertIn("· order 2", display["label"])
        self.assertNotIn("requested", display["label"])
        payload["mesh_orders"] = mesh_advisor.order_outcome([result(2), result(1)])
        display = run_tab.progress_display("campaign", payload)
        self.assertIn("order 1/2 (2 requested)", display["label"])

    def test_order_view_prefers_the_payload(self):
        orders = mesh_advisor.order_outcome([result(1)])
        self.assertIs(run_tab.order_view(self.tmp, {"mesh_orders": orders}), orders)
        self.assertIsNone(run_tab.order_view(self.tmp, {}))


if __name__ == "__main__":
    unittest.main()
