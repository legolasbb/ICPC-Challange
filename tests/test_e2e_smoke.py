"""End-to-end offline smoke tests wiring controller, evaluator, fake `agy`, and workflow."""

import errno
import json
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from challenge_lab.control import Action, Command
from challenge_lab.demo import _submit_and_wait, run_e2e_demo
from challenge_lab.evaluation import ToyFixture
from challenge_lab.ipc import request
from challenge_lab.offline_workflow import OfflineWorkflow
from challenge_lab.store import Store


class EndToEndSmokeTests(unittest.TestCase):
    def require_named_socket(self, root: Path) -> None:
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.bind(str(root / "probe.sock"))
            except OSError as error:
                if sys.platform == "darwin" and error.errno in {errno.EACCES, errno.EPERM}:
                    self.skipTest("this macOS sandbox denies pathname Unix sockets")
                raise

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="lab-")))
        self.socket = self.root / "control.sock"
        self.state = self.root / "state"
        self.campaign = "toy"

    @contextmanager
    def serve(self):
        with subprocess.Popen(
            [
                sys.executable,
                "-m",
                "challenge_lab.cli",
                "serve",
                "--fake-workflow",
                "--campaign",
                self.campaign,
                "--socket",
                str(self.socket),
                "--state-dir",
                str(self.state),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        ) as process:
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        self.fail(process.stderr.read())
                    try:
                        if request(self.socket, operation="health")["live"]:
                            break
                    except (FileNotFoundError, ConnectionRefusedError):
                        time.sleep(0.02)
                else:
                    self.fail("controller socket did not become ready")
                yield
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        raise

    def status(self, *, until=None):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status = request(self.socket, operation="snapshot", campaign_id=self.campaign)
            if until is None or until(status):
                return status
            time.sleep(0.02)
        self.fail(f"controller state did not reach expected condition: {status}")

    def test_persistent_store_reopens_between_trials_without_resetting_workflow(self) -> None:
        campaign = self.campaign
        with Store(self.state) as store:
            outcomes = []
            workflow = OfflineWorkflow(store, campaign, on_step=outcomes.append)
            baseline = ToyFixture.BASELINE.source.source_hash
            workflow.tick()
            self.assertEqual(outcomes, [])
            store.submit(
                Command(
                    "resume",
                    campaign,
                    store.campaign(campaign)["revision"],
                    Action.SET_MODE,
                    {"mode": "autonomous"},
                ),
                "operator:test",
                store.clock.now() + timedelta(seconds=5),
            )
            self.assertEqual(workflow.workflow.step().reason, "regressed")
            self.assertEqual(store.campaign(campaign)["incumbent"], baseline)

        with Store(self.state) as store:
            workflow = OfflineWorkflow(store, campaign, on_step=outcomes.append)
            self.assertEqual(workflow.workflow.stalled_trials, 1)
            workflow.tick()
            self.assertEqual(outcomes[-1].status, "promoted")
            workflow.tick()
            self.assertEqual(outcomes[-1].reason, "call_budget_exhausted")
            self.assertEqual(
                store.campaign(campaign)["incumbent"], ToyFixture.CHALLENGER.source.source_hash
            )
            self.assertEqual(
                store.row(
                    "SELECT count(*) AS total FROM events WHERE action = 'baseline_established'"
                )["total"],
                1,
            )
            calls = [
                json.loads(line)["index"]
                for line in workflow.trace_path.read_text().splitlines()
                if '"inference"' in line
            ]
            self.assertEqual(calls, list(range(5)))

    def test_serve_resumes_supervised_promotes_and_exports_across_restart(self) -> None:
        self.require_named_socket(self.root)
        with self.serve():
            startup = self.status()
            self.assertEqual(startup["mode"], "paused")
            self.assertEqual(startup["usage"]["calls"], 0)
            self.assertEqual(
                startup["score_provenance"]["hash"], ToyFixture.BASELINE.source.source_hash
            )
            _submit_and_wait(self.socket, self.campaign, Action.SET_MODE, {"mode": "supervised"})
            blocked = self.status(
                until=lambda status: status["blocking_reason"] == "approval_required"
            )
            self.assertEqual(blocked["usage"]["calls"], 0)
            proposal = blocked["approvals"][0]

        with self.serve():
            self.assertEqual(self.status()["approvals"][0], proposal)
            _submit_and_wait(
                self.socket,
                self.campaign,
                Action.APPROVE,
                {"proposal_id": proposal["id"], "proposal_hash": proposal["hash"]},
            )
            finished = self.status(
                until=lambda status: status["blocking_reason"] == "call_budget_exhausted"
            )
            self.assertEqual(finished["usage"]["calls"], 5)
            self.assertEqual(
                finished["score_provenance"]["hash"], ToyFixture.CHALLENGER.source.source_hash
            )
            _submit_and_wait(self.socket, self.campaign, Action.SET_MODE, {"mode": "paused"})

        with self.serve():
            restarted = self.status()
            self.assertEqual(restarted["mode"], "paused")
            self.assertEqual(restarted["usage"]["calls"], 5)
            self.assertEqual(restarted["score_provenance"], finished["score_provenance"])
            output = self.root / "best"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "challenge_lab.cli",
                    "export",
                    "--campaign",
                    self.campaign,
                    "--socket",
                    str(self.socket),
                    "--output",
                    str(output),
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(
                (output / "source").read_bytes(), ToyFixture.CHALLENGER.source.contents
            )
            manifest = json.loads((output / "manifest.json").read_text())
            self.assertEqual(manifest["source_hash"], ToyFixture.CHALLENGER.source.source_hash)

    def test_wired_demo_promotes_challenger_stops_on_budget_and_exports_verified_best(self) -> None:
        self.require_named_socket(self.root)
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
        self.assertEqual(summary["steps"][2]["reason"], "call_budget_exhausted")

    def test_cli_demo_command_succeeds_offline(self) -> None:
        self.require_named_socket(self.root)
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
