"""Tests for Multi-Agent Collaboration Routing scorer, C++ baseline, and offline C++ loop."""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from challenge_lab.cpp_runner import LocalCppRunner, RoutingEvaluator
from challenge_lab.evaluation import CaseStatus, Decision
from challenge_lab.icpc_live import DEFAULT_BASELINE_CPP, run_icpc_demo
from challenge_lab.icpc_routing import (
    EXAMPLE_1_INPUT,
    EXAMPLE_2_INPUT,
    POINTS_SCALE,
    build_routing_suite,
    parse_routing_instance,
    score_routing_output,
)
from challenge_lab.runner import CandidateSource

REPO_ROOT = Path(__file__).resolve().parents[1]
OFFICIAL_SCORER_CPP = REPO_ROOT / "problems" / "multi_agent_routing" / "local_scorer.cpp"


@unittest.skipUnless(shutil.which("g++"), "g++ is required for C++ scorer/baseline tests")
class IcpcRoutingTests(unittest.TestCase):
    def test_python_scorer_matches_official_local_scorer_cpp_on_examples_and_invalids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scorer_bin = root / "local_scorer"
            subprocess.run(
                ["g++", "-O2", "-std=c++17", str(OFFICIAL_SCORER_CPP), "-o", str(scorer_bin)],
                check=True,
                capture_output=True,
                timeout=30,
            )

            cases = [
                (EXAMPLE_1_INPUT, "2 1 3 4\n", True),
                (EXAMPLE_2_INPUT, "2 3 1\n", True),
                (EXAMPLE_2_INPUT, "1 2 3\n", False),  # budget exceeded
                (EXAMPLE_1_INPUT, "2 3 1 4\n", False),  # precedence violated
                (
                    EXAMPLE_1_INPUT,
                    "1 2 3 4\n",
                    False,
                ),  # interval violated? pos(2)=2 ok, check 4 1 2 3
                (EXAMPLE_1_INPUT, "4 1 2 3\n", False),  # interval violated
                (EXAMPLE_1_INPUT, "2 2 3 4\n", False),  # duplicate
                (EXAMPLE_1_INPUT, "2 1 3 4 1\n", False),  # extra token
            ]
            for idx, (inst_text, out_text, _hint) in enumerate(cases):
                inst_file = root / f"in_{idx}.txt"
                out_file = root / f"out_{idx}.txt"
                inst_file.write_text(inst_text, encoding="ascii")
                out_file.write_text(out_text, encoding="ascii")
                proc = subprocess.run(
                    [str(scorer_bin), str(inst_file), str(out_file)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                cpp_valid = "valid: yes" in proc.stdout
                pts_match = re.search(r"points:\s*([0-9.]+)", proc.stdout)
                self.assertIsNotNone(pts_match, proc.stdout)
                assert pts_match is not None
                cpp_points = float(pts_match.group(1))

                py_score = score_routing_output(parse_routing_instance(inst_text), out_text)
                self.assertEqual(py_score.valid, cpp_valid, f"case {idx}: {proc.stdout}")
                self.assertAlmostEqual(py_score.points, cpp_points, places=7)

    def test_cpp_baseline_compiles_and_solves_quick_suite_and_rejects_broken_cpp(self) -> None:
        suite = build_routing_suite("quick")
        runner = LocalCppRunner()
        evaluator = RoutingEvaluator(suite, runner, time_limit_seconds=5.0)
        baseline = CandidateSource(DEFAULT_BASELINE_CPP.read_bytes())

        base_eval = evaluator.evaluate_baseline(baseline)
        self.assertEqual(len(base_eval.cases), len(suite.cases))
        for case in base_eval.cases:
            self.assertIs(case.status, CaseStatus.OK, f"{case.case_id}: {case.diagnostic}")
            self.assertGreater(case.toy_score or 0, 0)
        total_pts = (base_eval.aggregate or 0) / POINTS_SCALE
        self.assertGreater(total_pts, 100.0)

        # Broken C++ candidate fails build and returns INVALID_CHALLENGER cleanly.
        broken = CandidateSource(b"int main() { broken syntax }\n")
        pair = evaluator.evaluate_pair(baseline, broken)
        self.assertIs(pair.comparison.decision, Decision.INVALID_CHALLENGER)

    def test_offline_cpp_e2e_demo_promotes_and_exports_verified_solution_cpp(self) -> None:
        summary = run_icpc_demo()
        self.assertGreater(summary["baseline_points"], 100.0)
        self.assertTrue(summary["promoted"])
        self.assertGreater(summary["final_points"], summary["baseline_points"])
        self.assertTrue(summary["export_matches_incumbent"])
        self.assertEqual(len(summary["steps"]), 3)
        self.assertEqual(summary["steps"][0]["status"], "kept_incumbent")
        self.assertTrue(summary["steps"][0]["used_designer"])
        self.assertEqual(summary["steps"][1]["status"], "promoted")
        self.assertEqual(summary["steps"][2]["status"], "stopped")
        self.assertEqual(summary["steps"][2]["reason"], "budget_exhausted")

    def test_live_stage_progress_exposes_current_job_without_counting_usage(self) -> None:
        from datetime import timedelta

        from challenge_lab.clock import SystemClock
        from challenge_lab.icpc_live import _clear_live_stage, _ProgressEvent, _set_live_stage
        from challenge_lab.read_model import snapshot
        from challenge_lab.scheduler import Scheduler
        from challenge_lab.store import Store

        with tempfile.TemporaryDirectory() as tmp:
            clock = SystemClock()
            with Store(Path(tmp) / "state", clock=clock) as store:
                store.create_campaign(
                    "icpc:live-test",
                    spec_hash="a" * 64,
                    evaluation_hash="b" * 64,
                    deadline=clock.now() + timedelta(hours=1),
                    families=("cpp",),
                    synthetic=False,
                )
                scheduler = Scheduler(store)
                _set_live_stage(
                    store,
                    "icpc:live-test",
                    _ProgressEvent(
                        event_type="stage_start",
                        stage="designer",
                        role="researcher",
                        kind="provider",
                        family_id="cpp",
                        incumbent_hash="c" * 64,
                        workspace="cand-test",
                        model_id="gemini-4-carbon-high",
                        purpose="[2/4] Designer (Carbon): designing C++ optimization algorithm",
                    ),
                    timeout_seconds=450,
                )
                scheduler.tick()
                snap = snapshot(store, scheduler, "icpc:live-test")
                self.assertIsNotNone(snap["current_job"])
                self.assertEqual(snap["current_job"]["role"], "researcher")
                self.assertEqual(snap["current_job"]["model_id"], "gemini-4-carbon-high")
                self.assertEqual(snap["current_job"]["state"], "running")
                self.assertNotEqual(snap["blocking_reason"], "reconciliation_required")
                self.assertIn("[2/4] Designer", snap["current_job"]["purpose"])
                self.assertEqual(snap["usage"]["calls"], 0)
                self.assertEqual(snap["usage"]["trials"], 0)

                _clear_live_stage(store, "icpc:live-test")
                snap_after = snapshot(store, scheduler, "icpc:live-test")
                self.assertIsNone(snap_after["current_job"])

    def test_async_worker_auto_reconciles_crash_and_detects_quota_exhaustion(self) -> None:
        import sqlite3
        import sys
        import time
        from datetime import timedelta

        from challenge_lab.antigravity import ModelBinding
        from challenge_lab.clock import SystemClock
        from challenge_lab.contracts import CampaignMode, Role
        from challenge_lab.fake_provider import FAKE_AGY_VERSION
        from challenge_lab.icpc_live import (
            DEFAULT_ICPC_PROMPTS,
            _AsyncStepWorker,
            _bootstrap_cpp_baseline,
            _build_step_request,
            _commit_step_result,
            _load_progress_state,
        )
        from challenge_lab.provider_budget import PoolPolicy, ProviderBudget
        from challenge_lab.provider_store import SQLiteBudgetStore
        from challenge_lab.store import Store

        suite = build_routing_suite("quick")
        baseline = CandidateSource(DEFAULT_BASELINE_CPP.read_bytes())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            provider_ws = root / "provider"
            provider_ws.mkdir(mode=0o700)
            settings_path = provider_ws / "settings.json"
            settings_path.write_text('{"useG1Credits": false}\n', encoding="utf-8")

            # Custom mini fake agy that simulates a crash on call #1, then quota-end crash on #2.
            fake_cli = provider_ws / "crash_then_ok.py"
            fake_cli.write_text(
                f"""\
import json, sys
from pathlib import Path

args = sys.argv[1:]
state_file = Path({str(provider_ws / "state.json")!r})
st = json.loads(state_file.read_text()) if state_file.exists() else {{"calls": 0, "remaining": 10}}

if args[0] == "--version":
    print({FAKE_AGY_VERSION!r})
elif args[0] == "--help":
    print(
        "--print --model --output-format --mode --sandbox "
        "--print-timeout --settings --effort --disable-slash-commands"
    )
elif args[0] == "models":
    print("fixture-neon\\nfixture-hydrogen")
elif args[0] == "usage":
    pool = {{"remaining": st["remaining"], "resets_at": "2050-01-01T04:00:00Z"}}
    print(json.dumps({{"pools": {{"shared": pool, "implementer": pool}}}}))
elif args[0] == "--print":
    st["calls"] += 1
    state_file.write_text(json.dumps(st))
    if st["calls"] == 1:
        print('{{"status":', flush=True)
        sys.exit(1)
    if st["calls"] == 2:
        st["remaining"] = 0
        state_file.write_text(json.dumps(st))
        print('{{"status":', flush=True)
        sys.exit(1)
    model = args[args.index("--model") + 1]
    payload = {{
        "status": "SUCCESS",
        "model": model,
        "response": "ACTION: REFINE\\nBRIEF: ok",
        "conversation_id": f"c-{{st['calls']}}",
        "usage": {{"input_tokens": 10, "output_tokens": 5}},
    }}
    print(json.dumps(payload))
""",
                encoding="utf-8",
            )

            clock = SystemClock()
            with Store(state_dir, clock=clock) as store:
                store.create_campaign(
                    "icpc:recover",
                    spec_hash="a" * 64,
                    evaluation_hash=suite.manifest_hash,
                    deadline=clock.now() + timedelta(hours=1),
                    families=("cpp",),
                    synthetic=False,
                )
                evaluator = RoutingEvaluator(suite, LocalCppRunner(), time_limit_seconds=5.0)
                _bootstrap_cpp_baseline(store, "icpc:recover", evaluator, baseline)
                with store.write():
                    store.db.execute(
                        "UPDATE campaigns SET mode = 'autonomous' WHERE id = 'icpc:recover'"
                    )
                    store.event(
                        "icpc:recover",
                        "workflow_rejected",
                        reason=(
                            "workspace_security_error:candidate file must be 1..65536 bytes "
                            "(got 76000 bytes; 64 KB limit): solution.cpp"
                        ),
                    )

                stalled, last_improved = _load_progress_state(store, "icpc:recover")
                self.assertEqual(stalled, 1)
                self.assertFalse(last_improved)

                req1 = _build_step_request(
                    store, "icpc:recover", stalled, last_attempt_improved=last_improved
                )
                self.assertIsNotNone(req1)
                assert req1 is not None
                self.assertEqual(len(req1.recent_rejections), 1)
                self.assertIn("76000 bytes", str(req1.recent_rejections[0]["reason"]))

                worker = _AsyncStepWorker(
                    budget_db_path=state_dir / "provider_budget.sqlite3",
                    worker_command=(sys.executable, str(fake_cli)),
                    worker_workspace=provider_ws,
                    agy_version=FAKE_AGY_VERSION,
                    agy_settings=settings_path,
                    role_models={
                        Role.ORCHESTRATOR: ModelBinding("fixture-neon", "shared"),
                        Role.IMPLEMENTER: ModelBinding("fixture-hydrogen", "implementer"),
                    },
                    pool_policies={
                        "shared": PoolPolicy(10, 0),
                        "implementer": PoolPolicy(10, 0),
                    },
                    evaluator=evaluator,
                    mode_getter=lambda: CampaignMode.AUTONOMOUS,
                    prompts_dir=DEFAULT_ICPC_PROMPTS,
                    step_timeout_seconds=15,
                )
                worker.start()
                try:
                    # Step 1: transient crash -> auto-reconciled, pending cleared to continue.
                    worker.submit(req1)
                    res1 = None
                    deadline = time.monotonic() + 10.0
                    while res1 is None and time.monotonic() < deadline:
                        res1 = worker.poll_result()
                        time.sleep(0.02)
                    self.assertIsNotNone(res1)
                    assert res1 is not None
                    self.assertEqual(res1.status, "blocked")
                    self.assertEqual(res1.reason, "crash")
                    self.assertIsNotNone(res1.reconciled_pending_id)
                    _commit_step_result(store, "icpc:recover", res1, 15)

                    with sqlite3.connect(
                        state_dir / "provider_budget.sqlite3", isolation_level=None
                    ) as bdb:
                        b = ProviderBudget(
                            {"shared": PoolPolicy(10, 0), "implementer": PoolPolicy(10, 0)},
                            SQLiteBudgetStore(bdb, "icpc-routing-primary"),
                        )
                        self.assertIsNone(b.state.pending)

                    # Step 2: crash caused by quota reaching 0 -> auto-reconciled and reclassified
                    # as cooldown with retry_after set to the window reset time.
                    req2 = _build_step_request(store, "icpc:recover", 1)
                    assert req2 is not None
                    worker.submit(req2)
                    res2 = None
                    deadline = time.monotonic() + 10.0
                    while res2 is None and time.monotonic() < deadline:
                        res2 = worker.poll_result()
                        time.sleep(0.02)
                    self.assertIsNotNone(res2)
                    assert res2 is not None
                    self.assertEqual(res2.status, "cooldown")
                    self.assertEqual(res2.reason, "quota_exhausted")
                    self.assertIsNotNone(res2.retry_after)
                    self.assertIsNotNone(res2.reconciled_pending_id)
                finally:
                    worker.stop()

    def test_implementer_gets_double_step_timeout(self) -> None:
        import json
        import sys
        import time
        from datetime import timedelta

        from challenge_lab.antigravity import ModelBinding
        from challenge_lab.clock import SystemClock
        from challenge_lab.contracts import CampaignMode, Role
        from challenge_lab.fake_provider import FAKE_AGY_VERSION
        from challenge_lab.icpc_live import (
            DEFAULT_ICPC_PROMPTS,
            _AsyncStepWorker,
            _bootstrap_cpp_baseline,
            _build_step_request,
            _commit_step_result,
        )
        from challenge_lab.provider_budget import PoolPolicy
        from challenge_lab.store import Store

        suite = build_routing_suite("quick")
        baseline = CandidateSource(DEFAULT_BASELINE_CPP.read_bytes())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            provider_ws = root / "provider"
            provider_ws.mkdir(mode=0o700)
            settings_path = provider_ws / "settings.json"
            settings_path.write_text('{"useG1Credits": false}\n', encoding="utf-8")
            log_file = provider_ws / "timeouts.json"

            fake_cli = provider_ws / "record_timeout.py"
            fake_cli.write_text(
                f"""\
import json, sys
from pathlib import Path

args = sys.argv[1:]
log_file = Path({str(log_file)!r})

if args[0] == "--version":
    print({FAKE_AGY_VERSION!r})
elif args[0] == "--help":
    print(
        "--print --model --output-format --mode --sandbox "
        "--print-timeout --settings --effort --disable-slash-commands"
    )
elif args[0] == "models":
    print("fixture-neon\\nfixture-hydrogen")
elif args[0] == "usage":
    pool = {{"remaining": 10, "resets_at": "2050-01-01T04:00:00Z"}}
    print(json.dumps({{"pools": {{"shared": pool, "implementer": pool}}}}))
elif args[0] == "--print":
    model = args[args.index("--model") + 1]
    pt = args[args.index("--print-timeout") + 1]
    seen = json.loads(log_file.read_text()) if log_file.exists() else []
    seen.append({{"model": model, "print_timeout": pt}})
    log_file.write_text(json.dumps(seen))
    response = "ACTION: REFINE\\nBRIEF: ok" if model == "fixture-neon" else "done"
    print(json.dumps({{
        "status": "SUCCESS",
        "model": model,
        "response": response,
        "conversation_id": f"c-{{len(seen)}}",
        "usage": {{"input_tokens": 10, "output_tokens": 5}},
    }}))
""",
                encoding="utf-8",
            )

            clock = SystemClock()
            with Store(state_dir, clock=clock) as store:
                store.create_campaign(
                    "icpc:timeout-test",
                    spec_hash="a" * 64,
                    evaluation_hash=suite.manifest_hash,
                    deadline=clock.now() + timedelta(hours=1),
                    families=("cpp",),
                    synthetic=False,
                )
                evaluator = RoutingEvaluator(suite, LocalCppRunner(), time_limit_seconds=5.0)
                _bootstrap_cpp_baseline(store, "icpc:timeout-test", evaluator, baseline)
                with store.write():
                    store.db.execute(
                        "UPDATE campaigns SET mode = 'autonomous' WHERE id = 'icpc:timeout-test'"
                    )

                req = _build_step_request(store, "icpc:timeout-test", 0)
                assert req is not None

                worker = _AsyncStepWorker(
                    budget_db_path=state_dir / "provider_budget.sqlite3",
                    worker_command=(sys.executable, str(fake_cli)),
                    worker_workspace=provider_ws,
                    agy_version=FAKE_AGY_VERSION,
                    agy_settings=settings_path,
                    role_models={
                        Role.ORCHESTRATOR: ModelBinding("fixture-neon", "shared"),
                        Role.IMPLEMENTER: ModelBinding("fixture-hydrogen", "implementer"),
                    },
                    pool_policies={
                        "shared": PoolPolicy(10, 0),
                        "implementer": PoolPolicy(10, 0),
                    },
                    evaluator=evaluator,
                    mode_getter=lambda: CampaignMode.AUTONOMOUS,
                    prompts_dir=DEFAULT_ICPC_PROMPTS,
                    step_timeout_seconds=15,
                )
                worker.start()
                try:
                    worker.submit(req)
                    res = None
                    progress = []
                    deadline = time.monotonic() + 20.0
                    while res is None and time.monotonic() < deadline:
                        progress.extend(worker.poll_progress())
                        res = worker.poll_result()
                        time.sleep(0.02)
                    progress.extend(worker.poll_progress())
                    self.assertIsNotNone(res)
                    assert res is not None
                    _commit_step_result(store, "icpc:timeout-test", res, 15)
                finally:
                    worker.stop()

                seen = json.loads(log_file.read_text())
                self.assertEqual(len(seen), 2)
                self.assertEqual(seen[0], {"model": "fixture-neon", "print_timeout": "15s"})
                self.assertEqual(seen[1], {"model": "fixture-hydrogen", "print_timeout": "30s"})

                starts = {
                    ev.stage: ev.timeout_seconds
                    for ev in progress
                    if ev.event_type == "stage_start"
                }
                self.assertEqual(starts["strategist"], 15)
                self.assertEqual(starts["implementer"], 30)

                rows = store.db.execute(
                    "SELECT j.role, a.timeout_seconds FROM jobs j "
                    "JOIN attempts a ON a.job_id = j.id WHERE j.kind = 'provider'"
                ).fetchall()
                by_role = {row["role"]: row["timeout_seconds"] for row in rows}
                self.assertEqual(by_role["orchestrator"], 15)
                self.assertEqual(by_role["implementer"], 30)
