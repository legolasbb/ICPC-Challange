import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from challenge_lab.antigravity import (
    AntigravityProvider,
    AntigravityWorker,
    ModelBinding,
    PreflightError,
    Status,
    redact,
)
from challenge_lab.contracts import CampaignMode, JobPacket, ResultStatus, Role
from challenge_lab.provider_budget import (
    BudgetBlocked,
    BudgetReason,
    MemoryBudgetStore,
    PendingCall,
    PoolPolicy,
    PoolQuota,
    ProviderBudget,
    UsageSnapshot,
    parse_usage,
)
from challenge_lab.provider_store import SQLiteBudgetStore
from challenge_lab.provider_worker import main as worker_main

FIXTURE = Path(__file__).parent.resolve() / "fixtures" / "provider" / "fake_agy.py"
NOW = datetime(2050, 1, 1, tzinfo=UTC)
SHARED = {
    Role.ORCHESTRATOR: ModelBinding("fixture-neon", "shared", "high"),
    Role.RESEARCHER: ModelBinding("fixture-carbon", "shared"),
    Role.IMPLEMENTER: ModelBinding("fixture-hydrogen", "hydrogen"),
}
POLICIES = {"shared": PoolPolicy(3, 1), "hydrogen": PoolPolicy(4)}


@dataclass
class FixtureClock:
    instant: datetime = NOW

    def now(self) -> datetime:
        return self.instant


class AdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name)
        (self.workspace / "trace.jsonl").touch()
        self.settings = self.workspace / "settings.json"
        self.settings.write_text('{"useG1Credits": false}')
        self.clock = FixtureClock()
        self.mode = CampaignMode.SUPERVISED
        self.budget = ProviderBudget(POLICIES, MemoryBudgetStore())
        self.attempts = []
        self.worker = self.make_worker()
        self.provider = self.make_provider()

    def make_worker(self, **options) -> AntigravityWorker:
        return AntigravityWorker(
            (sys.executable, str(FIXTURE)), self.workspace, self.clock, **options
        )

    def make_provider(self) -> AntigravityProvider:
        return AntigravityProvider(
            self.worker,
            self.budget,
            self.clock,
            lambda: self.mode,
            SHARED,
            self.attempts.append,
        )

    def case(self, name: str) -> None:
        (self.workspace / "fixture-mode").write_text(name)

    def preflight(self, **overrides) -> frozenset[str]:
        values = {
            "settings": self.settings,
            "version": "agy test-1.0",
            "tool_policy_verified": True,
        }
        return self.worker.preflight(**(values | overrides))

    def ready(self) -> None:
        self.preflight()
        self.provider.refresh_usage()

    def events(self) -> list[dict]:
        trace = self.workspace / "trace.jsonl"
        return [json.loads(line) for line in trace.read_text().splitlines()]

    def commands(self) -> list[str]:
        return [event["command"] for event in self.events()]

    def job(self, attempt: int = 1, role=Role.ORCHESTRATOR) -> JobPacket:
        return JobPacket(
            job_id=f"job:{attempt}",
            campaign_id="fixture",
            role=role,
            parent_hash="a" * 64,
            spec_hash="b" * 64,
            task="Return READY as a job result.",
            deadline=self.clock.now() + timedelta(seconds=10),
        )

    def test_success_records_bound_result_and_leaves_billing_environment_behind(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GOOGLE_API_KEY": "synthetic",
                "GEMINI_API_KEY": "synthetic",
                "GOOGLE_APPLICATION_CREDENTIALS": "/synthetic",
            },
        ):
            self.worker = self.make_worker()
            self.provider = self.make_provider()
            self.ready()
            attempt = self.provider.run_attempt(self.job())

        self.assertIs(attempt.status, Status.SUCCESS)
        self.assertEqual(attempt.result.summary, "READY")
        self.assertEqual(attempt.conversation_id, "fixture:conversation")
        self.assertEqual((attempt.model, attempt.effort), ("fixture-neon", "high"))
        self.assertEqual((attempt.input_tokens, attempt.output_tokens), (12, 3))
        self.assertEqual((attempt.exit_code, attempt.observed_at), (0, NOW))
        self.assertGreater(attempt.duration_seconds, 0)
        self.assertRegex(attempt.result_hash, r"^[0-9a-f]{64}$")
        self.assertIn("[redacted]", attempt.redacted_stderr)
        self.assertNotIn("synthetic-secret", attempt.redacted_stderr)
        self.assertNotIn("synthetic-refresh", attempt.redacted_stderr)
        self.assertNotIn("example.invalid", attempt.redacted_stderr)
        self.assertEqual(self.attempts, [attempt])
        self.assertEqual(self.commands(), ["--version", "--help", "models", "usage", "inference"])
        self.assertTrue(all(not event["api_credentials"] for event in self.events()))
        inference_event = self.events()[-1]
        self.assertEqual(inference_event["mode"], "plan")
        self.assertEqual(inference_event["effort"], "high")
        self.assertEqual(inference_event["settings"], str(self.settings))
        self.assertIs(self.provider.run_attempt(self.job()).status, BudgetReason.DUPLICATE)
        self.assertEqual(self.commands().count("inference"), 1)

    def test_implementer_uses_accept_edits_mode_in_isolated_workspace(self) -> None:
        self.ready()
        with tempfile.TemporaryDirectory() as isolated:
            isolated_dir = Path(isolated)
            (isolated_dir / "trace.jsonl").touch()
            attempt = self.provider.run_attempt(
                self.job(10, Role.IMPLEMENTER), workspace=isolated_dir
            )
            self.assertIs(attempt.status, Status.SUCCESS)
            isolated_events = [
                json.loads(line) for line in (isolated_dir / "trace.jsonl").read_text().splitlines()
            ]
            self.assertEqual(len(isolated_events), 1)
            self.assertEqual(isolated_events[0]["mode"], "accept-edits")
            self.assertNotIn("effort", isolated_events[0])

    def test_preflight_separately_gates_policy_credits_version_and_flags(self) -> None:
        self.assertIs(self.provider.run_attempt(self.job()).status, Status.PREFLIGHT_REQUIRED)
        with self.assertRaisesRegex(PreflightError, "deny policy"):
            self.preflight(tool_policy_verified=False)
        self.settings.write_text('{"useG1Credits": true}')
        with self.assertRaisesRegex(PreflightError, "extra credits"):
            self.preflight()
        self.assertEqual(self.commands(), [])

        self.settings.write_text('{"useG1Credits": false}')
        with self.assertRaisesRegex(PreflightError, "pinned version"):
            self.preflight(version="unverified")
        self.case("unsupported")
        with self.assertRaisesRegex(PreflightError, "lacks --print-timeout"):
            self.preflight()
        self.assertEqual(self.commands(), ["--version", "--version", "--help"])
        self.assertIs(self.provider.run_attempt(self.job()).status, Status.PREFLIGHT_REQUIRED)

    def test_model_discovery_and_settings_drift_never_trigger_fallback(self) -> None:
        self.assertEqual(
            self.preflight(), frozenset({"fixture-neon", "fixture-carbon", "fixture-hydrogen"})
        )
        self.provider.refresh_usage()
        status = self.provider.run_attempt(self.job(role=Role.CRITIC)).status
        self.assertIs(status, Status.MODEL_UNAVAILABLE)
        self.settings.write_text('{"useG1Credits": true}')
        with self.assertRaisesRegex(PreflightError, "extra credits"):
            self.provider.refresh_usage()
        status = self.provider.run_attempt(self.job()).status
        self.assertIs(status, Status.PREFLIGHT_REQUIRED)
        self.assertNotIn("inference", self.commands())
        self.assertEqual(self.budget.state.pools["shared"].used, 0)

    def test_paused_and_benchmark_only_block_inference_and_usage_probes(self) -> None:
        self.ready()
        for mode in (CampaignMode.PAUSED, CampaignMode.BENCHMARK_ONLY):
            with self.subTest(mode=mode):
                self.mode = mode
                self.assertIs(self.provider.run(self.job()).status, ResultStatus.BLOCKED)
                with self.assertRaises(PreflightError):
                    self.provider.refresh_usage()
        self.assertEqual(self.commands(), ["--version", "--help", "models", "usage"])

    def test_expired_deadline_never_reserves_or_launches(self) -> None:
        self.ready()
        job = self.job()
        self.clock.instant = job.deadline
        self.assertIs(self.provider.run_attempt(job).status, Status.DEADLINE)
        self.assertNotIn("inference", self.commands())
        self.assertIsNone(self.budget.state.pending)

    def test_malformed_wrong_binding_crash_timeout_and_no_automatic_retry(self) -> None:
        self.worker = self.make_worker(timeout_seconds=1, max_output_bytes=4096)
        self.provider = self.make_provider()
        self.ready()
        for index, (case, expected) in enumerate(
            (
                ("malformed", Status.MALFORMED),
                ("unbound", Status.MALFORMED),
                ("missing_model", Status.MALFORMED),
                ("crash", Status.CRASH),
                ("timeout", Status.TIMEOUT),
                ("output_limit", Status.OUTPUT_LIMIT),
            ),
            start=1,
        ):
            with self.subTest(case=case):
                self.budget = ProviderBudget({"shared": PoolPolicy(10)}, MemoryBudgetStore())
                self.provider = self.make_provider()
                self.provider.refresh_usage()
                self.case(case)
                # The usage fixture remains safe for all of the inference failure cases.
                job = self.job(index)
                attempt = self.provider.run_attempt(job)
                self.assertIs(attempt.status, expected)
                self.assertTrue(attempt.reconciliation_required)
                self.assertLess(attempt.duration_seconds, 4)
                self.assertEqual(self.budget.state.pending.attempt_id, job.job_id)
                self.assertIs(
                    self.provider.run_attempt(self.job(42)).status,
                    BudgetReason.RECONCILE,
                )
                with self.assertRaisesRegex(PreflightError, "reconcile"):
                    self.provider.refresh_usage()
                self.assertEqual(self.commands().count("inference"), index)
                self.budget.reconcile(job.job_id)
                self.assertIs(self.provider.run_attempt(job).status, BudgetReason.DUPLICATE)

    def test_denial_in_exit_zero_envelope_or_stderr_is_a_failed_result(self) -> None:
        self.ready()
        for index, case in enumerate(("tool_denial", "stderr_denial"), start=1):
            self.case(case)
            attempt = self.provider.run_attempt(self.job(index))
            self.assertIs(attempt.status, Status.TOOL_DENIED)
            self.assertEqual(attempt.exit_code, 0)
            self.assertIs(attempt.result.status, ResultStatus.BLOCKED)
            self.assertIsNone(self.budget.state.pending)

    def test_unknown_quota_prevents_dispatch_and_retains_redacted_observation(self) -> None:
        self.case("unknown_quota")
        self.preflight()
        snapshot = self.provider.refresh_usage()
        self.assertEqual(dict(snapshot.quotas), {})
        self.assertIn("Shared credits reset later today", snapshot.redacted_output)
        self.assertNotIn("user@example.invalid", snapshot.redacted_output)
        self.assertIs(self.provider.run_attempt(self.job()).status, BudgetReason.QUOTA_UNKNOWN)
        self.assertNotIn("inference", self.commands())

    def test_shared_pool_reserve_requires_approval_and_does_not_spend_other_pool(self) -> None:
        self.ready()
        self.assertIs(self.provider.run_attempt(self.job(1)).status, Status.SUCCESS)
        self.assertIs(
            self.provider.run_attempt(self.job(2, Role.RESEARCHER)).status,
            Status.SUCCESS,
        )
        self.assertIs(self.provider.run_attempt(self.job(3)).status, BudgetReason.RESERVE_REQUIRED)
        self.assertIs(
            self.provider.run_attempt(self.job(4, Role.IMPLEMENTER)).status,
            Status.SUCCESS,
        )
        self.assertIs(
            self.provider.run_attempt(self.job(3), reserve_approved=True).status, Status.SUCCESS
        )
        self.assertIs(
            self.provider.run_attempt(self.job(5), reserve_approved=True).status,
            BudgetReason.EXHAUSTED,
        )
        self.assertEqual(self.commands().count("inference"), 4)

    def test_known_throttle_blocks_shared_pool_until_reset_and_fresh_observation(self) -> None:
        self.ready()
        self.case("throttle")
        attempt = self.provider.run_attempt(self.job())
        self.assertIs(attempt.status, Status.THROTTLED)
        self.assertEqual(attempt.resets_at, NOW + timedelta(hours=1))
        self.case("success")
        self.assertIs(
            self.provider.run_attempt(self.job(2, Role.RESEARCHER)).status,
            BudgetReason.COOLDOWN,
        )
        self.assertIs(
            self.provider.run_attempt(self.job(3, Role.IMPLEMENTER)).status, Status.SUCCESS
        )
        self.clock.instant = attempt.resets_at
        self.assertIs(self.provider.run_attempt(self.job(2)).status, BudgetReason.QUOTA_UNKNOWN)
        self.provider.refresh_usage()
        self.assertIs(self.provider.run_attempt(self.job(2)).status, Status.SUCCESS)
        self.assertEqual(self.commands().count("inference"), 3)

    def test_unknown_throttle_blocks_until_new_supported_snapshot(self) -> None:
        self.ready()
        self.case("unknown_throttle")
        attempt = self.provider.run_attempt(self.job())
        self.assertIs(attempt.status, Status.THROTTLED)
        self.assertIsNone(attempt.resets_at)
        self.clock.instant += timedelta(seconds=1)
        self.case("unknown_quota")
        self.provider.refresh_usage()
        self.assertIs(self.provider.run_attempt(self.job(2)).status, BudgetReason.QUOTA_UNKNOWN)
        self.clock.instant += timedelta(seconds=1)
        self.case("success")
        self.provider.refresh_usage()
        self.assertIs(self.provider.run_attempt(self.job(2)).status, Status.SUCCESS)

    def test_expired_auth_pauses_account_and_entitlement_pauses_affected_model(self) -> None:
        self.ready()
        self.case("auth")
        self.assertIs(self.provider.run_attempt(self.job()).status, Status.AUTH_REQUIRED)
        self.assertIs(
            self.provider.run_attempt(self.job(2, Role.IMPLEMENTER)).status,
            BudgetReason.AUTH_REQUIRED,
        )
        with self.assertRaisesRegex(PreflightError, "authentication"):
            self.provider.refresh_usage()

        self.budget.restore_access("fixture-neon")
        self.case("entitlement")
        self.assertIs(self.provider.run_attempt(self.job(2)).status, Status.ENTITLEMENT)
        self.assertIs(self.provider.run_attempt(self.job(3)).status, BudgetReason.ENTITLEMENT)
        self.case("success")
        self.assertIs(
            self.provider.run_attempt(self.job(4, Role.RESEARCHER), reserve_approved=True).status,
            Status.SUCCESS,
        )
        self.assertEqual(self.commands().count("inference"), 3)

    def test_unexpected_reported_model_is_denied(self) -> None:
        self.ready()
        self.case("model_mismatch")
        self.assertIs(self.provider.run_attempt(self.job()).status, Status.ENTITLEMENT)
        self.assertEqual(self.commands().count("inference"), 1)

    def test_restart_after_failed_attempt_record_never_relaunches_an_uncertain_job(self) -> None:
        db_path = self.workspace / "controller.sqlite3"
        with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
            store = SQLiteBudgetStore(db, "primary")
            self.budget = ProviderBudget(POLICIES, store)

            def unavailable_recorder(_attempt) -> None:
                with closing(sqlite3.connect(db_path, isolation_level=None)) as verification_db:
                    fresh_store = SQLiteBudgetStore(verification_db, "primary")
                    self.assertEqual(fresh_store.load().pending.attempt_id, "job:1")
                raise RuntimeError("attempt storage unavailable")

            self.provider = AntigravityProvider(
                self.worker,
                self.budget,
                self.clock,
                lambda: self.mode,
                SHARED,
                unavailable_recorder,
            )
            self.ready()
            with self.assertRaisesRegex(RuntimeError, "attempt storage unavailable"):
                self.provider.run_attempt(self.job())
        with closing(sqlite3.connect(db_path, isolation_level=None)) as db:
            self.budget = ProviderBudget(POLICIES, SQLiteBudgetStore(db, "primary"))
            self.worker = self.make_worker()
            self.provider = self.make_provider()
            self.preflight()
            self.assertIs(self.provider.run_attempt(self.job()).status, BudgetReason.RECONCILE)
            self.assertIs(self.provider.run_attempt(self.job(2)).status, BudgetReason.RECONCILE)
        self.assertEqual(self.commands().count("inference"), 1)

    def make_executable(self) -> Path:
        executable = self.workspace / "fake-agy"
        source = FIXTURE.read_text().split("\n", 1)[1]
        executable.write_text(f"#!{sys.executable}\n{source}")
        executable.chmod(0o700)
        return executable

    def test_failed_spawn_releases_reservation_and_never_retries_by_itself(self) -> None:
        executable = self.make_executable()
        self.worker = AntigravityWorker((str(executable),), self.workspace, self.clock)
        self.provider = self.make_provider()
        self.ready()
        executable.unlink()
        attempt = self.provider.run_attempt(self.job())
        self.assertIs(attempt.status, Status.LAUNCH_FAILURE)
        self.assertIsNone(self.budget.state.pending)
        self.assertEqual(self.budget.state.pools["shared"].used, 0)
        self.assertEqual(self.commands().count("inference"), 0)
        self.make_executable()
        self.assertIs(self.provider.run_attempt(self.job()).status, Status.SUCCESS)
        self.assertEqual(self.commands().count("inference"), 1)

    def test_live_smoke_requires_opt_in_and_never_uses_quota_probe_or_second_call(self) -> None:
        executable = self.make_executable()
        args = [
            "live-smoke",
            "--executable",
            str(executable),
            "--workspace",
            str(self.workspace),
            "--version",
            "agy test-1.0",
            "--settings",
            str(self.settings),
            "--verified-tool-policy",
            "--model",
            "fixture-hydrogen",
        ]
        with patch("sys.stderr"), self.assertRaises(SystemExit) as missing_opt_in:
            worker_main(args)
        self.assertEqual(missing_opt_in.exception.code, 2)
        self.assertEqual(self.commands(), [])
        with patch("sys.stdout"):
            self.assertEqual(worker_main([*args, "--allow-one-live-call"]), 0)
        self.assertEqual(self.commands(), ["--version", "--help", "models", "inference"])


