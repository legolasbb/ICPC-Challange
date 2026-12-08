"""Offline end-to-end demo wiring controller, evaluator, fake `agy`, and multi-role workflow."""

import argparse
import asyncio
import json
import tempfile
import threading
import time
from hashlib import sha256
from pathlib import Path
from typing import Any

from .contracts import CampaignMode
from .control import Action
from .evaluation import ToyFixture
from .ipc import Endpoint, request
from .offline_workflow import OfflineWorkflow
from .store import Store
from .workflow import StepOutcome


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
    baseline = ToyFixture.BASELINE.source
    challenger = ToyFixture.CHALLENGER.source

    with tempfile.TemporaryDirectory(prefix="lab-demo-") as tmp:
        root = Path(tmp)
        state_dir = root / "state"
        socket_path = root / "control.sock"
        trace_path: Path | None = None

        outcomes: list[StepOutcome] = []
        ready = threading.Event()
        errors: list[BaseException] = []
        stop_loop: dict[str, Any] = {}

        def serve_controller() -> None:
            nonlocal trace_path
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            stop_event = asyncio.Event()
            stop_loop["loop"] = loop
            stop_loop["stop"] = stop_event
            try:
                with Store(state_dir) as store:
                    runtime = OfflineWorkflow(store, campaign_id, on_step=outcomes.append)
                    trace_path = runtime.trace_path
                    endpoint = Endpoint(store, socket_path, workflow=runtime)

                    async def run_server() -> None:
                        task = asyncio.create_task(endpoint.serve(stop_event))
                        while not socket_path.exists():
                            if task.done():
                                await task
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
                {"priority": "directive", "text": "Select top count_limit items by value."},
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

            assert trace_path is not None
            trace_lines = [
                json.loads(line)
                for line in trace_path.read_text("utf-8").splitlines()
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
                    "strategy_action": item.strategy_action,
                    "used_designer": item.used_designer,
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
