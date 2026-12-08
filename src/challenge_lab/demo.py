"""Offline end-to-end demo wiring controller, evaluator, fake provider, and workflow."""

import argparse
import asyncio
import json
import sys
import tempfile
import threading
import time
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

from .antigravity import AntigravityProvider, AntigravityWorker, ModelBinding
from .clock import SystemClock
from .contracts import CampaignMode, Role
from .control import Action
from .evaluation import ToyFixture, default_toy_suite
from .fake_provider import FAKE_AGY_VERSION
from .ipc import Endpoint, request
from .provider_budget import PoolPolicy, ProviderBudget
from .provider_store import SQLiteBudgetStore
from .runner import CandidateSource, Execution, RunStatus
from .store import Store, digest
from .toy import ToyInstance
from .workflow import CampaignWorkflow, FixtureCandidateEvaluator, StepOutcome

REGRESSED_SOURCE = b"import json, sys\ncase = json.load(sys.stdin)\nprint(json.dumps([]))\n"


def _regressed_fixture(_instance: ToyInstance) -> Execution:
    return Execution(RunStatus.OK, b"[]\n", exit_code=0)


def _demo_script(challenger_text: str) -> dict[str, Any]:
    return {
        "version": FAKE_AGY_VERSION,
        "usage_lines": [
            "Account: user@example.invalid",
            "shared: 10 calls remaining; resets at 2050-01-01T04:00:00Z",
            "hydrogen: 10 calls remaining; resets at 2050-01-01T04:00:00Z",
        ],
        "responses": [
            # Step 1 (explore): Strategist -> Designer -> Implementer -> regressed candidate
            {
                "summary": {
                    "version": 1,
                    "role": "strategist",
                    "action": "explore",
                    "family_id": "search",
                    "parent_hash": "$PARENT_HASH",
                    "hypothesis": "Explore empty selection baseline sanity check.",
                    "design_brief": "Test an extreme conservative selection rule.",
                    "target_paths": ["solver.py"],
                    "acknowledged_instructions": "$DIRECTIVE_IDS",
                }
            },
            {
                "summary": {
                    "version": 1,
                    "role": "designer",
                    "parent_hash": "$PARENT_HASH",
                    "approach_name": "empty_selector",
                    "mechanism": "Select no indices to verify regression guard.",
                    "expected_benefit": "Establishes lower bound behavior.",
                    "failure_mode": "Scores zero and should not replace incumbent.",
                    "target_paths": ["solver.py"],
                }
            },
            {
                "summary": {
                    "version": 1,
                    "role": "implementer",
                    "parent_hash": "$PARENT_HASH",
                    "summary": "Write empty selection solver.",
                    "edits": [
                        {
                            "path": "solver.py",
                            "operation": "replace",
                            "content": REGRESSED_SOURCE.decode("utf-8"),
                        }
                    ],
                },
                "artifact_paths": ["solver.py"],
            },
            # Step 2 (refine): Strategist -> Implementer -> optimal top-k challenger
            {
                "summary": {
                    "version": 1,
                    "role": "strategist",
                    "action": "refine",
                    "family_id": "greedy",
                    "parent_hash": "$PARENT_HASH",
                    "hypothesis": "Select top count_limit values by descending weight.",
                    "design_brief": "Sort indices by descending value and take count_limit.",
                    "target_paths": ["solver.py"],
                    "acknowledged_instructions": "$DIRECTIVE_IDS",
                }
            },
            {
                "summary": {
                    "version": 1,
                    "role": "implementer",
                    "parent_hash": "$PARENT_HASH",
                    "summary": "Implement greedy top-k selection.",
                    "edits": [
                        {
                            "path": "solver.py",
                            "operation": "replace",
                            "content": challenger_text,
                        }
                    ],
                },
                "artifact_paths": ["solver.py"],
            },
        ],
    }


