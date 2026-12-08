"""Lean Option-1 campaign loop: Neon (plan) -> optional Carbon (plan) -> Implementer (edits)."""

import asyncio
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from ._wire import dump_json
from .actions import (
    MAINTENANCE_FAMILY,
    WORKFLOW_PROPOSAL_KIND,
    add_job,
    apply_pending,
    set_job_cancelled,
)
from .antigravity import AgentMode, AntigravityProvider, Attempt, PreflightError, Status
from .clock import Clock
from .contracts import CampaignMode, JobPacket, Role, _read_time
from .evaluation import (
    CaseResult,
    CaseStatus,
    Comparison,
    Decision,
    EvaluationResult,
    FrozenSuite,
    PairedEvaluation,
    ToyFixture,
    compare_evaluations,
    evaluate_pair,
    score_case,
)
from .prompts import (
    DEFAULT_PROBLEM_SUMMARY,
    build_coding_task_prompt,
    build_designer_prompt,
    build_strategist_prompt,
    parse_strategist_action,
)
from .provider_budget import BudgetReason, ProviderBudget
from .runner import MAX_SOURCE_BYTES, CandidateSource, DockerRunner, Execution, RunStatus
from .store import Row, Store, digest, json_text
from .toy import ToyInstance
from .workspace import (
    WorkspaceSecurityError,
    prepare_candidate_workspace,
    verify_candidate_workspace,
)

_BUDGET_STOP_REASONS = {BudgetReason.EXHAUSTED, BudgetReason.RESERVE_REQUIRED}
_COOLDOWN_REASONS = {BudgetReason.COOLDOWN, Status.THROTTLED}
_AUTH_REASONS = {BudgetReason.AUTH_REQUIRED, Status.AUTH_REQUIRED}
_BLOCKING_REASONS = {
    BudgetReason.QUOTA_UNKNOWN,
    BudgetReason.ENTITLEMENT,
    BudgetReason.RECONCILE,
    Status.ENTITLEMENT,
    Status.MODEL_UNAVAILABLE,
    Status.PREFLIGHT_REQUIRED,
    Status.MODE_BLOCKED,
}


class CandidateEvaluator(Protocol):
    """Pluggable evaluation boundary (toy fixture, Docker runner, or real ICPC adapter)."""

    def evaluate_baseline(self, source: CandidateSource) -> EvaluationResult: ...

    def evaluate_pair(
        self, baseline: CandidateSource, challenger: CandidateSource
    ) -> PairedEvaluation: ...


