"""Unit tests for the prompt pack, patch security, and fake-provider campaign loop."""

import json
import sys
import tempfile
import unittest
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from challenge_lab._wire import ContractError
from challenge_lab.actions import apply_pending
from challenge_lab.antigravity import AntigravityProvider, AntigravityWorker, ModelBinding
from challenge_lab.contracts import CampaignMode, Role
from challenge_lab.control import Action, Command
from challenge_lab.evaluation import ToyFixture, default_toy_suite
from challenge_lab.fake_provider import FAKE_AGY_VERSION
from challenge_lab.patching import PatchSecurityError, materialize_patch
from challenge_lab.prompts import (
    PROMPT_PACK_VERSION,
    ROLE_SCHEMAS,
    FileEdit,
    build_strategist_prompt,
    parse_designer_proposal,
    parse_implementer_patch,
    parse_strategist_decision,
)
from challenge_lab.provider_budget import PoolPolicy, ProviderBudget
from challenge_lab.provider_store import SQLiteBudgetStore
from challenge_lab.runner import CandidateSource, Execution, RunStatus
from challenge_lab.store import Store, digest
from challenge_lab.workflow import CampaignWorkflow, FixtureCandidateEvaluator

NOW = datetime(2050, 1, 1, tzinfo=UTC)
REGRESSED_BYTES = b"import json, sys\nprint(json.dumps([]))\n"
INVALID_BYTES = b"import sys\nprint('not-json')\n"


@dataclass
class FixedClock:
    instant: datetime = NOW

    def now(self) -> datetime:
        return self.instant


def _submit_command(
    store: Store, campaign_id: str, action: Action, payload: dict[str, Any], req_id: str
) -> None:
    revision = store.campaign(campaign_id)["revision"]
    cmd = Command(req_id, campaign_id, revision, action, payload)
    store.submit(cmd, "operator:test", store.clock.now() + timedelta(seconds=30))
    apply_pending(store)


class PromptSchemaTests(unittest.TestCase):
    def test_role_schemas_are_versioned_and_validate_controller_state(self) -> None:
        self.assertEqual(PROMPT_PACK_VERSION, 1)
        self.assertEqual(set(ROLE_SCHEMAS), {"strategist", "designer", "implementer"})

        incumbent = "a" * 64
        valid_decision = json.dumps(
            {
                "version": 1,
                "role": "strategist",
                "action": "explore",
                "family_id": "search",
                "parent_hash": incumbent,
                "hypothesis": "Try sorting values descending.",
                "design_brief": "Design a top-k selector.",
                "target_paths": ["solver.py"],
                "acknowledged_instructions": ["dir-1"],
            }
        )
        decision = parse_strategist_decision(
            valid_decision,
            incumbent_hash=incumbent,
            enabled_families={"search", "greedy"},
            allowed_paths={"solver.py"},
            active_instruction_ids={"dir-1"},
            required_directive_ids={"dir-1"},
        )
        self.assertEqual(decision.action, "explore")
        self.assertEqual(decision.acknowledged_instructions, ("dir-1",))

        # Reject stale parent_hash, disabled family, unacknowledged directive, out-of-scope path.
        with self.assertRaises(ContractError):
            parse_strategist_decision(
                valid_decision,
                incumbent_hash="b" * 64,
                enabled_families={"search"},
                allowed_paths={"solver.py"},
                active_instruction_ids={"dir-1"},
                required_directive_ids={"dir-1"},
            )
        with self.assertRaises(ContractError):
            parse_strategist_decision(
                valid_decision,
                incumbent_hash=incumbent,
                enabled_families={"greedy"},
                allowed_paths={"solver.py"},
                active_instruction_ids={"dir-1"},
                required_directive_ids={"dir-1"},
            )
        with self.assertRaises(ContractError):
            parse_strategist_decision(
                valid_decision,
                incumbent_hash=incumbent,
                enabled_families={"search"},
                allowed_paths={"solver.py"},
                active_instruction_ids={"dir-1", "dir-2"},
                required_directive_ids={"dir-1", "dir-2"},
            )
        with self.assertRaises(ContractError):
            parse_strategist_decision(
                valid_decision,
                incumbent_hash=incumbent,
                enabled_families={"search"},
                allowed_paths={"other.py"},
                active_instruction_ids={"dir-1"},
            )

        # Prompt fits within JobPacket.task 4096-char cap.
        prompt = build_strategist_prompt(
            campaign_id="toy:test",
            incumbent_hash=incumbent,
            incumbent_score=100,
            enabled_families=("search",),
            allowed_paths=("solver.py",),
            recent_trials=[{"candidate_hash": incumbent, "score": 100}] * 20,
            active_instructions=[{"id": "dir-1", "priority": "directive", "text": "x" * 200}],
            remaining_calls=5,
        )
        self.assertLessEqual(len(prompt), 4096)

    def test_designer_and_implementer_validation_rejects_bad_scope(self) -> None:
        incumbent = "c" * 64
        bad_design = json.dumps(
            {
                "version": 1,
                "role": "designer",
                "parent_hash": incumbent,
                "approach_name": "escape",
                "mechanism": "edit outside allowlist",
                "expected_benefit": "none",
                "failure_mode": "rejected",
                "target_paths": ["other.py"],
            }
        )
        with self.assertRaises(ContractError):
            parse_designer_proposal(
                bad_design, incumbent_hash=incumbent, allowed_paths={"solver.py"}
            )

        bad_patch = json.dumps(
            {
                "version": 1,
                "role": "implementer",
                "parent_hash": incumbent,
                "summary": "wrong artifact_paths",
                "edits": [{"path": "solver.py", "operation": "replace", "content": "print([])\n"}],
            }
        )
        with self.assertRaises(ContractError):
            parse_implementer_patch(
                bad_patch,
                incumbent_hash=incumbent,
                allowed_paths={"solver.py"},
                artifact_paths=("other.py",),
            )