class BudgetStorageTests(unittest.TestCase):
    def test_reopened_controller_connection_retains_throttle_and_uncertain_launch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            db_path = Path(temporary) / "controller.sqlite3"
            db = sqlite3.connect(db_path, isolation_level=None)
            budget = ProviderBudget(POLICIES, SQLiteBudgetStore(db, "fixture"))
            budget.observe(
                UsageSnapshot(
                    NOW,
                    {
                        "shared": PoolQuota(50, NOW + timedelta(hours=4)),
                        "hydrogen": PoolQuota(50, NOW + timedelta(hours=4)),
                    },
                    "sanitized observation",
                )
            )
            budget.reserve(PendingCall("first", "shared", "fixture-neon", NOW))
            budget.settle("first", reason=BudgetReason.COOLDOWN, resets_at=NOW + timedelta(hours=1))
            budget.reserve(PendingCall("uncertain", "hydrogen", "fixture-hydrogen", NOW))
            db.close()

            db = sqlite3.connect(db_path, isolation_level=None)
            self.addCleanup(db.close)
            budget = ProviderBudget(POLICIES, SQLiteBudgetStore(db, "fixture"))
            self.assertEqual(budget.state.usage.redacted_output, "sanitized observation")
            self.assertEqual(budget.state.pending.attempt_id, "uncertain")
            with self.assertRaises(BudgetBlocked) as pending:
                budget.reserve(PendingCall("next", "hydrogen", "fixture-hydrogen", NOW))
            self.assertIs(pending.exception.reason, BudgetReason.RECONCILE)
            budget.reconcile("uncertain")
            with self.assertRaises(BudgetBlocked) as duplicate:
                budget.reserve(PendingCall("uncertain", "hydrogen", "fixture-hydrogen", NOW))
            self.assertIs(duplicate.exception.reason, BudgetReason.DUPLICATE)
            with self.assertRaises(BudgetBlocked) as throttle:
                budget.reserve(PendingCall("new", "shared", "fixture-carbon", NOW))
            self.assertIs(throttle.exception.reason, BudgetReason.COOLDOWN)
            self.assertEqual(budget.state.pools["hydrogen"].remaining, 49)

    def test_pending_budget_save_cannot_join_a_rollbackable_controller_transaction(self) -> None:
        with sqlite3.connect(":memory:", isolation_level=None) as db:
            store = SQLiteBudgetStore(db, "fixture")
            budget = ProviderBudget(POLICIES, store)
            db.execute("BEGIN")
            with self.assertRaisesRegex(RuntimeError, "committed controller connection"):
                budget.observe(UsageSnapshot(NOW, {}))
            db.execute("ROLLBACK")
            self.assertIsNone(budget.state.usage)

    def test_obsolete_budget_cannot_overwrite_controller_quota(self) -> None:
        with sqlite3.connect(":memory:", isolation_level=None) as db:
            first = ProviderBudget(POLICIES, SQLiteBudgetStore(db, "primary"))
            second = ProviderBudget(POLICIES, SQLiteBudgetStore(db, "primary"))
            first.observe(UsageSnapshot(NOW, {}))
            with self.assertRaisesRegex(RuntimeError, "another store instance"):
                second.observe(UsageSnapshot(NOW + timedelta(seconds=1), {}))
            store = SQLiteBudgetStore(db, "primary")
            self.assertEqual(store.load().usage.observed_at, NOW)

    def test_unknown_duplicate_invalid_reset_and_expired_rows_do_not_grant_quota(self) -> None:
        output = "\n".join(
            (
                "shared: 50 calls remaining; resets at 2050-01-01T04:00:00Z",
                "shared: 5 calls remaining; resets at 2050-01-01T04:00:00Z",
                "expired: 1 calls remaining; resets at 2050-01-01T00:00:00Z",
                "invalid: 5 calls remaining; resets at 2050-13-01T00:00:00Z",
                "unknown: 9% until tomorrow",
            )
        )
        self.assertEqual(dict(parse_usage(output, NOW).quotas), {})

    def test_redaction_covers_json_credentials_headers_oauth_and_private_account(self) -> None:
        value = (
            '{"access_token":"synthetic-with space", "client_secret": "fixture-secret"}\n'
            "Authorization: Bearer fixture-header\n"
            "https://example.invalid/?code=fixture-code&state=fixture-state\n"
            "account fixture@example.invalid"
        )
        sanitized = redact(value)
        for value in (
            "synthetic-with",
            "fixture-secret",
            "fixture-header",
            "fixture-code",
            "fixture-state",
            "fixture@example.invalid",
        ):
            self.assertNotIn(value, sanitized)

    def test_parse_usage_json_accepts_valid_shapes_and_fails_closed_on_invalid(self) -> None:
        dict_payload = json.dumps(
            {
                "pools": {
                    "shared": {"remaining": 12, "resets_at": "2050-01-01T04:00:00Z"},
                    "expired": {"remaining": 5, "resets_at": "2050-01-01T00:00:00Z"},
                }
            }
        )
        snap = parse_usage(dict_payload, NOW)
        self.assertEqual(set(snap.quotas), {"shared"})
        self.assertEqual(snap.quotas["shared"].remaining, 12)

        list_payload = json.dumps(
            {
                "quotas": [
                    {"name": "hydrogen", "calls_remaining": 7, "reset_at": "2050-01-01T02:00:00Z"}
                ]
            }
        )
        list_snap = parse_usage(list_payload, NOW)
        self.assertEqual(set(list_snap.quotas), {"hydrogen"})
        self.assertEqual(list_snap.quotas["hydrogen"].remaining, 7)

        for bad in (
            json.dumps(
                {"pools": [{"name": "a", "remaining": 1, "resets_at": "2050-01-01T02:00:00Z"}] * 2}
            ),
            json.dumps({"pools": {"a": {"remaining": True, "resets_at": "2050-01-01T02:00:00Z"}}}),
            json.dumps({"note": "unknown quota format"}),
            "{invalid json",
        ):
            with self.subTest(bad=bad):
                self.assertEqual(dict(parse_usage(bad, NOW).quotas), {})

    def test_parse_usage_supports_agy_v1_5_26_command_groups_and_quota_group_policy(self) -> None:
        payload = json.dumps(
            {
                "conversation_id": "",
                "status": "SUCCESS",
                "response": "Gemini Models\tFive Hour Limit Remaining\t78%\t2050-01-01T04:00:00Z\n",
                "duration_seconds": 0,
                "num_turns": 0,
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "thinking_tokens": 0,
                    "cache_read_tokens": 0,
                    "total_tokens": 0,
                },
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 0.83,
                                        "reset_time": "2050-01-07T00:00:00Z",
                                    },
                                    {
                                        "id": "gemini-5h",
                                        "window": "5h",
                                        "remaining_fraction": 0.77,
                                        "reset_time": "2050-01-01T04:00:00Z",
                                    },
                                ],
                            },
                            {
                                "name": "Claude and GPT models",
                                "buckets": [
                                    {
                                        "id": "3p-5h",
                                        "window": "5h",
                                        "remaining_fraction": 1,
                                        "reset_time": "1970-01-01T00:00:00Z",
                                    }
                                ],
                            },
                        ]
                    },
                },
            }
        )
        snap = parse_usage(payload, NOW)
        self.assertIn("gemini", snap.quotas)
        self.assertIn("3p", snap.quotas)
        self.assertEqual(snap.quotas["gemini"].remaining, 770)
        self.assertEqual(snap.quotas["gemini"].resets_at, NOW + timedelta(hours=4))
        self.assertEqual(snap.quotas["3p"].remaining, 1000)

        budget = ProviderBudget(
            {
                "shared": PoolPolicy(40, 2, quota_group="gemini"),
                "implementer": PoolPolicy(40, 2, quota_group="3p"),
            },
            MemoryBudgetStore(),
        )
        budget.observe(snap)
        budget.reserve(PendingCall("call:1", "shared", "gemini-4-neon-high", NOW))
        budget.settle("call:1")
        budget.reserve(PendingCall("call:2", "implementer", "claude-sonnet-5-5-high", NOW))
        budget.settle("call:2")
        self.assertEqual(budget.state.pools["shared"].used, 1)
        self.assertEqual(budget.state.pools["implementer"].used, 1)

    def test_interpret_accepts_agy_v1_5_26_envelope_and_stderr_help(self) -> None:
        from challenge_lab.antigravity import _interpret, _ProcessResult

        job = JobPacket(
            job_id="agy:1",
            campaign_id="icpc",
            role=Role.ORCHESTRATOR,
            parent_hash="a" * 64,
            spec_hash="b" * 64,
            task="Reply with READY.",
            deadline=NOW + timedelta(seconds=60),
        )
        binding = ModelBinding("gemini-4-hydrogen-low", "shared")
        stdout = json.dumps(
            {
                "conversation_id": "8b5860dd-8097-4d5e-bc2e-2ff2ef0da42e",
                "status": "SUCCESS",
                "response": "READY\n",
                "duration_seconds": 1.4,
                "num_turns": 1,
                "usage": {
                    "input_tokens": 9850,
                    "output_tokens": 27,
                    "thinking_tokens": 25,
                    "cache_read_tokens": 0,
                    "total_tokens": 9877,
                },
            }
        ).encode("utf-8")
        attempt = _interpret(job, binding, _ProcessResult(stdout, b"", 1.4, 0), NOW)
        self.assertIs(attempt.status, Status.SUCCESS)
        self.assertEqual(attempt.result.summary, "READY")
        self.assertEqual((attempt.input_tokens, attempt.output_tokens), (9850, 27))

        cancelled = json.dumps(
            {
                "conversation_id": "94710937-4738-48af-bd5e-f479aadd2fba",
                "status": "CANCELLED",
                "response": "",
                "duration_seconds": 55.0,
                "num_turns": 2,
            }
        ).encode("utf-8")
        cancel_attempt = _interpret(job, binding, _ProcessResult(cancelled, b"", 55.0, 0), NOW)
        self.assertIs(cancel_attempt.status, Status.TOOL_DENIED)
        self.assertFalse(cancel_attempt.reconciliation_required)

    def test_interpret_classifies_quota_limit_messages_as_throttled_without_reconcile_lock(
        self,
    ) -> None:
        from challenge_lab.antigravity import _interpret, _ProcessResult

        job = JobPacket(
            job_id="agy:quota:1",
            campaign_id="icpc",
            role=Role.IMPLEMENTER,
            parent_hash="a" * 64,
            spec_hash="b" * 64,
            task="Improve solution.cpp.",
            deadline=NOW + timedelta(seconds=60),
        )
        binding = ModelBinding("gemini-4-hydrogen-high", "implementer")
        reset_iso = "2050-01-01T03:00:00Z"

        # Case 1: JSON error envelope with human-readable 5-hour limit message.
        stdout_json = json.dumps(
            {
                "status": "ERROR",
                "response": f"You have hit your 5-hour limit. It will refresh at {reset_iso}.",
            }
        ).encode("utf-8")
        att1 = _interpret(job, binding, _ProcessResult(stdout_json, b"", 1.2, 1), NOW)
        self.assertIs(att1.status, Status.THROTTLED)
        self.assertFalse(att1.reconciliation_required)
        self.assertEqual(att1.resets_at, datetime.fromisoformat(reset_iso))

        # Case 2: Non-JSON crash output on stderr when quota/rate limit is reached.
        stderr_limit = f"Error: HTTP 429 quota exceeded; resets at {reset_iso}\n".encode("utf-8")
        att2 = _interpret(job, binding, _ProcessResult(b"", stderr_limit, 0.8, 1), NOW)
        self.assertIs(att2.status, Status.THROTTLED)
        self.assertFalse(att2.reconciliation_required)
        self.assertEqual(att2.resets_at, datetime.fromisoformat(reset_iso))

        # Case 3: Structured QUOTA_EXCEEDED error dict with reset_time field.
        stdout_err = json.dumps(
            {
                "status": "FAILED",
                "error": {
                    "code": "QUOTA_EXCEEDED",
                    "message": "Five hour limit reached",
                    "reset_time": reset_iso,
                },
            }
        ).encode("utf-8")
        att3 = _interpret(job, binding, _ProcessResult(stdout_err, b"", 0.5, 1), NOW)
        self.assertIs(att3.status, Status.THROTTLED)
        self.assertFalse(att3.reconciliation_required)
        self.assertEqual(att3.resets_at, datetime.fromisoformat(reset_iso))

    def test_interpret_preserves_long_agent_response_without_4096_truncation(self) -> None:
        from challenge_lab.antigravity import _interpret, _ProcessResult

        job = JobPacket(
            job_id="agy:long:1",
            campaign_id="icpc",
            role=Role.RESEARCHER,
            parent_hash="a" * 64,
            spec_hash="b" * 64,
            task="Design algorithm.",
            deadline=NOW + timedelta(seconds=60),
        )
        binding = ModelBinding("gemini-4-carbon-high", "shared")
        long_design = "APPROACH: hybrid\n" + ("DETAIL: " + ("x" * 100) + "\n") * 120
        self.assertGreater(len(long_design), 12000)
        stdout = json.dumps(
            {
                "conversation_id": "long-conv-1",
                "status": "SUCCESS",
                "response": long_design,
                "duration_seconds": 5.0,
                "num_turns": 2,
            }
        ).encode("utf-8")
        attempt = _interpret(
            job,
            binding,
            _ProcessResult(stdout, b"", 5.0, 0),
            NOW,
            max_output_bytes=262144,
        )
        self.assertIs(attempt.status, Status.SUCCESS)
        self.assertEqual(attempt.result.summary, long_design.strip())

    def test_parse_usage_group_reset_handles_fresh_5h_and_exhausted_weekly(self) -> None:
        # 5h bucket reset to 100% (epoch reset_time) while weekly is 65% (5 days away):
        # group reset should use the 5h window (+5h), not 5 days away.
        fresh_5h = json.dumps(
            {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "remaining_fraction": 0.65,
                                        "reset_time": "2050-01-06T00:00:00Z",
                                    },
                                    {
                                        "id": "gemini-5h",
                                        "remaining_fraction": 1.0,
                                        "reset_time": "1970-01-01T00:00:00Z",
                                    },
                                ],
                            }
                        ]
                    },
                },
            }
        )
        snap = parse_usage(fresh_5h, NOW)
        self.assertEqual(snap.quotas["gemini"].remaining, 650)
        self.assertEqual(snap.quotas["gemini"].resets_at, NOW + timedelta(hours=5))

        # Weekly bucket exhausted (0%) while 5h has quota: binding reset is weekly reset.
        exhausted_weekly = json.dumps(
            {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "remaining_fraction": 0.0,
                                        "reset_time": "2050-01-06T00:00:00Z",
                                    },
                                    {
                                        "id": "gemini-5h",
                                        "remaining_fraction": 0.5,
                                        "reset_time": "2050-01-01T03:00:00Z",
                                    },
                                ],
                            }
                        ]
                    },
                },
            }
        )
        snap2 = parse_usage(exhausted_weekly, NOW)
        self.assertEqual(snap2.quotas["gemini"].remaining, 0)
        self.assertEqual(snap2.quotas["gemini"].resets_at, datetime(2050, 1, 6, tzinfo=UTC))