class DockerCandidateEvaluator:
    """Evaluates arbitrary Python candidates in disposable Docker containers."""

    def __init__(
        self,
        suite: FrozenSuite,
        runner: DockerRunner,
        *,
        repetitions: int = 1,
        order_seed: int = 0,
    ) -> None:
        self.suite = suite
        self.runner = runner
        self.repetitions = repetitions
        self.order_seed = order_seed
        self._env_hash = sha256(
            json.dumps(
                runner.environment, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        ).hexdigest()

    def _failed_result(
        self, source: CandidateSource, execution: Execution, artifact_hash: str | None = None
    ) -> EvaluationResult:
        cases = tuple(
            score_case(case, execution, repetition=rep)
            for rep in range(self.repetitions)
            for case in self.suite.cases
        )
        return EvaluationResult(
            source.source_hash,
            artifact_hash,
            self.suite.manifest_hash,
            self._env_hash,
            cases,
        )

    def evaluate_baseline(self, source: CandidateSource) -> EvaluationResult:
        built = self.runner.build(source, self.suite.resources)
        if built.candidate is None:
            return self._failed_result(source, built.execution)
        paired = evaluate_pair(
            self.suite,
            built.candidate,
            built.candidate,
            runner=self.runner,
            repetitions=self.repetitions,
            order_seed=self.order_seed,
        )
        return paired.baseline

    def evaluate_pair(
        self, baseline: CandidateSource, challenger: CandidateSource
    ) -> PairedEvaluation:
        built_base = self.runner.build(baseline, self.suite.resources)
        if built_base.candidate is None:
            base_eval = self._failed_result(baseline, built_base.execution)
            chal_eval = self._failed_result(challenger, Execution(RunStatus.INFRA_ERROR))
            return PairedEvaluation(
                base_eval,
                chal_eval,
                Comparison(
                    Decision.INCONCLUSIVE,
                    "baseline build failed",
                    (),
                    base_eval.has_protected_cases,
                ),
                self.order_seed,
            )
        built_chal = self.runner.build(challenger, self.suite.resources)
        if built_chal.candidate is None:
            base_eval = self.evaluate_baseline(baseline)
            chal_status = (
                built_chal.execution
                if built_chal.execution.status is not RunStatus.OK
                else Execution(RunStatus.CRASH)
            )
            chal_eval = self._failed_result(challenger, chal_status)
            return PairedEvaluation(
                base_eval,
                chal_eval,
                Comparison(
                    Decision.INVALID_CHALLENGER,
                    "challenger build failed",
                    (),
                    base_eval.has_protected_cases,
                ),
                self.order_seed,
            )
        return evaluate_pair(
            self.suite,
            built_base.candidate,
            built_chal.candidate,
            runner=self.runner,
            repetitions=self.repetitions,
            order_seed=self.order_seed,
        )


class FixtureCandidateEvaluator:
    """Offline deterministic evaluator for trusted fixtures only. Never executes arbitrary code."""

    def __init__(
        self,
        suite: FrozenSuite,
        *,
        extra_fixtures: Mapping[str, Callable[[ToyInstance], Execution]] | None = None,
        repetitions: int = 1,
        order_seed: int = 0,
    ) -> None:
        self.suite = suite
        self.repetitions = repetitions
        self.order_seed = order_seed
        self._builtin: dict[str, ToyFixture] = {
            fixture.source.source_hash: fixture for fixture in ToyFixture
        }
        self._extra: dict[str, Callable[[ToyInstance], Execution]] = dict(extra_fixtures or {})
        self._env_hash = sha256(b'{"runner":"trusted-toy-fixtures-v1"}').hexdigest()

    def _run_fixture(self, source: CandidateSource, instance: ToyInstance) -> Execution:
        fixture = self._builtin.get(source.source_hash)
        if fixture is not None:
            if fixture is ToyFixture.BASELINE:
                output = dump_json(list(range(instance.count_limit))) + b"\n"
            else:
                ranked = sorted(
                    range(len(instance.values)), key=lambda index: -instance.values[index]
                )[: instance.count_limit]
                output = dump_json(sorted(ranked)) + b"\n"
            limit = self.suite.resources.max_output_bytes
            if len(output) > limit:
                return Execution(RunStatus.OUTPUT_LIMIT, output[:limit])
            return Execution(RunStatus.OK, output, exit_code=0)
        callback = self._extra.get(source.source_hash)
        if callback is not None:
            return callback(instance)
        return Execution(RunStatus.CRASH, stderr=b"unregistered candidate fixture", exit_code=1)

    def _eval_single(self, source: CandidateSource) -> EvaluationResult:
        cases: list[CaseResult] = []
        for repetition in range(self.repetitions):
            for case in self.suite.cases:
                execution = self._run_fixture(source, case.instance)
                cases.append(score_case(case, execution, repetition=repetition))
        return EvaluationResult(
            source.source_hash,
            None,
            self.suite.manifest_hash,
            self._env_hash,
            tuple(cases),
        )

    def evaluate_baseline(self, source: CandidateSource) -> EvaluationResult:
        fixture = self._builtin.get(source.source_hash)
        if fixture is not None:
            return evaluate_pair(
                self.suite,
                fixture,
                fixture,
                repetitions=self.repetitions,
                order_seed=self.order_seed,
            ).baseline
        return self._eval_single(source)

    def evaluate_pair(
        self, baseline: CandidateSource, challenger: CandidateSource
    ) -> PairedEvaluation:
        base_fixture = self._builtin.get(baseline.source_hash)
        chal_fixture = self._builtin.get(challenger.source_hash)
        if base_fixture is not None and chal_fixture is not None:
            return evaluate_pair(
                self.suite,
                base_fixture,
                chal_fixture,
                repetitions=self.repetitions,
                order_seed=self.order_seed,
            )
        base_eval = self._eval_single(baseline)
        chal_eval = self._eval_single(challenger)
        return PairedEvaluation(
            base_eval,
            chal_eval,
            compare_evaluations(base_eval, chal_eval),
            self.order_seed,
        )


@dataclass(frozen=True, slots=True)
class StepOutcome:
    status: str
    reason: str
    incumbent_hash: str | None
    incumbent_score: float | int | None
    candidate_hash: str | None = None
    candidate_score: float | int | None = None
    calls_made: int = 0
    strategy_action: str | None = None
    used_designer: bool = False
    agent_summary: str | None = None


class _DispatchBlocked(Exception):
    def __init__(self, status: str, reason: str) -> None:
        self.status = status
        self.reason = reason


class CampaignWorkflow:
    """Orchestrate Neon (plan), optional Carbon (plan), and Implementer (accept-edits)."""

    def __init__(
        self,
        store: Store,
        campaign_id: str,
        provider: AntigravityProvider,
        evaluator: CandidateEvaluator,
        *,
        entrypoint: str = "solver.py",
        allowed_paths: tuple[str, ...] = ("solver.py",),
        problem_summary: str = DEFAULT_PROBLEM_SUMMARY,
        agent_role: Role = Role.IMPLEMENTER,
        family_id: str | None = None,
        prompts_dir: Path | None = None,
        explore_after_stalls: int = 2,
        step_timeout_seconds: int = 120,
        implementer_timeout_seconds: int | None = None,
        budget: ProviderBudget | None = None,
        clock: Clock | None = None,
        observe_usage: bool = False,
    ) -> None:
        self.store = store
        self.campaign_id = campaign_id
        self.provider = provider
        self.evaluator = evaluator
        self.entrypoint = entrypoint
        self.allowed_paths = allowed_paths
        self.problem_summary = problem_summary
        self.agent_role = agent_role
        self.family_id = family_id
        self.prompts_dir = prompts_dir
        self.explore_after_stalls = explore_after_stalls
        self.step_timeout_seconds = step_timeout_seconds
        self.implementer_timeout_seconds = (
            min(step_timeout_seconds * 2, 3600)
            if implementer_timeout_seconds is None
            else implementer_timeout_seconds
        )
        self.budget = budget
        self.clock = clock if clock is not None else store.clock
        self.observe_usage = observe_usage
        self.active_provider_job: str | None = None
        self.stalled_trials = self.store.row(
            "SELECT count(*) AS stalls FROM events WHERE campaign_id = ? "
            "AND action IN ('candidate_rejected', 'workspace_rejected', 'workflow_rejected') "
            "AND sequence > coalesce((SELECT max(sequence) FROM events WHERE campaign_id = ? "
            "AND action = 'candidate_promoted'), 0)",
            campaign_id,
            campaign_id,
        )["stalls"]
        latest_outcome = self.store.row(
            "SELECT action FROM events WHERE campaign_id = ? "
            "AND action IN ('candidate_promoted', 'candidate_rejected', "
            "'workspace_rejected', 'workflow_rejected') "
            "ORDER BY sequence DESC LIMIT 1",
            campaign_id,
        )
        self.last_attempt_improved = (
            latest_outcome is not None and latest_outcome["action"] == "candidate_promoted"
        )

    def bootstrap_baseline(self, source: CandidateSource) -> EvaluationResult:
        """Evaluate and persist the initial baseline candidate as the campaign incumbent."""
        result = self.evaluator.evaluate_baseline(source)
        if result.aggregate is None:
            raise ValueError("baseline candidate failed evaluation")
        source_hash = self.store.artifacts.put(source.contents)
        assert source_hash == source.source_hash
        with self.store.write():
            campaign = self.store.campaign(self.campaign_id)
            self.store.register_artifact(source_hash, len(source.contents))
            self.store.db.execute(
                "INSERT INTO candidates (campaign_id, hash, spec_hash, evaluation_hash, "
                "raw_score, ranking, validated, approved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, 1, ?) "
                "ON CONFLICT(campaign_id, hash) DO UPDATE SET "
                "raw_score = excluded.raw_score, ranking = excluded.ranking, "
                "validated = 1, approved = 1",
                (
                    self.campaign_id,
                    source_hash,
                    campaign["spec_hash"],
                    campaign["evaluation_hash"],
                    result.aggregate,
                    result.aggregate,
                    self.store.now(),
                ),
            )
            self._record_dev_trials(campaign["evaluation_hash"], source_hash, result)
            self.store.db.execute(
                "UPDATE campaigns SET incumbent = ?, revision = revision + 1 WHERE id = ?",
                (source_hash, self.campaign_id),
            )
            self.store.event(
                self.campaign_id,
                "baseline_established",
                artifact_hash=source_hash,
                reason=f"score={result.aggregate}",
            )
        return result

    def _record_dev_trials(
        self, evaluation_hash: str, candidate_hash: str, evaluation: EvaluationResult
    ) -> None:
        dev_index = 0
        for case in evaluation.cases:
            if case.stage.protected:
                continue
            self.store.db.execute(
                "INSERT OR REPLACE INTO trials(campaign_id, candidate_hash, evaluation_hash, "
                "case_manifest_hash, seed, environment_hash, repetition, tier, raw_score, "
                "ranking, valid) VALUES (?, ?, ?, ?, ?, ?, ?, 'development', ?, ?, ?)",
                (
                    self.campaign_id,
                    candidate_hash,
                    evaluation_hash,
                    evaluation.manifest_hash,
                    dev_index,
                    evaluation.environment_hash,
                    case.repetition,
                    case.toy_score,
                    case.toy_score,
                    int(case.status is CaseStatus.OK),
                ),
            )
            dev_index += 1

    def _incumbent_info(self, incumbent_hash: str | None) -> tuple[str | None, float | int | None]:
        if incumbent_hash is None:
            return None, None
        row = self.store.row(
            "SELECT hash, raw_score FROM candidates WHERE campaign_id = ? AND hash = ?",
            self.campaign_id,
            incumbent_hash,
        )
        if row is None:
            return incumbent_hash, None
        return row["hash"], row["raw_score"]

    def _remaining_calls_hint(self, limits: Mapping[str, int], used_calls: int) -> int | None:
        candidates: list[int] = []
        candidates.append(max(0, limits["max_calls"] - limits["reserve_calls"] - used_calls))
        if self.budget is not None:
            pool_rem = [
                pool.remaining
                for pool in self.budget.state.pools.values()
                if pool.remaining is not None and pool.quota_known
            ]
            if pool_rem:
                candidates.append(min(pool_rem))
        return min(candidates) if candidates else None

    def _select_family(self) -> Row | None:
        rows = self.store.db.execute(
            "SELECT * FROM families WHERE campaign_id = ? AND enabled = 1 AND id != ? ORDER BY id",
            (self.campaign_id, MAINTENANCE_FAMILY),
        ).fetchall()
        return next((row for row in rows if self.family_id in (None, row["id"])), None)

    def _active_instructions(self) -> list[dict[str, object]]:
        rows = self.store.db.execute(
            "SELECT id, priority, text, state FROM instructions "
            "WHERE campaign_id = ? AND state IN ('pending', 'delivered', 'acknowledged') "
            "ORDER BY rowid",
            (self.campaign_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def _recent_trials(self) -> list[dict[str, object]]:
        rows = self.store.db.execute(
            "SELECT hash, raw_score, validated, approved FROM candidates "
            "WHERE campaign_id = ? ORDER BY rowid DESC LIMIT 8",
            (self.campaign_id,),
        ).fetchall()
        return [
            {
                "candidate_hash": row["hash"],
                "score": row["raw_score"],
                "valid": bool(row["validated"]),
                "approved": bool(row["approved"]),
            }
            for row in rows
        ]

    def _recent_rejections(self) -> list[dict[str, object]]:
        rows = self.store.db.execute(
            "SELECT action, reason, timestamp FROM events WHERE campaign_id = ? "
            "AND action IN ('workspace_rejected', 'workflow_rejected') "
            "ORDER BY sequence DESC LIMIT 4",
            (self.campaign_id,),
        ).fetchall()
        return [
            {
                "action": row["action"],
                "reason": row["reason"] or "",
                "timestamp": row["timestamp"],
            }
            for row in rows
        ]

    def _expire_instructions(self) -> None:
        now = self.store.now()
        with self.store.write():
            self.store.db.execute(
                "UPDATE instructions SET state = 'expired' WHERE campaign_id = ? "
                "AND expires_at <= ? AND state IN ('pending', 'delivered', 'acknowledged')",
                (self.campaign_id, now),
            )

    def _acknowledge_instructions(self, instruction_ids: list[str]) -> None:
        if not instruction_ids:
            return
        with self.store.write():
            for inst_id in instruction_ids:
                self.store.db.execute(
                    "UPDATE instructions SET state = 'acknowledged' "
                    "WHERE campaign_id = ? AND id = ? AND state IN ('pending', 'delivered')",
                    (self.campaign_id, inst_id),
                )

    def _new_family_proposal(
        self, campaign: Row, family: Row, instructions: list[dict[str, object]]
    ) -> str | None:
        if campaign["mode"] != CampaignMode.SUPERVISED or family["established"]:
            return None

        inputs = {
            "hypothesis": "Run one candidate trial in a new family.",
            "spec_hash": campaign["spec_hash"],
            "evaluation_hash": campaign["evaluation_hash"],
            "config_hash": campaign["config_hash"],
            "entrypoint": self.entrypoint,
            "allowed_paths": self.allowed_paths,
            "problem_hash": digest(self.problem_summary),
            "instructions_hash": digest(
                [{k: v for k, v in item.items() if k != "state"} for item in instructions]
            ),
        }
        proposal_input = json_text(inputs)
        with self.store.write():
            proposals = self.store.db.execute(
                "SELECT jobs.*, approvals.state AS approval_state FROM jobs "
                "JOIN approvals ON jobs.id = approvals.job_id "
                "WHERE jobs.campaign_id = ? AND jobs.kind = ? AND jobs.family_id = ? "
                "ORDER BY jobs.sequence DESC",
                (self.campaign_id, WORKFLOW_PROPOSAL_KIND, family["id"]),
            ).fetchall()
            matching = []
            for proposal in proposals:
                if (
                    proposal["parent_hash"] == campaign["incumbent"]
                    and proposal["input"] == proposal_input
                ):
                    matching.append(proposal)
                elif proposal["state"] == "queued":
                    set_job_cancelled(self.store, proposal, reason="approval_scope_changed")
            latest = matching[0] if matching else None
            if (
                latest is None
                or latest["approval_state"] == "consumed"
                or (
                    latest["approval_state"] == "cancelled"
                    and latest["reason"] == "approval_scope_changed"
                )
            ):
                # The previous equivalent job remains as an audit record. Link its replacement
                # so the job and approval hash identify a distinct authorization.
                add_job(
                    self.store,
                    campaign,
                    kind=WORKFLOW_PROPOSAL_KIND,
                    role=self.agent_role,
                    family=family["id"],
                    parent_hash=campaign["incumbent"],
                    parent_job_id=latest["id"] if latest is not None else None,
                    input_data=inputs,
                    attempt_limit=1,
                    max_calls=3,
                )
        if latest is not None and latest["state"] == "queued":
            if latest["approval_state"] == "approved":
                return latest["id"]
        elif latest is not None and (
            latest["approval_state"] == "rejected" or latest["reason"] == "cancelled"
        ):
            raise _DispatchBlocked("blocked", "proposal_" + latest["approval_state"])
        raise _DispatchBlocked("blocked", "approval_required")

    def _step_gate(
        self,
        campaign: Row,
        limits: dict[str, int],
        usage: Row,
        should_stop: Callable[[], bool],
        *,
        provider: bool = True,
        timeout_seconds: int | None = None,
    ) -> int:
        if should_stop():
            raise _DispatchBlocked("stopped", "controller_stopping")
        if campaign["mode"] == CampaignMode.PAUSED:
            raise _DispatchBlocked("paused", "paused")
        if campaign["draining"]:
            raise _DispatchBlocked("stopped", "draining")
        if campaign["deadline"] <= self.store.now():
            raise _DispatchBlocked("stopped", "campaign_deadline")
        if campaign["mode"] in (CampaignMode.BENCHMARK_ONLY, CampaignMode.MANUAL):
            reason = "manual_mode" if campaign["mode"] == CampaignMode.MANUAL else "benchmark_only"
            raise _DispatchBlocked("blocked", reason)
        active = self.store.row("SELECT state FROM jobs WHERE state IN ('running', 'reconciling')")
        if active is not None:
            reason = "reconciliation_required" if active["state"] == "reconciling" else "job_active"
            raise _DispatchBlocked("blocked", reason)
        if usage["trials"] >= limits["max_trials"]:
            raise _DispatchBlocked("stopped", "trial_budget_exhausted")
        if provider and usage["calls"] >= limits["max_calls"] - limits["reserve_calls"]:
            raise _DispatchBlocked("stopped", "call_budget_exhausted")
        requested_timeout = (
            self.step_timeout_seconds if timeout_seconds is None else timeout_seconds
        )
        timeout = min(requested_timeout, limits["job_timeout_seconds"])
        if usage["reserved_wall_seconds"] + timeout > limits["max_wall_seconds"]:
            raise _DispatchBlocked("stopped", "time_budget_exhausted")
        return timeout

    def _check_trial_scope(self, original: Row, current: Row, family_id: str) -> Row:
        if any(
            current[key] != original[key]
            for key in ("incumbent", "spec_hash", "evaluation_hash", "config_hash")
        ):
            raise _DispatchBlocked("blocked", "approval_scope_changed")
        family = self.store.row(
            "SELECT enabled, established FROM families WHERE campaign_id = ? AND id = ?",
            self.campaign_id,
            family_id,
        )
        if not family["enabled"]:
            raise _DispatchBlocked("blocked", "family_disabled")
        return family

    def _record_provider_result(self, packet: JobPacket, attempt: Attempt) -> bool:
        now = self.store.now()
        usage = "provider" if self._charged(attempt) else "not_launched"
        with self.store.write():
            job = self.store.row("SELECT cancel_requested FROM jobs WHERE id = ?", packet.job_id)
            cancelled = bool(job["cancel_requested"] and not attempt.reconciliation_required)
            reason = "cancelled" if cancelled else attempt.status.value
            if attempt.reconciliation_required:
                state = "reconciling"
            elif cancelled:
                state = "cancelled"
            else:
                state = "completed" if attempt.status is Status.SUCCESS else "failed"
            self.store.db.execute(
                "UPDATE jobs SET state = ?, reason = ?, lease_expiry = NULL WHERE id = ?",
                (state, reason, packet.job_id),
            )
            self.store.db.execute(
                "UPDATE attempts SET finished_at = ?, exit_class = ?, usage_status = ?, "
                "model_id = ? WHERE job_id = ?",
                (now, attempt.status.value, usage, attempt.model, packet.job_id),
            )
            self.store.event(
                self.campaign_id,
                "provider_call_completed" if state == "completed" else "provider_call_blocked",
                reason=reason,
                job_id=packet.job_id,
            )
        return cancelled

    @staticmethod
    def _charged(attempt: Attempt) -> bool:
        return attempt.exit_code is not None or attempt.reconciliation_required

    def _handle_provider_failure(
        self,
        attempt: Attempt,
        *,
        incumbent_hash: str,
        incumbent_score: float | int | None,
        calls_made: int,
    ) -> StepOutcome:
        now = self.clock.now()
        status_code = attempt.status
        if status_code in _COOLDOWN_REASONS:
            reset_at = (
                attempt.resets_at
                if attempt.resets_at is not None and attempt.resets_at > now
                else None
            )
            self.store.record_provider_observation(
                self.campaign_id,
                "cooldown",
                source="workflow",
                observed_at=now,
                reset_at=reset_at,
            )
            return StepOutcome(
                status="blocked",
                reason="cooldown",
                incumbent_hash=incumbent_hash,
                incumbent_score=incumbent_score,
                calls_made=calls_made,
            )
        if status_code in _AUTH_REASONS:
            self.store.record_provider_observation(
                self.campaign_id,
                "auth_missing",
                source="workflow",
                observed_at=now,
            )
            return StepOutcome(
                status="blocked",
                reason="auth_required",
                incumbent_hash=incumbent_hash,
                incumbent_score=incumbent_score,
                calls_made=calls_made,
            )
        if status_code in _BUDGET_STOP_REASONS:
            return StepOutcome(
                status="stopped",
                reason=status_code.value,
                incumbent_hash=incumbent_hash,
                incumbent_score=incumbent_score,
                calls_made=calls_made,
            )
        if status_code is Status.MODE_BLOCKED:
            return StepOutcome(
                status="paused",
                reason="mode_blocked",
                incumbent_hash=incumbent_hash,
                incumbent_score=incumbent_score,
                calls_made=calls_made,
            )
        if status_code in _BLOCKING_REASONS or attempt.reconciliation_required:
            return StepOutcome(
                status="blocked",
                reason=status_code.value,
                incumbent_hash=incumbent_hash,
                incumbent_score=incumbent_score,
                calls_made=calls_made,
            )
        return StepOutcome(
            status="rejected",
            reason=status_code.value,
            incumbent_hash=incumbent_hash,
            incumbent_score=incumbent_score,
            calls_made=calls_made,
        )

    async def _run_role(
        self,
        *,
        role: Role,
        agent_mode: AgentMode,
        campaign: Row,
        family_id: str,
        approval_id: str | None,
        task: str,
        workspace: Path,
        should_stop: Callable[[], bool],
        background: bool,
    ) -> tuple[JobPacket, Attempt]:
        apply_pending(self.store)
        with self.store.write():
            current = self.store.campaign(self.campaign_id)
            limits, _ = self.store.config(self.campaign_id)
            usage = self.store.campaign_usage(self.campaign_id)
            role_timeout = (
                self.implementer_timeout_seconds
                if role in {Role.IMPLEMENTER, Role.SENIOR}
                else self.step_timeout_seconds
            )
            timeout = self._step_gate(
                current, limits, usage, should_stop, timeout_seconds=role_timeout
            )
            family = self._check_trial_scope(campaign, current, family_id)
            if current["mode"] == CampaignMode.SUPERVISED and not family["established"]:
                proposal = self.store.row(
                    "SELECT state FROM approvals WHERE campaign_id = ? AND id = ?",
                    self.campaign_id,
                    approval_id,
                )
                if proposal is None or proposal["state"] not in {"approved", "consumed"}:
                    raise _DispatchBlocked("blocked", "approval_required")
            if approval_id is not None:
                consumed = self.store.db.execute(
                    "UPDATE approvals SET state = 'consumed' WHERE id = ? AND state = 'approved'",
                    (approval_id,),
                )
                if consumed.rowcount:
                    self.store.db.execute(
                        "UPDATE jobs SET state = 'completed', reason = 'approval_consumed' "
                        "WHERE id = ?",
                        (approval_id,),
                    )
                    self.store.event(self.campaign_id, "approval_consumed", job_id=approval_id)

            packet = JobPacket(
                job_id=f"wf:{role.value}:{uuid4().hex[:12]}",
                campaign_id=self.campaign_id,
                role=role,
                parent_hash=current["incumbent"],
                spec_hash=current["spec_hash"],
                task=task,
                deadline=min(
                    _read_time(current["deadline"]),
                    self.clock.now() + timedelta(seconds=timeout),
                ),
                allowed_paths=self.allowed_paths,
            )
            # Charge a potentially dispatched call before launching the subprocess.
            # Recovery keeps the attempt charged and blocks dispatch if its result is unknown.
            self.store.db.execute(
                "INSERT INTO jobs(id, campaign_id, role, parent_job_id, parent_hash, input_hash, "
                "priority, kind, family_id, input, state, lease_expiry, attempt_limit, "
                "attempt_number, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 50, 'provider', ?, ?, 'running', ?, 1, 1, ?)",
                (
                    packet.job_id,
                    self.campaign_id,
                    str(packet.role),
                    approval_id,
                    packet.parent_hash,
                    digest(packet.job_id),
                    family_id,
                    json_text({"hypothesis": str(packet.role)}),
                    packet.deadline.isoformat(),
                    self.store.now(),
                ),
            )
            self.store.db.execute(
                "INSERT INTO attempts(id, job_id, number, workspace, started_at, usage_status, "
                "evaluation_hash, reserved_wall_seconds, timeout_seconds, output_limit) "
                "VALUES (?, ?, 1, ?, ?, 'provider', ?, ?, ?, ?)",
                (
                    packet.job_id,
                    packet.job_id,
                    workspace.name,
                    self.store.now(),
                    current["evaluation_hash"],
                    timeout,
                    timeout,
                    limits["max_output_bytes"],
                ),
            )
        self.active_provider_job = packet.job_id
        try:
            if background:
                attempt = await self.provider.run_attempt_async(
                    packet, workspace=workspace, agent_mode=agent_mode
                )
            else:
                attempt = self.provider.run_attempt(
                    packet, workspace=workspace, agent_mode=agent_mode
                )
            if self._record_provider_result(packet, attempt):
                raise _DispatchBlocked("stopped", "cancelled")
        finally:
            self.active_provider_job = None
        return packet, attempt

    async def _refresh_usage(self, *, background: bool) -> None:
        if self.observe_usage and self.budget is not None and self.budget.state.usage is None:
            try:
                observation = (
                    await self.provider.refresh_usage_async()
                    if background
                    else self.provider.refresh_usage()
                )
            except PreflightError:
                # The provider will report the precise block without launching inference.
                pass
            else:
                if observation.quotas:
                    self.store.record_provider_observation(
                        self.campaign_id,
                        "available",
                        source="workflow",
                        observed_at=observation.observed_at,
                    )

    def step(self) -> StepOutcome:
        """Execute one trial: seed workspace -> Neon/Carbon (plan) -> Implementer -> eval."""
        return asyncio.run(self.step_async(lambda: False, background=False))

    async def step_async(
        self, should_stop: Callable[[], bool], *, background: bool = True
    ) -> StepOutcome:
        apply_pending(self.store)
        self._expire_instructions()
        campaign = self.store.campaign(self.campaign_id)
        incumbent_hash, incumbent_score = self._incumbent_info(campaign["incumbent"])
        limits, _ = self.store.config(self.campaign_id)
        usage = self.store.campaign_usage(self.campaign_id)
        calls_used = usage["calls"]
        try:
            self._step_gate(campaign, limits, usage, should_stop)
            if incumbent_hash is None:
                raise _DispatchBlocked("blocked", "specification_unavailable")
            family = self._select_family()
            if family is None:
                raise _DispatchBlocked("blocked", "family_disabled")
            instructions = self._active_instructions()
            approval_id = self._new_family_proposal(campaign, family, instructions)
            await self._refresh_usage(background=background)
            return await self._trial(
                campaign,
                family["id"],
                approval_id,
                incumbent_hash,
                incumbent_score,
                limits,
                calls_used,
                instructions,
                should_stop=should_stop,
                background=background,
            )
        except _DispatchBlocked as block:
            return StepOutcome(
                block.status,
                block.reason,
                incumbent_hash,
                incumbent_score,
                calls_made=self.store.campaign_usage(self.campaign_id)["calls"] - calls_used,
            )

    async def _trial(
        self,
        campaign: Row,
        family_id: str,
        approval_id: str | None,
        incumbent_hash: str,
        incumbent_score: float | int | None,
        limits: dict[str, int],
        calls_used: int,
        instructions: list[dict[str, object]],
        *,
        should_stop: Callable[[], bool],
        background: bool,
    ) -> StepOutcome:
        incumbent_bytes = self.store.artifacts.read(incumbent_hash)
        incumbent_source = CandidateSource(incumbent_bytes)
        instruction_ids = [str(item["id"]) for item in instructions]
        recent_trials = self._recent_trials()
        recent_rejections = self._recent_rejections()

        # 1. Seed a fresh isolated candidate directory with the current incumbent.
        candidate_dir = self.store.workspaces / f"cand-{uuid4().hex[:12]}"
        prepare_candidate_workspace({self.entrypoint: incumbent_bytes}, candidate_dir)

        calls_made = 0
        strategy_action: str | None = None
        strategy_brief: str | None = None
        design_proposal: str | None = None
        used_designer = False

        # 2. Optional Strategist (Neon, --mode plan) when Role.ORCHESTRATOR is bound.
        if self.provider.has_role(Role.ORCHESTRATOR):
            strat_prompt = build_strategist_prompt(
                campaign_id=self.campaign_id,
                problem_summary=self.problem_summary,
                entrypoint=self.entrypoint,
                allowed_paths=self.allowed_paths,
                incumbent_hash=incumbent_hash,
                incumbent_score=incumbent_score,
                recent_trials=recent_trials,
                active_instructions=instructions,
                stalled_trials=self.stalled_trials,
                remaining_calls=self._remaining_calls_hint(limits, calls_used),
                prompts_dir=self.prompts_dir,
                incumbent_size_bytes=len(incumbent_bytes),
                max_source_bytes=MAX_SOURCE_BYTES,
                recent_rejections=recent_rejections,
                last_attempt_improved=self.last_attempt_improved,
                explore_after_stalls=self.explore_after_stalls,
            )
            _, strat_attempt = await self._run_role(
                role=Role.ORCHESTRATOR,
                agent_mode=AgentMode.PLAN,
                campaign=campaign,
                family_id=family_id,
                approval_id=approval_id,
                task=strat_prompt,
                workspace=candidate_dir,
                should_stop=should_stop,
                background=background,
            )
            calls_made += int(self._charged(strat_attempt))
            if strat_attempt.status is not Status.SUCCESS:
                return self._handle_provider_failure(
                    strat_attempt,
                    incumbent_hash=incumbent_hash,
                    incumbent_score=incumbent_score,
                    calls_made=calls_made,
                )
            strategy_action, strategy_brief = parse_strategist_action(
                strat_attempt.result.summary,
                stalled_trials=self.stalled_trials,
                explore_after_stalls=self.explore_after_stalls,
            )
            if self.last_attempt_improved and strategy_action == "explore":
                strategy_action = "refine"
            self._acknowledge_instructions(instruction_ids)
            if strategy_action == "stop":
                with self.store.write():
                    self.store.event(
                        self.campaign_id, "strategist_stopped", reason=strategy_brief[:256]
                    )
                return StepOutcome(
                    status="stopped",
                    reason="strategist_stopped",
                    incumbent_hash=incumbent_hash,
                    incumbent_score=incumbent_score,
                    calls_made=calls_made,
                    strategy_action="stop",
                    agent_summary=strategy_brief,
                )

        # 3. Optional Algorithmic Designer (Carbon, --mode plan) on EXPLORE or stall,
        # but keep refining while the previous attempt improved.
        should_design = (
            not self.last_attempt_improved
            and self.provider.has_role(Role.RESEARCHER)
            and (
                strategy_action == "explore"
                or (strategy_action is None and self.stalled_trials >= self.explore_after_stalls)
            )
        )
        if should_design:
            design_prompt = build_designer_prompt(
                campaign_id=self.campaign_id,
                problem_summary=self.problem_summary,
                entrypoint=self.entrypoint,
                incumbent_hash=incumbent_hash,
                incumbent_score=incumbent_score,
                strategy_brief=strategy_brief or "Propose a stronger algorithmic approach.",
                recent_trials=recent_trials,
                active_instructions=instructions,
                prompts_dir=self.prompts_dir,
                incumbent_size_bytes=len(incumbent_bytes),
                max_source_bytes=MAX_SOURCE_BYTES,
                recent_rejections=recent_rejections,
            )
            _, design_attempt = await self._run_role(
                role=Role.RESEARCHER,
                agent_mode=AgentMode.PLAN,
                campaign=campaign,
                family_id=family_id,
                approval_id=approval_id,
                task=design_prompt,
                workspace=candidate_dir,
                should_stop=should_stop,
                background=background,
            )
            calls_made += int(self._charged(design_attempt))
            if design_attempt.status is not Status.SUCCESS:
                return self._handle_provider_failure(
                    design_attempt,
                    incumbent_hash=incumbent_hash,
                    incumbent_score=incumbent_score,
                    calls_made=calls_made,
                )
            design_proposal = design_attempt.result.summary
            used_designer = True

        # 4. Implementer (--mode accept-edits) edits the isolated candidate workspace directly.
        coding_role = (
            Role.SENIOR
            if self.agent_role is Role.IMPLEMENTER
            and not self.provider.has_role(Role.IMPLEMENTER)
            and self.provider.has_role(Role.SENIOR)
            else self.agent_role
        )
        task_prompt = build_coding_task_prompt(
            campaign_id=self.campaign_id,
            problem_summary=self.problem_summary,
            entrypoint=self.entrypoint,
            allowed_paths=self.allowed_paths,
            incumbent_hash=incumbent_hash,
            incumbent_score=incumbent_score,
            recent_trials=recent_trials,
            active_instructions=instructions,
            remaining_calls=self._remaining_calls_hint(limits, calls_used + calls_made),
            strategy_brief=strategy_brief,
            design_proposal=design_proposal,
            prompts_dir=self.prompts_dir,
            incumbent_size_bytes=len(incumbent_bytes),
            max_source_bytes=MAX_SOURCE_BYTES,
            recent_rejections=recent_rejections,
        )
        packet, attempt = await self._run_role(
            role=coding_role,
            agent_mode=AgentMode.ACCEPT_EDITS,
            campaign=campaign,
            family_id=family_id,
            approval_id=approval_id,
            task=task_prompt,
            workspace=candidate_dir,
            should_stop=should_stop,
            background=background,
        )
        calls_made += int(self._charged(attempt))
        if attempt.status is not Status.SUCCESS:
            return self._handle_provider_failure(
                attempt,
                incumbent_hash=incumbent_hash,
                incumbent_score=incumbent_score,
                calls_made=calls_made,
            )

        self._acknowledge_instructions(instruction_ids)
        agent_summary = attempt.result.summary

        # 5. Verify workspace safety (no symlinks, hardlinks, escapes, or out-of-scope files).
        try:
            verified = verify_candidate_workspace(
                candidate_dir,
                entrypoint=self.entrypoint,
                allowed_paths=self.allowed_paths,
                parent_hash=incumbent_hash,
            )
        except (WorkspaceSecurityError, ValueError) as error:
            self.stalled_trials += 1
            self.last_attempt_improved = False
            with self.store.write():
                self.store.event(
                    self.campaign_id,
                    "workspace_rejected",
                    reason=str(error)[:256],
                    job_id=packet.job_id,
                )
            return StepOutcome(
                status="rejected",
                reason="workspace_security_error",
                incumbent_hash=incumbent_hash,
                incumbent_score=incumbent_score,
                calls_made=calls_made,
                strategy_action=strategy_action,
                used_designer=used_designer,
                agent_summary=agent_summary,
            )

        # 6. Evaluate candidate deterministically against incumbent via evaluation.py / runner.py.
        apply_pending(self.store)
        current = self.store.campaign(self.campaign_id)
        current_limits, _ = self.store.config(self.campaign_id)
        timeout = self._step_gate(
            current,
            current_limits,
            self.store.campaign_usage(self.campaign_id),
            should_stop,
            provider=False,
        )
        self._check_trial_scope(campaign, current, family_id)
        paired = self.evaluator.evaluate_pair(incumbent_source, verified.source)
        return self._commit_evaluation(
            incumbent_hash=incumbent_hash,
            incumbent_score=incumbent_score,
            family_id=family_id,
            coding_role=coding_role,
            strategy_action=strategy_action,
            used_designer=used_designer,
            agent_summary=agent_summary,
            candidate_dir=candidate_dir,
            candidate_source=verified.source,
            workspace_hash=verified.workspace_hash,
            paired=paired,
            calls_made=calls_made,
            timeout=timeout,
            output_limit=current_limits["max_output_bytes"],
        )

    def _commit_evaluation(
        self,
        *,
        incumbent_hash: str,
        incumbent_score: float | int | None,
        family_id: str,
        coding_role: Role,
        strategy_action: str | None,
        used_designer: bool,
        agent_summary: str,
        candidate_dir: Path,
        candidate_source: CandidateSource,
        workspace_hash: str,
        paired: PairedEvaluation,
        calls_made: int,
        timeout: int,
        output_limit: int,
    ) -> StepOutcome:
        candidate_hash = self.store.artifacts.put(candidate_source.contents)
        challenger_score = paired.challenger.aggregate
        valid = challenger_score is not None and paired.comparison.decision not in {
            Decision.INVALID_CHALLENGER,
            Decision.INCONCLUSIVE,
        }
        eval_job_id = f"wf:eval:{uuid4().hex[:12]}"
        eval_attempt_id = uuid4().hex
        now = self.store.now()
        input_data = {
            "hypothesis": agent_summary[:512],
            "strategy_action": strategy_action,
            "used_designer": used_designer,
            "workspace_hash": workspace_hash,
            "candidate_hash": candidate_hash,
        }

        with self.store.write():
            campaign = self.store.campaign(self.campaign_id)
            self.store.register_artifact(candidate_hash, len(candidate_source.contents))
            if valid:
                self.store.db.execute(
                    "UPDATE families SET established = 1 WHERE campaign_id = ? AND id = ?",
                    (self.campaign_id, family_id),
                )
            self.store.db.execute(
                "INSERT INTO candidates (campaign_id, hash, spec_hash, evaluation_hash, "
                "raw_score, ranking, validated, approved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?) "
                "ON CONFLICT(campaign_id, hash) DO UPDATE SET "
                "raw_score = excluded.raw_score, ranking = excluded.ranking, "
                "validated = excluded.validated",
                (
                    self.campaign_id,
                    candidate_hash,
                    campaign["spec_hash"],
                    campaign["evaluation_hash"],
                    challenger_score,
                    challenger_score,
                    int(valid),
                    now,
                ),
            )
            if candidate_hash != incumbent_hash:
                self.store.db.execute(
                    "INSERT OR IGNORE INTO candidate_parents(campaign_id, candidate_hash, "
                    "parent_hash) VALUES (?, ?, ?)",
                    (self.campaign_id, candidate_hash, incumbent_hash),
                )
            self._record_dev_trials(campaign["evaluation_hash"], candidate_hash, paired.challenger)

            promoted = False
            reason = paired.comparison.decision.value
            if (
                paired.comparison.decision is Decision.IMPROVED
                and campaign["incumbent"] == incumbent_hash
            ):
                changed = self.store.db.execute(
                    "UPDATE campaigns SET incumbent = ?, revision = revision + 1 "
                    "WHERE id = ? AND incumbent IS ?",
                    (candidate_hash, self.campaign_id, incumbent_hash),
                )
                if changed.rowcount == 1:
                    self.store.db.execute(
                        "UPDATE candidates SET approved = 1 WHERE campaign_id = ? AND hash = ?",
                        (self.campaign_id, candidate_hash),
                    )
                    promoted = True
                    reason = "promoted"
                else:
                    reason = "stale_parent"

            self.store.db.execute(
                "INSERT INTO jobs(id, campaign_id, role, parent_job_id, parent_hash, input_hash, "
                "priority, kind, family_id, input, state, reason, attempt_limit, attempt_number, "
                "created_at) VALUES (?, ?, ?, NULL, ?, ?, 50, 'local', ?, ?, ?, ?, 1, 1, ?)",
                (
                    eval_job_id,
                    self.campaign_id,
                    str(coding_role),
                    incumbent_hash,
                    digest({"job_id": eval_job_id, "input": input_data}),
                    family_id,
                    json_text(input_data),
                    "completed" if valid else "failed",
                    reason,
                    now,
                ),
            )
            self.store.db.execute(
                "INSERT INTO attempts(id, job_id, number, workspace, started_at, finished_at, "
                "exit_class, usage_status, output_hash, evaluation_hash, model_id, "
                "reserved_wall_seconds, timeout_seconds, output_limit) "
                "VALUES (?, ?, 1, ?, ?, ?, ?, 'local', ?, ?, NULL, ?, ?, ?)",
                (
                    eval_attempt_id,
                    eval_job_id,
                    candidate_dir.name,
                    now,
                    now,
                    reason,
                    candidate_hash,
                    campaign["evaluation_hash"],
                    timeout,
                    timeout,
                    output_limit,
                ),
            )
            self.store.event(
                self.campaign_id,
                "candidate_promoted" if promoted else "candidate_rejected",
                reason=reason,
                artifact_hash=candidate_hash,
                job_id=eval_job_id,
            )

        if promoted:
            self.stalled_trials = 0
            self.last_attempt_improved = True
            return StepOutcome(
                status="promoted",
                reason="promoted",
                incumbent_hash=candidate_hash,
                incumbent_score=challenger_score,
                candidate_hash=candidate_hash,
                candidate_score=challenger_score,
                calls_made=calls_made,
                strategy_action=strategy_action,
                used_designer=used_designer,
                agent_summary=agent_summary,
            )
        self.stalled_trials += 1
        self.last_attempt_improved = False
        return StepOutcome(
            status="kept_incumbent",
            reason=reason,
            incumbent_hash=incumbent_hash,
            incumbent_score=incumbent_score,
            candidate_hash=candidate_hash,
            candidate_score=challenger_score,
            calls_made=calls_made,
            strategy_action=strategy_action,
            used_designer=used_designer,
            agent_summary=agent_summary,
        )

    def run(self, *, max_steps: int = 20) -> list[StepOutcome]:
        """Run steps until paused, blocked, stopped, or max_steps is reached."""
        outcomes: list[StepOutcome] = []
        for _ in range(max_steps):
            campaign = self.store.campaign(self.campaign_id)
            mode = CampaignMode(campaign["mode"])
            outcome = self.step()
            outcomes.append(outcome)
            if outcome.status in {"paused", "blocked", "stopped"}:
                break
            if mode is CampaignMode.SUPERVISED:
                break
        return outcomes