class PatchSecurityTests(unittest.TestCase):
    def test_rejects_absolute_paths_traversal_symlinks_and_out_of_workspace_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.txt"
            outside.write_text("SECRET", encoding="utf-8")
            outside_dir = root / "outside_dir"
            outside_dir.mkdir()

            # 1. Absolute path and .. traversal rejected before creating files.
            for bad_path in (
                "/etc/passwd",
                str(outside),
                "../outside.txt",
                "sub/../../outside.txt",
                "./solver.py",
                ".git/config",
                "sub\\solver.py",
            ):
                with self.subTest(bad_path=bad_path), self.assertRaises(ContractError):
                    FileEdit(path=bad_path, operation="replace", content="pwn\n")

            # 2. Path outside allowed_paths rejected.
            ws_scope = root / "ws_scope"
            with self.assertRaises(PatchSecurityError):
                materialize_patch(
                    {"solver.py": b"print([])\n"},
                    [FileEdit(path="extra.py", operation="replace", content="print(1)\n")],
                    destination=ws_scope,
                    entrypoint="solver.py",
                    allowed_paths=("solver.py",),
                )

            # 3. Symlinked target file inside candidate workspace rejected.
            ws_symlink_file = root / "ws_symlink_file"
            ws_symlink_file.mkdir(mode=0o700)
            (ws_symlink_file / "solver.py").symlink_to(outside)
            with self.assertRaises(PatchSecurityError):
                materialize_patch(
                    {},
                    [FileEdit(path="solver.py", operation="replace", content="OVERWRITE\n")],
                    destination=ws_symlink_file,
                    entrypoint="solver.py",
                    allowed_paths=("solver.py",),
                )
            self.assertEqual(outside.read_text(encoding="utf-8"), "SECRET")

            # 4. Symlinked parent directory inside candidate workspace rejected.
            ws_symlink_dir = root / "ws_symlink_dir"
            ws_symlink_dir.mkdir(mode=0o700)
            (ws_symlink_dir / "pkg").symlink_to(outside_dir)
            with self.assertRaises(PatchSecurityError):
                materialize_patch(
                    {"solver.py": b"print([])\n"},
                    [FileEdit(path="pkg/escape.py", operation="replace", content="pwn\n")],
                    destination=ws_symlink_dir,
                    entrypoint="solver.py",
                    allowed_paths=("solver.py", "pkg/escape.py"),
                )
            self.assertFalse((outside_dir / "escape.py").exists())

            # 5. Symlinked workspace root rejected.
            ws_root_link = root / "ws_root_link"
            ws_root_link.symlink_to(outside_dir)
            with self.assertRaises(PatchSecurityError):
                materialize_patch(
                    {"solver.py": b"print([])\n"},
                    [FileEdit(path="solver.py", operation="replace", content="print([])\n")],
                    destination=ws_root_link,
                    entrypoint="solver.py",
                    allowed_paths=("solver.py",),
                )

    def test_valid_replace_and_hunk_patch_record_source_and_workspace_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "candidate"
            base = b"def solve():\n    return 1\n"
            result = materialize_patch(
                {"solver.py": base},
                [
                    FileEdit(
                        path="solver.py",
                        operation="patch",
                        old_text="return 1",
                        new_text="return 2",
                    )
                ],
                destination=ws,
                entrypoint="solver.py",
                allowed_paths=("solver.py",),
            )
            self.assertEqual(result.source.contents, b"def solve():\n    return 2\n")
            self.assertEqual(result.source_hash, result.source.source_hash)
            self.assertEqual(result.file_hashes["solver.py"], result.source_hash)
            self.assertEqual(len(result.workspace_hash), 64)
            self.assertEqual(result.modified_paths, ("solver.py",))


