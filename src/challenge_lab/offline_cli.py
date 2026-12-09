"""CLI subcommands for LLM-independent parameter tuning (`tune`, `tune-discover`) and `audit`."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .artifacts import atomic_file
from .audit import (
    ImplementationTarget,
    audit_implementations,
    format_audit_report,
    load_file_targets,
    load_store_targets,
)
from .cpp_runner import (
    DEFAULT_TIME_LIMIT_SECONDS,
    CppRunner,
    DockerCppRunner,
    LocalCppRunner,
)
from .icpc_live import DEFAULT_BASELINE_CPP
from .icpc_routing import (
    RoutingSuite,
    build_routing_suite,
    generate_randomized_suite,
    load_cases_from_dir,
)
from .tuner import (
    default_progress_logger,
    discover_parameters,
    load_incumbent_from_store,
    load_param_spec,
    parse_param_override,
    promote_tuned_candidate_to_store,
    tune_parameters,
)

OFFLINE_COMMANDS = frozenset({"tune-discover", "tune", "audit"})


def _default_workers() -> int:
    return max(1, (os.cpu_count() or 2) - 1)


def _make_runner(args: argparse.Namespace) -> CppRunner:
    if getattr(args, "runner_image", None):
        return DockerCppRunner(args.runner_image)
    return LocalCppRunner()


def _load_tune_source(args: argparse.Namespace) -> tuple[str, str]:
    if args.source is not None:
        return str(args.source), args.source.read_text(encoding="utf-8")
    if args.state_dir is not None:
        inc_hash, raw = load_incumbent_from_store(args.state_dir.absolute(), args.campaign)
        return f"store:{args.campaign}:{inc_hash[:12]}", raw.decode("utf-8")
    return str(DEFAULT_BASELINE_CPP), DEFAULT_BASELINE_CPP.read_text(encoding="utf-8")


def _build_suite_from_args(
    args: argparse.Namespace, *, default_random_count: int = 24
) -> RoutingSuite:
    if args.cases_dir is not None:
        base = load_cases_from_dir(args.cases_dir)
    elif args.suite == "random":
        families = (
            tuple(f.strip() for f in args.families.split(",") if f.strip())
            if args.families
            else None
        )
        return generate_randomized_suite(
            seed=args.seed,
            count=args.random_cases if args.random_cases is not None else default_random_count,
            families=families,
            min_n=args.min_n,
            max_n=args.max_n,
            include_examples=False,
            include_edge_cases=not getattr(args, "no_edge_cases", False),
        )
    else:
        base = build_routing_suite(args.suite)

    extra = getattr(args, "extra_random", 0) or 0
    if extra > 0:
        families = (
            tuple(f.strip() for f in args.families.split(",") if f.strip())
            if args.families
            else None
        )
        extra_suite = generate_randomized_suite(
            seed=args.seed,
            count=extra,
            families=families,
            min_n=args.min_n,
            max_n=args.max_n,
            include_examples=False,
            include_edge_cases=False,
        )
        return RoutingSuite(
            suite_id=f"{base.suite_id}+rand{extra}-s{args.seed}",
            cases=base.cases + extra_suite.cases,
        )
    return base


def register(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register `tune-discover`, `tune`, and `audit` subcommands."""
    disc = commands.add_parser(
        "tune-discover",
        help="Discover tunable parameters in a C++ solution (no LLM)",
    )
    disc.add_argument("--source", type=Path, help="Path to solution.cpp")
    disc.add_argument("--state-dir", type=Path, help="Controller state directory (loads incumbent)")
    disc.add_argument(
        "--campaign", default="icpc-routing", help="Campaign ID when using --state-dir"
    )
    disc.add_argument("--force-auto", action="store_true", help="Include auto-discovered constants")
    disc.add_argument(
        "--param",
        action="append",
        default=[],
        help="Override/add parameter bounds: NAME=low:high[:int|log] or NAME=[v1,v2]",
    )
    disc.add_argument("--out", type=Path, help="Write discovered parameter spec to JSON file")

    tune = commands.add_parser(
        "tune",
        help="Run multi-core LLM-independent parameter fine-tuning on C++ solution",
    )
    tune.add_argument("--source", type=Path, help="Path to solution.cpp")
    tune.add_argument("--state-dir", type=Path, help="Controller state directory (loads incumbent)")
    tune.add_argument(
        "--campaign", default="icpc-routing", help="Campaign ID when using --state-dir"
    )
    tune.add_argument("--spec", type=Path, help="JSON parameter spec from tune-discover")
    tune.add_argument(
        "--param",
        action="append",
        default=[],
        help="Override/add parameter bounds: NAME=low:high[:int|log] or NAME=[v1,v2]",
    )
    tune.add_argument("--force-auto", action="store_true", help="Include auto-discovered constants")
    tune.add_argument(
        "--suite",
        choices=("quick", "dev", "full", "stress", "random"),
        default="dev",
        help="Benchmark suite for tuning (default: dev)",
    )
    tune.add_argument("--cases-dir", type=Path, help="Optional directory of .in/.txt instances")
    tune.add_argument("--random-cases", type=int, help="Number of cases when --suite random")
    tune.add_argument("--extra-random", type=int, default=0, help="Append N randomized cases")
    tune.add_argument("--families", help="Comma-separated families for randomized cases")
    tune.add_argument("--min-n", type=int, default=10)
    tune.add_argument("--max-n", type=int, default=500)
    tune.add_argument(
        "--holdout-suite",
        choices=("quick", "dev", "full", "stress"),
        help="Optional holdout preset suite to check generalization",
    )
    tune.add_argument(
        "--holdout-random",
        type=int,
        default=0,
        help="Optional N fresh randomized holdout cases to check generalization",
    )
    tune.add_argument("--holdout-seed", type=int, default=9999)
    tune.add_argument(
        "--strategy",
        choices=("hybrid", "coordinate", "random", "evolutionary"),
        default="hybrid",
    )
    tune.add_argument("--max-evals", type=int, default=30)
    tune.add_argument("--time-budget", type=float, help="Wall-clock budget in seconds")
    tune.add_argument("--seed", type=int, default=42)
    tune.add_argument("--workers", type=int, default=_default_workers())
    tune.add_argument("--time-limit", type=float, default=DEFAULT_TIME_LIMIT_SECONDS)
    tune.add_argument(
        "--runner-image", help="Optional immutable sha256:... Docker C++ runner image"
    )
    tune.add_argument("--output", type=Path, help="Write best tuned solution.cpp to this path")
    tune.add_argument("--report", type=Path, help="Write detailed tuning report JSON to this path")
    tune.add_argument(
        "--promote",
        action="store_true",
        help="Promote improved tuned solution directly into --state-dir/--campaign Store",
    )
    tune.add_argument(
        "--force-promote",
        action="store_true",
        help="Allow promotion even if holdout suite did not improve",
    )
    tune.add_argument("--quiet", action="store_true", help="Suppress stderr progress output")

    audit = commands.add_parser(
        "audit",
        help="Stress-test implementations (randomized/edge cases) and diagnose weakest areas",
    )
    audit.add_argument(
        "--source",
        type=Path,
        action="append",
        default=[],
        help="Path to a .cpp file or directory of .cpp files (repeatable)",
    )
    audit.add_argument("--state-dir", type=Path, help="Controller state directory to audit")
    audit.add_argument(
        "--campaign", default="icpc-routing", help="Campaign ID when using --state-dir"
    )
    audit.add_argument(
        "--incumbent-only",
        action="store_true",
        help="Audit only the incumbent when loading from --state-dir",
    )
    audit.add_argument(
        "--top",
        type=int,
        default=None,
        help="Audit incumbent + top K candidates from --state-dir",
    )
    audit.add_argument(
        "--suite",
        choices=("quick", "dev", "full", "stress", "random"),
        default="stress",
        help="Benchmark suite preset or 'random' (default: stress)",
    )
    audit.add_argument("--cases-dir", type=Path, help="Optional directory of .in/.txt instances")
    audit.add_argument("--random-cases", type=int, help="Number of cases when --suite random")
    audit.add_argument("--extra-random", type=int, default=0, help="Append N randomized cases")
    audit.add_argument(
        "--no-edge-cases", action="store_true", help="Omit edge cases from random suite"
    )
    audit.add_argument("--families", help="Comma-separated families for randomized cases")
    audit.add_argument("--min-n", type=int, default=10)
    audit.add_argument("--max-n", type=int, default=500)
    audit.add_argument("--seed", type=int, default=2026)
    audit.add_argument("--workers", type=int, default=_default_workers())
    audit.add_argument("--time-limit", type=float, default=DEFAULT_TIME_LIMIT_SECONDS)
    audit.add_argument(
        "--runner-image", help="Optional immutable sha256:... Docker C++ runner image"
    )
    audit.add_argument(
        "--check-warnings",
        action="store_true",
        help="Run g++ -Wall -Wextra -fsyntax-only to count compiler warnings",
    )
    audit.add_argument(
        "--verify-scorer",
        action="store_true",
        help="Cross-check Python scorer against official local_scorer.cpp",
    )
    audit.add_argument("--verify-scorer-limit", type=int, default=10)
    audit.add_argument(
        "--check-determinism",
        type=int,
        default=0,
        help="Re-run K cases twice to check output/score determinism",
    )
    audit.add_argument("--json", action="store_true", help="Print full JSON report to stdout")
    audit.add_argument("--json-out", type=Path, help="Write full JSON report to file")


