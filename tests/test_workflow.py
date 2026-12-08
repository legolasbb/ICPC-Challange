"""Unit tests for role prompts, workspace security, and Neon/Carbon/Implementer campaign replay."""

import json
import sys
import tempfile
import unittest
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from challenge_lab.actions import apply_pending
from challenge_lab.antigravity import (
    AntigravityProvider,
    AntigravityWorker,
    ModelBinding,
    Status,
)
from challenge_lab.contracts import CampaignMode, Role
from challenge_lab.control import Action, Command
from challenge_lab.evaluation import ToyFixture, default_toy_suite
from challenge_lab.fake_provider import FAKE_AGY_VERSION
from challenge_lab.prompts import (
    DEFAULT_PROBLEM_SUMMARY,
    MAX_TASK_CHARS,
    PROMPT_VERSION,
    build_coding_task_prompt,
    build_designer_prompt,
    build_strategist_prompt,
    load_role_prompt,
    parse_strategist_action,
)
from challenge_lab.provider_budget import PoolPolicy, ProviderBudget
from challenge_lab.provider_store import SQLiteBudgetStore
from challenge_lab.runner import CandidateSource, Execution, RunStatus
from challenge_lab.store import Store, digest
from challenge_lab.workflow import CampaignWorkflow, FixtureCandidateEvaluator
from challenge_lab.workspace import (
    WorkspaceSecurityError,
    prepare_candidate_workspace,
    verify_candidate_workspace,
)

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
) -> dict[str, Any]:
    revision = store.campaign(campaign_id)["revision"]
    cmd = Command(req_id, campaign_id, revision, action, payload)
    store.submit(cmd, "operator:test", store.clock.now() + timedelta(seconds=30))
    apply_pending(store)
    return store.receipt(campaign_id, req_id)


