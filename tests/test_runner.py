import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from challenge_lab.runner import (
    CandidateSource,
    DockerRunner,
    IsolationUnavailable,
    RunStatus,
    _collect,
)


class RunnerBoundaryTests(unittest.TestCase):
    def test_requires_an_immutable_image_and_local_socket(self) -> None:
        with self.assertRaisesRegex(IsolationUnavailable, "approved Docker image ID"):
            DockerRunner("runner:latest")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "docker.sock"
            with self.assertRaisesRegex(IsolationUnavailable, "socket is unavailable"):
                DockerRunner("sha256:" + "a" * 64, socket=path)
            path.touch()
            with self.assertRaisesRegex(IsolationUnavailable, "must be a local Unix socket"):
                DockerRunner("sha256:" + "a" * 64, socket=path)
        with self.assertRaisesRegex(ValueError, "one Python source"):
            CandidateSource(b"")

    def collect(self, program: str, payload: bytes = b"", *, timeout: float = 5, limit: int = 1024):
        with subprocess.Popen(
            [sys.executable, "-I", "-u", "-c", program],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            try:
                return _collect(process, payload, time.monotonic() + timeout, limit, limit)
            finally:
                if process.poll() is None:
                    process.kill()

    def test_streams_input_and_both_outputs_without_deadlock(self) -> None:
        program = "import sys; sys.stderr.write('record'); print(len(sys.stdin.buffer.read()))"
        status, stdout, stderr = self.collect(program, b"x" * (256 * 1024))
        self.assertEqual((status, stdout, stderr), (RunStatus.OK, b"262144\n", b"record"))

    def test_output_is_bounded_even_while_input_is_pending(self) -> None:
        for stream in ("stdout", "stderr"):
            with self.subTest(stream=stream):
                program = f"import sys; sys.{stream}.write('x' * 65536)"
                status, stdout, stderr = self.collect(program, b"x" * (256 * 1024))
                self.assertEqual(status, RunStatus.OUTPUT_LIMIT)
                self.assertEqual(len(stdout) + len(stderr), 1024)

    def test_deadline_is_enforced_when_candidate_ignores_input(self) -> None:
        status, stdout, stderr = self.collect(
            "import time; time.sleep(30)",
            b"x" * (256 * 1024),
            timeout=0.1,
        )
        self.assertEqual((status, stdout, stderr), (RunStatus.TIMEOUT, b"", b""))
