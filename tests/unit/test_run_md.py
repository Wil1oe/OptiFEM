"""T-177: RUN.md must describe only supported, path-clean commands."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUN_MD = ROOT / "RUN.md"


def text():
    return RUN_MD.read_text(encoding="utf-8")


class TestRunMd(unittest.TestCase):
    def test_no_machine_paths(self):
        body = text()
        for literal in ("/" + "opt" + "/", "/" + "home" + "/",
                        "/" + "snap" + "/" + "freecad" + "/",
                        "/" + "usr/lib/" + "x86_64" + "-linux-gnu"):
            self.assertNotIn(literal, body)

    def test_no_timeout_or_env_wrappers(self):
        body = text()
        pattern = re.compile(r"(?m)(?:^|[;&|]\s*)(timeout|env)\s+")
        matches = pattern.findall(body)
        self.assertEqual(matches, [], "RUN.md must not use timeout or env wrappers")

    def test_every_stage_uses_the_right_launcher(self):
        body = text()
        self.assertGreaterEqual(body.count("./runner/optifem-run"), 3)
        self.assertIn("python3 run_study.py", body)
        self.assertIn("--study", body)
        self.assertIn("--workdir", body)
        self.assertIn("--export", body)
        self.assertIn("--report", body)

    def test_no_phase_token(self):
        self.assertNotIn("run" + "tab", text().lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