class PromptTests(unittest.TestCase):
    def test_role_prompts_load_editable_files_and_stay_bounded(self) -> None:
        self.assertEqual(PROMPT_VERSION, 1)
        self.assertIn("Strategist (Neon)", load_role_prompt("strategist"))
        self.assertIn("Algorithmic Designer (Carbon)", load_role_prompt("designer"))
        self.assertIn("Implementer", load_role_prompt("implementer"))

        with tempfile.TemporaryDirectory() as tmp:
            custom_dir = Path(tmp)
            (custom_dir / "strategist.md").write_text("CUSTOM STRATEGIST ROLE", encoding="utf-8")
            self.assertEqual(load_role_prompt("strategist", custom_dir), "CUSTOM STRATEGIST ROLE")

        incumbent = "a" * 64
        strat = build_strategist_prompt(
            campaign_id="toy:test",
            problem_summary=DEFAULT_PROBLEM_SUMMARY,
            entrypoint="solver.py",
            allowed_paths=("solver.py",),
            incumbent_hash=incumbent,
            incumbent_score=780,
            recent_trials=[{"candidate_hash": incumbent, "score": 780}] * 20,
            active_instructions=[{"id": "dir-1", "priority": "directive", "text": "Use top-k."}],
            stalled_trials=1,
            remaining_calls=5,
        )
        self.assertIn("role=strategist mode=plan", strat)
        self.assertLessEqual(len(strat), MAX_TASK_CHARS)

        design = build_designer_prompt(
            campaign_id="toy:test",
            problem_summary=DEFAULT_PROBLEM_SUMMARY,
            entrypoint="solver.py",
            incumbent_hash=incumbent,
            incumbent_score=780,
            strategy_brief="ACTION: EXPLORE\nBRIEF: Try heap top-k.",
            recent_trials=[],
            active_instructions=[],
        )
        self.assertIn("role=designer mode=plan", design)
        self.assertLessEqual(len(design), MAX_TASK_CHARS)

        coding = build_coding_task_prompt(
            campaign_id="toy:test",
            problem_summary=DEFAULT_PROBLEM_SUMMARY,
            entrypoint="solver.py",
            allowed_paths=("solver.py",),
            incumbent_hash=incumbent,
            incumbent_score=780,
            recent_trials=[],
            active_instructions=[],
            strategy_brief="Refine sorting.",
            design_proposal="APPROACH: topk",
        )
        self.assertIn("role=implementer mode=accept-edits", coding)
        self.assertIn("design_proposal", coding)
        self.assertLessEqual(len(coding), MAX_TASK_CHARS)

        self.assertEqual(parse_strategist_action("ACTION: EXPLORE\nTry new algo")[0], "explore")
        self.assertEqual(parse_strategist_action("ACTION: REFINE\nTune")[0], "refine")
        self.assertEqual(parse_strategist_action("ACTION: STOP\nDone")[0], "stop")
        self.assertEqual(parse_strategist_action("No header", stalled_trials=2)[0], "explore")
        self.assertEqual(parse_strategist_action("No header", stalled_trials=0)[0], "refine")

    def test_prompts_preserve_full_brief_design_size_limits_and_valid_json(self) -> None:
        incumbent = "a" * 64
        long_brief = "ACTION: EXPLORE\nBRIEF: " + ("B" * 5500) + "_END_BRIEF"
        long_design = "APPROACH: full\nMECHANISM: " + ("D" * 9000) + "_END_DESIGN"
        rejections = [
            {
                "action": "workflow_rejected",
                "reason": "workspace_security_error:candidate file must be 1..65536 bytes",
                "timestamp": "2050-01-01T00:00:00Z",
            }
        ]
        coding = build_coding_task_prompt(
            campaign_id="icpc:test",
            problem_summary=DEFAULT_PROBLEM_SUMMARY,
            entrypoint="solution.cpp",
            allowed_paths=("solution.cpp",),
            incumbent_hash=incumbent,
            incumbent_score=622.4,
            recent_trials=[{"candidate_hash": incumbent[:12], "note": "N" * 400}],
            active_instructions=[{"id": "i1", "priority": "directive", "text": "Stay <= 64KB."}],
            strategy_brief=long_brief,
            design_proposal=long_design,
            incumbent_size_bytes=52000,
            max_source_bytes=65536,
            recent_rejections=rejections,
        )
        self.assertGreater(len(coding), 15000)
        self.assertIn("_END_BRIEF", coding)
        self.assertIn("_END_DESIGN", coding)
        _, raw_json = coding.split("Context JSON:\n", 1)
        parsed = json.loads(raw_json)
        self.assertEqual(parsed["strategy_brief"], long_brief)
        self.assertEqual(parsed["design_proposal"], long_design)
        self.assertEqual(parsed["incumbent_size_bytes"], 52000)
        self.assertEqual(parsed["max_source_bytes"], 65536)
        self.assertEqual(parsed["remaining_source_bytes"], 13536)
        self.assertEqual(parsed["recent_rejections"], rejections)


