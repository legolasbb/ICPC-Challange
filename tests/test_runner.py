import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from challenge_lab.config import ResourceSettings
from challenge_lab.runner import (
    _READY,
    CandidateSource,
    DockerRunner,
    Execution,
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

    def collect(
        self,
        program: str,
        payload: bytes = b"",
        *,
        timeout: float = 5,
        limit: int = 1024,
        work_timeout: float | None = None,
    ):
        with subprocess.Popen(
            [sys.executable, "-I", "-u", "-c", program],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as process:
            try:
                return _collect(
                    process,
                    payload,
                    time.monotonic() + timeout,
                    limit,
                    limit,
                    work_timeout=work_timeout,
                )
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

    def test_startup_timeout_is_infrastructure_failure(self) -> None:
        result = self.collect("import time; time.sleep(30)", timeout=0.1, work_timeout=5)
        self.assertEqual(result, (RunStatus.INFRA_ERROR, b"", b""))

    def test_collector_strips_readiness_and_starts_the_work_deadline(self) -> None:
        ready = f"import sys; sys.stdout.buffer.write({_READY!r})"
        result = self.collect(ready + "; print('ok')", limit=3, work_timeout=5)
        self.assertEqual(result, (RunStatus.OK, b"ok\n", b""))
        result = self.collect(ready + "; import time; time.sleep(30)", work_timeout=0.1)
        self.assertEqual(result, (RunStatus.TIMEOUT, b"", b""))

    def test_collector_bounds_stderr_that_arrives_before_the_ready_frame(self) -> None:
        program = f"import sys; sys.stderr.write('x' * 65536); sys.stdout.buffer.write({_READY!r})"
        result = self.collect(program, limit=3, work_timeout=5)
        self.assertEqual(result, (RunStatus.OUTPUT_LIMIT, b"", b"xxx"))

    def new_runner(self, directory: Path) -> DockerRunner:
        image_id = "sha256:" + "a" * 64
        endpoint = directory / "docker.sock"
        endpoint.touch()
        info = {
            "ID": "docker-daemon",
            "OSType": "linux",
            "CpuCfsQuota": True,
            "MemoryLimit": True,
            "SwapLimit": True,
            "PidsLimit": True,
            "SecurityOptions": ["name=seccomp,profile=builtin"],
        }
        image = {"Id": image_id, "Architecture": "amd64", "Os": "linux"}
        with (
            patch("challenge_lab.runner.stat.S_ISSOCK", return_value=True),
            patch.object(DockerRunner, "_inspect", side_effect=[info, image]),
        ):
            runner = DockerRunner(image_id, socket=endpoint, state_directory=directory)
        self.addCleanup(runner._config.cleanup)
        return runner

    def test_timeout_requires_docker_to_confirm_the_container_is_running(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runner = self.new_runner(Path(directory))
            for state, expected in (
                ({"Status": "created", "Running": False}, RunStatus.INFRA_ERROR),
                ({"Status": "exited", "Running": False}, RunStatus.INFRA_ERROR),
                (
                    {"Status": "running", "Running": True, "Error": "daemon error"},
                    RunStatus.INFRA_ERROR,
                ),
                ({"Status": "running", "Running": True, "Error": ""}, RunStatus.TIMEOUT),
            ):
                with (
                    self.subTest(state=state),
                    patch("challenge_lab.runner.subprocess.Popen"),
                    patch(
                        "challenge_lab.runner._collect", return_value=(RunStatus.TIMEOUT, b"", b"")
                    ),
                    patch.object(runner, "_inspect", return_value=state),
                ):
                    result = runner._start("a" * 64, b"", 0, 100, 100, 1)
                    self.assertEqual(result.status, expected)

    def test_late_create_is_reconciled_after_a_controller_restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_directory = Path(directory)
            runner = self.new_runner(state_directory)
            names: list[str] = []
            existing: set[str] = set()

            def control(*args: str, **kwargs) -> subprocess.CompletedProcess:
                match args:
                    case ("container", "create", "--name", name, *_):
                        names.append(name)
                        self.assertTrue((runner._state_directory / (name + ".pending")).is_file())
                        if len(names) == 1:
                            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
                        existing.add(name)
                        return subprocess.CompletedProcess(args, 0, stdout=b"b" * 64)
                    case ("container", "rm", "--force", name):
                        if name in existing:
                            existing.remove(name)
                            return subprocess.CompletedProcess(args, 0, stdout=f"{name}\n".encode())
                        error = f"Error response from daemon: No such container: {name}\n"
                        return subprocess.CompletedProcess(
                            args, 0, stdout=b"", stderr=error.encode()
                        )
                    case _:
                        self.fail(f"unexpected Docker command {args}")

            source = CandidateSource(b"print('hello')")
            resources = ResourceSettings()
            with patch.object(runner, "_control", side_effect=control):
                self.assertEqual(
                    runner.build(source, resources).execution.status, RunStatus.INFRA_ERROR
                )

            name = names[0]
            restarted = self.new_runner(state_directory)
            pending = restarted._state_directory / (name + ".pending")
            self.assertTrue(pending.is_file())
            with (
                patch.object(restarted, "_control", side_effect=control),
                patch.object(
                    restarted, "_start", return_value=Execution(RunStatus.OK, b"artifact")
                ),
            ):
                self.assertEqual(
                    restarted.build(source, resources).execution.status, RunStatus.INFRA_ERROR
                )
                self.assertEqual(names, [name])
                self.assertTrue(pending.is_file())
                existing.add(name)
                self.assertEqual(restarted.build(source, resources).execution.status, RunStatus.OK)
                self.assertEqual(len(names), 2)
                self.assertFalse(existing)
                self.assertEqual(
                    list(restarted._state_directory.iterdir()), [pending.parent / "lock"]
                )