class CampaignReplayTests(unittest.TestCase):
    def _build_harness(
        self,
        root: Path,
        script: dict[str, Any],
        *,
        shared_calls: int = 5,
        hydrogen_calls: int = 3,
    ) -> tuple[Store, CampaignWorkflow, AntigravityProvider, Path]:
        clock = FixedClock()
        suite = default_toy_suite()
        store = Store(root / "state", clock=clock)
        self.addCleanup(store.close)
        campaign_id = "toy:replay"
        store.create_campaign(
            campaign_id,
            spec_hash=digest("toy replay spec v1"),
            evaluation_hash=suite.manifest_hash,
            deadline=clock.now() + timedelta(hours=2),
            families=("search", "greedy"),
            synthetic=True,
        )

        provider_ws = root / "provider"
        provider_ws.mkdir(mode=0o700)
        settings = provider_ws / "settings.json"
        settings.write_text('{"useG1Credits": false}\n', encoding="utf-8")
        (provider_ws / "fake_script.json").write_text(json.dumps(script), encoding="utf-8")

        worker = AntigravityWorker(
            (sys.executable, "-m", "challenge_lab.fake_provider"),
            provider_ws,
            clock,
            timeout_seconds=15,
        )
        worker.preflight(version=FAKE_AGY_VERSION, settings=settings, tool_policy_verified=True)
        budget = ProviderBudget(
            {
                "shared": PoolPolicy(shared_calls, 0),
                "hydrogen": PoolPolicy(hydrogen_calls, 0),
            },
            SQLiteBudgetStore(store.db, "replay-primary"),
        )
        provider = AntigravityProvider(
            worker,
            budget,
            clock,
            lambda: CampaignMode(store.campaign(campaign_id)["mode"]),
            {
                Role.ORCHESTRATOR: ModelBinding("fixture-neon", "shared", "high"),
                Role.RESEARCHER: ModelBinding("fixture-carbon", "shared"),
                Role.IMPLEMENTER: ModelBinding("fixture-hydrogen", "hydrogen"),
            },
            lambda _attempt: None,
        )
        regressed = CandidateSource(REGRESSED_BYTES)
        invalid = CandidateSource(INVALID_BYTES)
        evaluator = FixtureCandidateEvaluator(
            suite,
            extra_fixtures={
                regressed.source_hash: lambda _i: Execution(RunStatus.OK, b"[]\n", exit_code=0),
                invalid.source_hash: lambda _i: Execution(RunStatus.OK, b"not-json\n", exit_code=0),
            },
        )
        workflow = CampaignWorkflow(store, campaign_id, provider, evaluator, budget=budget)
        return store, workflow, provider, provider_ws

    def test_full_campaign_replay_modes_directives_regression_failure_promotion_and_budget_stop(
        self,
    ) -> None:
        challenger = ToyFixture.CHALLENGER.source
        baseline = ToyFixture.BASELINE.source
        script = {
            "version": FAKE_AGY_VERSION,
            "usage_lines": [
                "Account: user@example.invalid",
                "shared: 20 calls remaining; resets at 2050-01-01T04:00:00Z",
                "hydrogen: 20 calls remaining; resets at 2050-01-01T04:00:00Z",
            ],
            "responses": [
                # Step 1 (explore): regressed candidate -> incumbent preserved
                {
                    "summary": {
                        "version": 1,
                        "role": "strategist",
                        "action": "explore",
                        "family_id": "search",
                        "parent_hash": "$PARENT_HASH",
                        "hypothesis": "Explore empty selector.",
                        "design_brief": "Try empty selection.",
                        "target_paths": ["solver.py"],
                        "acknowledged_instructions": "$DIRECTIVE_IDS",
                    }
                },
                {
                    "summary": {
                        "version": 1,
                        "role": "designer",
                        "parent_hash": "$PARENT_HASH",
                        "approach_name": "empty",
                        "mechanism": "Return empty array.",
                        "expected_benefit": "None (regression test).",
                        "failure_mode": "Zero score.",
                        "target_paths": ["solver.py"],
                    }
                },
                {
                    "summary": {
                        "version": 1,
                        "role": "implementer",
                        "parent_hash": "$PARENT_HASH",
                        "summary": "Write empty solver.",
                        "edits": [
                            {
                                "path": "solver.py",
                                "operation": "replace",
                                "content": REGRESSED_BYTES.decode("utf-8"),
                            }
                        ],
                    },
                    "artifact_paths": ["solver.py"],
                },
                # Step 2 (refine): invalid-output candidate -> incumbent preserved
                {
                    "summary": {
                        "version": 1,
                        "role": "strategist",
                        "action": "refine",
                        "family_id": "search",
                        "parent_hash": "$PARENT_HASH",
                        "hypothesis": "Try broken formatter.",
                        "design_brief": "Emit invalid output to verify rejection.",
                        "target_paths": ["solver.py"],
                        "acknowledged_instructions": "$DIRECTIVE_IDS",
                    }
                },
                {
                    "summary": {
                        "version": 1,
                        "role": "implementer",
                        "parent_hash": "$PARENT_HASH",
                        "summary": "Write invalid output solver.",
                        "edits": [
                            {
                                "path": "solver.py",
                                "operation": "replace",
                                "content": INVALID_BYTES.decode("utf-8"),
                            }
                        ],
                    },
                    "artifact_paths": ["solver.py"],
                },
                # Step 3 (refine): optimal challenger -> promoted
                {
                    "summary": {
                        "version": 1,
                        "role": "strategist",
                        "action": "refine",
                        "family_id": "greedy",
                        "parent_hash": "$PARENT_HASH",
                        "hypothesis": "Sort descending and take count_limit.",
                        "design_brief": "Use top-k greedy selector.",
                        "target_paths": ["solver.py"],
                        "acknowledged_instructions": "$DIRECTIVE_IDS",
                    }
                },
                {
                    "summary": {
                        "version": 1,
                        "role": "implementer",
                        "parent_hash": "$PARENT_HASH",
                        "summary": "Implement optimal greedy top-k solver.",
                        "edits": [
                            {
                                "path": "solver.py",
                                "operation": "replace",
                                "content": challenger.contents.decode("utf-8"),
                            }
                        ],
                    },
                    "artifact_paths": ["solver.py"],
                },
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            # Budget: shared=4 (step1 uses 2, step2 uses 1, step3 uses 1 -> 0 left for step4!)
            # hydrogen=3 (step1 uses 1, step2 uses 1, step3 uses 1 -> 0 left!)
            store, workflow, provider, provider_ws = self._build_harness(
                Path(tmp), script, shared_calls=4, hydrogen_calls=3
            )
            campaign_id = "toy:replay"
            baseline_eval = workflow.bootstrap_baseline(baseline)
            self.assertIsNotNone(baseline_eval.aggregate)
            baseline_score = baseline_eval.aggregate

            # Paused mode makes ZERO provider calls.
            paused = workflow.step()
            self.assertEqual(paused.status, "paused")
            self.assertEqual(paused.calls_made, 0)

            # benchmark_only mode makes ZERO provider calls.
            _submit_command(
                store, campaign_id, Action.SET_MODE, {"mode": "benchmark_only"}, "req-bench"
            )
            bench = workflow.step()
            self.assertEqual(bench.status, "blocked")
            self.assertEqual(bench.reason, "benchmark_only")
            self.assertEqual(bench.calls_made, 0)

            # Add human directive and switch to autonomous mode.
            _submit_command(
                store,
                campaign_id,
                Action.INSTRUCT,
                {"priority": "directive", "text": "Try greedy top-k after exploring."},
                "req-dir",
            )
            _submit_command(store, campaign_id, Action.SET_MODE, {"mode": "autonomous"}, "req-auto")
            provider.refresh_usage()

            outcomes = workflow.run(max_steps=6)
            self.assertEqual(len(outcomes), 4)

            # Step 1: regression keeps baseline incumbent.
            self.assertEqual(outcomes[0].status, "kept_incumbent")
            self.assertEqual(outcomes[0].reason, "regressed")
            self.assertEqual(outcomes[0].incumbent_hash, baseline.source_hash)
            self.assertEqual(outcomes[0].incumbent_score, baseline_score)

            # Step 2: invalid challenger output keeps baseline incumbent.
            self.assertEqual(outcomes[1].status, "kept_incumbent")
            self.assertEqual(outcomes[1].reason, "invalid_challenger")
            self.assertEqual(outcomes[1].incumbent_hash, baseline.source_hash)

            # Step 3: valid improvement promotes challenger to incumbent.
            self.assertEqual(outcomes[2].status, "promoted")
            self.assertEqual(outcomes[2].incumbent_hash, challenger.source_hash)
            self.assertGreater(outcomes[2].incumbent_score, baseline_score)

            # Step 4: budget exhausted stops cleanly without launching another subprocess.
            self.assertEqual(outcomes[3].status, "stopped")
            self.assertEqual(outcomes[3].reason, "budget_exhausted")
            self.assertEqual(outcomes[3].calls_made, 0)

            # Verify lineage and directive acknowledgment persisted in SQLite.
            parent_row = store.row(
                "SELECT parent_hash FROM candidate_parents "
                "WHERE campaign_id = ? AND candidate_hash = ?",
                campaign_id,
                challenger.source_hash,
            )
            self.assertIsNotNone(parent_row)
            self.assertEqual(parent_row["parent_hash"], baseline.source_hash)

            inst_row = store.row(
                "SELECT state FROM instructions WHERE campaign_id = ?", campaign_id
            )
            self.assertIsNotNone(inst_row)
            self.assertEqual(inst_row["state"], "acknowledged")

            trace = [
                json.loads(line)
                for line in (provider_ws / "trace.jsonl").read_text("utf-8").splitlines()
            ]
            inference_trace = [row for row in trace if row["command"] == "inference"]
            self.assertEqual(len(inference_trace), 7)
            self.assertTrue(all(not row["api_credentials"] for row in trace))

    def test_provider_throttle_records_cooldown_and_stops_cleanly(self) -> None:
        script = {
            "version": FAKE_AGY_VERSION,
            "usage_lines": [
                "Account: user@example.invalid",
                "shared: 10 calls remaining; resets at 2050-01-01T04:00:00Z",
                "hydrogen: 10 calls remaining; resets at 2050-01-01T04:00:00Z",
            ],
            "responses": [
                {
                    "kind": "error",
                    "code": "RATE_LIMITED",
                    "resets_at": "2050-01-01T02:00:00Z",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            store, workflow, provider, provider_ws = self._build_harness(Path(tmp), script)
            campaign_id = "toy:replay"
            workflow.bootstrap_baseline(ToyFixture.BASELINE.source)
            _submit_command(
                store, campaign_id, Action.SET_MODE, {"mode": "autonomous"}, "req-auto-cd"
            )
            provider.refresh_usage()

            first = workflow.step()
            self.assertEqual(first.status, "blocked")
            self.assertEqual(first.reason, "cooldown")

            obs = store.row(
                "SELECT status, reset_at FROM provider_observations "
                "WHERE campaign_id = ? ORDER BY id DESC LIMIT 1",
                campaign_id,
            )
            self.assertIsNotNone(obs)
            self.assertEqual(obs["status"], "cooldown")
            self.assertIsNotNone(obs["reset_at"])

            # Subsequent step is blocked by budget cooldown with zero subprocess launch.
            second = workflow.step()
            self.assertEqual(second.status, "blocked")
            self.assertEqual(second.reason, "cooldown")
            self.assertEqual(second.calls_made, 0)

            trace = [
                json.loads(line)
                for line in (provider_ws / "trace.jsonl").read_text("utf-8").splitlines()
            ]
            inference_trace = [row for row in trace if row["command"] == "inference"]
            self.assertEqual(len(inference_trace), 1)
