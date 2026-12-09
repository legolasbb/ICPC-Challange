"""Tests for LLM-independent C++ parameter discovery and multi-core fine-tuning."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from challenge_lab import cli
from challenge_lab.clock import SystemClock
from challenge_lab.cpp_runner import LocalCppRunner
from challenge_lab.icpc_live import DEFAULT_BASELINE_CPP
from challenge_lab.icpc_routing import build_routing_suite, generate_randomized_suite
from challenge_lab.store import Store
from challenge_lab.tuner import (
    apply_parameters,
    discover_parameters,
    load_incumbent_from_store,
    load_param_spec,
    parse_param_override,
    promote_tuned_candidate_to_store,
    tune_parameters,
)

ANNOTATED_SAMPLE_CPP = """\
#include <iostream>
constexpr int MAXN = 505;
constexpr double RISK_DECAY = 0.002;
constexpr double MAX_GAIN = 100.0;
constexpr double W_GAIN = 1.0; // @tune(0.0, 4.0)
constexpr double TEMP_INIT = 10.0; // @tune(1.0, 100.0, log)
const int BEAM_W = 8; // @tune(2, 32, int)
#define RESTARTS 4 // @tune([1, 2, 4, 8])
int arr[MAXN];
int main() { return 0; }
"""

AUTO_DISCOVERY_SAMPLE_CPP = """\
#include <bitset>
constexpr int MAXN = 505;
constexpr int ARRAY_CAP = 600;
constexpr double EPS = 1e-9;
constexpr double SCORE_RISK = 0.002;
constexpr double W_GAIN = 1.25;
constexpr double W_SMITH = 2.0;
const int MAX_PASSES = 32;
const int FLAG_ZERO = 0;
#define SA_STEPS 500
std::bitset<MAXN> bits;
int buf[ARRAY_CAP];
"""


def _make_tunable_baseline_cpp() -> str:
    """Create a fast tunable variant of the baseline C++ solver with explicit @tune params."""
    src = DEFAULT_BASELINE_CPP.read_text(encoding="utf-8")
    # Inject tunable scalar weights used in the balanced config and shorten deadline for fast tests.
    inject = (
        "constexpr double TUNE_W_GAIN = 0.2; // @tune(0.0, 3.0)\n"
        "constexpr double TUNE_W_RISK = 0.0; // @tune(0.0, 2.0)\n"
        "constexpr double TUNE_W_SMITH = 2.5; // @tune(0.2, 4.0)\n"
        "constexpr int TUNE_PASSES = 4; // @tune(1, 24, int)\n"
    )
    src = src.replace("constexpr int MAXN = 505;\n", "constexpr int MAXN = 505;\n" + inject, 1)
    src = src.replace(
        "for (int pass = 0; pass < 32; ++pass)", "for (int pass = 0; pass < TUNE_PASSES; ++pass)", 1
    )
    src = src.replace(
        "{1.0, 0.2, 1.5, 0.5},    // Balanced cost + gain",
        "{TUNE_W_GAIN, TUNE_W_RISK, TUNE_W_SMITH, 0.5},    // Tunable balanced",
        1,
    )
    src = src.replace("std::chrono::milliseconds(1500)", "std::chrono::milliseconds(250)", 1)
    return src


class ParameterDiscoveryTests(unittest.TestCase):
    def test_annotated_discovery_and_surgical_patching(self) -> None:
        params = discover_parameters(ANNOTATED_SAMPLE_CPP)
        self.assertEqual([p.name for p in params], ["W_GAIN", "TEMP_INIT", "BEAM_W", "RESTARTS"])
        by_name = {p.name: p for p in params}
        self.assertEqual(by_name["W_GAIN"].scale, "linear")
        self.assertEqual(by_name["TEMP_INIT"].scale, "log")
        self.assertEqual(by_name["BEAM_W"].param_type, "int")
        self.assertEqual(by_name["RESTARTS"].choices, (1.0, 2.0, 4.0, 8.0))

        patched = apply_parameters(
            ANNOTATED_SAMPLE_CPP,
            params,
            {"W_GAIN": 2.5, "TEMP_INIT": 25.0, "BEAM_W": 16, "RESTARTS": 8},
        )
        self.assertIn("constexpr double W_GAIN = 2.5; // @tune(0.0, 4.0)", patched)
        self.assertIn("constexpr double TEMP_INIT = 25.0; // @tune(1.0, 100.0, log)", patched)
        self.assertIn("const int BEAM_W = 16; // @tune(2, 32, int)", patched)
        self.assertIn("#define RESTARTS 8 // @tune([1, 2, 4, 8])", patched)
        self.assertIn("constexpr int MAXN = 505;", patched)

    def test_auto_discovery_excludes_structural_and_scoring_constants(self) -> None:
        params = discover_parameters(AUTO_DISCOVERY_SAMPLE_CPP)
        names = [p.name for p in params]
        self.assertIn("W_GAIN", names)
        self.assertIn("W_SMITH", names)
        self.assertIn("MAX_PASSES", names)
        self.assertIn("SA_STEPS", names)
        # Structural / array-size / sentinel / scoring constants must be excluded.
        for forbidden in ("MAXN", "ARRAY_CAP", "EPS", "SCORE_RISK", "FLAG_ZERO"):
            self.assertNotIn(forbidden, names)

    def test_param_override_and_json_spec_roundtrip(self) -> None:
        ov = parse_param_override("W_GAIN=0.5:5.0:log")
        self.assertEqual(ov.name, "W_GAIN")
        self.assertEqual((ov.low, ov.high, ov.scale), (0.5, 5.0, "log"))

        ov_choices = parse_param_override("BEAM_W=[4,8,16]")
        self.assertEqual(ov_choices.choices, (4.0, 8.0, 16.0))
        self.assertEqual(ov_choices.param_type, "int")

        params = discover_parameters(ANNOTATED_SAMPLE_CPP)
        with tempfile.TemporaryDirectory() as tmp:
            spec_path = Path(tmp) / "params.json"
            spec_path.write_text(
                json.dumps({"parameters": [p.to_spec_dict() for p in params[:2]]}),
                encoding="utf-8",
            )
            loaded = load_param_spec(ANNOTATED_SAMPLE_CPP, spec_path)
            self.assertEqual([p.name for p in loaded], ["W_GAIN", "TEMP_INIT"])


@unittest.skipUnless(shutil.which("g++"), "g++ is required for C++ tuning tests")
class ParameterTunerExecutionTests(unittest.TestCase):
    def test_hybrid_tuner_parallel_with_holdout_and_store_promotion(self) -> None:
        source_text = _make_tunable_baseline_cpp()
        params = discover_parameters(source_text)
        self.assertEqual(len(params), 4)

        suite = build_routing_suite("quick")
        holdout = generate_randomized_suite(
            seed=777, count=4, min_n=15, max_n=40, include_edge_cases=False
        )
        runner = LocalCppRunner()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_cpp = root / "best.cpp"
            report_json = root / "report.json"

            result = tune_parameters(
                source_text,
                params,
                suite,
                runner,
                strategy="hybrid",
                max_evals=8,
                workers=2,
                seed=123,
                time_limit_seconds=3.0,
                holdout_suite=holdout,
                output_path=out_cpp,
                report_path=report_json,
            )
            self.assertEqual(len(result.trials), 8)
            self.assertTrue(result.baseline.compiled)
            self.assertEqual(result.baseline.valid_count, len(suite.cases))
            self.assertGreaterEqual(result.best.total_points, result.baseline.total_points)
            self.assertTrue(out_cpp.is_file())
            self.assertTrue(report_json.is_file())
            self.assertIsNotNone(result.holdout)
            assert result.holdout is not None
            self.assertEqual(result.holdout.total_cases, 4)

            # Test Store loading + promotion round-trip.
            state_dir = root / "state"
            clock = SystemClock()
            base_bytes = source_text.encode("utf-8")
            with Store(state_dir, clock=clock) as store:
                store.create_campaign(
                    "icpc:tune-test",
                    spec_hash="a" * 64,
                    evaluation_hash=suite.manifest_hash,
                    deadline=clock.now() + timedelta(hours=1),
                    families=("cpp",),
                    synthetic=False,
                )
                base_hash = store.artifacts.put(base_bytes)
                with store.write():
                    store.register_artifact(base_hash, len(base_bytes))
                    store.db.execute(
                        "INSERT INTO candidates (campaign_id, hash, spec_hash, evaluation_hash, "
                        "raw_score, ranking, validated, approved, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, 1, 1, ?)",
                        (
                            "icpc:tune-test",
                            base_hash,
                            "a" * 64,
                            suite.manifest_hash,
                            result.baseline.total_points,
                            result.baseline.total_points,
                            store.now(),
                        ),
                    )
                    store.db.execute(
                        "UPDATE campaigns SET incumbent = ? WHERE id = ?",
                        (base_hash, "icpc:tune-test"),
                    )
            inc_hash, inc_bytes = load_incumbent_from_store(state_dir, "icpc:tune-test")
            self.assertEqual(inc_bytes, base_bytes)
            assert result.best_eval is not None
            promoted_hash = promote_tuned_candidate_to_store(
                state_dir, "icpc:tune-test", result.best_source, result.best_eval
            )
            new_hash, new_bytes = load_incumbent_from_store(state_dir, "icpc:tune-test")
            self.assertEqual(new_hash, promoted_hash)
            self.assertEqual(new_bytes, result.best_source)
            self.assertIsNotNone(inc_hash)

    def test_coordinate_random_and_evolutionary_strategies_run_cleanly(self) -> None:
        source_text = _make_tunable_baseline_cpp()
        params = discover_parameters(source_text)[:2]
        suite = generate_randomized_suite(
            seed=55, count=3, min_n=12, max_n=25, include_edge_cases=False
        )
        runner = LocalCppRunner()
        for strategy in ("coordinate", "random", "evolutionary"):
            res = tune_parameters(
                source_text,
                params,
                suite,
                runner,
                strategy=strategy,
                max_evals=5,
                workers=2,
                seed=99,
                time_limit_seconds=3.0,
            )
            self.assertEqual(res.strategy, strategy)
            self.assertGreaterEqual(len(res.trials), 2)
            self.assertTrue(res.best.compiled)

    def test_cli_tune_discover_and_tune(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_file = root / "sol.cpp"
            src_file.write_text(_make_tunable_baseline_cpp(), encoding="utf-8")
            spec_file = root / "spec.json"
            out_file = root / "tuned.cpp"

            rc1 = cli.main(["tune-discover", "--source", str(src_file), "--out", str(spec_file)])
            self.assertEqual(rc1, 0)
            spec = json.loads(spec_file.read_text(encoding="utf-8"))
            self.assertEqual(spec["count"], 4)

            rc2 = cli.main(
                [
                    "tune",
                    "--source",
                    str(src_file),
                    "--spec",
                    str(spec_file),
                    "--suite",
                    "random",
                    "--random-cases",
                    "3",
                    "--min-n",
                    "10",
                    "--max-n",
                    "25",
                    "--max-evals",
                    "4",
                    "--workers",
                    "2",
                    "--output",
                    str(out_file),
                    "--quiet",
                ]
            )
            self.assertEqual(rc2, 0)
            self.assertTrue(out_file.is_file())


if __name__ == "__main__":
    unittest.main()
