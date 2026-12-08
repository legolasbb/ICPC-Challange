"""Persistent offline toy campaign backed by the real controller and workflow."""

import asyncio
import json
import sys
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from .antigravity import AntigravityProvider, AntigravityWorker, ModelBinding
from .artifacts import atomic_file
from .contracts import Role
from .control import ControlError
from .evaluation import ToyFixture, default_toy_suite
from .fake_provider import FAKE_AGY_VERSION
from .provider_budget import PoolPolicy, ProviderBudget
from .provider_store import SQLiteBudgetStore
from .runner import CandidateSource, Execution, RunStatus
from .store import Store, digest
from .toy import ToyInstance
from .workflow import CampaignWorkflow, FixtureCandidateEvaluator, StepOutcome

_SPEC_HASH = digest("challenge-lab offline workflow spec v1")
_DEFAULT_CALL_CAP = 5


REGRESSED_SOURCE = b"import json, sys\ncase = json.load(sys.stdin)\nprint(json.dumps([]))\n"


def _regressed_fixture(_instance: ToyInstance) -> Execution:
    return Execution(RunStatus.OK, b"[]\n", exit_code=0)


def _demo_script(challenger_text: str) -> dict[str, Any]:
    return {
        "version": FAKE_AGY_VERSION,
        "usage": {
            "account": "user@example.invalid",
            "pools": {
                "shared": {"remaining": 10, "resets_at": "2050-01-01T04:00:00Z"},
                "hydrogen": {"remaining": 10, "resets_at": "2050-01-01T04:00:00Z"},
            },
        },
        "responses": [
            # Step 1 (EXPLORE): Neon (plan) -> Carbon (plan) -> Implementer (edits) -> regressed
            {
                "summary": (
                    "ACTION: EXPLORE\n"
                    "HYPOTHESIS: Test an empty conservative baseline sanity check.\n"
                    "BRIEF: Ask Carbon to propose a lower-bound sanity check."
                )
            },
            {
                "summary": (
                    "APPROACH: empty_selector\n"
                    "MECHANISM: Output an empty JSON array to verify regression guard.\n"
                    "EXPECTED_BENEFIT: Confirms evaluator rejects score regressions.\n"
                    "FAILURE_MODE: Scores zero and preserves incumbent."
                )
            },
            {
                "summary": "Tried empty selection in solver.py to verify regression guard.",
                "write_files": {"solver.py": REGRESSED_SOURCE.decode("utf-8")},
            },
            # Step 2 (REFINE): Neon (plan) -> Implementer (accept-edits, skips Carbon) -> promoted
            {
                "summary": (
                    "ACTION: REFINE\n"
                    "HYPOTHESIS: Sort values descending and pick top count_limit indices.\n"
                    "BRIEF: Implement greedy top-k selection per operator directive."
                )
            },
            {
                "summary": "Updated solver.py to sort values descending and pick top count_limit.",
                "write_files": {"solver.py": challenger_text},
            },
        ],
    }


class OfflineWorkflow:
    def __init__(
        self,
        store: Store,
        campaign_id: str,
        *,
        on_step: Callable[[StepOutcome], None] | None = None,
    ) -> None:
        self.store = store
        self.campaign_id = campaign_id
        self.on_step = on_step
        self.blocked_revision: int | None = None
        self.blocking_reason: str | None = None

        suite = default_toy_suite()
        campaign = store.row("SELECT * FROM campaigns WHERE id = ?", campaign_id)
        if campaign is None:
            store.create_campaign(
                campaign_id,
                spec_hash=_SPEC_HASH,
                evaluation_hash=suite.manifest_hash,
                deadline=store.clock.now() + timedelta(days=1),
                families=("coding",),
                synthetic=True,
                limits={"max_calls": _DEFAULT_CALL_CAP},
            )
        elif (
            not campaign["synthetic"]
            or campaign["spec_hash"] != _SPEC_HASH
            or campaign["evaluation_hash"] != suite.manifest_hash
        ):
            raise ControlError("campaign_exists", "campaign ID is already bound")

        tag = digest(campaign_id)[:16]
        provider_workspace = store.root / f"fake-provider-{tag}"
        provider_workspace.mkdir(mode=0o700, exist_ok=True)
        settings = provider_workspace / "settings.json"
        atomic_file(settings, b'{"useG1Credits": false}\n')
        atomic_file(
            provider_workspace / "fake_script.json",
            json.dumps(_demo_script(ToyFixture.CHALLENGER.source.contents.decode())).encode(),
        )
        self.trace_path = provider_workspace / "trace.jsonl"

        worker = AntigravityWorker(
            (
                sys.executable,
                "-m",
                "challenge_lab.fake_provider",
                "--fixture-dir",
                str(provider_workspace),
            ),
            provider_workspace,
            store.clock,
            timeout_seconds=15,
        )
        worker.preflight(version=FAKE_AGY_VERSION, settings=settings, tool_policy_verified=True)
        budget = ProviderBudget(
            {"shared": PoolPolicy(3), "hydrogen": PoolPolicy(2)},
            SQLiteBudgetStore(store.db, f"fake:{tag}"),
        )
        provider = AntigravityProvider(
            worker,
            budget,
            store.clock,
            lambda: store.campaign(campaign_id)["mode"],
            {
                Role.ORCHESTRATOR: ModelBinding("fixture-neon", "shared", "high"),
                Role.RESEARCHER: ModelBinding("fixture-carbon", "shared"),
                Role.IMPLEMENTER: ModelBinding("fixture-hydrogen", "hydrogen"),
            },
            lambda _attempt: None,
        )
        regressed_hash = CandidateSource(REGRESSED_SOURCE).source_hash
        evaluator = FixtureCandidateEvaluator(
            suite, extra_fixtures={regressed_hash: _regressed_fixture}
        )
        self.workflow = CampaignWorkflow(
            store,
            campaign_id,
            provider,
            evaluator,
            budget=budget,
            observe_usage=True,
        )
        if store.campaign(campaign_id)["incumbent"] is None:
            self.workflow.bootstrap_baseline(ToyFixture.BASELINE.source)

    def tick(self) -> None:
        asyncio.run(self.tick_async(lambda: False, background=False))

    @property
    def active_provider_job(self) -> str | None:
        return self.workflow.active_provider_job

    async def tick_async(self, should_stop: Callable[[], bool], *, background: bool = True) -> None:
        campaign = self.store.campaign(self.campaign_id)
        if campaign["mode"] == "paused":
            self.blocked_revision = None
            self.blocking_reason = None
            return
        if campaign["revision"] == self.blocked_revision:
            return

        outcome = await self.workflow.step_async(should_stop, background=background)
        if outcome.status in {"blocked", "paused", "stopped"} and outcome.reason != "job_active":
            self.blocked_revision = campaign["revision"]
            self.blocking_reason = outcome.reason
        else:
            self.blocking_reason = None
        if self.on_step is not None:
            self.on_step(outcome)

    def block(self, campaign_id: str) -> str | None:
        if campaign_id == self.campaign_id:
            return self.blocking_reason
        return None
