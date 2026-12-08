"""Live & offline-demo launcher for the ICPC Multi-Agent Collaboration Routing C++ loop.

Keeps the controller Unix socket (CLI + dashboard) non-blocking on the main thread while
running `agy` and C++ compilation/evaluation on a dedicated background worker thread.
"""

import argparse
import asyncio
import json
import queue
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from .actions import MAINTENANCE_FAMILY, apply_pending
from .antigravity import (
    AgentMode,
    AntigravityProvider,
    AntigravityWorker,
    Attempt,
    ModelBinding,
    Status,
)
from .clock import SystemClock
from .contracts import CampaignMode, JobPacket, Role, _read_time
from .control import Action, utc_text
from .cpp_runner import CppRunner, DockerCppRunner, LocalCppRunner, RoutingEvaluator
from .evaluation import CaseStatus, Decision, PairedEvaluation
from .fake_provider import FAKE_AGY_VERSION
from .icpc_routing import (
    POINTS_SCALE,
    PROBLEM_SUMMARY,
    build_routing_suite,
    load_cases_from_dir,
)
from .ipc import Endpoint, request
from .prompts import (
    build_coding_task_prompt,
    build_designer_prompt,
    build_strategist_prompt,
    parse_strategist_action,
)
from .provider_budget import BudgetReason, PoolPolicy, ProviderBudget
from .provider_store import SQLiteBudgetStore
from .runner import MAX_SOURCE_BYTES, CandidateSource
from .store import Store, digest, json_text
from .workspace import (
    WorkspaceSecurityError,
    prepare_candidate_workspace,
    verify_candidate_workspace,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASELINE_CPP = REPO_ROOT / "problems" / "multi_agent_routing" / "baseline" / "solution.cpp"
DEFAULT_ICPC_PROMPTS = REPO_ROOT / "prompts" / "icpc_routing"

_BUDGET_STOP_REASONS = {BudgetReason.EXHAUSTED, BudgetReason.RESERVE_REQUIRED}
_COOLDOWN_REASONS = {BudgetReason.COOLDOWN, Status.THROTTLED}
_AUTH_REASONS = {BudgetReason.AUTH_REQUIRED, Status.AUTH_REQUIRED}
_TRANSIENT_FAILURE_REASONS = {
    Status.CRASH.value,
    Status.TIMEOUT.value,
    Status.MALFORMED.value,
    Status.OUTPUT_LIMIT.value,
}
_QUOTA_WAIT_REASONS = {
    Status.THROTTLED.value,
    BudgetReason.COOLDOWN.value,
    BudgetReason.QUOTA_UNKNOWN.value,
    "quota_exhausted",
}
_DEFAULT_WORKER_MAX_OUTPUT_BYTES = 262144
_COOLDOWN_RESET_BUFFER_SECONDS = 15
_COOLDOWN_POLL_SECONDS = 60
_TRANSIENT_RETRY_BACKOFF_SECONDS = 15


@dataclass(frozen=True, slots=True)
class _StepRequest:
    campaign_id: str
    spec_hash: str
    evaluation_hash: str
    family_id: str
    incumbent_hash: str
    incumbent_bytes: bytes
    incumbent_score: float | int | None
    recent_trials: tuple[dict[str, object], ...]
    instructions: tuple[dict[str, object], ...]
    stalled_trials: int
    remaining_calls: int | None
    candidate_dir: Path
    recent_rejections: tuple[dict[str, object], ...] = ()
    last_attempt_improved: bool = False


@dataclass(frozen=True, slots=True)
class _StepResult:
    status: str
    reason: str
    incumbent_hash: str
    family_id: str
    candidate_dir: Path
    provider_records: tuple[tuple[JobPacket, Attempt, str], ...]
    instruction_ids: tuple[str, ...]
    strategy_action: str | None = None
    used_designer: bool = False
    agent_summary: str | None = None
    candidate_source: CandidateSource | None = None
    workspace_hash: str | None = None
    paired: PairedEvaluation | None = None
    eval_report: str = ""
    coding_role: Role = Role.IMPLEMENTER
    failed_attempt: Attempt | None = None
    retry_after: datetime | None = None
    error_detail: str = ""
    reconciled_pending_id: str | None = None


@dataclass(frozen=True, slots=True)
class _ProgressEvent:
    event_type: str  # "stage_start" | "stage_done"
    stage: str
    role: str
    kind: str
    family_id: str
    incumbent_hash: str
    workspace: str
    model_id: str | None
    purpose: str
    elapsed_seconds: float | None = None
    status: str | None = None
    detail: str = ""
    timeout_seconds: int | None = None


def _live_job_id(campaign_id: str) -> str:
    return f"icpc:live:{campaign_id}"


def _set_live_stage(
    store: Store, campaign_id: str, event: _ProgressEvent, timeout_seconds: int
) -> None:
    live_id = _live_job_id(campaign_id)
    now = store.now()
    lease_expiry = utc_text(store.clock.now() + timedelta(seconds=timeout_seconds + 60))
    campaign = store.campaign(campaign_id)
    input_data = {"hypothesis": event.purpose[:512], "stage": event.stage}
    with store.write():
        store.db.execute("DELETE FROM attempts WHERE job_id = ?", (live_id,))
        store.db.execute("DELETE FROM jobs WHERE id = ?", (live_id,))
        store.db.execute(
            "INSERT INTO jobs(id, campaign_id, role, parent_job_id, parent_hash, input_hash, "
            "priority, kind, family_id, input, state, reason, lease_expiry, attempt_limit, "
            "attempt_number, created_at) "
            "VALUES (?, ?, ?, NULL, ?, ?, 50, ?, ?, ?, 'running', ?, ?, 1, 1, ?)",
            (
                live_id,
                campaign_id,
                event.role,
                event.incumbent_hash,
                digest({"job_id": live_id, "stage": event.stage, "started_at": now}),
                event.kind,
                event.family_id,
                json_text(input_data),
                event.stage,
                lease_expiry,
                now,
            ),
        )
        store.db.execute(
            "INSERT INTO attempts(id, job_id, number, workspace, started_at, finished_at, "
            "exit_class, usage_status, output_hash, evaluation_hash, model_id, "
            "reserved_wall_seconds, timeout_seconds, output_limit) "
            "VALUES (?, ?, 1, ?, ?, NULL, NULL, 'not_launched', NULL, ?, ?, 0, ?, 65536)",
            (
                uuid4().hex,
                live_id,
                event.workspace,
                now,
                campaign["evaluation_hash"],
                event.model_id,
                timeout_seconds,
            ),
        )


def _clear_live_stage(store: Store, campaign_id: str) -> None:
    live_id = _live_job_id(campaign_id)
    with store.write():
        store.db.execute("DELETE FROM attempts WHERE job_id = ?", (live_id,))
        store.db.execute("DELETE FROM jobs WHERE id = ?", (live_id,))


def _quota_group_for_model(model: str | None) -> str | None:
    if not model:
        return None
    if model.startswith("gemini-"):
        return "gemini"
    if model.startswith(("claude-", "gpt-")):
        return "3p"
    return None


def _load_progress_state(store: Store, campaign_id: str) -> tuple[int, bool]:
    stalled = int(
        store.row(
            "SELECT count(*) AS stalls FROM events WHERE campaign_id = ? "
            "AND action IN ('candidate_rejected', 'workspace_rejected', 'workflow_rejected') "
            "AND sequence > coalesce((SELECT max(sequence) FROM events WHERE campaign_id = ? "
            "AND action = 'candidate_promoted'), 0)",
            campaign_id,
            campaign_id,
        )["stalls"]
    )
    latest = store.row(
        "SELECT action FROM events WHERE campaign_id = ? "
        "AND action IN ('candidate_promoted', 'candidate_rejected', "
        "'workspace_rejected', 'workflow_rejected') "
        "ORDER BY sequence DESC LIMIT 1",
        campaign_id,
    )
    last_improved = latest is not None and latest["action"] == "candidate_promoted"
    return stalled, last_improved


def _pool_retry_after(
    budget: ProviderBudget, pool_name: str | None, att: Attempt | None, now: datetime
) -> datetime | None:
    if att is not None and att.resets_at is not None and att.resets_at > now:
        return att.resets_at
    candidates: list[datetime] = []
    pools = (
        [budget.state.pools[pool_name]]
        if pool_name is not None and pool_name in budget.state.pools
        else list(budget.state.pools.values())
    )
    for pool in pools:
        if pool.cooldown_until is not None and pool.cooldown_until > now:
            candidates.append(pool.cooldown_until)
        elif pool.window_end is not None and pool.window_end > now:
            candidates.append(pool.window_end)
    return min(candidates) if candidates else None


def _compact_error_detail(att: Attempt) -> str:
    parts: list[str] = []
    if att.exit_code is not None and att.exit_code != 0:
        parts.append(f"exit={att.exit_code}")
    stderr = " ".join(att.redacted_stderr.split())
    if stderr:
        parts.append(f"stderr={stderr[:240]}")
    elif att.result.summary:
        parts.append(" ".join(att.result.summary.split())[:240])
    return " ".join(parts)


class _AsyncStepWorker:
    """Runs slow `agy` + C++ evaluation off the main asyncio loop without touching controller DB."""

    def __init__(
        self,
        *,
        budget_db_path: Path,
        worker_command: tuple[str, ...],
        worker_workspace: Path,
        agy_version: str,
        agy_settings: Path,
        role_models: dict[Role, ModelBinding],
        pool_policies: dict[str, PoolPolicy],
        evaluator: RoutingEvaluator,
        mode_getter: Any,
        prompts_dir: Path,
        step_timeout_seconds: int = 300,
        implementer_timeout_seconds: int | None = None,
        explore_after_stalls: int = 2,
        auto_reconcile: bool = True,
        max_output_bytes: int = _DEFAULT_WORKER_MAX_OUTPUT_BYTES,
    ) -> None:
        self._budget_db_path = budget_db_path
        self._worker_command = worker_command
        self._worker_workspace = worker_workspace
        self._agy_version = agy_version
        self._agy_settings = agy_settings
        self._role_models = role_models
        self._pool_policies = pool_policies
        self._evaluator = evaluator
        self._mode_getter = mode_getter
        self._prompts_dir = prompts_dir
        self._step_timeout = step_timeout_seconds
        self._implementer_timeout = (
            min(step_timeout_seconds * 2, 3600)
            if implementer_timeout_seconds is None
            else implementer_timeout_seconds
        )
        self._explore_after_stalls = explore_after_stalls
        self._auto_reconcile = auto_reconcile
        self._max_output_bytes = max_output_bytes

        self._inbox: queue.Queue[_StepRequest | None] = queue.Queue()
        self._outbox: queue.Queue[_StepResult] = queue.Queue()
        self._progress: queue.Queue[_ProgressEvent] = queue.Queue()
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None
        self.busy = False
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        if not self._ready.wait(timeout=30.0):
            raise RuntimeError("background workflow worker timed out during preflight")
        if self._startup_error is not None:
            raise self._startup_error

    def stop(self) -> None:
        self._inbox.put(None)
        self._thread.join(timeout=15.0)

    def submit(self, req: _StepRequest) -> None:
        self.busy = True
        self._inbox.put(req)

    def poll_result(self) -> _StepResult | None:
        try:
            res = self._outbox.get_nowait()
        except queue.Empty:
            return None
        self.busy = False
        return res

    def poll_progress(self) -> list[_ProgressEvent]:
        events: list[_ProgressEvent] = []
        while True:
            try:
                events.append(self._progress.get_nowait())
            except queue.Empty:
                return events

    def _run(self) -> None:
        clock = SystemClock()
        db: sqlite3.Connection | None = None
        try:
            db = sqlite3.connect(self._budget_db_path, isolation_level=None)
            budget = ProviderBudget(
                self._pool_policies, SQLiteBudgetStore(db, "icpc-routing-primary")
            )
            worker = AntigravityWorker(
                self._worker_command,
                self._worker_workspace,
                clock,
                timeout_seconds=max(self._step_timeout, self._implementer_timeout),
                max_output_bytes=self._max_output_bytes,
            )
            worker.preflight(
                version=self._agy_version,
                settings=self._agy_settings,
                tool_policy_verified=True,
            )
            provider = AntigravityProvider(
                worker,
                budget,
                clock,
                self._mode_getter,
                self._role_models,
                lambda _attempt: None,
            )
            self._ready.set()
        except BaseException as error:  # pragma: no cover
            self._startup_error = error
            self._ready.set()
            if db is not None:
                db.close()
            return

        try:
            while True:
                req = self._inbox.get()
                if req is None:
                    break
                if self._auto_reconcile and budget.state.pending is not None:
                    stale_id = budget.state.pending.attempt_id
                    budget.reconcile(stale_id)
                    print(
                        f"icpc-live: auto-reconciled stale pending attempt {stale_id}",
                        file=sys.stderr,
                        flush=True,
                    )
                if budget.state.pending is None and not budget.state.auth_required:
                    try:
                        provider.refresh_usage()
                    except Exception:
                        pass
                result = self._execute_step(req, provider, budget, clock)
                self._outbox.put(result)
        finally:
            if db is not None:
                db.close()

    def _execute_step(
        self,
        req: _StepRequest,
        provider: AntigravityProvider,
        budget: ProviderBudget,
        clock: SystemClock,
    ) -> _StepResult:
        prepare_candidate_workspace({"solution.cpp": req.incumbent_bytes}, req.candidate_dir)
        records: list[tuple[JobPacket, Attempt, str]] = []
        inst_ids = tuple(str(item["id"]) for item in req.instructions)
        strategy_action: str | None = None
        strategy_brief: str | None = None
        design_proposal: str | None = None
        used_designer = False
        incumbent_size_bytes = len(req.incumbent_bytes)

        def call_role(
            role: Role,
            mode: AgentMode,
            family_id: str,
            task: str,
            *,
            stage: str,
            purpose: str,
        ) -> tuple[JobPacket, Attempt]:
            binding = self._role_models.get(role)
            model_id = binding.model if binding is not None else None
            role_timeout = (
                self._implementer_timeout
                if role in {Role.IMPLEMENTER, Role.SENIOR}
                else self._step_timeout
            )
            self._progress.put(
                _ProgressEvent(
                    event_type="stage_start",
                    stage=stage,
                    role=str(role),
                    kind="provider",
                    family_id=family_id,
                    incumbent_hash=req.incumbent_hash,
                    workspace=req.candidate_dir.name,
                    model_id=model_id,
                    purpose=purpose,
                    timeout_seconds=role_timeout,
                )
            )
            started = time.monotonic()
            pkt = JobPacket(
                job_id=f"icpc:{role.value}:{uuid4().hex[:12]}",
                campaign_id=req.campaign_id,
                role=role,
                parent_hash=req.incumbent_hash,
                spec_hash=req.spec_hash,
                task=task,
                deadline=clock.now() + timedelta(seconds=role_timeout),
                allowed_paths=("solution.cpp",),
            )
            att = provider.run_attempt(pkt, workspace=req.candidate_dir, agent_mode=mode)
            records.append((pkt, att, family_id))
            detail = _compact_error_detail(att) if att.status is not Status.SUCCESS else ""
            self._progress.put(
                _ProgressEvent(
                    event_type="stage_done",
                    stage=stage,
                    role=str(role),
                    kind="provider",
                    family_id=family_id,
                    incumbent_hash=req.incumbent_hash,
                    workspace=req.candidate_dir.name,
                    model_id=att.model or model_id,
                    purpose=purpose,
                    elapsed_seconds=time.monotonic() - started,
                    status=att.status.value,
                    detail=detail,
                )
            )
            return pkt, att

        def failed(att: Attempt, role: Role) -> _StepResult:
            code = att.status
            binding = self._role_models.get(role)
            pool_name = binding.pool if binding is not None else None
            reconciled_id: str | None = None
            detail = _compact_error_detail(att)

            # AntigravityWorker._execute always kills and waits on the subprocess before returning,
            # so a pending reservation after an ambiguous exit represents a finished dead process.
            if self._auto_reconcile and att.reconciliation_required:
                pending = budget.state.pending
                if pending is not None:
                    reconciled_id = pending.attempt_id
                    budget.reconcile(reconciled_id)
                if not budget.state.auth_required:
                    try:
                        provider.refresh_usage()
                    except Exception:
                        pass
                pool_state = budget.state.pools.get(pool_name) if pool_name else None
                policy = self._pool_policies.get(pool_name) if pool_name else None
                if (
                    pool_state is not None
                    and policy is not None
                    and (
                        pool_state.cooldown_until is not None
                        or pool_state.unknown_cooldown
                        or (
                            pool_state.remaining is not None
                            and pool_state.remaining <= policy.reserve_calls
                        )
                    )
                ):
                    retry_after = _pool_retry_after(budget, pool_name, att, clock.now())
                    return _StepResult(
                        status="cooldown",
                        reason="quota_exhausted",
                        incumbent_hash=req.incumbent_hash,
                        family_id=req.family_id,
                        candidate_dir=req.candidate_dir,
                        provider_records=tuple(records),
                        instruction_ids=(),
                        strategy_action=strategy_action,
                        used_designer=used_designer,
                        failed_attempt=att,
                        retry_after=retry_after,
                        error_detail=detail,
                        reconciled_pending_id=reconciled_id,
                    )

            retry_after: datetime | None = None
            if code in _COOLDOWN_REASONS | _BUDGET_STOP_REASONS | {BudgetReason.QUOTA_UNKNOWN}:
                retry_after = _pool_retry_after(budget, pool_name, att, clock.now())
            if code in _BUDGET_STOP_REASONS:
                st = "stopped"
            elif code in _COOLDOWN_REASONS:
                st = "cooldown"
            elif code in _AUTH_REASONS or att.reconciliation_required:
                st = "blocked"
            elif code is Status.MODE_BLOCKED:
                st = "paused"
            else:
                st = "blocked"
            return _StepResult(
                status=st,
                reason=code.value,
                incumbent_hash=req.incumbent_hash,
                family_id=req.family_id,
                candidate_dir=req.candidate_dir,
                provider_records=tuple(records),
                instruction_ids=(),
                strategy_action=strategy_action,
                used_designer=used_designer,
                failed_attempt=att,
                retry_after=retry_after,
                error_detail=detail,
                reconciled_pending_id=reconciled_id,
            )

        # 1. Strategist (Neon, --mode plan)
        if provider.has_role(Role.ORCHESTRATOR):
            strat_prompt = build_strategist_prompt(
                campaign_id=req.campaign_id,
                problem_summary=PROBLEM_SUMMARY,
                entrypoint="solution.cpp",
                allowed_paths=("solution.cpp",),
                incumbent_hash=req.incumbent_hash,
                incumbent_score=req.incumbent_score,
                recent_trials=req.recent_trials,
                active_instructions=req.instructions,
                stalled_trials=req.stalled_trials,
                remaining_calls=req.remaining_calls,
                prompts_dir=self._prompts_dir,
                incumbent_size_bytes=incumbent_size_bytes,
                max_source_bytes=MAX_SOURCE_BYTES,
                recent_rejections=req.recent_rejections,
                last_attempt_improved=req.last_attempt_improved,
                explore_after_stalls=self._explore_after_stalls,
            )
            _, strat_att = call_role(
                Role.ORCHESTRATOR,
                AgentMode.PLAN,
                MAINTENANCE_FAMILY,
                strat_prompt,
                stage="strategist",
                purpose="[1/4] Strategist (Neon): reviewing solution.cpp & choosing EXPLORE/REFINE",
            )
            if strat_att.status is not Status.SUCCESS:
                return failed(strat_att, Role.ORCHESTRATOR)
            strategy_action, strategy_brief = parse_strategist_action(
                strat_att.result.summary,
                stalled_trials=req.stalled_trials,
                explore_after_stalls=self._explore_after_stalls,
            )
            if req.last_attempt_improved and strategy_action == "explore":
                strategy_action = "refine"
            if strategy_action == "stop":
                return _StepResult(
                    status="stopped",
                    reason="strategist_stopped",
                    incumbent_hash=req.incumbent_hash,
                    family_id=req.family_id,
                    candidate_dir=req.candidate_dir,
                    provider_records=tuple(records),
                    instruction_ids=inst_ids,
                    strategy_action="stop",
                    agent_summary=strategy_brief,
                )

        # 2. Algorithmic Designer (Carbon, --mode plan) only when we stopped improving / stalled
        should_design = (
            not req.last_attempt_improved
            and provider.has_role(Role.RESEARCHER)
            and (
                strategy_action == "explore"
                or (strategy_action is None and req.stalled_trials >= self._explore_after_stalls)
            )
        )
        if should_design:
            design_prompt = build_designer_prompt(
                campaign_id=req.campaign_id,
                problem_summary=PROBLEM_SUMMARY,
                entrypoint="solution.cpp",
                incumbent_hash=req.incumbent_hash,
                incumbent_score=req.incumbent_score,
                strategy_brief=strategy_brief or "Propose a stronger C++ optimization algorithm.",
                recent_trials=req.recent_trials,
                active_instructions=req.instructions,
                prompts_dir=self._prompts_dir,
                incumbent_size_bytes=incumbent_size_bytes,
                max_source_bytes=MAX_SOURCE_BYTES,
                recent_rejections=req.recent_rejections,
            )
            _, design_att = call_role(
                Role.RESEARCHER,
                AgentMode.PLAN,
                req.family_id,
                design_prompt,
                stage="designer",
                purpose="[2/4] Designer (Carbon): designing C++ optimization algorithm",
            )
            if design_att.status is not Status.SUCCESS:
                return failed(design_att, Role.RESEARCHER)
            design_proposal = design_att.result.summary
            used_designer = True

        # 3. Implementer (--mode accept-edits) edits solution.cpp inside isolated workspace
        coding_role = (
            Role.SENIOR
            if not provider.has_role(Role.IMPLEMENTER) and provider.has_role(Role.SENIOR)
            else Role.IMPLEMENTER
        )
        coding_prompt = build_coding_task_prompt(
            campaign_id=req.campaign_id,
            problem_summary=PROBLEM_SUMMARY,
            entrypoint="solution.cpp",
            allowed_paths=("solution.cpp",),
            incumbent_hash=req.incumbent_hash,
            incumbent_score=req.incumbent_score,
            recent_trials=req.recent_trials,
            active_instructions=req.instructions,
            remaining_calls=req.remaining_calls,
            strategy_brief=strategy_brief,
            design_proposal=design_proposal,
            prompts_dir=self._prompts_dir,
            incumbent_size_bytes=incumbent_size_bytes,
            max_source_bytes=MAX_SOURCE_BYTES,
            recent_rejections=req.recent_rejections,
        )
        _, impl_att = call_role(
            coding_role,
            AgentMode.ACCEPT_EDITS,
            req.family_id,
            coding_prompt,
            stage="implementer",
            purpose="[3/4] Implementer: editing solution.cpp in isolated workspace",
        )
        if impl_att.status is not Status.SUCCESS:
            return failed(impl_att, coding_role)

        # 4. Verify workspace safety
        try:
            verified = verify_candidate_workspace(
                req.candidate_dir,
                entrypoint="solution.cpp",
                allowed_paths=("solution.cpp",),
                parent_hash=req.incumbent_hash,
            )
        except (WorkspaceSecurityError, ValueError) as error:
            return _StepResult(
                status="rejected",
                reason=f"workspace_security_error:{error}",
                incumbent_hash=req.incumbent_hash,
                family_id=req.family_id,
                candidate_dir=req.candidate_dir,
                provider_records=tuple(records),
                instruction_ids=inst_ids,
                strategy_action=strategy_action,
                used_designer=used_designer,
                agent_summary=impl_att.result.summary,
                coding_role=coding_role,
            )

        # 5. Deterministic C++ compilation & scoring
        eval_purpose = (
            f"[4/4] C++ Evaluator: compiling & scoring solution.cpp "
            f"on {len(self._evaluator.suite.cases)} cases"
        )
        self._progress.put(
            _ProgressEvent(
                event_type="stage_start",
                stage="evaluate",
                role=str(coding_role),
                kind="local",
                family_id=req.family_id,
                incumbent_hash=req.incumbent_hash,
                workspace=req.candidate_dir.name,
                model_id=None,
                purpose=eval_purpose,
            )
        )
        eval_started = time.monotonic()
        paired = self._evaluator.evaluate_pair(
            CandidateSource(req.incumbent_bytes), verified.source
        )
        self._progress.put(
            _ProgressEvent(
                event_type="stage_done",
                stage="evaluate",
                role=str(coding_role),
                kind="local",
                family_id=req.family_id,
                incumbent_hash=req.incumbent_hash,
                workspace=req.candidate_dir.name,
                model_id=None,
                purpose=eval_purpose,
                elapsed_seconds=time.monotonic() - eval_started,
                status=paired.comparison.decision.value,
                detail=self._evaluator.last_report,
            )
        )
        return _StepResult(
            status="evaluated",
            reason=paired.comparison.decision.value,
            incumbent_hash=req.incumbent_hash,
            family_id=req.family_id,
            candidate_dir=req.candidate_dir,
            provider_records=tuple(records),
            instruction_ids=inst_ids,
            strategy_action=strategy_action,
            used_designer=used_designer,
            agent_summary=impl_att.result.summary,
            candidate_source=verified.source,
            workspace_hash=verified.workspace_hash,
            paired=paired,
            eval_report=self._evaluator.last_report,
            coding_role=coding_role,
        )


def _commit_step_result(
    store: Store,
    campaign_id: str,
    res: _StepResult,
    timeout_seconds: int,
    implementer_timeout_seconds: int | None = None,
) -> tuple[str, bool]:
    now = store.now()
    campaign = store.campaign(campaign_id)
    impl_timeout = (
        min(timeout_seconds * 2, 3600)
        if implementer_timeout_seconds is None
        else implementer_timeout_seconds
    )

    # Record provider attempts & instruction acknowledgments.
    live_id = _live_job_id(campaign_id)
    with store.write():
        store.db.execute("DELETE FROM attempts WHERE job_id = ?", (live_id,))
        store.db.execute("DELETE FROM jobs WHERE id = ?", (live_id,))
        for pkt, att, fam in res.provider_records:
            launched = att.exit_code is not None or att.reconciliation_required
            pkt_timeout = (
                impl_timeout if pkt.role in {Role.IMPLEMENTER, Role.SENIOR} else timeout_seconds
            )
            input_data = {"hypothesis": att.result.summary[:1024], "role": str(pkt.role)}
            store.db.execute(
                "INSERT INTO jobs(id, campaign_id, role, parent_job_id, parent_hash, input_hash, "
                "priority, kind, family_id, input, state, reason, attempt_limit, attempt_number, "
                "created_at) VALUES (?, ?, ?, NULL, ?, ?, 50, 'provider', ?, ?, ?, ?, 1, 1, ?)",
                (
                    pkt.job_id,
                    campaign_id,
                    str(pkt.role),
                    pkt.parent_hash,
                    digest({"job_id": pkt.job_id, "input": input_data}),
                    fam,
                    json_text(input_data),
                    "completed" if att.status is Status.SUCCESS else "failed",
                    att.status.value,
                    now,
                ),
            )
            store.db.execute(
                "INSERT INTO attempts(id, job_id, number, workspace, started_at, finished_at, "
                "exit_class, usage_status, output_hash, evaluation_hash, model_id, "
                "reserved_wall_seconds, timeout_seconds, output_limit) "
                "VALUES (?, ?, 1, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?)",
                (
                    uuid4().hex,
                    pkt.job_id,
                    res.candidate_dir.name,
                    now,
                    now,
                    att.status.value,
                    "provider" if launched else "not_launched",
                    campaign["evaluation_hash"],
                    att.model,
                    pkt_timeout,
                    pkt_timeout,
                    65536,
                ),
            )
        for inst_id in res.instruction_ids:
            store.db.execute(
                "UPDATE instructions SET state = 'acknowledged' "
                "WHERE campaign_id = ? AND id = ? AND state IN ('pending', 'delivered')",
                (campaign_id, inst_id),
            )

    if res.failed_attempt is not None:
        att = res.failed_attempt
        clock_now = store.clock.now()
        if res.status == "cooldown" or att.status in _COOLDOWN_REASONS:
            reset_candidate = res.retry_after or att.resets_at
            reset_at = reset_candidate if reset_candidate and reset_candidate > clock_now else None
            store.record_provider_observation(
                campaign_id,
                "cooldown",
                source="icpc_live",
                observed_at=clock_now,
                reset_at=reset_at,
            )
        elif att.status in _AUTH_REASONS:
            store.record_provider_observation(
                campaign_id, "auth_missing", source="icpc_live", observed_at=clock_now
            )
        return res.status, False

    if res.status != "evaluated" or res.paired is None or res.candidate_source is None:
        with store.write():
            store.event(campaign_id, "workflow_rejected", reason=res.reason[:256])
        return res.status, False

    cand_hash = store.artifacts.put(res.candidate_source.contents)
    chal_micro = res.paired.challenger.aggregate or 0
    chal_points = chal_micro / POINTS_SCALE
    valid = res.paired.comparison.decision not in {
        Decision.INVALID_CHALLENGER,
        Decision.INCONCLUSIVE,
    }
    eval_job_id = f"icpc:eval:{uuid4().hex[:12]}"
    input_data = {
        "hypothesis": f"{res.eval_report} | {(res.agent_summary or '')[:1024]}",
        "strategy_action": res.strategy_action,
        "used_designer": res.used_designer,
        "workspace_hash": res.workspace_hash,
        "candidate_hash": cand_hash,
    }

    promoted = False
    reason = res.paired.comparison.decision.value
    with store.write():
        campaign = store.campaign(campaign_id)
        store.register_artifact(cand_hash, len(res.candidate_source.contents))
        store.db.execute(
            "UPDATE families SET established = 1 WHERE campaign_id = ? AND id = ?",
            (campaign_id, res.family_id),
        )
        store.db.execute(
            "INSERT INTO candidates (campaign_id, hash, spec_hash, evaluation_hash, "
            "raw_score, ranking, validated, approved, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?) "
            "ON CONFLICT(campaign_id, hash) DO UPDATE SET "
            "raw_score = excluded.raw_score, ranking = excluded.ranking, "
            "validated = excluded.validated",
            (
                campaign_id,
                cand_hash,
                campaign["spec_hash"],
                campaign["evaluation_hash"],
                chal_points,
                chal_points,
                int(valid),
                now,
            ),
        )
        if cand_hash != res.incumbent_hash:
            store.db.execute(
                "INSERT OR IGNORE INTO candidate_parents(campaign_id, candidate_hash, parent_hash) "
                "VALUES (?, ?, ?)",
                (campaign_id, cand_hash, res.incumbent_hash),
            )
        for idx, case in enumerate(res.paired.challenger.cases):
            store.db.execute(
                "INSERT OR REPLACE INTO trials(campaign_id, candidate_hash, evaluation_hash, "
                "case_manifest_hash, seed, environment_hash, repetition, tier, raw_score, "
                "ranking, valid) VALUES (?, ?, ?, ?, ?, ?, ?, 'development', ?, ?, ?)",
                (
                    campaign_id,
                    cand_hash,
                    campaign["evaluation_hash"],
                    res.paired.challenger.manifest_hash,
                    idx,
                    res.paired.challenger.environment_hash,
                    case.repetition,
                    (case.toy_score or 0) / POINTS_SCALE,
                    (case.toy_score or 0) / POINTS_SCALE,
                    int(case.status is CaseStatus.OK),
                ),
            )
        if (
            res.paired.comparison.decision is Decision.IMPROVED
            and campaign["incumbent"] == res.incumbent_hash
        ):
            changed = store.db.execute(
                "UPDATE campaigns SET incumbent = ?, revision = revision + 1 "
                "WHERE id = ? AND incumbent IS ?",
                (cand_hash, campaign_id, res.incumbent_hash),
            )
            if changed.rowcount == 1:
                store.db.execute(
                    "UPDATE candidates SET approved = 1 WHERE campaign_id = ? AND hash = ?",
                    (campaign_id, cand_hash),
                )
                promoted = True
                reason = "promoted"
        store.db.execute(
            "INSERT INTO jobs(id, campaign_id, role, parent_job_id, parent_hash, input_hash, "
            "priority, kind, family_id, input, state, reason, attempt_limit, attempt_number, "
            "created_at) VALUES (?, ?, ?, NULL, ?, ?, 50, 'local', ?, ?, ?, ?, 1, 1, ?)",
            (
                eval_job_id,
                campaign_id,
                str(res.coding_role),
                res.incumbent_hash,
                digest({"job_id": eval_job_id, "input": input_data}),
                res.family_id,
                json_text(input_data),
                "completed" if valid else "failed",
                reason,
                now,
            ),
        )
        store.db.execute(
            "INSERT INTO attempts(id, job_id, number, workspace, started_at, finished_at, "
            "exit_class, usage_status, output_hash, evaluation_hash, model_id, "
            "reserved_wall_seconds, timeout_seconds, output_limit) "
            "VALUES (?, ?, 1, ?, ?, ?, ?, 'local', ?, ?, NULL, ?, ?, ?)",
            (
                uuid4().hex,
                eval_job_id,
                res.candidate_dir.name,
                now,
                now,
                reason,
                cand_hash,
                campaign["evaluation_hash"],
                timeout_seconds,
                timeout_seconds,
                65536,
            ),
        )
        store.event(
            campaign_id,
            "candidate_promoted" if promoted else "candidate_rejected",
            reason=reason,
            artifact_hash=cand_hash,
            job_id=eval_job_id,
        )
    return ("promoted" if promoted else "kept_incumbent"), promoted


def _bootstrap_cpp_baseline(
    store: Store, campaign_id: str, evaluator: RoutingEvaluator, baseline: CandidateSource
) -> float:
    base_eval = evaluator.evaluate_baseline(baseline)
    total_points = (base_eval.aggregate or 0) / POINTS_SCALE
    source_hash = store.artifacts.put(baseline.contents)
    with store.write():
        campaign = store.campaign(campaign_id)
        store.register_artifact(source_hash, len(baseline.contents))
        store.db.execute(
            "INSERT INTO candidates (campaign_id, hash, spec_hash, evaluation_hash, "
            "raw_score, ranking, validated, approved, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, 1, ?) "
            "ON CONFLICT(campaign_id, hash) DO UPDATE SET "
            "raw_score = excluded.raw_score, ranking = excluded.ranking, "
            "validated = 1, approved = 1",
            (
                campaign_id,
                source_hash,
                campaign["spec_hash"],
                campaign["evaluation_hash"],
                total_points,
                total_points,
                store.now(),
            ),
        )
        for idx, case in enumerate(base_eval.cases):
            store.db.execute(
                "INSERT OR REPLACE INTO trials(campaign_id, candidate_hash, evaluation_hash, "
                "case_manifest_hash, seed, environment_hash, repetition, tier, raw_score, "
                "ranking, valid) VALUES (?, ?, ?, ?, ?, ?, ?, 'development', ?, ?, ?)",
                (
                    campaign_id,
                    source_hash,
                    campaign["evaluation_hash"],
                    base_eval.manifest_hash,
                    idx,
                    base_eval.environment_hash,
                    case.repetition,
                    (case.toy_score or 0) / POINTS_SCALE,
                    (case.toy_score or 0) / POINTS_SCALE,
                    int(case.status is CaseStatus.OK),
                ),
            )
        store.db.execute(
            "UPDATE campaigns SET incumbent = ?, revision = revision + 1 WHERE id = ?",
            (source_hash, campaign_id),
        )
        store.event(
            campaign_id,
            "baseline_established",
            artifact_hash=source_hash,
            reason=evaluator.last_report[:256],
        )
    return total_points


def _build_step_request(
    store: Store,
    campaign_id: str,
    stalled_trials: int,
    *,
    last_attempt_improved: bool = False,
) -> _StepRequest | None:
    apply_pending(store)
    campaign = store.campaign(campaign_id)
    mode = CampaignMode(campaign["mode"])
    if mode not in {CampaignMode.AUTONOMOUS, CampaignMode.SUPERVISED}:
        return None
    if campaign["draining"] or campaign["deadline"] <= store.now() or campaign["incumbent"] is None:
        return None
    limits, _ = store.config(campaign_id)
    usage = store.row(
        "SELECT count(*) FILTER (WHERE jobs.kind IN ('local', 'restore', 'compare')) AS trials,"
        " count(*) FILTER (WHERE jobs.kind IN ('provider', 'review')) AS calls"
        " FROM attempts JOIN jobs ON jobs.id = attempts.job_id WHERE jobs.campaign_id = ?"
        " AND attempts.usage_status != 'not_launched'",
        campaign_id,
    )
    trials_used = int(usage["trials"]) if usage else 0
    calls_used = int(usage["calls"]) if usage else 0
    if trials_used >= limits["max_trials"]:
        return None
    if limits["max_calls"] > 0 and calls_used >= limits["max_calls"] - limits["reserve_calls"]:
        return None
    fam = store.row(
        "SELECT id FROM families WHERE campaign_id = ? AND enabled = 1 "
        "AND id != ? ORDER BY id LIMIT 1",
        campaign_id,
        MAINTENANCE_FAMILY,
    )
    if fam is None:
        return None
    inc_hash = campaign["incumbent"]
    inc_row = store.row(
        "SELECT raw_score FROM candidates WHERE campaign_id = ? AND hash = ?",
        campaign_id,
        inc_hash,
    )
    recent_rows = store.db.execute(
        "SELECT c.hash, c.raw_score, c.validated, c.approved, "
        "(SELECT json_extract(j.input, '$.hypothesis') FROM jobs j "
        " WHERE j.campaign_id = c.campaign_id AND j.kind = 'local' "
        " AND json_extract(j.input, '$.candidate_hash') = c.hash ORDER BY j.sequence DESC LIMIT 1) "
        "AS note FROM candidates c WHERE c.campaign_id = ? ORDER BY c.rowid DESC LIMIT 6",
        (campaign_id,),
    ).fetchall()
    recent = tuple(
        {
            "candidate_hash": row["hash"][:12],
            "points": round(float(row["raw_score"]), 4) if row["raw_score"] is not None else 0.0,
            "valid": bool(row["validated"]),
            "approved": bool(row["approved"]),
            "note": row["note"] or "",
        }
        for row in recent_rows
    )
    rejection_rows = store.db.execute(
        "SELECT action, reason, timestamp FROM events WHERE campaign_id = ? "
        "AND action IN ('workflow_rejected', 'workspace_rejected') "
        "ORDER BY sequence DESC LIMIT 4",
        (campaign_id,),
    ).fetchall()
    recent_rejections = tuple(
        {
            "action": row["action"],
            "reason": row["reason"] or "",
            "timestamp": row["timestamp"],
        }
        for row in rejection_rows
    )
    inst_rows = store.db.execute(
        "SELECT id, priority, text, state FROM instructions "
        "WHERE campaign_id = ? AND state IN ('pending', 'delivered', 'acknowledged') "
        "ORDER BY rowid",
        (campaign_id,),
    ).fetchall()
    remaining_calls = (
        max(0, limits["max_calls"] - limits["reserve_calls"] - calls_used)
        if limits["max_calls"] > 0
        else None
    )
    return _StepRequest(
        campaign_id=campaign_id,
        spec_hash=campaign["spec_hash"],
        evaluation_hash=campaign["evaluation_hash"],
        family_id=fam["id"],
        incumbent_hash=inc_hash,
        incumbent_bytes=store.artifacts.read(inc_hash),
        incumbent_score=inc_row["raw_score"] if inc_row else None,
        recent_trials=recent,
        instructions=tuple(dict(row) for row in inst_rows),
        stalled_trials=stalled_trials,
        remaining_calls=remaining_calls,
        candidate_dir=store.workspaces / f"cand-{uuid4().hex[:12]}",
        recent_rejections=recent_rejections,
        last_attempt_improved=last_attempt_improved,
    )


def run_icpc_demo() -> dict[str, Any]:
    """Run an offline C++ E2E demo compiling real solution.cpp with fake `agy` over Unix socket."""
    from . import operator as operator_cli

    campaign_id = "icpc:routing-demo"
    suite = build_routing_suite("quick")
    baseline_bytes = DEFAULT_BASELINE_CPP.read_bytes()
    baseline = CandidateSource(baseline_bytes)

    # Improved C++ candidate: adds feasible 1-shift (single-element relocation) local search.
    shift_pass = """
    // Phase 3: Feasible 1-shift relocations to escape adjacent-swap local optima.
    for (int pass = 0; pass < 4; ++pass) {
        if (std::chrono::steady_clock::now() >= deadline) break;
        bool moved = false;
        for (int i = 1; i <= n; ++i) {
            int u = order[i];
            int lo = inst.left[u], hi = inst.right[u];
            for (int k = i - 1; k >= lo; --k) {
                if (inst.anc[u].test(order[k])) { lo = k + 1; break; }
            }
            for (int k = i + 1; k <= hi; ++k) {
                if (inst.desc[u].test(order[k])) { hi = k - 1; break; }
            }
            int best_j = i;
            Eval best_ev = cur;
            for (int j = lo; j <= hi; ++j) {
                if (j == i) continue;
                std::vector<int> trial = order;
                if (j < i) {
                    for (int k = i; k > j; --k) trial[k] = trial[k - 1];
                } else {
                    for (int k = i; k < j; ++k) trial[k] = trial[k + 1];
                }
                trial[j] = u;
                Eval ev = evaluate(inst, trial);
                if (ev.valid && ev.points > best_ev.points + 1e-12) {
                    best_ev = ev;
                    best_j = j;
                }
            }
            if (best_j != i) {
                if (best_j < i) {
                    for (int k = i; k > best_j; --k) order[k] = order[k - 1];
                } else {
                    for (int k = i; k < best_j; ++k) order[k] = order[k + 1];
                }
                order[best_j] = u;
                cur = best_ev;
                moved = true;
            }
        }
        if (!moved) break;
    }
}"""
    improved_code = baseline_bytes.decode("utf-8").replace(
        "        if (!improved) break;\n    }\n}",
        "        if (!improved) break;\n    }\n" + shift_pass,
        1,
    )
    broken_code = "int main() { this does not compile; }\n"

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
            # Step 1 (EXPLORE): Neon -> Carbon -> Implementer writes broken C++ -> kept incumbent
            {"summary": "ACTION: EXPLORE\nBRIEF: Try a risky rewrite to verify CE protection."},
            {
                "summary": (
                    "APPROACH: ce_guard\n"
                    "MECHANISM: Verify compile error does not replace incumbent."
                )
            },
            {"summary": "Wrote broken syntax test.", "write_files": {"solution.cpp": broken_code}},
            # Step 2 (REFINE): Neon -> Implementer adds extra weight portfolios -> promoted
            {
                "summary": (
                    "ACTION: REFINE\n"
                    "BRIEF: Add gain/risk-tuned greedy portfolios and more swap passes."
                )
            },
            {
                "summary": "Added multi-weight greedy portfolios and 64 hill-climb passes.",
                "write_files": {"solution.cpp": improved_code},
            },
        ],
    }

    with tempfile.TemporaryDirectory(prefix="cl-icpc-demo-") as tmp:
        root = Path(tmp)
        state_dir = root / "state"
        socket_path = root / "control.sock"
        provider_ws = root / "provider"
        provider_ws.mkdir(mode=0o700)
        settings_path = provider_ws / "settings.json"
        settings_path.write_text('{"useG1Credits": false}\n', encoding="utf-8")
        (provider_ws / "fake_script.json").write_text(json.dumps(script), encoding="utf-8")

        ready = threading.Event()
        errors: list[BaseException] = []
        step_log: list[dict[str, Any]] = []
        stop_handles: dict[str, Any] = {}

        def serve() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            stop_event = asyncio.Event()
            stop_handles["loop"] = loop
            stop_handles["stop"] = stop_event
            worker_thread: _AsyncStepWorker | None = None
            try:
                clock = SystemClock()
                with Store(state_dir, clock=clock) as store:
                    store.create_campaign(
                        campaign_id,
                        spec_hash=digest(PROBLEM_SUMMARY),
                        evaluation_hash=suite.manifest_hash,
                        deadline=clock.now() + timedelta(hours=1),
                        families=("cpp",),
                        synthetic=False,
                    )
                    evaluator = RoutingEvaluator(suite, LocalCppRunner(), time_limit_seconds=5.0)
                    _bootstrap_cpp_baseline(store, campaign_id, evaluator, baseline)

                    current_mode = [CampaignMode.PAUSED]
                    stalled = [0]
                    last_improved = [False]
                    halted = [False]

                    worker_thread = _AsyncStepWorker(
                        budget_db_path=state_dir / "provider_budget.sqlite3",
                        worker_command=(
                            sys.executable,
                            "-m",
                            "challenge_lab.fake_provider",
                            "--fixture-dir",
                            str(provider_ws),
                        ),
                        worker_workspace=provider_ws,
                        agy_version=FAKE_AGY_VERSION,
                        agy_settings=settings_path,
                        role_models={
                            Role.ORCHESTRATOR: ModelBinding("fixture-neon", "shared", "high"),
                            Role.RESEARCHER: ModelBinding("fixture-carbon", "shared"),
                            Role.IMPLEMENTER: ModelBinding("fixture-hydrogen", "hydrogen"),
                        },
                        pool_policies={"shared": PoolPolicy(3, 0), "hydrogen": PoolPolicy(2, 0)},
                        evaluator=evaluator,
                        mode_getter=lambda: current_mode[0],
                        prompts_dir=DEFAULT_ICPC_PROMPTS,
                        step_timeout_seconds=30,
                    )
                    worker_thread.start()

                    def on_tick() -> None:
                        apply_pending(store)
                        current_mode[0] = CampaignMode(store.campaign(campaign_id)["mode"])
                        res = worker_thread.poll_result()
                        if res is not None:
                            status, promoted = _commit_step_result(store, campaign_id, res, 30)
                            if status in {"promoted", "kept_incumbent", "rejected"}:
                                stalled[0] = 0 if promoted else stalled[0] + 1
                                last_improved[0] = promoted
                            if status in {"stopped", "blocked", "cooldown"}:
                                halted[0] = True
                            step_log.append(
                                {
                                    "status": status,
                                    "reason": res.reason,
                                    "used_designer": res.used_designer,
                                    "eval_report": res.eval_report,
                                }
                            )
                        if not worker_thread.busy and not halted[0]:
                            req = _build_step_request(
                                store,
                                campaign_id,
                                stalled[0],
                                last_attempt_improved=last_improved[0],
                            )
                            if req is not None:
                                worker_thread.submit(req)

                    endpoint = Endpoint(store, socket_path)

                    async def run_server() -> None:
                        async def tick_loop() -> None:
                            while not stop_event.is_set():
                                on_tick()
                                await asyncio.sleep(0.05)

                        server_task = asyncio.create_task(endpoint.serve(stop_event))
                        tick_task = asyncio.create_task(tick_loop())
                        while not socket_path.exists():
                            await asyncio.sleep(0.01)
                        ready.set()
                        try:
                            await server_task
                        finally:
                            tick_task.cancel()
                            await asyncio.gather(tick_task, return_exceptions=True)

                    loop.run_until_complete(run_server())
            except BaseException as error:  # pragma: no cover
                errors.append(error)
                ready.set()
            finally:
                if worker_thread is not None:
                    worker_thread.stop()
                loop.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        if not ready.wait(timeout=20.0):
            raise RuntimeError("ICPC demo controller failed to start")
        if errors:
            raise errors[0]

        try:
            start_snap = request(socket_path, operation="snapshot", campaign_id=campaign_id)
            receipt = request(
                socket_path,
                campaign_id=campaign_id,
                expected_revision=start_snap["revision"],
                action=Action.SET_MODE,
                payload={"mode": CampaignMode.AUTONOMOUS},
            )
            assert receipt["state"] == "accepted"

            deadline = time.monotonic() + 45.0
            while len(step_log) < 3 and time.monotonic() < deadline:
                if errors:
                    raise errors[0]
                time.sleep(0.05)

            snap = request(socket_path, operation="snapshot", campaign_id=campaign_id)
            export_dir = root / "exported-cpp"
            export_receipt = operator_cli.run(
                argparse.Namespace(
                    command="export",
                    socket=socket_path,
                    campaign=campaign_id,
                    revision=None,
                    request_id=None,
                    candidate_hash=None,
                    output=export_dir,
                )
            )
            assert export_receipt is not None and export_receipt["state"] == "applied"
            exported_bytes = (export_dir / "source").read_bytes()
            exported_hash = sha256(exported_bytes).hexdigest()
        finally:
            stop_handles["loop"].call_soon_threadsafe(stop_handles["stop"].set)
            thread.join(timeout=15.0)

        if errors:
            raise errors[0]

        return {
            "campaign_id": campaign_id,
            "suite_id": suite.suite_id,
            "baseline_points": round(float(start_snap["score_provenance"]["raw_score"]), 6),
            "final_points": round(float(snap["score_provenance"]["raw_score"]), 6),
            "promoted": snap["score_provenance"]["hash"] != start_snap["score_provenance"]["hash"],
            "export_source_hash": exported_hash,
            "export_matches_incumbent": exported_hash == snap["score_provenance"]["hash"],
            "steps": step_log,
        }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the live ICPC Multi-Agent Collaboration Routing C++ campaign."
    )
    parser.add_argument("--demo", action="store_true", help="Run offline C++ demo with fake agy")
    parser.add_argument("--state-dir", type=Path, help="Private controller state directory")
    parser.add_argument("--socket", type=Path, help="Controller Unix socket path")
    parser.add_argument("--campaign", default="icpc-routing", help="Campaign identifier")
    parser.add_argument("--suite", choices=("quick", "dev", "full"), default="dev")
    parser.add_argument("--cases-dir", type=Path, help="Optional directory of .in/.txt instances")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE_CPP)
    parser.add_argument("--prompts-dir", type=Path, default=DEFAULT_ICPC_PROMPTS)
    parser.add_argument("--runner-image", help="Immutable sha256:... Docker C++ runner image ID")
    parser.add_argument("--local-cpp", action="store_true", help="Use host g++ instead of Docker")
    parser.add_argument("--agy-bin", type=Path, help="Path to reviewed agy executable")
    parser.add_argument(
        "--agy-settings", type=Path, help="Verified settings.json (useG1Credits:false)"
    )
    parser.add_argument("--neon-model", help="Model ID for Strategist (Neon)")
    parser.add_argument("--carbon-model", help="Model ID for Algorithmic Designer (Carbon)")
    parser.add_argument("--implementer-model", help="Model ID for Implementer")
    parser.add_argument("--neon-effort", default="high")
    parser.add_argument("--shared-calls", type=int, default=40)
    parser.add_argument("--implementer-calls", type=int, default=40)
    parser.add_argument("--reserve-calls", type=int, default=2)
    parser.add_argument("--step-timeout", type=int, default=450)
    parser.add_argument(
        "--implementer-timeout",
        type=int,
        default=None,
        help="Timeout in seconds for Implementer calls (defaults to 2x --step-timeout)",
    )
    parser.add_argument("--deadline-hours", type=int, default=24)
    parser.add_argument(
        "--reconcile-pending",
        action="store_true",
        help="Reconcile a previously interrupted pending provider call before serving",
    )
    args = parser.parse_args(argv)

    if args.demo:
        print(json.dumps(run_icpc_demo(), indent=2, sort_keys=True))
        return 0

    if not args.state_dir or not args.socket or not args.agy_settings or not args.implementer_model:
        parser.error("--state-dir, --socket, --agy-settings, and --implementer-model are required")

    agy_path = args.agy_bin or Path(shutil.which("agy") or "")
    if not agy_path.is_absolute() or not agy_path.is_file():
        print("icpc-live: cannot find absolute agy executable; pass --agy-bin", file=sys.stderr)
        return 2
    agy_version = subprocess.run(
        [str(agy_path), "--version"], capture_output=True, text=True, timeout=10, check=True
    ).stdout.strip()

    suite = (
        load_cases_from_dir(args.cases_dir) if args.cases_dir else build_routing_suite(args.suite)
    )
    cpp_runner: CppRunner
    if args.runner_image:
        cpp_runner = DockerCppRunner(args.runner_image)
    elif args.local_cpp:
        cpp_runner = LocalCppRunner()
    else:
        print(
            "icpc-live: pass --runner-image sha256:... (recommended) or --local-cpp",
            file=sys.stderr,
        )
        return 2

    evaluator = RoutingEvaluator(suite, cpp_runner)
    role_models: dict[Role, ModelBinding] = {
        Role.IMPLEMENTER: ModelBinding(args.implementer_model, "implementer"),
    }
    if args.neon_model:
        role_models[Role.ORCHESTRATOR] = ModelBinding(args.neon_model, "shared", args.neon_effort)
    if args.carbon_model:
        role_models[Role.RESEARCHER] = ModelBinding(args.carbon_model, "shared")

    state_dir = args.state_dir.absolute()
    socket_path = args.socket.absolute()
    worker_ws = state_dir / "agy-worker"
    worker_ws.mkdir(mode=0o700, parents=True, exist_ok=True)

    clock = SystemClock()
    with Store(state_dir, clock=clock) as store:
        if store.row("SELECT 1 FROM campaigns WHERE id = ?", args.campaign) is None:
            store.create_campaign(
                args.campaign,
                spec_hash=digest(PROBLEM_SUMMARY),
                evaluation_hash=suite.manifest_hash,
                deadline=clock.now() + timedelta(hours=args.deadline_hours),
                families=("cpp",),
                synthetic=False,
            )
            pts = _bootstrap_cpp_baseline(
                store, args.campaign, evaluator, CandidateSource(args.baseline.read_bytes())
            )
            print(
                f"icpc-live: baseline established on {suite.suite_id} "
                f"({len(suite.cases)} cases, points={pts:.4f}); campaign starts PAUSED.",
                file=sys.stderr,
            )

        _clear_live_stage(store, args.campaign)
        if args.reconcile_pending:
            with sqlite3.connect(
                state_dir / "provider_budget.sqlite3", isolation_level=None
            ) as bdb:
                bstore = SQLiteBudgetStore(bdb, "icpc-routing-primary")
                b = ProviderBudget(
                    {
                        "shared": PoolPolicy(
                            args.shared_calls,
                            args.reserve_calls,
                            quota_group=_quota_group_for_model(
                                args.neon_model or args.carbon_model
                            ),
                        ),
                        "implementer": PoolPolicy(
                            args.implementer_calls,
                            args.reserve_calls,
                            quota_group=_quota_group_for_model(args.implementer_model),
                        ),
                    },
                    bstore,
                )
                if b.state.pending is not None:
                    pending_id = b.state.pending.attempt_id
                    b.reconcile(pending_id)
                    print(
                        f"icpc-live: reconciled pending attempt {pending_id}",
                        file=sys.stderr,
                    )

        current_mode = [CampaignMode(store.campaign(args.campaign)["mode"])]
        init_stalled, init_improved = _load_progress_state(store, args.campaign)
        stalled = [init_stalled]
        last_improved = [init_improved]
        consecutive_tool_denials = [0]
        consecutive_transient_failures = [0]
        supervised_pending = [False]
        cooldown_until: list[datetime | None] = [None]

        shared_group = _quota_group_for_model(args.neon_model or args.carbon_model)
        impl_group = _quota_group_for_model(args.implementer_model)
        implementer_timeout = (
            min(args.step_timeout * 2, 3600)
            if args.implementer_timeout is None
            else args.implementer_timeout
        )
        worker = _AsyncStepWorker(
            budget_db_path=state_dir / "provider_budget.sqlite3",
            worker_command=(str(agy_path),),
            worker_workspace=worker_ws,
            agy_version=agy_version,
            agy_settings=args.agy_settings.absolute(),
            role_models=role_models,
            pool_policies={
                "shared": PoolPolicy(
                    args.shared_calls, args.reserve_calls, quota_group=shared_group
                ),
                "implementer": PoolPolicy(
                    args.implementer_calls, args.reserve_calls, quota_group=impl_group
                ),
            },
            evaluator=evaluator,
            mode_getter=lambda: current_mode[0],
            prompts_dir=args.prompts_dir.absolute(),
            step_timeout_seconds=args.step_timeout,
            implementer_timeout_seconds=implementer_timeout,
        )
        worker.start()
        print(
            f"icpc-live: serving campaign={args.campaign} on {socket_path} "
            "(use `challenge-lab resume supervised|autonomous` or the dashboard to start).",
            file=sys.stderr,
        )

        def on_tick() -> None:
            apply_pending(store)
            campaign_row = store.campaign(args.campaign)
            mode = CampaignMode(campaign_row["mode"])
            current_mode[0] = mode
            if cooldown_until[0] is not None:
                if mode not in {CampaignMode.AUTONOMOUS, CampaignMode.SUPERVISED}:
                    cooldown_until[0] = None
                    _clear_live_stage(store, args.campaign)
                elif clock.now() >= cooldown_until[0]:
                    cooldown_until[0] = None
                    _clear_live_stage(store, args.campaign)
                    print(
                        "icpc-live: cooldown/backoff elapsed; resuming autonomous loop",
                        file=sys.stderr,
                        flush=True,
                    )
            for ev in worker.poll_progress():
                stamp = time.strftime("%H:%M:%S", time.gmtime())
                if ev.event_type == "stage_start":
                    _set_live_stage(
                        store, args.campaign, ev, ev.timeout_seconds or args.step_timeout
                    )
                    model_note = f" model={ev.model_id}" if ev.model_id else ""
                    print(
                        f"icpc-live: [{stamp}Z] {ev.purpose}{model_note}",
                        file=sys.stderr,
                        flush=True,
                    )
                elif ev.event_type == "stage_done":
                    secs = f"{ev.elapsed_seconds:.1f}s" if ev.elapsed_seconds is not None else "?"
                    extra = f" {ev.detail}" if ev.detail else ""
                    print(
                        f"icpc-live: [{stamp}Z] stage={ev.stage} done in {secs} "
                        f"status={ev.status}{extra}",
                        file=sys.stderr,
                        flush=True,
                    )
            res = worker.poll_result()
            if res is not None:
                status, promoted = _commit_step_result(
                    store, args.campaign, res, args.step_timeout, implementer_timeout
                )
                if status in {"promoted", "kept_incumbent", "rejected"}:
                    stalled[0] = 0 if promoted else stalled[0] + 1
                    last_improved[0] = promoted
                    consecutive_transient_failures[0] = 0
                reconcile_note = (
                    f" reconciled={res.reconciled_pending_id}" if res.reconciled_pending_id else ""
                )
                detail_note = f" {res.error_detail}" if res.error_detail else ""
                print(
                    f"icpc-live: step={status} reason={res.reason} designer={res.used_designer} "
                    f"{res.eval_report}{reconcile_note}{detail_note}",
                    file=sys.stderr,
                    flush=True,
                )
                if res.reason == Status.TOOL_DENIED.value:
                    consecutive_tool_denials[0] += 1
                else:
                    consecutive_tool_denials[0] = 0

                is_quota_wait = (
                    status == "cooldown"
                    or res.reason in _QUOTA_WAIT_REASONS
                    or (
                        res.reason
                        in {BudgetReason.EXHAUSTED.value, BudgetReason.RESERVE_REQUIRED.value}
                        and res.retry_after is not None
                    )
                )
                is_transient_failure = (
                    status == "blocked" and res.reason in _TRANSIENT_FAILURE_REASONS
                )

                if mode is CampaignMode.AUTONOMOUS and is_quota_wait:
                    now = clock.now()
                    wait_until = (
                        res.retry_after + timedelta(seconds=_COOLDOWN_RESET_BUFFER_SECONDS)
                        if res.retry_after is not None and res.retry_after > now
                        else now + timedelta(seconds=_COOLDOWN_POLL_SECONDS)
                    )
                    deadline = _read_time(campaign_row["deadline"])
                    if wait_until >= deadline:
                        should_pause_on_block = True
                    else:
                        should_pause_on_block = False
                        cooldown_until[0] = wait_until
                        store.record_provider_observation(
                            args.campaign,
                            "cooldown",
                            source="icpc_live",
                            observed_at=now,
                            reset_at=wait_until,
                        )
                        wait_secs = max(60, int((wait_until - now).total_seconds()) + 60)
                        _set_live_stage(
                            store,
                            args.campaign,
                            _ProgressEvent(
                                event_type="stage_start",
                                stage="cooldown",
                                role="orchestrator",
                                kind="provider",
                                family_id=res.family_id,
                                incumbent_hash=res.incumbent_hash,
                                workspace=res.candidate_dir.name,
                                model_id=None,
                                purpose=(
                                    f"Cooldown ({res.reason}): waiting until "
                                    f"{utc_text(wait_until)} for quota reset (auto-resume)"
                                ),
                            ),
                            timeout_seconds=wait_secs,
                        )
                        print(
                            f"icpc-live: quota/cooldown ({res.reason}); "
                            f"waiting until {utc_text(wait_until)} to auto-resume",
                            file=sys.stderr,
                            flush=True,
                        )
                elif mode is CampaignMode.AUTONOMOUS and is_transient_failure:
                    consecutive_transient_failures[0] += 1
                    if consecutive_transient_failures[0] < 3:
                        should_pause_on_block = False
                        now = clock.now()
                        wait_until = now + timedelta(seconds=_TRANSIENT_RETRY_BACKOFF_SECONDS)
                        cooldown_until[0] = wait_until
                        _set_live_stage(
                            store,
                            args.campaign,
                            _ProgressEvent(
                                event_type="stage_start",
                                stage="recovering",
                                role="orchestrator",
                                kind="provider",
                                family_id=res.family_id,
                                incumbent_hash=res.incumbent_hash,
                                workspace=res.candidate_dir.name,
                                model_id=None,
                                purpose=(
                                    f"Recovering from transient {res.reason} "
                                    f"({consecutive_transient_failures[0]}/3); "
                                    f"retrying at {utc_text(wait_until)}"
                                ),
                            ),
                            timeout_seconds=120,
                        )
                        print(
                            f"icpc-live: transient {res.reason} "
                            f"({consecutive_transient_failures[0]}/3); "
                            f"backing off until {utc_text(wait_until)}",
                            file=sys.stderr,
                            flush=True,
                        )
                    else:
                        should_pause_on_block = True
                else:
                    should_pause_on_block = status in {"stopped", "blocked", "cooldown"} and (
                        res.reason != Status.TOOL_DENIED.value or consecutive_tool_denials[0] >= 3
                    )

                if should_pause_on_block:
                    with store.write():
                        store.db.execute(
                            "UPDATE campaigns SET mode = 'paused', revision = revision + 1 "
                            "WHERE id = ?",
                            (args.campaign,),
                        )
                        store.event(
                            args.campaign,
                            "workflow_halted",
                            reason=res.reason[:256],
                        )
                    current_mode[0] = CampaignMode.PAUSED
                    mode = CampaignMode.PAUSED
                    supervised_pending[0] = False
                    cooldown_until[0] = None
                    print(
                        f"icpc-live: paused campaign={args.campaign} after {status} ({res.reason})",
                        file=sys.stderr,
                        flush=True,
                    )
                elif mode is CampaignMode.SUPERVISED and supervised_pending[0]:
                    # Pause automatically after 1 supervised cycle so operator can review.
                    with store.write():
                        store.db.execute(
                            "UPDATE campaigns SET mode = 'paused', revision = revision + 1 "
                            "WHERE id = ?",
                            (args.campaign,),
                        )
                    current_mode[0] = CampaignMode.PAUSED
                    mode = CampaignMode.PAUSED
                    supervised_pending[0] = False
            if (
                not worker.busy
                and cooldown_until[0] is None
                and mode in {CampaignMode.AUTONOMOUS, CampaignMode.SUPERVISED}
            ):
                req = _build_step_request(
                    store,
                    args.campaign,
                    stalled[0],
                    last_attempt_improved=last_improved[0],
                )
                if req is not None:
                    supervised_pending[0] = mode is CampaignMode.SUPERVISED
                    worker.submit(req)

        async def serve_live() -> None:
            endpoint = Endpoint(store, socket_path)

            async def tick_loop() -> None:
                while True:
                    on_tick()
                    await asyncio.sleep(0.05)

            tick_task = asyncio.create_task(tick_loop())
            try:
                await endpoint.serve()
            finally:
                tick_task.cancel()
                await asyncio.gather(tick_task, return_exceptions=True)

        try:
            asyncio.run(serve_live())
        finally:
            worker.stop()
            _clear_live_stage(store, args.campaign)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
