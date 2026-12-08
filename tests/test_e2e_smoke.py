"""End-to-end offline smoke tests wiring controller, evaluator, fake `agy`, and workflow."""

import json
import subprocess
import sys
import unittest

from challenge_lab.demo import run_e2e_demo
from challenge_lab.evaluation import ToyFixture


class EndToEndSmokeTests(unittest.TestCase):
    def test_wired_demo_promotes_challenger_stops_on_budget_and_exports_verified_best(self) -> None:
        summary = run_e2e_demo()
        self.assertEqual(summary["startup_mode"], "paused")
        self.assertEqual(summary["final_mode"], "paused")
        self.assertEqual(summary["baseline_hash"], ToyFixture.BASELINE.source.source_hash)
        self.assertEqual(summary["promoted_hash"], ToyFixture.CHALLENGER.source.source_hash)
        self.assertGreater(summary["promoted_score"], summary["baseline_score"])
        self.assertTrue(summary["export_verified"])
        self.assertEqual(summary["export_source_hash"], ToyFixture.CHALLENGER.source.source_hash)
        self.assertEqual(summary["export_score"], summary["promoted_score"])
        self.assertEqual(summary["inference_calls"], 5)

        self.assertEqual(len(summary["steps"]), 3)
        self.assertEqual(summary["steps"][0]["status"], "kept_incumbent")
        self.assertEqual(summary["steps"][0]["reason"], "regressed")
        self.assertTrue(summary["steps"][0]["used_designer"])
        self.assertEqual(summary["steps"][1]["status"], "promoted")
        self.assertFalse(summary["steps"][1]["used_designer"])
        self.assertEqual(summary["steps"][2]["status"], "stopped")
        self.assertEqual(summary["steps"][2]["reason"], "budget_exhausted")

    def test_cli_demo_command_succeeds_offline(self) -> None:
        completed = subprocess.run(
            [sys.executable, "-m", "challenge_lab.cli", "demo"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["export_verified"])
        self.assertGreater(payload["promoted_score"], payload["baseline_score"])