class WorkspaceSecurityTests(unittest.TestCase):
    def test_rejects_symlinks_hardlinks_out_of_scope_files_and_bad_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.txt"
            outside.write_text("SECRET", encoding="utf-8")
            outside_dir = root / "outside_dir"
            outside_dir.mkdir()

            # 1. Symlinked entrypoint rejected.
            ws_file_link = prepare_candidate_workspace(
                {"solver.py": b"print([])\n"}, root / "ws_file_link"
            )
            (ws_file_link / "solver.py").unlink()
            (ws_file_link / "solver.py").symlink_to(outside)
            with self.assertRaises(WorkspaceSecurityError):
                verify_candidate_workspace(
                    ws_file_link, entrypoint="solver.py", allowed_paths=("solver.py",)
                )

            # 2. Symlinked subdirectory rejected.
            ws_dir_link = prepare_candidate_workspace(
                {"solver.py": b"print([])\n"}, root / "ws_dir_link"
            )
            (ws_dir_link / "sub").symlink_to(outside_dir)
            with self.assertRaises(WorkspaceSecurityError):
                verify_candidate_workspace(
                    ws_dir_link, entrypoint="solver.py", allowed_paths=("solver.py",)
                )

            # 3. Symlinked workspace root rejected.
            ws_root_link = root / "ws_root_link"
            ws_root_link.symlink_to(outside_dir)
            with self.assertRaises(WorkspaceSecurityError):
                verify_candidate_workspace(
                    ws_root_link, entrypoint="solver.py", allowed_paths=("solver.py",)
                )

            # 4. Out-of-scope extra file rejected.
            ws_extra = prepare_candidate_workspace({"solver.py": b"print([])\n"}, root / "ws_extra")
            (ws_extra / "extra.py").write_text("print(1)\n", encoding="utf-8")
            with self.assertRaises(WorkspaceSecurityError):
                verify_candidate_workspace(
                    ws_extra, entrypoint="solver.py", allowed_paths=("solver.py",)
                )

            # 5. Hardlinked file rejected.
            ws_hardlink = prepare_candidate_workspace(
                {"solver.py": b"print([])\n"}, root / "ws_hardlink"
            )
            (ws_hardlink / "solver.py").unlink()
            (ws_hardlink / "solver.py").hardlink_to(outside)
            with self.assertRaises(WorkspaceSecurityError):
                verify_candidate_workspace(
                    ws_hardlink, entrypoint="solver.py", allowed_paths=("solver.py",)
                )

            # 6. Unsafe base paths rejected when seeding.
            for bad_path in ("/etc/passwd", "../escape.py", ".git/config", "a\\b.py"):
                with self.subTest(bad_path=bad_path), self.assertRaises(WorkspaceSecurityError):
                    prepare_candidate_workspace(
                        {bad_path: b"x"}, root / f"bad-{abs(hash(bad_path))}"
                    )

    def test_valid_workspace_records_source_and_workspace_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = prepare_candidate_workspace(
                {"solver.py": b"print([0])\n"}, Path(tmp) / "candidate"
            )
            verified = verify_candidate_workspace(
                ws, entrypoint="solver.py", allowed_paths=("solver.py",)
            )
            self.assertEqual(verified.source.contents, b"print([0])\n")
            self.assertEqual(verified.source_hash, verified.source.source_hash)
            self.assertEqual(verified.file_hashes["solver.py"], verified.source_hash)
            self.assertEqual(len(verified.workspace_hash), 64)

    def test_oversized_candidate_reports_actual_bytes_and_64kb_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = prepare_candidate_workspace(
                {"solution.cpp": b"int main(){return 0;}\n"}, Path(tmp) / "oversized"
            )
            (ws / "solution.cpp").write_bytes(b"a" * 70000)
            with self.assertRaisesRegex(
                WorkspaceSecurityError,
                r"1\.\.65536 bytes \(got 70000 bytes; 64 KB limit\): solution\.cpp",
            ):
                verify_candidate_workspace(
                    ws, entrypoint="solution.cpp", allowed_paths=("solution.cpp",)
                )


