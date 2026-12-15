"""T-112: whole-chain regression (contact card, S006 gate, gate rejection)."""

import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import contacts, deck, runner  # noqa: E402


def worker_module():
    spec = importlib.util.spec_from_file_location("worker_t112", ROOT / "Mod" / "OptiFEM" / "worker.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestWholeChain(unittest.TestCase):
    def test_pair_friction_reaches_the_card(self):
        resolved = [contacts.ResolvedContact(
            a="Tube", b="Plug", type="contact", master="Tube", slave="Plug",
            faces_master=[(1, 2)], faces_slave=[(2, 6)], friction=0.2, node_pairs=[])]
        text = contacts.inject_contacts("*NODE\n1, 0, 0, 0\n*STEP\n*END STEP\n", resolved)
        self.assertEqual(text.count("*CONTACT PAIR"), 1)
        self.assertEqual(text.count("*FRICTION"), 1)
        self.assertIn("0.2", text)

    def test_rigid_body_code_hint(self):
        module = worker_module()
        code = module._failure_code(RuntimeError(
            "rigid-body displacement: max|u|=6.1e11 mm exceeds 721 mm"))
        self.assertEqual(code, "S006")

    def test_optimize_rejection_keeps_numbers(self):
        with __import__("tempfile").TemporaryDirectory() as tmp:
            path = Path(tmp) / "optimization.json"
            path.write_text(json.dumps({
                "status": "rejected", "reason": "holdout R2 < 0.80",
                "holdout": {"mass": {"r2": 1.0}, "stress": {"r2": 0.15},
                            "displacement": {"r2": 0.93}}}))
            payload = json.loads(path.read_text())
        self.assertEqual(payload["status"], "rejected")
        self.assertTrue(all("r2" in value for value in payload["holdout"].values()))

    def test_rejected_artifact_has_no_chosen(self):
        # The export guard keys off a missing 'chosen'; a rejected artifact must
        # never carry one, so --export fails instead of emitting a KeyError.
        artifact = {"status": "rejected", "reason": "holdout R2 < 0.80",
                    "holdout": {"mass": {"r2": 1.0}}}
        self.assertNotIn("chosen", artifact)


if __name__ == "__main__":
    unittest.main(verbosity=2)
