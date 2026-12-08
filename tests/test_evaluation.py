import json
import unittest
from dataclasses import dataclass, replace

from challenge_lab.config import ResourceSettings
from challenge_lab.evaluation import (
    CaseDefinition,
    CaseSpec,
    CaseStatus,
    Decision,
    FrozenSuite,
    InvalidOutput,
    Stage,
    ToyFixture,
    ToyTaskAdapter,
    compare_evaluations,
    default_toy_suite,
    evaluate_pair,
    freeze_suite,
    score_case,
)
from challenge_lab.runner import BuiltCandidate, Execution, IsolationUnavailable, RunStatus
from challenge_lab.toy import ToyInstance, brute_force_oracle, score_selection


class ToyEvaluationTests(unittest.TestCase):
    def test_toy_validator_matches_independent_oracle(self) -> None:
        instance = ToyInstance((12, 150, 21, 150, 21), 3)
        selection = brute_force_oracle(instance)
        expected = score_selection(instance, selection)
        self.assertEqual(ToyTaskAdapter.score(instance, b"[1,2,3]\n"), expected)
        self.assertEqual(ToyTaskAdapter.score(instance, b"[3,2,1]"), expected)
        self.assertEqual(ToyTaskAdapter.score(instance, b"[]"), 0)
        for output in (
            b"[0,0]",
            b"[-1]",
            b"[5]",
            b"[true]",
            b"[1.0]",
            b"[0,1,2,3]",
            b"{}",
            b"[1] [2]",
            b"[1,NaN]",
            b"\xff",
            b"[0]" + b" " * (64 * 1024),
        ):
            with self.subTest(output=output[:40]), self.assertRaises(InvalidOutput):
                ToyTaskAdapter.score(instance, output)

    def test_freeze_and_replay_saved_manifest(self) -> None:
        suite = default_toy_suite()
        original = suite.private_manifest()
        self.assertEqual(
            suite.manifest_hash, "ce2879e6c847755b5868ab8f57bbdf475808073b2ef17949e1fb2c3a6520847a"
        )
        self.assertEqual(
            ToyFixture.BASELINE.source.source_hash,
            "d97c9f12b9e2759f1944c8e37934bd3218fad86f7207714443d6556ad64780da",
        )
        self.assertEqual(FrozenSuite.replay(original), suite)
        self.assertEqual(FrozenSuite.replay(original).manifest_hash, suite.manifest_hash)
        self.assertEqual(
            evaluate_pair(FrozenSuite.replay(original), ToyFixture.BASELINE, ToyFixture.CHALLENGER),
            evaluate_pair(suite, ToyFixture.BASELINE, ToyFixture.CHALLENGER),
        )
        changed = original.replace(b'"seed":42', b'"seed":43')
        with self.assertRaisesRegex(ValueError, "do not match"):
            FrozenSuite.replay(changed)
        with self.assertRaisesRegex(ValueError, "distinct inputs"):
            freeze_suite("toy-bad", [suite.cases[0].definition] * 2)

    def test_freeze_rejects_dataclass_subclasses_that_change_the_manifest_schema(self) -> None:
        @dataclass(frozen=True, slots=True)
        class ExtendedDefinition(CaseDefinition):
            note: str = "extra case field"

        @dataclass(frozen=True, slots=True)
        class ExtendedResources(ResourceSettings):
            note: str = "extra resource field"

        with self.assertRaisesRegex(ValueError, "requires a CaseDefinition"):
            freeze_suite("toy-test", [ExtendedDefinition(Stage.SMOKE, 1, 3, 1)])
        with self.assertRaisesRegex(ValueError, "requires ResourceSettings"):
            freeze_suite("toy-test", [CaseDefinition(Stage.SMOKE, 1, 3, 1)], ExtendedResources())

    def test_case_spec_rejects_an_instance_from_different_generation_parameters(self) -> None:
        case = default_toy_suite().cases[1]
        for change in ({"seed": 43}, {"size": 6}, {"count_limit": 3}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "does not match"):
                CaseSpec(replace(case.definition, **change), case.instance)
        with self.assertRaisesRegex(ValueError, "does not match"):
            replace(case, instance=ToyInstance((1, 2, 3, 4, 5), case.instance.count_limit))
        self.assertEqual(CaseSpec(case.definition, case.instance), case)

    def test_comparisons_improve_tie_or_regress_and_ignore_pair_order(self) -> None:
        suite = default_toy_suite()
        result = evaluate_pair(suite, ToyFixture.BASELINE, ToyFixture.CHALLENGER, repetitions=2)
        counterbalanced = evaluate_pair(
            suite,
            ToyFixture.BASELINE,
            ToyFixture.CHALLENGER,
            repetitions=2,
            order_seed=1,
        )
        self.assertEqual(result.comparison, counterbalanced.comparison)
        self.assertEqual(result.baseline, counterbalanced.baseline)
        self.assertEqual(result.challenger, counterbalanced.challenger)
        self.assertEqual(result.comparison.decision, Decision.IMPROVED)
        self.assertEqual(len(result.comparison.paired_differences), 8)
        self.assertEqual(result.challenger.cases[0].toy_score, 0)
        self.assertIsNone(result.challenger.cases[0].official_score)
        self.assertEqual(
            evaluate_pair(suite, ToyFixture.CHALLENGER, ToyFixture.CHALLENGER).comparison.decision,
            Decision.TIE,
        )
        self.assertEqual(
            compare_evaluations(result.challenger, result.baseline).decision, Decision.REGRESSED
        )

        for case, observation in zip(suite.cases, result.challenger.cases):
            if len(case.instance.values) <= 16:
                self.assertEqual(
                    observation.toy_score,
                    score_selection(case.instance, brute_force_oracle(case.instance)),
                )

    def test_reports_distinct_failures_and_scorer_error(self) -> None:
        suite = default_toy_suite()
        pair = evaluate_pair(suite, ToyFixture.BASELINE, ToyFixture.CHALLENGER)
        for run_status in (
            RunStatus.TIMEOUT,
            RunStatus.OOM,
            RunStatus.CRASH,
            RunStatus.OUTPUT_LIMIT,
            RunStatus.INFRA_ERROR,
        ):
            result = score_case(suite.cases[0], Execution(run_status, b"partial", b"error"))
            self.assertEqual(result.status.value, run_status.value)
            self.assertIsNone(result.toy_score)
            self.assertEqual(len(result.stdout_hash), 64)

        invalid = score_case(suite.cases[0], Execution(RunStatus.OK, b"[0]"))
        self.assertEqual(invalid.status, CaseStatus.INVALID)
        self.assertIsNone(invalid.official_score)
        rejected = replace(pair.challenger, cases=(invalid, *pair.challenger.cases[1:]))
        self.assertEqual(
            compare_evaluations(pair.baseline, rejected).decision, Decision.INVALID_CHALLENGER
        )

        def broken_scorer(instance: ToyInstance, output: bytes) -> int:
            raise RuntimeError("protected data")

        failed = score_case(suite.cases[0], Execution(RunStatus.OK, b"[]"), score=broken_scorer)
        self.assertIsNone(failed.toy_score)
        self.assertEqual(failed.status, CaseStatus.INFRA_ERROR)
        self.assertEqual(failed.diagnostic, "trusted scorer failed")
        inconclusive = replace(pair.challenger, cases=(failed, *pair.challenger.cases[1:]))
        self.assertEqual(
            compare_evaluations(pair.baseline, inconclusive).decision, Decision.INCONCLUSIVE
        )

    def test_incompatible_suites_and_environments_cannot_be_compared(self) -> None:
        suite = default_toy_suite()
        result = evaluate_pair(suite, ToyFixture.BASELINE, ToyFixture.CHALLENGER)
        changed_limits = replace(suite, resources=ResourceSettings(max_output_bytes=200))
        changed_order = replace(suite, cases=tuple(reversed(suite.cases)))
        variants = [
            evaluate_pair(other, ToyFixture.BASELINE, ToyFixture.CHALLENGER).challenger
            for other in (replace(suite, dataset_version="toy-v2"), changed_limits, changed_order)
        ]
        variants.extend(
            [
                replace(result.challenger, environment_hash="different"),
                replace(result.challenger, cases=result.challenger.cases[:-1]),
            ]
        )
        for other in variants:
            with self.assertRaisesRegex(ValueError, "require the same suite"):
                compare_evaluations(result.baseline, other)

    def test_agent_view_excludes_protected_cases_and_aggregates(self) -> None:
        suite = freeze_suite("private-test", [CaseDefinition(Stage.QUALIFICATION, 984571, 23, 8)])
        pair = evaluate_pair(suite, ToyFixture.BASELINE, ToyFixture.CHALLENGER)
        summary = pair.challenger.agent_summary()
        self.assertEqual(
            summary,
            {"candidate_hash": ToyFixture.CHALLENGER.source.source_hash, "development_cases": []},
        )
        self.assertEqual(pair.comparison.agent_summary(), {"decision": "improved"})
        self.assertNotIn(suite.cases[0].case_id, json.dumps(summary))
        self.assertNotIn(suite.manifest_hash, json.dumps(summary))

    def test_trusted_fixture_obeys_output_limit_and_arbitrary_candidates_refuse_fallback(
        self,
    ) -> None:
        suite = replace(default_toy_suite(), resources=ResourceSettings(max_output_bytes=1))
        pair = evaluate_pair(suite, ToyFixture.BASELINE, ToyFixture.CHALLENGER)
        self.assertTrue(
            all(case.status is CaseStatus.OUTPUT_LIMIT for case in pair.challenger.cases)
        )
        candidate = BuiltCandidate(ToyFixture.BASELINE.source, b"untrusted", "sha256:" + "a" * 64)
        with self.assertRaisesRegex(IsolationUnavailable, "require an isolated Docker runner"):
            evaluate_pair(suite, candidate, candidate)
        with self.assertRaisesRegex(ValueError, "two trusted fixtures"):
            evaluate_pair(suite, candidate, ToyFixture.BASELINE)

    def test_replay_an_exact_candidate_output(self) -> None:
        suite = freeze_suite("toy-replay", [CaseDefinition(Stage.SMOKE, 1, 3, 1)])
        case = suite.cases[0]
        first = score_case(case, Execution(RunStatus.OK, b"[1]", b""))
        replay_case = FrozenSuite.replay(suite.private_manifest()).cases[0]
        replayed = score_case(replay_case, Execution(RunStatus.OK, b"[1]", b""))
        self.assertEqual(replayed, first)
        self.assertEqual(first.toy_score, 73)