def run(args: argparse.Namespace) -> dict[str, Any] | str:
    """Execute one offline tuning/audit command and return JSON dict or formatted text."""
    if args.command == "tune-discover":
        origin, source_text = _load_tune_source(args)
        overrides = [parse_param_override(spec) for spec in args.param]
        params = discover_parameters(
            source_text,
            include_auto=True,
            force_auto=args.force_auto,
            overrides=overrides,
        )
        payload: dict[str, Any] = {
            "source": origin,
            "count": len(params),
            "parameters": [p.to_spec_dict() for p in params],
        }
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            atomic_file(args.out, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))
        return payload

    if args.command == "tune":
        origin, source_text = _load_tune_source(args)
        overrides = [parse_param_override(spec) for spec in args.param]
        if args.spec is not None:
            params = load_param_spec(source_text, args.spec)
        else:
            params = discover_parameters(
                source_text,
                include_auto=True,
                force_auto=args.force_auto,
                overrides=overrides,
            )
        if not params:
            raise ValueError(
                f"no tunable parameters discovered in {origin}; "
                "add `// @tune(low, high)` comments or pass `--param NAME=low:high`"
            )

        suite = _build_suite_from_args(args, default_random_count=20)
        holdout_suite: RoutingSuite | None = None
        if args.holdout_suite is not None:
            holdout_suite = build_routing_suite(args.holdout_suite)
        elif args.holdout_random > 0:
            holdout_suite = generate_randomized_suite(
                seed=args.holdout_seed,
                count=args.holdout_random,
                min_n=args.min_n,
                max_n=args.max_n,
                include_edge_cases=True,
            )

        runner = _make_runner(args)
        callback = None if args.quiet else default_progress_logger
        result = tune_parameters(
            source_text,
            params,
            suite,
            runner,
            strategy=args.strategy,
            max_evals=args.max_evals,
            time_budget_seconds=args.time_budget,
            workers=args.workers,
            seed=args.seed,
            time_limit_seconds=args.time_limit,
            holdout_suite=holdout_suite,
            output_path=args.output,
            report_path=args.report,
            progress_callback=callback,
        )

        promoted_hash: str | None = None
        if args.promote:
            if args.state_dir is None:
                raise ValueError("--promote requires --state-dir")
            holdout_ok = result.holdout is None or result.holdout.improved or args.force_promote
            if result.improved and result.best_eval is not None and holdout_ok:
                promoted_hash = promote_tuned_candidate_to_store(
                    args.state_dir.absolute(),
                    args.campaign,
                    result.best_source,
                    result.best_eval,
                    reason=(
                        f"offline {args.strategy} tuning "
                        f"(delta={result.best.total_points - result.baseline.total_points:+.4f})"
                    ),
                )
            elif not args.quiet:
                print(
                    "challenge-lab tune: skipping promotion "
                    f"(improved={result.improved}, holdout_ok={holdout_ok})",
                    file=sys.stderr,
                )

        summary = result.to_dict()
        summary["source"] = origin
        summary["promoted_hash"] = promoted_hash
        return summary

    if args.command == "audit":
        targets: list[ImplementationTarget] = []
        if args.source:
            targets.extend(load_file_targets(args.source))
        if args.state_dir is not None:
            targets.extend(
                load_store_targets(
                    args.state_dir.absolute(),
                    args.campaign,
                    all_candidates=not args.incumbent_only,
                    top_k=args.top,
                )
            )
        if not targets:
            targets = load_file_targets([DEFAULT_BASELINE_CPP])

        suite = _build_suite_from_args(args, default_random_count=30)
        runner = _make_runner(args)
        report = audit_implementations(
            targets,
            suite,
            runner,
            workers=args.workers,
            time_limit_seconds=args.time_limit,
            check_warnings=args.check_warnings,
            determinism_checks=args.check_determinism,
            verify_scorer=args.verify_scorer,
            verify_scorer_limit=args.verify_scorer_limit,
        )
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            atomic_file(
                args.json_out,
                (json.dumps(report.to_dict(), indent=2) + "\n").encode("utf-8"),
            )
        if args.json:
            return report.to_dict()
        return format_audit_report(report)

    raise ValueError(f"unsupported offline command: {args.command!r}")