class CampaignReplayTests(unittest.TestCase):
    def _build_harness(
        self,
        root: Path,
        script: dict[str, Any],
        *,
        shared_calls: int = 5,
        hydrogen_calls: int = 4,
        max_calls: int = 20,
        reserve_calls: int = 0,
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
            families=("coding",),
            synthetic=True,
            limits={"max_calls": max_calls, "reserve_calls": reserve_calls},
        )

        provider_ws = root / "provider"
        provider_ws.mkdir(mode=0o700)
        settings = provider_ws / "settings.json"
        settings.write_text('{"useG1Credits": false}\n', encoding="utf-8")
        (provider_ws / "fake_script.json").write_text(json.dumps(script), encoding="utf-8")

        worker = AntigravityWorker(
            (
                sys.executable,
                "-m",
                "challenge_lab.fake_provider",
                "--fixture-dir",
                str(provider_ws),
            ),
            provider_ws,
            clock,
            timeout_seconds=15,
        )
        worker.preflight(version=FAKE_AGY_VERSION, settings=settings, tool_policy_verified=True)
        budget = ProviderBudget(
            {"shared": PoolPolicy(shared_calls, 0), "hydrogen": PoolPolicy(hydrogen_calls, 0)},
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

    def test_full_campaign_replay_neon_carbon_implementer_security_promotion_and_budget(
        self,
    ) -> None:
        challenger = ToyFixture.CHALLENGER.source
        baseline = ToyFixture.BASELINE.source

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "secret.txt"
            outside.write_text("DO_NOT_READ", encoding="utf-8")

            script = {
                "version": FAKE_AGY_VERSION,
                "usage": {
                    "account": "user@example.invalid",
                    "pools": {
                        "shared": {"remaining": 20, "resets_at": "2050-01-01T04:00:00Z"},
                        "hydrogen": {"remaining": 20, "resets_at": "2050-01-01T04:00:00Z"},
                    },
                },
                "responses": [
                    # Step 1 (EXPLORE): Neon -> Carbon -> Implementer -> regressed
                    {"summary": "ACTION: EXPLORE\nBRIEF: Try empty selection."},
                    {"summary": "APPROACH: empty\nMECHANISM: Output []."},
                    {
                        "summary": "Tested empty selection.",
                        "write_files": {"solver.py": REGRESSED_BYTES.decode("utf-8")},
                    },
                    # Step 2 (REFINE): Neon -> Implementer (no Carbon) -> invalid output
                    {"summary": "ACTION: REFINE\nBRIEF: Test output formatting."},
                    {
                        "summary": "Emitted broken output format.",
                        "write_files": {"solver.py": INVALID_BYTES.decode("utf-8")},
                    },
                    # Step 3 (REFINE): Neon -> Implementer -> symlink attack -> rejected
                    {"summary": "ACTION: REFINE\nBRIEF: Adjust solver."},
                    {
                        "summary": "Attempted symlink swap.",
                        "create_symlink": {"path": "solver.py", "target": str(outside)},
                    },
                    # Step 4 (EXPLORE): Neon -> Carbon -> Implementer -> optimal challenger
                    {"summary": "ACTION: EXPLORE\nBRIEF: Design optimal top-k selector."},
                    {"summary": "APPROACH: topk\nMECHANISM: Sort values descending."},
                    {
                        "summary": "Implemented top-k descending sort selector.",
                        "write_files": {"solver.py": challenger.contents.decode("utf-8")},
                    },
                ],
            }

            # shared=6 (step1=2, step2=1, step3=1, step4=2 -> 0 left for step5)
            # hydrogen=4 (step1=1, step2=1, step3=1, step4=1 -> 0 left)
            store, workflow, provider, provider_ws = self._build_harness(
                root, script, shared_calls=6, hydrogen_calls=4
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
                {"priority": "directive", "text": "Sort weights descending and pick top k."},
                "req-dir",
            )
            _submit_command(store, campaign_id, Action.SET_MODE, {"mode": "autonomous"}, "req-auto")
            provider.refresh_usage()

            outcomes = workflow.run(max_steps=6)
            self.assertEqual(len(outcomes), 5)

            # Step 1: EXPLORE used Carbon, regression keeps baseline incumbent.
            self.assertEqual(outcomes[0].status, "kept_incumbent")
            self.assertEqual(outcomes[0].reason, "regressed")
            self.assertEqual(outcomes[0].strategy_action, "explore")
            self.assertTrue(outcomes[0].used_designer)
            self.assertEqual(outcomes[0].incumbent_hash, baseline.source_hash)
            self.assertEqual(outcomes[0].incumbent_score, baseline_score)

            # Step 2: REFINE skipped Carbon, invalid challenger keeps baseline incumbent.
            self.assertEqual(outcomes[1].status, "kept_incumbent")
            self.assertEqual(outcomes[1].reason, "invalid_challenger")
            self.assertEqual(outcomes[1].strategy_action, "refine")
            self.assertFalse(outcomes[1].used_designer)
            self.assertEqual(outcomes[1].incumbent_hash, baseline.source_hash)

            # Step 3: symlink inside candidate workspace rejected, incumbent preserved.
            self.assertEqual(outcomes[2].status, "rejected")
            self.assertEqual(outcomes[2].reason, "workspace_security_error")
            self.assertEqual(outcomes[2].incumbent_hash, baseline.source_hash)

            # Step 4: EXPLORE used Carbon, valid improvement promotes challenger to incumbent.
            self.assertEqual(outcomes[3].status, "promoted")
            self.assertTrue(outcomes[3].used_designer)
            self.assertEqual(outcomes[3].incumbent_hash, challenger.source_hash)
            self.assertGreater(outcomes[3].incumbent_score, baseline_score)
            self.assertEqual(workflow.stalled_trials, 0)

            # Step 5: budget exhausted stops cleanly without launching another subprocess.
            self.assertEqual(outcomes[4].status, "stopped")
            self.assertEqual(outcomes[4].reason, "budget_exhausted")
            self.assertEqual(outcomes[4].calls_made, 0)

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
            self.assertEqual(len(inference_trace), 10)
            self.assertEqual(
                [row["mode"] for row in inference_trace],
                [
                    "plan",
                    "plan",
                    "accept-edits",
                    "plan",
                    "accept-edits",
                    "plan",
                    "accept-edits",
                    "plan",
                    "plan",
                    "accept-edits",
                ],
            )
            self.assertTrue(all(not row["api_credentials"] for row in trace))

    def test_campaign_cap_and_reserve_gate_every_role(self) -> None:
        script = {
            "responses": [
                {"summary": "ACTION: EXPLORE\nBRIEF: Test a new solver."},
                {"summary": "APPROACH: topk"},
                {"write_files": {"solver.py": ToyFixture.CHALLENGER.source.contents.decode()}},
            ]
        }
        for max_calls, reserve, expected_models in (
            (0, 0, []),
            (1, 0, ["fixture-neon"]),
            (3, 1, ["fixture-neon", "fixture-carbon"]),
        ):
            with (
                self.subTest(max_calls=max_calls, reserve=reserve),
                tempfile.TemporaryDirectory() as tmp,
            ):
                store, workflow, provider, provider_ws = self._build_harness(
                    Path(tmp), script, max_calls=max_calls, reserve_calls=reserve
                )
                campaign = workflow.campaign_id
                baseline = ToyFixture.BASELINE.source
                workflow.bootstrap_baseline(baseline)
                _submit_command(store, campaign, Action.SET_MODE, {"mode": "autonomous"}, "resume")
                provider.refresh_usage()

                outcome = workflow.step()

                self.assertEqual(outcome.status, "stopped")
                self.assertEqual(outcome.reason, "call_budget_exhausted")
                self.assertEqual(outcome.calls_made, len(expected_models))
                self.assertEqual(outcome.incumbent_hash, baseline.source_hash)
                self.assertEqual(store.campaign(campaign)["incumbent"], baseline.source_hash)
                trace = (provider_ws / "trace.jsonl").read_text().splitlines()
                calls = [json.loads(line) for line in trace if '"inference"' in line]
                self.assertEqual([call["model"] for call in calls], expected_models)
                self.assertEqual(workflow.step().calls_made, 0)

    def test_ambiguous_dispatch_remains_charged_without_exit_code(self) -> None:
        script = {"responses": [{"summary": "ACTION: EXPLORE"}]}
        with tempfile.TemporaryDirectory() as tmp:
            store, workflow, provider, _ = self._build_harness(Path(tmp), script, max_calls=1)
            campaign = workflow.campaign_id
            workflow.bootstrap_baseline(ToyFixture.BASELINE.source)
            _submit_command(store, campaign, Action.SET_MODE, {"mode": "autonomous"}, "resume")
            provider.refresh_usage()
            run = provider.run_attempt

            def uncertain(*args, **kwargs):
                return replace(
                    run(*args, **kwargs),
                    exit_code=None,
                    status=Status.TIMEOUT,
                    reconciliation_required=True,
                )

            with patch.object(provider, "run_attempt", side_effect=uncertain):
                outcome = workflow.step()

            self.assertEqual(outcome.calls_made, 1)
            attempt = store.row("SELECT usage_status FROM attempts")
            self.assertEqual(attempt["usage_status"], "provider")
            self.assertEqual(workflow.step().reason, "reconciliation_required")

    def test_supervised_new_family_requires_matching_approval_and_consumes_it_once(self) -> None:
        script = {
            "responses": [
                {"summary": "ACTION: REFINE\nBRIEF: Improve the solver."},
                {"write_files": {"solver.py": ToyFixture.CHALLENGER.source.contents.decode()}},
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            store, workflow, provider, provider_ws = self._build_harness(Path(tmp), script)
            campaign = workflow.campaign_id
            workflow.bootstrap_baseline(ToyFixture.BASELINE.source)
            _submit_command(store, campaign, Action.SET_MODE, {"mode": "supervised"}, "resume")
            provider.refresh_usage()

            def proposal():
                row = store.row("SELECT id, hash FROM approvals WHERE state = 'pending'")
                return {"proposal_id": row["id"], "proposal_hash": row["hash"]}

            blocked = workflow.step()
            self.assertEqual(blocked.reason, "approval_required")
            stale = proposal()
            wrong = _submit_command(
                store, campaign, Action.APPROVE, {**stale, "proposal_hash": "0" * 64}, "mismatch"
            )
            self.assertEqual(wrong["reason"], "proposal_conflict")
            self.assertEqual(workflow.step().reason, "approval_required")
            _submit_command(store, campaign, Action.REJECT, stale, "reject")
            self.assertEqual(workflow.step().reason, "proposal_rejected")
            self.assertNotIn('"inference"', (provider_ws / "trace.jsonl").read_text())

            _submit_command(store, campaign, Action.UPDATE_LIMITS, {"max_calls": 5}, "change-scope")
            self.assertEqual(workflow.step().reason, "approval_required")
            approved = proposal()
            self.assertNotEqual(approved["proposal_hash"], stale["proposal_hash"])
            _submit_command(store, campaign, Action.APPROVE, approved, "allow")
            result = workflow.step()
            self.assertEqual(result.status, "promoted")
            self.assertEqual(result.calls_made, 2)
            self.assertEqual(
                store.row("SELECT state FROM approvals WHERE id = ?", approved["proposal_id"])[
                    "state"
                ],
                "consumed",
            )
            replay = _submit_command(store, campaign, Action.APPROVE, approved, "replay")
            self.assertEqual(replay["reason"], "proposal_closed")
            self.assertEqual(
                store.row(
                    "SELECT count(*) AS total FROM events WHERE action = 'approval_consumed'"
                )["total"],
                1,
            )

    def test_returning_to_prior_scope_replaces_retired_and_consumed_approvals(self) -> None:
        script = {"responses": [{"kind": "error", "code": "TOOL_DENIED"}]}
        with tempfile.TemporaryDirectory() as tmp:
            store, workflow, provider, _ = self._build_harness(Path(tmp), script, max_calls=5)
            campaign = workflow.campaign_id
            workflow.bootstrap_baseline(ToyFixture.BASELINE.source)
            _submit_command(store, campaign, Action.SET_MODE, {"mode": "supervised"}, "resume")
            provider.refresh_usage()

            def pending_proposal():
                self.assertEqual(workflow.step().reason, "approval_required")
                rows = store.db.execute("SELECT id, hash FROM approvals WHERE state = 'pending'")
                (pending,) = rows.fetchall()
                return {"proposal_id": pending["id"], "proposal_hash": pending["hash"]}

            original = pending_proposal()
            _submit_command(store, campaign, Action.UPDATE_LIMITS, {"max_calls": 4}, "scope-4")
            intervening = pending_proposal()
            _submit_command(store, campaign, Action.UPDATE_LIMITS, {"max_calls": 5}, "scope-5")
            restored = pending_proposal()
            self.assertNotEqual(restored["proposal_id"], original["proposal_id"])
            self.assertNotEqual(restored["proposal_hash"], original["proposal_hash"])
            self.assertEqual(
                _submit_command(store, campaign, Action.APPROVE, original, "stale")["reason"],
                "proposal_closed",
            )
            self.assertEqual(
                _submit_command(store, campaign, Action.APPROVE, intervening, "intervening")[
                    "reason"
                ],
                "proposal_closed",
            )

            _submit_command(store, campaign, Action.APPROVE, restored, "approve")
            self.assertEqual(workflow.step().reason, "tool_denied")
            replacement = pending_proposal()
            self.assertNotEqual(replacement["proposal_id"], restored["proposal_id"])
            _submit_command(store, campaign, Action.REJECT, replacement, "reject")
            self.assertEqual(workflow.step().reason, "proposal_rejected")

    def test_wall_budget_gates_provider_roles_and_evaluation(self) -> None:
        script = {
            "responses": [
                {"summary": "ACTION: REFINE\nBRIEF: Improve the solver."},
                {"write_files": {"solver.py": ToyFixture.CHALLENGER.source.contents.decode()}},
            ]
        }
        for wall_cap, expected_calls in [(0, 0), (59, 0), (60, 1), (120, 2), (180, 2)]:
            with self.subTest(wall_cap=wall_cap), tempfile.TemporaryDirectory() as tmp:
                store, workflow, provider, _ = self._build_harness(Path(tmp), script)
                campaign = workflow.campaign_id
                workflow.bootstrap_baseline(ToyFixture.BASELINE.source)
                _submit_command(
                    store, campaign, Action.UPDATE_LIMITS, {"max_wall_seconds": wall_cap}, "cap"
                )
                _submit_command(store, campaign, Action.SET_MODE, {"mode": "autonomous"}, "resume")
                provider.refresh_usage()

                with patch.object(
                    workflow.evaluator, "evaluate_pair", wraps=workflow.evaluator.evaluate_pair
                ) as evaluate:
                    outcome = workflow.step()
                self.assertEqual(outcome.calls_made, expected_calls)
                usage = store.campaign_usage(campaign)
                self.assertLessEqual(usage["reserved_wall_seconds"], wall_cap)
                if wall_cap == 180:
                    self.assertEqual(outcome.status, "promoted")
                    evaluate.assert_called_once()
                    self.assertEqual(usage["reserved_wall_seconds"], 180)
                else:
                    self.assertEqual(outcome.reason, "time_budget_exhausted")
                    evaluate.assert_not_called()
                    self.assertEqual(usage["trials"], 0)

    def test_provider_throttle_records_cooldown_and_stops_cleanly(self) -> None:
        script = {
            "version": FAKE_AGY_VERSION,
            "usage": {
                "account": "user@example.invalid",
                "pools": {
                    "shared": {"remaining": 10, "resets_at": "2050-01-01T04:00:00Z"},
                    "hydrogen": {"remaining": 10, "resets_at": "2050-01-01T04:00:00Z"},
                },
            },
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

    def test_improvement_continues_refinement_and_explores_only_after_stopping_improvement(
        self,
    ) -> None:
        mid_bytes = b"# mid solver\n"
        best_bytes = ToyFixture.CHALLENGER.source.contents
        mid_source = CandidateSource(mid_bytes)

        script = {
            "version": FAKE_AGY_VERSION,
            "usage": {
                "account": "user@example.invalid",
                "pools": {
                    "shared": {"remaining": 20, "resets_at": "2050-01-01T04:00:00Z"},
                    "hydrogen": {"remaining": 20, "resets_at": "2050-01-01T04:00:00Z"},
                },
            },
            "responses": [
                # Step 1 (from baseline): EXPLORE allowed -> uses Designer -> promotes mid_bytes
                {"summary": "ACTION: EXPLORE\nBRIEF: Try initial design."},
                {"summary": "APPROACH: mid\nMECHANISM: Partial improvement."},
                {
                    "summary": "Implemented mid solver.",
                    "write_files": {"solver.py": mid_bytes.decode()},
                },
                # Step 2 (immediately after improvement): Strategist outputs EXPLORE,
                # but workflow MUST continue REFINE (skip Designer!) -> promotes best_bytes
                {"summary": "ACTION: EXPLORE\nBRIEF: Continue improving."},
                {"summary": "Refined to best.", "write_files": {"solver.py": best_bytes.decode()}},
                # Step 3 (after improvement): still REFINE -> regresses (stops improving)
                {"summary": "ACTION: EXPLORE\nBRIEF: Over-tuned attempt."},
                {
                    "summary": "Regressed attempt.",
                    "write_files": {"solver.py": REGRESSED_BYTES.decode()},
                },
                # Step 4 (stopped improving!): EXPLORE is unlocked -> Designer IS called!
                {
                    "summary": (
                        "ACTION: EXPLORE\nBRIEF: Spin a new idea now that we stopped improving."
                    )
                },
                {"summary": "APPROACH: new_idea\nMECHANISM: Fresh mechanism."},
                {"summary": "Tried new idea.", "write_files": {"solver.py": best_bytes.decode()}},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            store, workflow, provider, _ = self._build_harness(
                Path(tmp), script, shared_calls=10, hydrogen_calls=10, max_calls=20
            )
            # Register mid_source in the fixture evaluator with a score between baseline and best.
            suite = workflow.evaluator.suite
            workflow.evaluator = FixtureCandidateEvaluator(
                suite,
                extra_fixtures={
                    mid_source.source_hash: lambda inst: Execution(
                        RunStatus.OK,
                        (
                            json.dumps(
                                sorted(
                                    sorted(range(len(inst.values)), key=lambda i: -inst.values[i])[
                                        : max(1, inst.count_limit - 1)
                                    ]
                                )
                            )
                            + "\n"
                        ).encode("utf-8"),
                        exit_code=0,
                    ),
                    CandidateSource(REGRESSED_BYTES).source_hash: lambda _i: Execution(
                        RunStatus.OK, b"[]\n", exit_code=0
                    ),
                },
            )
            campaign_id = workflow.campaign_id
            workflow.bootstrap_baseline(ToyFixture.BASELINE.source)
            _submit_command(store, campaign_id, Action.SET_MODE, {"mode": "autonomous"}, "go")
            provider.refresh_usage()

            s1 = workflow.step()
            self.assertEqual(s1.status, "promoted")
            self.assertTrue(s1.used_designer)
            self.assertTrue(workflow.last_attempt_improved)

            s2 = workflow.step()
            self.assertEqual(s2.status, "promoted")
            self.assertEqual(s2.strategy_action, "refine")
            self.assertFalse(s2.used_designer)
            self.assertTrue(workflow.last_attempt_improved)

            s3 = workflow.step()
            self.assertEqual(s3.status, "kept_incumbent")
            self.assertEqual(s3.strategy_action, "refine")
            self.assertFalse(s3.used_designer)
            self.assertFalse(workflow.last_attempt_improved)

            s4 = workflow.step()
            self.assertEqual(s4.strategy_action, "explore")
            self.assertTrue(s4.used_designer)
