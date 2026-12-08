"""Lean agent campaign loop wired to controller store, evaluator, and Antigravity provider."""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from ._wire import ContractError, dump_json
from .actions import MAINTENANCE_FAMILY, apply_pending
from .antigravity import AntigravityProvider, Attempt, Status
from .clock import Clock
from .contracts import CampaignMode, JobPacket, Role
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
from .patching import PatchSecurityError, materialize_patch
from .prompts import (
    DesignerProposal,
    ImplementerPatch,
    StrategistDecision,
    build_designer_prompt,
    build_implementer_prompt,
    build_strategist_prompt,
    parse_designer_proposal,
    parse_implementer_patch,
    parse_strategist_decision,
)
from .provider_budget import BudgetReason, ProviderBudget
from .runner import CandidateSource, DockerRunner, Execution, RunStatus
from .store import Store, digest, json_text
from .toy import ToyInstance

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
    decision_action: str | None = None


class CampaignWorkflow:
    """Runs Strategist -> (Designer) -> Implementer -> Patch -> Evaluate -> Promote/Keep."""

    def __init__(
        self,
        store: Store,
        campaign_id: str,
        provider: AntigravityProvider,
        evaluator: CandidateEvaluator,
        *,
        entrypoint: str = "solver.py",
        allowed_paths: tuple[str, ...] = ("solver.py",),
        implementer_role: Role = Role.IMPLEMENTER,
        step_timeout_seconds: int = 120,
        budget: ProviderBudget | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.store = store
        self.campaign_id = campaign_id
        self.provider = provider
        self.evaluator = evaluator
        self.entrypoint = entrypoint
        self.allowed_paths = allowed_paths
        self.implementer_role = implementer_role
        self.step_timeout_seconds = step_timeout_seconds
        self.budget = budget
        self.clock = clock if clock is not None else store.clock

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

    def _usage(self) -> tuple[int, int]:
        row = self.store.row(
            "SELECT count(*) FILTER (WHERE jobs.kind IN ('local', 'restore', 'compare')) AS trials,"
            " count(*) FILTER (WHERE jobs.kind IN ('provider', 'review')) AS calls"
            " FROM attempts JOIN jobs ON jobs.id = attempts.job_id WHERE jobs.campaign_id = ?"
            " AND attempts.usage_status != 'not_launched'",
            self.campaign_id,
        )
        return (int(row["trials"]), int(row["calls"])) if row is not None else (0, 0)

    def _remaining_calls_hint(self, limits: Mapping[str, int], used_calls: int) -> int | None:
        candidates: list[int] = []
        if limits["max_calls"] > 0:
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

    def _enabled_families(self) -> tuple[str, ...]:
        rows = self.store.db.execute(
            "SELECT id FROM families WHERE campaign_id = ? AND enabled = 1 AND id != ? ORDER BY id",
            (self.campaign_id, MAINTENANCE_FAMILY),
        ).fetchall()
        return tuple(row["id"] for row in rows)

    def _active_instructions(self) -> list[dict[str, Any]]:
        rows = self.store.db.execute(
            "SELECT id, priority, text, state FROM instructions "
            "WHERE campaign_id = ? AND state IN ('pending', 'delivered', 'acknowledged') "
            "ORDER BY rowid",
            (self.campaign_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def _recent_trials(self) -> list[dict[str, Any]]:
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

    def _expire_instructions(self) -> None:
        now = self.store.now()
        with self.store.write():
            self.store.db.execute(
                "UPDATE instructions SET state = 'expired' WHERE campaign_id = ? "
                "AND expires_at <= ? AND state IN ('pending', 'delivered', 'acknowledged')",
                (self.campaign_id, now),
            )

    def _mark_instructions(
        self, delivered_ids: list[str], acknowledged_ids: tuple[str, ...]
    ) -> None:
        if not delivered_ids and not acknowledged_ids:
            return
        with self.store.write():
            for inst_id in delivered_ids:
                self.store.db.execute(
                    "UPDATE instructions SET state = 'delivered' "
                    "WHERE campaign_id = ? AND id = ? AND state = 'pending'",
                    (self.campaign_id, inst_id),
                )
            for inst_id in acknowledged_ids:
                self.store.db.execute(
                    "UPDATE instructions SET state = 'acknowledged' "
                    "WHERE campaign_id = ? AND id = ? AND state IN ('pending', 'delivered')",
                    (self.campaign_id, inst_id),
                )

    def _record_provider_attempt(
        self,
        *,
        packet: JobPacket,
        family_id: str,
        evaluation_hash: str,
        attempt: Attempt,
        hypothesis: str,
    ) -> None:
        now = self.store.now()
        succeeded = attempt.status is Status.SUCCESS
        launched = attempt.exit_code is not None or attempt.reconciliation_required
        input_data = {"hypothesis": hypothesis, "role": str(packet.role)}
        input_hash = digest({"job_id": packet.job_id, "input": input_data})
        attempt_id = uuid4().hex
        with self.store.write():
            self.store.db.execute(
                "INSERT INTO jobs(id, campaign_id, role, parent_job_id, parent_hash, input_hash, "
                "priority, kind, family_id, input, state, reason, attempt_limit, attempt_number, "
                "created_at) VALUES (?, ?, ?, NULL, ?, ?, 50, 'provider', ?, ?, ?, ?, 1, 1, ?)",
                (
                    packet.job_id,
                    self.campaign_id,
                    str(packet.role),
                    packet.parent_hash,
                    input_hash,
                    family_id,
                    json_text(input_data),
                    "completed" if succeeded else "failed",
                    attempt.status.value,
                    now,
                ),
            )
            self.store.db.execute(
                "INSERT INTO attempts(id, job_id, number, workspace, started_at, finished_at, "
                "exit_class, usage_status, output_hash, evaluation_hash, model_id, "
                "reserved_wall_seconds, timeout_seconds, output_limit) "
                "VALUES (?, ?, 1, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?)",
                (
                    attempt_id,
                    packet.job_id,
                    attempt_id,
                    now,
                    now,
                    attempt.status.value,
                    "provider" if launched else "not_launched",
                    evaluation_hash,
                    attempt.model,
                    self.step_timeout_seconds,
                    self.step_timeout_seconds,
                    65536,
                ),
            )
            self.store.event(
                self.campaign_id,
                "provider_call_completed" if succeeded else "provider_call_blocked",
                reason=attempt.status.value,
                job_id=packet.job_id,
            )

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

    def _call_role(
        self,
        *,
        role: Role,
        parent_hash: str,
        spec_hash: str,
        evaluation_hash: str,
        family_id: str,
        task: str,
        allowed_paths: tuple[str, ...],
        hypothesis: str,
    ) -> Attempt:
        packet = JobPacket(
            job_id=f"wf:{role.value}:{uuid4().hex[:12]}",
            campaign_id=self.campaign_id,
            role=role,
            parent_hash=parent_hash,
            spec_hash=spec_hash,
            task=task,
            deadline=self.clock.now() + timedelta(seconds=self.step_timeout_seconds),
            allowed_paths=allowed_paths,
        )
        attempt = self.provider.run_attempt(packet)
        self._record_provider_attempt(
            packet=packet,
            family_id=family_id,
            evaluation_hash=evaluation_hash,
            attempt=attempt,
            hypothesis=hypothesis,
        )
        return attempt

    def _record_rejection(self, reason: str) -> None:
        with self.store.write():
            self.store.event(self.campaign_id, "workflow_rejected", reason=reason)

    def step(self) -> StepOutcome:
        """Execute one bounded campaign iteration while honoring controller modes and limits."""
        apply_pending(self.store)
        self._expire_instructions()
        campaign = self.store.campaign(self.campaign_id)
        incumbent_hash, incumbent_score = self._incumbent_info(campaign["incumbent"])

        mode = CampaignMode(campaign["mode"])
        if mode is CampaignMode.PAUSED:
            return StepOutcome("paused", "paused", incumbent_hash, incumbent_score)
        if campaign["draining"]:
            return StepOutcome("stopped", "draining", incumbent_hash, incumbent_score)
        if campaign["deadline"] <= self.store.now():
            return StepOutcome("stopped", "campaign_deadline", incumbent_hash, incumbent_score)
        if mode is CampaignMode.BENCHMARK_ONLY:
            return StepOutcome("blocked", "benchmark_only", incumbent_hash, incumbent_score)
        if mode is CampaignMode.MANUAL:
            return StepOutcome("blocked", "manual_mode", incumbent_hash, incumbent_score)
        if incumbent_hash is None:
            return StepOutcome(
                "blocked", "specification_unavailable", incumbent_hash, incumbent_score
            )

        limits, _ = self.store.config(self.campaign_id)
        trials_used, calls_used = self._usage()
        if trials_used >= limits["max_trials"]:
            return StepOutcome("stopped", "trial_budget_exhausted", incumbent_hash, incumbent_score)
        if limits["max_calls"] > 0 and calls_used >= limits["max_calls"] - limits["reserve_calls"]:
            return StepOutcome("stopped", "call_budget_exhausted", incumbent_hash, incumbent_score)

        enabled_families = self._enabled_families()
        if not enabled_families:
            return StepOutcome("blocked", "family_disabled", incumbent_hash, incumbent_score)

        incumbent_bytes = self.store.artifacts.read(incumbent_hash)
        incumbent_source = CandidateSource(incumbent_bytes)
        incumbent_text = incumbent_bytes.decode("utf-8")
        instructions = self._active_instructions()
        active_ids = [item["id"] for item in instructions]
        directive_ids = [item["id"] for item in instructions if item["priority"] == "directive"]
        recent_trials = self._recent_trials()

        calls_made = 0

        # 1. Strategist (Neon): choose next hypothesis/experiment.
        strat_prompt = build_strategist_prompt(
            campaign_id=self.campaign_id,
            incumbent_hash=incumbent_hash,
            incumbent_score=incumbent_score,
            enabled_families=enabled_families,
            allowed_paths=self.allowed_paths,
            recent_trials=recent_trials,
            active_instructions=instructions,
            remaining_calls=self._remaining_calls_hint(limits, calls_used),
        )
        strat_attempt = self._call_role(
            role=Role.ORCHESTRATOR,
            parent_hash=incumbent_hash,
            spec_hash=campaign["spec_hash"],
            evaluation_hash=campaign["evaluation_hash"],
            family_id=MAINTENANCE_FAMILY,
            task=strat_prompt,
            allowed_paths=self.allowed_paths,
            hypothesis="strategist_plan",
        )
        calls_made += int(strat_attempt.exit_code is not None)
        if strat_attempt.status is not Status.SUCCESS:
            return self._handle_provider_failure(
                strat_attempt,
                incumbent_hash=incumbent_hash,
                incumbent_score=incumbent_score,
                calls_made=calls_made,
            )

        try:
            decision: StrategistDecision = parse_strategist_decision(
                strat_attempt.result.summary,
                incumbent_hash=incumbent_hash,
                enabled_families=enabled_families,
                allowed_paths=self.allowed_paths,
                active_instruction_ids=active_ids,
                required_directive_ids=directive_ids,
            )
        except ContractError as error:
            self._record_rejection(f"invalid_strategist_decision:{error}")
            return StepOutcome(
                "rejected",
                "invalid_strategist_decision",
                incumbent_hash,
                incumbent_score,
                calls_made=calls_made,
            )

        self._mark_instructions(active_ids, decision.acknowledged_instructions)
        if decision.action == "stop":
            with self.store.write():
                self.store.event(self.campaign_id, "strategist_stopped", reason=decision.hypothesis)
            return StepOutcome(
                "stopped",
                "strategist_stopped",
                incumbent_hash,
                incumbent_score,
                calls_made=calls_made,
                decision_action="stop",
            )

        # 2. Designer (Carbon): propose algorithmic idea/hybrid when exploring.
        proposal: DesignerProposal | None = None
        target_paths = decision.target_paths
        if decision.action == "explore":
            design_prompt = build_designer_prompt(
                decision=decision,
                incumbent_score=incumbent_score,
                recent_trials=recent_trials,
                incumbent_files={self.entrypoint: incumbent_text},
            )
            design_attempt = self._call_role(
                role=Role.RESEARCHER,
                parent_hash=incumbent_hash,
                spec_hash=campaign["spec_hash"],
                evaluation_hash=campaign["evaluation_hash"],
                family_id=decision.family_id,
                task=design_prompt,
                allowed_paths=decision.target_paths,
                hypothesis=decision.hypothesis,
            )
            calls_made += int(design_attempt.exit_code is not None)
            if design_attempt.status is not Status.SUCCESS:
                return self._handle_provider_failure(
                    design_attempt,
                    incumbent_hash=incumbent_hash,
                    incumbent_score=incumbent_score,
                    calls_made=calls_made,
                )
            try:
                proposal = parse_designer_proposal(
                    design_attempt.result.summary,
                    incumbent_hash=incumbent_hash,
                    allowed_paths=decision.target_paths,
                )
            except ContractError as error:
                self._record_rejection(f"invalid_designer_proposal:{error}")
                return StepOutcome(
                    "rejected",
                    "invalid_designer_proposal",
                    incumbent_hash,
                    incumbent_score,
                    calls_made=calls_made,
                    decision_action=decision.action,
                )
            target_paths = proposal.target_paths

        # 3. Implementer (Neon senior / Hydrogen): emit scoped file patch.
        impl_prompt = build_implementer_prompt(
            decision=decision,
            proposal=proposal,
            incumbent_files={self.entrypoint: incumbent_text},
        )
        impl_attempt = self._call_role(
            role=self.implementer_role,
            parent_hash=incumbent_hash,
            spec_hash=campaign["spec_hash"],
            evaluation_hash=campaign["evaluation_hash"],
            family_id=decision.family_id,
            task=impl_prompt,
            allowed_paths=target_paths,
            hypothesis=decision.hypothesis,
        )
        calls_made += int(impl_attempt.exit_code is not None)
        if impl_attempt.status is not Status.SUCCESS:
            return self._handle_provider_failure(
                impl_attempt,
                incumbent_hash=incumbent_hash,
                incumbent_score=incumbent_score,
                calls_made=calls_made,
            )

        try:
            patch: ImplementerPatch = parse_implementer_patch(
                impl_attempt.result.summary,
                incumbent_hash=incumbent_hash,
                allowed_paths=target_paths,
                artifact_paths=impl_attempt.result.artifact_paths,
            )
        except ContractError as error:
            self._record_rejection(f"invalid_implementer_patch:{error}")
            return StepOutcome(
                "rejected",
                "invalid_implementer_patch",
                incumbent_hash,
                incumbent_score,
                calls_made=calls_made,
                decision_action=decision.action,
            )

        # 4. Materialize scoped patch into an isolated candidate workspace.
        candidate_dir = self.store.workspaces / f"cand-{uuid4().hex[:12]}"
        try:
            materialized = materialize_patch(
                {self.entrypoint: incumbent_bytes},
                patch.edits,
                destination=candidate_dir,
                entrypoint=self.entrypoint,
                parent_hash=incumbent_hash,
                allowed_paths=target_paths,
            )
        except (PatchSecurityError, ValueError) as error:
            self._record_rejection(f"patch_materialization_rejected:{error}")
            return StepOutcome(
                "rejected",
                "patch_rejected",
                incumbent_hash,
                incumbent_score,
                calls_made=calls_made,
                decision_action=decision.action,
            )

        # 5. Evaluate challenger against incumbent via evaluation.py / runner.py.
        paired = self.evaluator.evaluate_pair(incumbent_source, materialized.source)
        return self._commit_evaluation(
            incumbent_hash=incumbent_hash,
            incumbent_score=incumbent_score,
            decision=decision,
            proposal=proposal,
            patch=patch,
            candidate_dir=candidate_dir,
            candidate_source=materialized.source,
            workspace_hash=materialized.workspace_hash,
            paired=paired,
            calls_made=calls_made,
        )

    def _commit_evaluation(
        self,
        *,
        incumbent_hash: str,
        incumbent_score: float | int | None,
        decision: StrategistDecision,
        proposal: DesignerProposal | None,
        patch: ImplementerPatch,
        candidate_dir: Path,
        candidate_source: CandidateSource,
        workspace_hash: str,
        paired: PairedEvaluation,
        calls_made: int,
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
            "hypothesis": decision.hypothesis,
            "action": decision.action,
            "approach": proposal.approach_name if proposal is not None else None,
            "patch_summary": patch.summary,
            "workspace_hash": workspace_hash,
            "candidate_hash": candidate_hash,
        }

        with self.store.write():
            campaign = self.store.campaign(self.campaign_id)
            self.store.register_artifact(candidate_hash, len(candidate_source.contents))
            self.store.db.execute(
                "UPDATE families SET established = 1 WHERE campaign_id = ? AND id = ?",
                (self.campaign_id, decision.family_id),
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
                    str(self.implementer_role),
                    incumbent_hash,
                    digest({"job_id": eval_job_id, "input": input_data}),
                    decision.family_id,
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
                    self.step_timeout_seconds,
                    self.step_timeout_seconds,
                    65536,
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
            return StepOutcome(
                status="promoted",
                reason="promoted",
                incumbent_hash=candidate_hash,
                incumbent_score=challenger_score,
                candidate_hash=candidate_hash,
                candidate_score=challenger_score,
                calls_made=calls_made,
                decision_action=decision.action,
            )
        return StepOutcome(
            status="kept_incumbent",
            reason=reason,
            incumbent_hash=incumbent_hash,
            incumbent_score=incumbent_score,
            candidate_hash=candidate_hash,
            candidate_score=challenger_score,
            calls_made=calls_made,
            decision_action=decision.action,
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
