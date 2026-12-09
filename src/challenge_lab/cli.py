import argparse
import json
import sys
from collections.abc import Sequence
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

from . import demo, offline_cli, operator
from .clock import SystemClock
from .config import Settings
from .contracts import JobPacket, Role
from .provider import MockProvider
from .toy import brute_force_oracle, generate_instance, score_selection


def _toy(args: argparse.Namespace) -> dict[str, object]:
    settings = Settings.load(args.config) if args.config is not None else Settings()
    instance = generate_instance(seed=args.seed, size=args.size, count_limit=args.count_limit)
    indices = brute_force_oracle(instance)
    case_id = instance.case_id
    clock = SystemClock()
    job = JobPacket(
        job_id=f"{case_id}:oracle",
        campaign_id=case_id,
        role=Role.IMPLEMENTER,
        parent_hash=sha256(b"challenge-lab/synthetic-parent/v1").hexdigest(),
        spec_hash=sha256(b"challenge-lab/toy-task/v1").hexdigest(),
        task="Demonstrate the synthetic challenge with the mock provider.",
        deadline=clock.now() + timedelta(seconds=settings.resources.job_timeout_seconds),
    )
    result = MockProvider(clock).run(job)
    result.validate_for(job)
    return {
        "case_id": case_id,
        "seed": args.seed,
        "values": instance.values,
        "count_limit": instance.count_limit,
        "selected_indices": indices,
        "score": score_selection(instance, indices),
        "provider": settings.provider,
        "provider_result": json.loads(result.to_json()),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run offline challenge experiments.")
    commands = parser.add_subparsers(dest="command", required=True)

    validate = commands.add_parser("validate-config", help="Validate a local TOML configuration")
    validate.add_argument("path", type=Path)

    toy = commands.add_parser("toy", help="Generate and solve a small synthetic instance")
    toy.add_argument("--config", type=Path, help="Optional mock-only TOML configuration")
    toy.add_argument("--seed", type=int, default=42)
    toy.add_argument("--size", type=int, default=8)
    toy.add_argument("--count-limit", type=int, default=3)

    commands.add_parser(
        "demo",
        help="Run an offline end-to-end campaign with fake inference, promotion, and export_best",
    )

    operator.register(commands)
    offline_cli.register(commands)

    args = parser.parse_args(argv)
    try:
        if args.command == "validate-config":
            settings = Settings.load(args.path)
            print(
                f"Configuration is valid (schema {settings.version}, provider {settings.provider})."
            )
        elif args.command == "toy":
            print(json.dumps(_toy(args), sort_keys=True))
        elif args.command == "demo":
            print(json.dumps(demo.run_e2e_demo(), indent=2, sort_keys=True))
        elif args.command in offline_cli.OFFLINE_COMMANDS:
            result = offline_cli.run(args)
            if isinstance(result, str):
                print(result, end="")
            else:
                print(json.dumps(result, indent=2, sort_keys=True))
        else:
            result = operator.run(args)
            if result is not None:
                print(json.dumps(result, sort_keys=True))
                if result.get("state") in {"rejected", "failed"}:
                    return 2
    except (OSError, ValueError) as error:
        print(f"challenge-lab: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