def _wait_applied(socket_path: Path, campaign_id: str, receipt: dict[str, Any]) -> dict[str, Any]:
    deadline = time.monotonic() + 5.0
    while receipt["state"] == "accepted" and time.monotonic() < deadline:
        time.sleep(0.02)
        receipt = request(
            socket_path,
            operation="receipt",
            campaign_id=campaign_id,
            command_id=receipt["request_id"],
        )
    if receipt["state"] != "applied":
        raise RuntimeError(f"command did not apply cleanly: {receipt}")
    return receipt


def _submit_and_wait(
    socket_path: Path, campaign_id: str, action: Action, payload: dict[str, Any]
) -> dict[str, Any]:
    snap = request(socket_path, operation="snapshot", campaign_id=campaign_id)
    receipt = request(
        socket_path,
        campaign_id=campaign_id,
        expected_revision=snap["revision"],
        action=action,
        payload=payload,
    )
    return _wait_applied(socket_path, campaign_id, receipt)


def run_e2e_demo() -> dict[str, Any]:
    """Run a self-contained offline campaign over the real controller socket and return summary."""
    from . import operator as operator_cli

    campaign_id = "toy:demo"
    suite = default_toy_suite()
    baseline = ToyFixture.BASELINE.source
    challenger = ToyFixture.CHALLENGER.source
    regressed = CandidateSource(REGRESSED_SOURCE)

    with tempfile.TemporaryDirectory(prefix="challenge-lab-demo-") as tmp:
        root = Path(tmp)
        state_dir = root / "state"
        socket_path = root / "control.sock"
        provider_workspace = root / "provider"
        provider_workspace.mkdir(mode=0o700)
        settings_path = provider_workspace / "settings.json"
        settings_path.write_text('{"useG1Credits": false}\n', encoding="utf-8")
        (provider_workspace / "fake_script.json").write_text(
            json.dumps(_demo_script(challenger.contents.decode("utf-8"))),
            encoding="utf-8",
        )

        outcomes: list[StepOutcome] = []
        ready = threading.Event()
        errors: list[BaseException] = []
        stop_loop: dict[str, Any] = {}

        def serve_controller() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            stop_event = asyncio.Event()
            stop_loop["loop"] = loop
            stop_loop["stop"] = stop_event
            try:
                clock = SystemClock()
                with Store(state_dir, clock=clock) as store:
                    store.create_campaign(
                        campaign_id,
                        spec_hash=digest("challenge-lab demo spec v1"),
                        evaluation_hash=suite.manifest_hash,
                        deadline=clock.now() + timedelta(hours=1),
                        families=("search", "greedy"),
                        synthetic=True,
                    )
                    worker = AntigravityWorker(
                        (sys.executable, "-m", "challenge_lab.fake_provider"),
                        provider_workspace,
                        clock,
                        timeout_seconds=15,
                    )
                    worker.preflight(
                        version=FAKE_AGY_VERSION,
                        settings=settings_path,
                        tool_policy_verified=True,
                    )
                    # Budget allows exactly 5 calls: 3 (step 1) + 2 (step 2); step 3 stops cleanly.
                    budget = ProviderBudget(
                        {"shared": PoolPolicy(3, 0), "hydrogen": PoolPolicy(2, 0)},
                        SQLiteBudgetStore(store.db, "demo-primary"),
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
                    evaluator = FixtureCandidateEvaluator(
                        suite, extra_fixtures={regressed.source_hash: _regressed_fixture}
                    )
                    workflow = CampaignWorkflow(
                        store,
                        campaign_id,
                        provider,
                        evaluator,
                        budget=budget,
                    )
                    workflow.bootstrap_baseline(baseline)
                    usage_refreshed = False

                    def on_tick() -> None:
                        nonlocal usage_refreshed
                        mode = CampaignMode(store.campaign(campaign_id)["mode"])
                        if mode is not CampaignMode.AUTONOMOUS:
                            return
                        if not usage_refreshed:
                            provider.refresh_usage()
                            usage_refreshed = True
                        if outcomes and outcomes[-1].status in {"stopped", "blocked"}:
                            return
                        outcomes.append(workflow.step())

                    endpoint = Endpoint(store, socket_path, on_tick=on_tick)

                    async def run_server() -> None:
                        task = asyncio.create_task(endpoint.serve(stop_event))
                        while not socket_path.exists():
                            await asyncio.sleep(0.01)
                        ready.set()
                        await task

                    loop.run_until_complete(run_server())
            except BaseException as error:  # pragma: no cover - surfaced to caller
                errors.append(error)
                ready.set()
            finally:
                loop.close()

        thread = threading.Thread(target=serve_controller, daemon=True)
        thread.start()
        if not ready.wait(timeout=10.0):
            raise RuntimeError("controller endpoint failed to start")
        if errors:
            raise errors[0]

        try:
            startup_status = request(socket_path, operation="snapshot", campaign_id=campaign_id)
            assert startup_status["mode"] == "paused"
            baseline_score = startup_status["score_provenance"]["raw_score"]

            # Issue an operator directive, then resume autonomous mode.
            _submit_and_wait(
                socket_path,
                campaign_id,
                Action.INSTRUCT,
                {"priority": "directive", "text": "Prefer greedy top-k after sanity check."},
            )
            _submit_and_wait(
                socket_path, campaign_id, Action.SET_MODE, {"mode": CampaignMode.AUTONOMOUS}
            )

            # Wait for step 1 (regressed), step 2 (promoted), and step 3 (budget exhausted stop).
            deadline = time.monotonic() + 20.0
            while len(outcomes) < 3 and time.monotonic() < deadline:
                if errors:
                    raise errors[0]
                time.sleep(0.05)

            # Pause and export the promoted best candidate via the real operator CLI.
            _submit_and_wait(
                socket_path, campaign_id, Action.SET_MODE, {"mode": CampaignMode.PAUSED}
            )
            final_status = request(socket_path, operation="snapshot", campaign_id=campaign_id)

            export_dir = root / "exported-best"
            export_args = argparse.Namespace(
                command="export",
                socket=socket_path,
                campaign=campaign_id,
                revision=None,
                request_id=None,
                candidate_hash=None,
                output=export_dir,
            )
            export_receipt = operator_cli.run(export_args)
            assert export_receipt is not None and export_receipt["state"] == "applied"
            exported_source = (export_dir / "source").read_bytes()
            exported_manifest = json.loads((export_dir / "manifest.json").read_text("utf-8"))
            exported_hash = sha256(exported_source).hexdigest()

            trace_lines = [
                json.loads(line)
                for line in (provider_workspace / "trace.jsonl").read_text("utf-8").splitlines()
                if line.strip()
            ]
            inference_calls = [item for item in trace_lines if item["command"] == "inference"]
        finally:
            loop = stop_loop.get("loop")
            stop_event = stop_loop.get("stop")
            if loop is not None and stop_event is not None:
                loop.call_soon_threadsafe(stop_event.set)
            thread.join(timeout=10.0)

        if errors:
            raise errors[0]

        return {
            "campaign_id": campaign_id,
            "startup_mode": startup_status["mode"],
            "baseline_hash": baseline.source_hash,
            "baseline_score": baseline_score,
            "promoted_hash": final_status["score_provenance"]["hash"],
            "promoted_score": final_status["score_provenance"]["raw_score"],
            "final_mode": final_status["mode"],
            "steps": [
                {
                    "status": item.status,
                    "reason": item.reason,
                    "candidate_score": item.candidate_score,
                    "incumbent_score": item.incumbent_score,
                    "calls_made": item.calls_made,
                }
                for item in outcomes
            ],
            "inference_calls": len(inference_calls),
            "export_verified": (
                exported_hash == challenger.source_hash
                and exported_manifest["source_hash"] == challenger.source_hash
            ),
            "export_source_hash": exported_hash,
            "export_score": exported_manifest["raw_score"],
        }
