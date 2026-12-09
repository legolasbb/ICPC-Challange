"""Tests for randomized/stress suites, parallel evaluation, and multi-implementation audit."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from challenge_lab import cli
from challenge_lab.audit import (
    ImplementationTarget,
    audit_implementations,
    format_audit_report,
    load_store_targets,
)
from challenge_lab.clock import SystemClock
from challenge_lab.cpp_runner import LocalCppRunner, RoutingEvaluator
from challenge_lab.icpc_live import DEFAULT_BASELINE_CPP
from challenge_lab.icpc_routing import (
    ALL_FAMILIES,
    build_routing_suite,
    edge_cases,
    generate_randomized_suite,
    generate_routing_instance,
)
from challenge_lab.runner import CandidateSource
from challenge_lab.store import Store


class RandomizedAndStressSuiteTests(unittest.TestCase):
    def test_all_families_and_edge_cases_have_valid_planted_solutions(self) -> None:
        for idx, family in enumerate(ALL_FAMILIES):
            case = generate_routing_instance(seed=1000 + idx, family=family, n=30)
            self.assertEqual(case.family, family)
            self.assertIsNotNone(case.planted_points, f"family {family} failed planted check")
            assert case.planted_points is not None
            self.assertGreater(case.planted_points, 0.0)

        edges = edge_cases()
        self.assertGreaterEqual(len(edges), 6)
        for case in edges:
            self.assertIsNotNone(case.planted_points)
            assert case.planted_points is not None
            self.assertGreater(case.planted_points, 0.0)

    def test_randomized_suite_is_deterministic_and_stress_preset_builds(self) -> None:
        s1 = generate_randomized_suite(seed=4242, count=10, min_n=10, max_n=60)
        s2 = generate_randomized_suite(seed=4242, count=10, min_n=10, max_n=60)
        self.assertEqual(s1.manifest_hash, s2.manifest_hash)
        self.assertEqual(len(s1.cases), 10 + len(edge_cases()))

        stress = build_routing_suite("stress")
        self.assertGreaterEqual(len(stress.cases), 25)
        families_present = {c.family for c in stress.cases}
        for expected in ("edge_case", "ultra_tight_budget", "narrow_intervals", "dense_dag"):
            self.assertIn(expected, families_present)


@unittest.skipUnless(shutil.which("g++"), "g++ is required for C++ audit tests")
class AuditEngineTests(unittest.TestCase):
    def test_parallel_evaluator_matches_serial_evaluator(self) -> None:
        suite = build_routing_suite("quick")
        runner = LocalCppRunner()
        baseline = CandidateSource(DEFAULT_BASELINE_CPP.read_bytes())

        ev1 = RoutingEvaluator(suite, runner, max_workers=1).evaluate_baseline(baseline)
        ev2 = RoutingEvaluator(suite, runner, max_workers=2).evaluate_baseline(baseline)
        self.assertEqual([c.case_id for c in ev1.cases], [c.case_id for c in ev2.cases])
        self.assertEqual([c.status for c in ev1.cases], [c.status for c in ev2.cases])
        self.assertEqual([c.toy_score for c in ev1.cases], [c.toy_score for c in ev2.cases])

    def test_multi_implementation_audit_checks_warnings_scorer_determinism_and_weakness(
        self,
    ) -> None:
        suite = generate_randomized_suite(
            seed=2026,
            count=6,
            families=("tight_budget", "gain_dominant", "risk_dominant"),
            min_n=12,
            max_n=35,
            include_edge_cases=True,
        )
        baseline_bytes = DEFAULT_BASELINE_CPP.read_bytes()
        # A deliberately weak implementation that outputs 1..N (fails constraints/budget).
        naive_cpp = (
            b"#include <iostream>\n"
            b"int main() { int n; if (!(std::cin >> n)) return 0; "
            b"for (int i = 1; i <= n; ++i) std::cout << i << (i == n ? '\\n' : ' '); }\n"
        )
        broken_cpp = b"int main() { syntax error }\n"

        targets = [
            ImplementationTarget("baseline.cpp", baseline_bytes, "h1", "file"),
            ImplementationTarget("naive.cpp", naive_cpp, "h2", "file"),
            ImplementationTarget("broken.cpp", broken_cpp, "h3", "file"),
        ]
        report = audit_implementations(
            targets,
            suite,
            LocalCppRunner(),
            workers=2,
            time_limit_seconds=3.0,
            check_warnings=True,
            determinism_checks=3,
            verify_scorer=True,
            verify_scorer_limit=5,
        )
        self.assertEqual(len(report.implementations), 3)
        base_audit, naive_audit, broken_audit = report.implementations

        self.assertTrue(base_audit.compiled)
        self.assertTrue(base_audit.within_size_limit)
        self.assertIsNotNone(base_audit.warning_count)
        self.assertEqual(base_audit.valid_count, len(suite.cases))
        self.assertIsNotNone(base_audit.scorer_check)
        assert base_audit.scorer_check is not None
        self.assertEqual(
            base_audit.scorer_check.matched_cases, base_audit.scorer_check.checked_cases
        )
        self.assertIsNotNone(base_audit.determinism)
        assert base_audit.determinism is not None
        self.assertEqual(base_audit.determinism.consistent_cases, 3)

        self.assertTrue(naive_audit.compiled)
        self.assertLess(naive_audit.valid_count, base_audit.valid_count)
        self.assertGreater(len(naive_audit.failure_reasons), 0)

        self.assertFalse(broken_audit.compiled)
        self.assertIsNotNone(broken_audit.compile_error)

        text = format_audit_report(report)
        self.assertIn("1. Implementation Leaderboard", text)
        self.assertIn("2. Weakest Areas by Family", text)
        self.assertIn("3. Breakdown by Instance Size", text)
        self.assertIn("4. Worst Individual Cases", text)
        self.assertIn("Virtual-Best Oracle Portfolio", text)

    def test_store_multi_candidate_audit_and_cli(self) -> None:
        baseline_bytes = DEFAULT_BASELINE_CPP.read_bytes()
        alt_bytes = baseline_bytes.replace(
            b"{2.0, 0.3, 0.8, 0.4},    // Gain-focused",
            b"{3.0, 0.1, 0.5, 0.3},    // Gain-focused-alt",
            1,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            clock = SystemClock()
            with Store(state_dir, clock=clock) as store:
                store.create_campaign(
                    "icpc:audit-store",
                    spec_hash="a" * 64,
                    evaluation_hash="b" * 64,
                    deadline=clock.now() + timedelta(hours=1),
                    families=("cpp",),
                    synthetic=False,
                )
                base_hash = store.artifacts.put(baseline_bytes)
                alt_hash = store.artifacts.put(alt_bytes)
                with store.write():
                    store.register_artifact(base_hash, len(baseline_bytes))
                    store.register_artifact(alt_hash, len(alt_bytes))
                    store.db.execute(
                        "INSERT INTO candidates (campaign_id, hash, spec_hash, evaluation_hash, "
                        "raw_score, ranking, validated, approved, created_at) "
                        "VALUES (?, ?, ?, ?, 150.0, 150.0, 1, 1, ?)",
                        ("icpc:audit-store", base_hash, "a" * 64, "b" * 64, store.now()),
                    )
                    store.db.execute(
                        "UPDATE campaigns SET incumbent = ? WHERE id = ?",
                        (base_hash, "icpc:audit-store"),
                    )
                    store.db.execute(
                        "INSERT INTO candidates (campaign_id, hash, spec_hash, evaluation_hash, "
                        "raw_score, ranking, validated, approved, created_at) "
                        "VALUES (?, ?, ?, ?, 123.0, 123.0, 1, 1, ?)",
                        ("icpc:audit-store", alt_hash, "a" * 64, "b" * 64, store.now()),
                    )

            targets = load_store_targets(state_dir, "icpc:audit-store", all_candidates=True)
            self.assertEqual(len(targets), 2)
            self.assertEqual(targets[0].origin, "store_incumbent")

            json_out = root / "audit.json"
            rc = cli.main(
                [
                    "audit",
                    "--state-dir",
                    str(state_dir),
                    "--campaign",
                    "icpc:audit-store",
                    "--suite",
                    "random",
                    "--random-cases",
                    "3",
                    "--min-n",
                    "10",
                    "--max-n",
                    "25",
                    "--workers",
                    "2",
                    "--json-out",
                    str(json_out),
                ]
            )
            self.assertEqual(rc, 0)
            payload = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(len(payload["implementations"]), 2)


if __name__ == "__main__":
    unittest.main()
