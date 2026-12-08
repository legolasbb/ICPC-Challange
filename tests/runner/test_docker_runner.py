import json
import os
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from challenge_lab.config import ResourceSettings
from challenge_lab.evaluation import (
    CaseDefinition,
    CaseStatus,
    Decision,
    Stage,
    ToyFixture,
    evaluate_pair,
    freeze_suite,
)
from challenge_lab.runner import CandidateSource, DockerRunner, RunStatus


class DockerRunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.socket = Path(os.environ.get("CHALLENGE_LAB_RUNNER_SOCKET", "/var/run/docker.sock"))
        docker = shutil.which("docker")
        if docker is None:
            raise RuntimeError("make test-runner requires Docker")
        cls.docker = Path(docker)
        cls.runner = DockerRunner(
            os.environ["CHALLENGE_LAB_RUNNER_IMAGE"], socket=cls.socket, executable=cls.docker
        )
        cls.resources = ResourceSettings(
            worker_memory_mib=96, job_timeout_seconds=8, max_output_bytes=4096, max_processes=16
        )

    def setUp(self) -> None:
        self.initial_containers = self.runner_containers()
        self.addCleanup(self.assert_cleanup)

    def runner_containers(self) -> set[bytes]:
        result = subprocess.run(
            [
                str(self.docker),
                "--host",
                f"unix://{self.socket}",
                "container",
                "ls",
                "--all",
                "--quiet",
                "--filter",
                "label=challenge-lab.runner=v1",
            ],
            capture_output=True,
            check=True,
            timeout=10,
        )
        return set(result.stdout.splitlines())

    def assert_cleanup(self) -> None:
        self.assertEqual(self.runner_containers(), self.initial_containers)

    def build(self, source: bytes):
        built = self.runner.build(CandidateSource(source), self.resources)
        self.assertEqual(built.execution.status, RunStatus.OK, built.execution.stderr)
        self.assertIsNotNone(built.candidate)
        return built.candidate

    def test_build_and_evaluate_baseline_and_challenger(self) -> None:
        suite = freeze_suite("toy-runner", [CaseDefinition(Stage.SMOKE, 42, 5, 2)], self.resources)
        baseline = self.build(ToyFixture.BASELINE.source.contents)
        challenger = self.build(ToyFixture.CHALLENGER.source.contents)
        repeated = self.build(ToyFixture.CHALLENGER.source.contents)
        self.assertEqual(challenger.artifact_hash, repeated.artifact_hash)
        pair = evaluate_pair(suite, baseline, challenger, runner=self.runner)
        self.assertEqual(pair.baseline.aggregate, 97)
        self.assertEqual(pair.challenger.aggregate, 177)
        self.assertEqual(pair.comparison.decision, Decision.IMPROVED)
        self.assertEqual(pair.challenger.cases[0].status, CaseStatus.OK)
        self.assertIsNotNone(pair.challenger.cases[0].wall_seconds)
        syntax = self.runner.build(CandidateSource(b"def broken("), self.resources)
        self.assertEqual(syntax.execution.status, RunStatus.CRASH)
        self.assertIsNone(syntax.candidate)

    def test_resource_limits_and_cleanup_on_candidate_failures(self) -> None:
        examples = (
            (b"import time; time.sleep(30)", RunStatus.TIMEOUT),
            (b"raise SystemExit(7)", RunStatus.CRASH),
            (b"print('x' * 65536)", RunStatus.OUTPUT_LIMIT),
            (b"import sys; sys.stderr.write('x' * 65536)", RunStatus.OUTPUT_LIMIT),
            (b"data = bytearray(256 * 1024 * 1024)", RunStatus.OOM),
        )
        for source, status in examples:
            with self.subTest(status=status, source=source):
                candidate = self.build(source)
                resources = replace(self.resources, job_timeout_seconds=4)
                result = self.runner.run(candidate, b"{}\n", resources)
                self.assertEqual(result.status, status, result.stderr)
                self.assertLessEqual(len(result.stdout), resources.max_output_bytes)
                self.assertLessEqual(len(result.stderr), resources.max_output_bytes)
                if status is RunStatus.CRASH:
                    self.assertEqual(result.exit_code, 7)
                self.assert_cleanup()

    def test_isolation_prevents_protected_case_leakage_and_cross_case_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            protected_path = Path(directory) / "protected-fixture.json"
            protected_path.write_bytes(b'{"case":"protected fixture"}')
            self.addCleanup(os.environ.pop, "CHALLENGE_LAB_TEST_SECRET", None)
            os.environ["CHALLENGE_LAB_TEST_SECRET"] = "host-only-canary"
            program = f"""
import json, os, socket, sys
from pathlib import Path

assert os.getuid() == 10001 and os.getgid() == 10001
assert not Path('/var/run/docker.sock').exists()
assert not Path({str(protected_path)!r}).exists()
assert 'CHALLENGE_LAB_TEST_SECRET' not in os.environ
assert [name for _, name in socket.if_nameindex()] == ['lo']
status = Path('/proc/self/status').read_text()
assert 'NoNewPrivs:\\t1' in status
assert 'Seccomp:\\t2' in status
assert 'CapEff:\\t0000000000000000' in status
mounts = (line.split() for line in Path('/proc/mounts').read_text().splitlines())
root = next(mount for mount in mounts if mount[1] == '/')
assert 'ro' in root[3].split(',')
scratch = Path('/tmp/from-previous-case')
assert not scratch.exists()
scratch.write_text('one case only')
case = json.load(sys.stdin)
print(json.dumps(case, sort_keys=True))
"""
            candidate = self.build(program.encode("utf-8"))
            for case in ({"count_limit": 1, "values": [7]}, {"count_limit": 0, "values": [9]}):
                received = self.runner.run(candidate, json.dumps(case).encode(), self.resources)
                self.assertEqual(received.status, RunStatus.OK, received.stderr)
                self.assertEqual(json.loads(received.stdout), case)
                self.assertNotIn(b"host-only-canary", received.stdout + received.stderr)
            self.assertEqual(protected_path.read_bytes(), b'{"case":"protected fixture"}')

    def test_docker_candidate_evaluator_scores_improvement_and_rejects_broken_build(self) -> None:
        from challenge_lab.workflow import DockerCandidateEvaluator

        suite = freeze_suite("toy-wf", [CaseDefinition(Stage.SMOKE, 42, 5, 2)], self.resources)
        evaluator = DockerCandidateEvaluator(suite, self.runner)
        base_eval = evaluator.evaluate_baseline(ToyFixture.BASELINE.source)
        self.assertEqual(base_eval.aggregate, 97)

        improved = evaluator.evaluate_pair(ToyFixture.BASELINE.source, ToyFixture.CHALLENGER.source)
        self.assertEqual(improved.comparison.decision, Decision.IMPROVED)
        self.assertEqual(improved.challenger.aggregate, 177)

        broken = evaluator.evaluate_pair(ToyFixture.BASELINE.source, CandidateSource(b"def bad("))
        self.assertEqual(broken.comparison.decision, Decision.INVALID_CHALLENGER)
