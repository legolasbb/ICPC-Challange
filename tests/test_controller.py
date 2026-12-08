import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from challenge_lab.actions import apply_pending
from challenge_lab.clock import FixedClock
from challenge_lab.contracts import Role
from challenge_lab.control import Command, ControlError
from challenge_lab.read_model import page, snapshot
from challenge_lab.scheduler import Scheduler, _workspace_lock
from challenge_lab.store import Store, digest, json_text
from challenge_lab.synthetic_worker import PREPARED_INPUT, SOURCE_FORMAT, START_PROOF


def initialize(store: Store) -> str:
    store.create_campaign(
        "toy",
        spec_hash=digest("spec"),
        evaluation_hash=digest("evaluation"),
        deadline=store.clock.now() + timedelta(days=1),
        families=("parameters", "other"),
        synthetic=True,
        baseline=json_text({"format": SOURCE_FORMAT, "score": 0}).encode(),
    )
    return store.campaign("toy")["incumbent"]


class ControllerTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp) / "state"
        self.store = Store(self.root)
        self.addCleanup(self.close_store)
        self.baseline = initialize(self.store)
        self.scheduler = Scheduler(self.store)

    def close_store(self) -> None:
        if self.scheduler.running is not None:
            self.scheduler.stopping = True
            self.wait_until(lambda: self.scheduler.running is None)
        self.store.close()

    def reopen(self) -> None:
        self.store.close()
        self.store = Store(self.root)
        self.scheduler = Scheduler(self.store)

    def command(self, action, payload, *, revision=None, request_id=None) -> Command:
        values = {
            "version": 1,
            "request_id": request_id or uuid4().hex,
            "campaign_id": "toy",
            "expected_revision": (
                self.store.campaign("toy")["revision"] if revision is None else revision
            ),
            "action": action,
            "payload": payload,
        }
        return Command.from_mapping(values)

    def receive(self, command, actor="operator:fixture"):
        return self.store.submit(command, actor, self.store.clock.now() + timedelta(seconds=5))

    def apply(self, action, payload, *, state="applied", reason=None):
        command = self.command(action, payload)
        self.assertEqual(self.receive(command)["state"], "accepted")
        apply_pending(self.store)
        result = self.store.receipt("toy", command.request_id)
        self.assertEqual((result["state"], result["reason"]), (state, reason), result)
        return result.get("result")

    def enqueue(self, name, *, family="parameters", parent=None, **configuration) -> str:
        result = self.apply(
            "enqueue_experiment",
            {
                "parent_hash": parent or self.baseline,
                "family_id": family,
                "hypothesis": name,
                "configuration": configuration,
            },
        )
        return result["job_id"]

    def job(self, job_id):
        return self.store.row("SELECT * FROM jobs WHERE id = ?", job_id)

    def approve(self, job_id, action="approve"):
        approval = self.store.row("SELECT hash FROM approvals WHERE id = ?", job_id)
        return self.apply(action, {"proposal_id": job_id, "proposal_hash": approval["hash"]})

    def wait_until(self, predicate, *, tick=True, seconds=4):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate():
                return
            if tick:
                self.scheduler.tick()
            time.sleep(0.02)
        self.fail("controller did not reach expected state")

    def test_receipt_replay_precedes_revision_and_concurrent_acceptance_rechecks_state(self):
        first = self.command("set_mode", {"mode": "manual"})
        second = self.command("set_mode", {"mode": "supervised"})
        original = self.receive(first)
        self.assertEqual(self.receive(second)["state"], "accepted")
        apply_pending(self.store)
        self.assertEqual(self.receive(first), original)
        self.assertEqual(self.store.receipt("toy", first.request_id)["state"], "applied")
        stale = self.store.receipt("toy", second.request_id)
        self.assertEqual(
            (stale["state"], stale["reason"], stale["revision"]), ("rejected", "stale_revision", 1)
        )
        self.assertEqual(
            self.receive(self.command("drain", {}, revision=0))["reason"], "stale_revision"
        )
        different = self.command("set_mode", {"mode": "paused"}, request_id=first.request_id)
        with self.assertRaisesRegex(ControlError, "already bound"):
            self.receive(different)
        with self.assertRaisesRegex(ControlError, "already bound"):
            self.receive(first, "operator:different")
        self.reopen()
        self.assertEqual(self.receive(first), original)

    def test_supervisor_excludes_a_writer_in_another_process(self):
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from pathlib import Path; from challenge_lab.store import Store; "
                "Store(Path(sys.argv[1])).close()",
                str(self.root),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        self.assertNotEqual(probe.returncode, 0)
        self.assertIn("another supervisor owns this state", probe.stderr)
        self.assertEqual(self.store.row("PRAGMA journal_mode")[0], "wal")
        self.assertEqual(self.store.row("PRAGMA synchronous")[0], 2)
        self.assertEqual(self.store.row("PRAGMA foreign_keys")[0], 1)

    def test_manual_approval_binds_exact_work_and_is_consumed_once(self):
        wanted = self.enqueue("approved", parameters={"score": 7})
        other = self.enqueue("unapproved", parameters={"score": 99})
        self.apply("set_mode", {"mode": "manual"})
        self.scheduler.tick()
        self.assertIsNone(self.scheduler.active_job())
        self.apply(
            "approve",
            {"proposal_id": wanted, "proposal_hash": digest("wrong")},
            state="rejected",
            reason="proposal_conflict",
        )
        self.approve(wanted)
        self.wait_until(lambda: self.job(wanted)["state"] == "completed")
        self.assertEqual(self.job(other)["state"], "queued")
        approval = self.store.row("SELECT * FROM approvals WHERE id = ?", wanted)
        self.assertEqual(approval["state"], "consumed")
        self.apply(
            "approve",
            {"proposal_id": wanted, "proposal_hash": approval["hash"]},
            state="rejected",
            reason="proposal_closed",
        )
        self.assertEqual(self.store.row("SELECT count(*) FROM attempts")[0], 1)

    def test_pause_finishes_active_job_and_leaves_queue_until_explicit_resume(self):
        first = self.enqueue("run first", priority=90, parameters={"delay_ms": 180, "score": 5})
        second = self.enqueue("run second", priority=20, parameters={"score": 9})
        self.apply("set_mode", {"mode": "autonomous"})
        self.scheduler.tick()
        self.assertEqual(self.scheduler.active_job()["id"], first)
        self.apply("set_mode", {"mode": "paused"})
        self.wait_until(lambda: self.job(first)["state"] == "completed")
        for _ in range(3):
            self.scheduler.tick()
        self.assertEqual(self.job(second)["state"], "queued")
        self.apply("set_mode", {"mode": "autonomous"})
        self.wait_until(lambda: self.job(second)["state"] == "completed")

    def test_timeout_removes_worker_and_retry_is_a_new_linked_attempt(self):
        original = self.enqueue("slow trial", timeout_seconds=1, parameters={"delay_ms": 4500})
        self.apply("set_mode", {"mode": "autonomous"})
        self.scheduler.tick()
        pid = self.scheduler.running.process.pid
        self.wait_until(lambda: self.job(original)["state"] == "timed_out")
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertIsNone(self.job(original)["lease_expiry"])
        retry = self.apply("retry", {"job_id": original})["job_id"]
        self.assertNotEqual(retry, original)
        self.assertEqual(self.job(retry)["parent_job_id"], original)
        self.apply("cancel", {"job_id": retry})
        self.assertEqual(self.job(retry)["state"], "cancelled")

    def crash_supervisor(self, code, exit_code):
        self.store.close()
        try:
            process = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import os, sys, time\n"
                    "from pathlib import Path\n"
                    "from challenge_lab.store import Store\n"
                    "from challenge_lab.scheduler import Scheduler\n"
                    "store = Store(Path(sys.argv[1]))\n"
                    "scheduler = Scheduler(store)\n" + code,
                    str(self.root),
                ],
                capture_output=True,
                timeout=5,
                text=True,
                check=False,
            )
        finally:
            self.store = Store(self.root)
            self.scheduler = Scheduler(self.store)
        self.assertEqual(process.returncode, exit_code, process.stderr)

    def test_restart_after_claim_recovers_same_attempt_before_launch(self):
        job_id = self.enqueue("recover claim", timeout_seconds=5, parameters={"score": 11})
        self.approve(job_id)
        self.apply("set_mode", {"mode": "autonomous"})
        self.crash_supervisor("assert scheduler._claim() is not None\nos._exit(71)", 71)
        attempt = self.store.row("SELECT * FROM attempts WHERE job_id = ?", job_id)
        self.assertEqual(self.job(job_id)["state"], "running")
        self.apply("set_mode", {"mode": "benchmark_only"})
        self.apply(
            "update_limits",
            {
                "max_trials": 1,
                "max_wall_seconds": 4,
                "job_timeout_seconds": 4,
                "max_output_bytes": 384,
            },
        )
        self.wait_until(lambda: self.job(job_id)["state"] == "completed")
        (recovered,) = self.store.db.execute("SELECT * FROM attempts").fetchall()
        self.assertEqual(recovered["id"], attempt["id"])
        self.assertEqual(recovered["timeout_seconds"], 4)
        self.assertEqual(recovered["reserved_wall_seconds"], 4)
        self.assertEqual(recovered["output_limit"], 384)

    def test_restart_rechecks_pending_modes_before_launching_unapproved_claims(self):
        for mode in ("manual", "supervised", "benchmark_only"):
            with self.subTest(mode=mode):
                job_id = self.enqueue(f"unapproved after transition to {mode}")
                self.apply("set_mode", {"mode": "autonomous"})
                self.crash_supervisor("assert scheduler._claim() is not None\nos._exit(71)", 71)
                command = self.command("set_mode", {"mode": mode})
                self.assertEqual(self.receive(command)["state"], "accepted")
                self.scheduler.tick()
                job = self.job(job_id)
                self.assertEqual((job["state"], job["reason"]), ("failed", "approval_required"))
                self.assertIsNone(self.scheduler.running)
                attempt = self.store.row("SELECT * FROM attempts WHERE job_id = ?", job_id)
                self.assertFalse(
                    (self.store.workspaces / attempt["workspace"] / PREPARED_INPUT).exists()
                )
                self.assertEqual(attempt["usage_status"], "not_launched")
        self.assertEqual(self.scheduler.usage("toy")["trials"], 0)
        self.assertEqual(self.store.campaign("toy")["incumbent"], self.baseline)

    def test_restart_rechecks_lower_campaign_budgets_before_launch(self):
        for limits, reason in (
            ({"max_trials": 0}, "trial_budget_exhausted"),
            ({"max_trials": 1, "max_wall_seconds": 1}, "time_budget_exhausted"),
        ):
            with self.subTest(reason=reason):
                self.apply("update_limits", {"max_trials": 1})
                job_id = self.enqueue(reason, timeout_seconds=3)
                self.apply("set_mode", {"mode": "autonomous"})
                self.crash_supervisor("assert scheduler._claim() is not None\nos._exit(71)", 71)
                self.apply("update_limits", limits)
                self.scheduler.tick()
                job = self.job(job_id)
                self.assertEqual((job["state"], job["reason"]), ("failed", reason))
                self.assertIsNone(self.scheduler.running)
        self.assertEqual(self.scheduler.usage("toy")["reserved_wall_seconds"], 0)

    def test_upgrade_from_v1_clears_family_establishment_from_legacy_nonstarts(self):
        self.check_upgrade_for_legacy_nonstarts(1)

    def test_upgrade_from_v2_clears_family_establishment_from_legacy_nonstarts(self):
        self.check_upgrade_for_legacy_nonstarts(2)

    def check_upgrade_for_legacy_nonstarts(self, schema_version):
        established = self.enqueue(
            "prior launch", family="other", timeout_seconds=2, parameters={"score": 2}
        )
        self.apply("set_mode", {"mode": "autonomous"})
        self.wait_until(lambda: self.job(established)["state"] == "completed")
        legacy_attempts = {}
        for family, exit_class, state, reason in (
            ("parameters", "launch_gate_changed", "failed", "launch_gate_changed"),
            ("parameters", "shutdown_before_launch", "cancelled", "cancelled"),
            ("parameters", "launch_failed", "failed", "launch_failed"),
            ("other", "launch_failed", "failed", "launch_failed"),
        ):
            job_id = self.enqueue(f"{family} {exit_class}", family=family, timeout_seconds=7)
            self.assertEqual(self.scheduler._claim()["job_id"], job_id)
            legacy_attempts[job_id] = (family, exit_class)
            # The original controller established families even when launch never happened.
            already_repaired = schema_version == 2 and exit_class == "launch_gate_changed"
            usage_status = "not_launched" if already_repaired else "local"
            with self.store.write():
                self.store.db.execute(
                    "UPDATE jobs SET state = ?, reason = ?, lease_expiry = NULL WHERE id = ?",
                    (state, reason, job_id),
                )
                self.store.db.execute(
                    "UPDATE attempts SET finished_at = ?, exit_class = ?, usage_status = ? "
                    "WHERE job_id = ?",
                    (self.store.now(), exit_class, usage_status, job_id),
                )
        with self.store.write():
            self.store.db.execute(f"PRAGMA user_version = {schema_version}")
            self.store.db.execute("UPDATE families SET established = 1 WHERE id = 'parameters'")
        self.reopen()
        for job_id, (family, exit_class) in legacy_attempts.items():
            with self.subTest(family=family, exit_class=exit_class):
                self.assertEqual(
                    self.store.row("SELECT usage_status FROM attempts WHERE job_id = ?", job_id)[0],
                    "not_launched",
                )
        usage = self.scheduler.usage("toy")
        self.assertEqual((usage["trials"], usage["reserved_wall_seconds"]), (1, 2))
        self.apply("set_mode", {"mode": "supervised"})
        parent = self.store.campaign("toy")["incumbent"]
        followup = self.enqueue("unapproved work from unused family", parent=parent, priority=90)
        eligible = self.enqueue("established family followup", family="other", parent=parent)
        self.wait_until(lambda: self.job(eligible)["state"] == "completed")
        self.assertEqual(self.job(followup)["state"], "queued")
        _, reason = self.scheduler.next_work(self.store.campaign("toy"))
        self.assertEqual(reason, "approval_required")
        self.approve(followup)
        self.wait_until(lambda: self.job(followup)["state"] == "completed")

    def test_killed_after_packet_persistence_recovers_same_unstarted_trial(self):
        self.apply("update_limits", {"max_trials": 1})
        job_id = self.enqueue("recover prepared trial", parameters={"score": 11})
        self.approve(job_id)
        self.apply("set_mode", {"mode": "autonomous"})
        self.crash_supervisor(
            "from signal import SIGKILL\n"
            "from challenge_lab.scheduler import subprocess\n"
            "from challenge_lab.synthetic_worker import PREPARED_INPUT\n"
            "def kill_before_spawn(*args, cwd, **kwargs):\n"
            "    assert (cwd / PREPARED_INPUT).is_file()\n"
            "    os.kill(os.getpid(), SIGKILL)\n"
            "subprocess.Popen = kill_before_spawn\n"
            "scheduler.tick()\n",
            -signal.SIGKILL,
        )
        attempt = self.store.row("SELECT * FROM attempts WHERE job_id = ?", job_id)
        workspace = self.store.workspaces / attempt["workspace"]
        self.assertTrue((workspace / PREPARED_INPUT).is_file())
        self.assertFalse((workspace / START_PROOF).exists())
        self.apply("set_mode", {"mode": "benchmark_only"})
        self.wait_until(lambda: self.job(job_id)["state"] == "completed")
        self.assertEqual(self.store.row("SELECT id FROM attempts")[0], attempt["id"])
        self.assertEqual(self.scheduler.usage("toy")["trials"], 1)
        self.assertEqual(self.store.row("SELECT count(*) FROM trials")[0], 1)

    def test_killed_after_worker_start_preserves_usage_without_relaunch(self):
        job_id = self.enqueue("recover failed started trial", parameters={"fail": True})
        self.apply("set_mode", {"mode": "autonomous"})
        self.crash_supervisor(
            "from signal import SIGKILL\n"
            "from challenge_lab.synthetic_worker import START_PROOF\n"
            "scheduler.tick()\n"
            "assert scheduler.running.process.wait(timeout=3) == 1\n"
            "attempt = store.row('SELECT workspace FROM attempts')\n"
            "assert (store.workspaces / attempt[0] / START_PROOF).is_file()\n"
            "os.kill(os.getpid(), SIGKILL)\n",
            -signal.SIGKILL,
        )
        with patch("challenge_lab.scheduler.subprocess.Popen", side_effect=AssertionError):
            self.scheduler.tick()
        job = self.job(job_id)
        self.assertEqual((job["state"], job["reason"]), ("failed", "interrupted_or_invalid_output"))
        self.assertEqual(self.scheduler.usage("toy")["trials"], 1)

    def test_legacy_proofless_output_requires_open_lease_after_workspace_lock(self):
        for crosses_expiry in (True, False):
            with self.subTest(crosses_expiry=crosses_expiry):
                job_id = self.enqueue(f"legacy packet {crosses_expiry}")
                self.apply("set_mode", {"mode": "autonomous"})
                attempt = self.scheduler._claim()
                job = self.job(job_id)
                lease_end = datetime.fromisoformat(job["lease_expiry"])
                workspace = self.store.workspaces / attempt["workspace"]
                workspace.mkdir(mode=0o700)
                (workspace / "input.json").write_text('{"timeout_seconds": 10}', encoding="ascii")
                self.store.clock = FixedClock(lease_end - timedelta(microseconds=1))

                @contextmanager
                def lock_after_output(path):
                    if crosses_expiry:
                        self.store.clock = FixedClock(lease_end)
                    source = {"format": SOURCE_FORMAT, "score": 11, "input_hash": job["input_hash"]}
                    (workspace / "completed.json").write_text(
                        json_text({"attempt_id": attempt["id"], "source": source}), encoding="ascii"
                    )
                    with _workspace_lock(path) as lock:
                        yield lock

                with patch("challenge_lab.scheduler._workspace_lock", lock_after_output):
                    self.scheduler.tick()
                self.assertEqual(
                    self.job(job_id)["state"], "timed_out" if crosses_expiry else "completed"
                )
                self.assertEqual(
                    self.store.row("SELECT count(*) FROM trials")[0], int(not crosses_expiry)
                )

    def test_legacy_ambiguous_packet_keeps_reservation_without_relaunch(self):
        job_id = self.enqueue("legacy packet without completion")
        self.apply("set_mode", {"mode": "autonomous"})
        attempt = self.scheduler._claim()
        workspace = self.store.workspaces / attempt["workspace"]
        workspace.mkdir(mode=0o700)
        (workspace / "input.json").write_text('{"timeout_seconds": 10}', encoding="ascii")
        self.reopen()
        with patch("challenge_lab.scheduler.subprocess.Popen", side_effect=AssertionError):
            self.scheduler.tick()
        job = self.job(job_id)
        self.assertEqual((job["state"], job["reason"]), ("failed", "interrupted_or_invalid_output"))
        self.assertEqual(self.scheduler.usage("toy")["trials"], 1)

    def test_restart_does_not_duplicate_a_live_orphan(self):
        job_id = self.enqueue("recover orphan", parameters={"delay_ms": 400, "score": 13})
        self.apply("set_mode", {"mode": "autonomous"})
        self.crash_supervisor(
            "scheduler.tick()\nassert scheduler.running is not None\nos._exit(72)", 72
        )
        self.assertEqual(self.job(job_id)["state"], "running")
        self.wait_until(lambda: self.job(job_id)["state"] == "completed")
        self.assertEqual(self.store.row("SELECT count(*) FROM attempts")[0], 1)
        self.assertEqual(
            snapshot(self.store, self.scheduler, "toy")["score_provenance"]["raw_score"], 13
        )

    def test_restart_after_worker_exits_rejects_late_work_and_recovers_on_time_results(self):
        for delay_ms, expected in ((1400, "timed_out"), (0, "completed")):
            with self.subTest(delay_ms=delay_ms):
                job_id = self.enqueue(
                    f"work without a supervisor during lease, delay {delay_ms}",
                    timeout_seconds=1,
                    parameters={"delay_ms": delay_ms, "score": 11},
                )
                self.apply("set_mode", {"mode": "autonomous"})
                self.crash_supervisor(
                    "scheduler.tick()\nassert scheduler.running is not None\nos._exit(72)",
                    72,
                )
                attempt = self.store.row("SELECT * FROM attempts WHERE job_id = ?", job_id)
                workspace = self.store.workspaces / attempt["workspace"]

                def orphan_exited():
                    with _workspace_lock(workspace) as lock:
                        return lock is not None

                self.wait_until(orphan_exited, tick=False)
                lease_end = datetime.fromisoformat(self.job(job_id)["lease_expiry"])
                self.store.clock = FixedClock(max(lease_end, self.store.clock.now()))
                self.scheduler.tick()
                self.assertEqual(self.job(job_id)["state"], expected)
                score = snapshot(self.store, self.scheduler, "toy")["score_provenance"]["raw_score"]
                self.assertEqual(score, 0 if delay_ms else 11)
                self.assertEqual(
                    self.store.row("SELECT count(*) FROM trials")[0], int(not delay_ms)
                )

    def test_restart_after_artifact_persistence_and_atomic_promotion(self):
        job_id = self.enqueue("recover artifact", parameters={"score": 11})
        self.apply("set_mode", {"mode": "autonomous"})
        self.crash_supervisor(
            "scheduler._complete = lambda *_: os._exit(73)\n"
            "while True:\n"
            "    scheduler.tick()\n"
            "    time.sleep(0.02)\n",
            73,
        )
        attempt = self.store.row("SELECT * FROM attempts WHERE job_id = ?", job_id)
        blobs = set(self.store.artifacts.root.iterdir()) - {
            self.store.artifacts.root / self.baseline
        }
        self.assertEqual(len(blobs), 1)
        output_hash = blobs.pop().name
        self.assertEqual(self.store.campaign("toy")["incumbent"], self.baseline)
        self.assertIsNone(self.store.row("SELECT hash FROM artifacts WHERE hash = ?", output_hash))
        self.crash_supervisor(
            "original_event = store.event\n"
            "def crash_on_promotion(campaign_id, action, **kwargs):\n"
            "    if action == 'candidate_promoted':\n"
            "        os._exit(74)\n"
            "    original_event(campaign_id, action, **kwargs)\n"
            "store.event = crash_on_promotion\n"
            "scheduler.tick()\n",
            74,
        )
        self.assertEqual(self.store.campaign("toy")["incumbent"], self.baseline)
        self.assertEqual(self.job(job_id)["state"], "running")
        self.assertEqual(self.store.row("SELECT count(*) FROM trials")[0], 0)
        self.scheduler.tick()
        self.assertEqual(self.store.campaign("toy")["incumbent"], output_hash)
        self.assertEqual(self.store.row("SELECT id FROM attempts")[0], attempt["id"])
        self.assertEqual(self.store.row("SELECT count(*) FROM attempts")[0], 1)
        self.assertEqual(self.store.row("SELECT count(*) FROM trials")[0], 1)
        self.assertEqual(
            self.store.row("SELECT count(*) FROM events WHERE action = 'candidate_promoted'")[0],
            1,
        )

    def test_stale_parent_keeps_original_decision_and_requeues_comparison(self):
        first = self.enqueue("first winner", priority=90, parameters={"score": 5})
        second = self.enqueue("stale comparison", parameters={"score": 9})
        self.apply("set_mode", {"mode": "autonomous"})
        self.wait_until(lambda: self.job(second)["state"] == "completed")
        self.assertEqual(self.job(first)["reason"], "promoted")
        self.assertEqual(self.job(second)["reason"], "stale_parent")
        comparison = self.store.row("SELECT * FROM jobs WHERE parent_job_id = ?", second)
        self.assertEqual(comparison["kind"], "compare")
        self.assertEqual(
            snapshot(self.store, self.scheduler, "toy")["score_provenance"]["raw_score"], 5
        )
        self.wait_until(lambda: self.job(comparison["id"])["state"] == "completed")
        self.assertEqual(self.job(comparison["id"])["reason"], "promoted")
        self.assertEqual(
            snapshot(self.store, self.scheduler, "toy")["score_provenance"]["raw_score"], 9
        )

    def test_benchmark_only_keeps_provider_and_unapproved_local_jobs_queued(self):
        provider = self.enqueue("provider", priority=100, work="provider")
        local = self.enqueue("local", priority=30)
        unapproved = self.enqueue("unapproved")
        self.approve(provider)
        self.approve(local)
        self.apply("set_mode", {"mode": "benchmark_only"})
        self.wait_until(lambda: self.job(local)["state"] == "completed")
        self.scheduler.tick()
        self.assertEqual(self.job(provider)["state"], "queued")
        self.assertEqual(self.job(unapproved)["state"], "queued")
        self.assertEqual(self.scheduler.usage("toy")["calls"], 0)

    def test_cooldown_does_not_change_mode_or_block_local_work(self):
        provider = self.enqueue("provider", priority=100, work="provider")
        local = self.enqueue("local", priority=30)
        self.store.record_provider_observation(
            "toy",
            "cooldown",
            source="fixture",
            observed_at=self.store.clock.now(),
        )
        self.apply("set_mode", {"mode": "autonomous"})
        self.wait_until(lambda: self.job(local)["state"] == "completed")
        current = snapshot(self.store, self.scheduler, "toy")
        self.assertEqual(current["mode"], "autonomous")
        self.assertEqual(current["blocking_reason"], "provider_reset_unknown")
        self.assertIsNone(current["provider_observation"]["reset_at"])
        self.assertEqual(self.job(provider)["state"], "queued")
        self.store.replace_discovered_models("toy", Role.REVIEWER, ("synthetic-model",))
        self.apply("set_model", {"role": "reviewer", "model_id": "synthetic-model"})
        self.assertEqual(self.store.config("toy")[1], {"reviewer": "synthetic-model"})

    def test_controls_preserve_history_and_do_not_launch_analysis(self):
        job_id = self.enqueue("operator controls", parameters={"score": 4})
        self.apply("disable_family", {"family_id": "parameters"})
        self.apply("set_mode", {"mode": "autonomous"})
        self.scheduler.tick()
        self.assertEqual(
            snapshot(self.store, self.scheduler, "toy")["blocking_reason"], "family_disabled"
        )
        self.apply("enable_family", {"family_id": "parameters"})
        self.wait_until(lambda: self.job(job_id)["state"] == "completed")
        winner = self.store.campaign("toy")["incumbent"]
        self.apply("pin", {"candidate_hash": winner})
        note = self.apply("add_note", {"text": "compare results", "experiment_ids": [job_id]})
        self.apply("set_note_status", {"note_id": note["note_id"], "status": "confirmed"})
        records = page(self.store, "toy", "notes", 0, 10)
        self.assertEqual(records["items"][0]["experiment_ids"], [job_id])
        self.apply("suggest_analysis", {"target": job_id, "question": "Investigate the result"})
        self.assertEqual(self.store.row("SELECT count(*) FROM inbox")[0], 1)
        self.assertEqual(self.store.row("SELECT count(*) FROM jobs")[0], 1)
        review = self.apply("request_review", {"target": job_id, "question": "Review result"})
        self.assertEqual(self.job(review["job_id"])["role"], "reviewer")
        self.approve(review["job_id"], action="reject")
        self.apply(
            "set_model",
            {"role": "reviewer", "model_id": "missing"},
            state="rejected",
            reason="model_unavailable",
        )
        self.apply("update_limits", {"max_trials": 12})
        self.assertEqual(self.store.config("toy")[0]["max_trials"], 12)
        instruction = self.apply("instruct", {"priority": "directive", "text": "Review notes"})
        self.apply("revoke", instruction)
        self.apply("drain", {})
        self.assertTrue(self.store.campaign("toy")["draining"])
        self.apply(
            "restore_candidate",
            {"candidate_hash": self.baseline, "reason": "verify rollback", "confirmation": True},
        )
        self.assertEqual(self.store.campaign("toy")["incumbent"], self.baseline)
        self.assertEqual(self.store.row("SELECT count(*) FROM candidates")[0], 2)
        export = self.apply("export_best", {"candidate_hash": winner})
        self.assertEqual(export["source_hash"], winner)

    def test_worker_limit_changes_reject_caps_the_executor_cannot_apply(self):
        current = self.store.campaign("toy")
        limits = self.store.config("toy")[0]
        for cap in ("worker_cpu_millicores", "worker_memory_mib"):
            with self.subTest(cap=cap):
                self.apply(
                    "update_limits",
                    {cap: 1, "max_trials": 2},
                    state="rejected",
                    reason="worker_limit_unsupported",
                )
                self.assertEqual(self.store.campaign("toy")["revision"], current["revision"])
                self.assertEqual(self.store.config("toy")[0], limits)

    def test_preexisting_unsupported_worker_limits_block_until_restored(self):
        job_id = self.enqueue("do not start under an unsupported cap")
        self.apply("set_mode", {"mode": "autonomous"})
        limits, models = self.store.config("toy")
        default_memory = limits["worker_memory_mib"]
        limits["worker_memory_mib"] = 1
        revision = self.store.campaign("toy")["revision"] + 1
        with self.store.write():
            self.store.save_config("toy", revision, limits, models)
            self.store.db.execute("UPDATE campaigns SET revision = ? WHERE id = 'toy'", (revision,))
        self.reopen()
        self.scheduler.tick()
        self.assertEqual(self.job(job_id)["state"], "queued")
        self.assertEqual(
            snapshot(self.store, self.scheduler, "toy")["blocking_reason"],
            "worker_limit_unsupported",
        )
        self.apply("update_limits", {"worker_memory_mib": default_memory})
        self.wait_until(lambda: self.job(job_id)["state"] == "completed")

    def test_confirmed_immediate_instruction_cancels_the_active_worker(self):
        job_id = self.enqueue("running", parameters={"delay_ms": 3000})
        self.apply("set_mode", {"mode": "autonomous"})
        self.scheduler.tick()
        self.apply("instruct", {"priority": "immediate", "confirmation": True, "text": "Replan"})
        self.wait_until(lambda: self.job(job_id)["state"] == "cancelled")
        self.assertEqual(self.store.campaign("toy")["mode"], "paused")
        self.assertEqual(self.store.campaign("toy")["incumbent"], self.baseline)
