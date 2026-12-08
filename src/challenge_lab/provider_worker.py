"""Private operator commands for verifying a worker and performing one live smoke call."""

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path

from .antigravity import AgentMode, AntigravityWorker, ModelBinding, PreflightError, Status
from .clock import SystemClock
from .contracts import JobPacket, ResultStatus, Role


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify a dedicated Antigravity worker.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("verify-binary", "preflight", "live-smoke"):
        command = commands.add_parser(name)
        command.add_argument("--executable", type=Path, default=Path("/opt/agy/agy"))
        command.add_argument("--workspace", type=Path, required=True)
        command.add_argument("--version", required=True)
        if name != "verify-binary":
            command.add_argument("--settings", type=Path, required=True)
            command.add_argument("--verified-tool-policy", action="store_true", required=True)
        if name == "live-smoke":
            command.add_argument("--model", required=True)
            command.add_argument("--allow-one-live-call", action="store_true", required=True)

    args = parser.parse_args(argv)
    clock = SystemClock()
    try:
        worker = AntigravityWorker((str(args.executable),), args.workspace, clock)
        if args.command == "verify-binary":
            worker.verify_binary(args.version)
            print(json.dumps({"binary": "verified"}))
            return 0
        models = worker.preflight(
            version=args.version,
            settings=args.settings,
            tool_policy_verified=args.verified_tool_policy,
        )
        if args.command == "preflight":
            print(json.dumps({"models": sorted(models)}))
            return 0

        binding = ModelBinding(args.model, "smoke")
        if not worker.supports(binding.model):
            raise PreflightError("the explicitly requested model was not discovered")
        job = JobPacket(
            job_id="toy:worker-smoke",
            campaign_id="toy:worker-smoke",
            role=Role.ORCHESTRATOR,
            parent_hash="0" * 64,
            spec_hash="0" * 64,
            task="Reply with READY without modifying any files.",
            deadline=clock.now() + timedelta(seconds=120),
        )
        attempt = worker._infer(job, binding, agent_mode=AgentMode.PLAN)
        ready = (
            attempt.status is Status.SUCCESS
            and attempt.result.status is ResultStatus.READY
            and "READY" in attempt.result.summary
        )
        print(
            json.dumps(
                {
                    "status": attempt.status,
                    "ready": ready,
                    "model": binding.model,
                    "reconciliation_required": attempt.reconciliation_required,
                }
            )
        )
        return 0 if ready else 2
    except (OSError, ValueError) as error:
        print(f"provider-worker: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
