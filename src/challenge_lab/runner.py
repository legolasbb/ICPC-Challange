"""Compile and execute Python candidates in disposable local Docker containers."""

import json
import os
import re
import selectors
import stat
import subprocess
import time
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4

from ._wire import require_hash
from .config import ResourceSettings

MAX_SOURCE_BYTES = 64 * 1024
MAX_ARTIFACT_BYTES = 1024 * 1024
MAX_INPUT_BYTES = 64 * 1024
_CONTROL_TIMEOUT = 10
_LABEL = "challenge-lab.runner=v1"
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_LOCK = Lock()

_BUILD = """
import marshal, sys
code = compile(sys.stdin.buffer.read(), '<candidate>', 'exec', dont_inherit=True)
sys.stdout.buffer.write(marshal.dumps(code))
"""
_RUN = """
import marshal, sys
length = int.from_bytes(sys.stdin.buffer.read(4), 'big')
code = marshal.loads(sys.stdin.buffer.read(length))
exec(code, {'__name__': '__main__', '__file__': '<candidate>'})
"""


class RunStatus(StrEnum):
    OK = "ok"
    TIMEOUT = "timeout"
    OOM = "oom"
    CRASH = "crash"
    OUTPUT_LIMIT = "output_limit"
    INFRA_ERROR = "infra_error"


@dataclass(frozen=True, slots=True)
class Execution:
    status: RunStatus
    stdout: bytes = b""
    stderr: bytes = b""
    exit_code: int | None = None
    wall_seconds: float | None = None


class IsolationUnavailable(RuntimeError):
    """The configured daemon or image cannot provide the required sandbox."""


@dataclass(frozen=True, slots=True)
class CandidateSource:
    contents: bytes
    parent_hash: str | None = None

    def __post_init__(self) -> None:
        if type(self.contents) is not bytes or not 1 <= len(self.contents) <= MAX_SOURCE_BYTES:
            raise ValueError(f"candidate must be one Python source of 1–{MAX_SOURCE_BYTES} bytes")
        if self.parent_hash is not None:
            require_hash(self.parent_hash, "parent hash")

    @property
    def source_hash(self) -> str:
        return sha256(self.contents).hexdigest()


@dataclass(frozen=True, slots=True)
class BuiltCandidate:
    source: CandidateSource
    artifact: bytes
    image_id: str

    def __post_init__(self) -> None:
        if type(self.artifact) is not bytes or not 1 <= len(self.artifact) <= MAX_ARTIFACT_BYTES:
            raise ValueError("invalid build artifact size or type")
        if not _IMAGE_ID.fullmatch(self.image_id):
            raise ValueError("build artifact requires an immutable image ID")

    @property
    def artifact_hash(self) -> str:
        return sha256(self.artifact).hexdigest()


@dataclass(frozen=True, slots=True)
class BuildResult:
    execution: Execution
    candidate: BuiltCandidate | None = None


class DockerRunner:
    """Trusted caller supplies the executable, local socket and approved immutable image ID."""

    def __init__(
        self,
        image_id: str,
        *,
        socket: Path = Path("/var/run/docker.sock"),
        executable: Path = Path("/usr/bin/docker"),
    ) -> None:
        if not _IMAGE_ID.fullmatch(image_id):
            raise IsolationUnavailable("runner requires an approved Docker image ID, not a tag")
        if not executable.is_absolute() or not socket.is_absolute():
            raise IsolationUnavailable("Docker executable and socket paths must be absolute")
        try:
            if not stat.S_ISSOCK(socket.stat().st_mode):
                raise IsolationUnavailable("Docker endpoint must be a local Unix socket")
        except OSError as error:
            raise IsolationUnavailable("Docker Unix socket is unavailable") from error

        self._config = TemporaryDirectory(prefix="challenge-lab-docker-")
        self._command = [
            str(executable),
            "--config",
            self._config.name,
            "--host",
            f"unix://{socket}",
        ]
        try:
            info = self._inspect("info", "--format", "{{json .}}")
            image = self._inspect("image", "inspect", "--format", "{{json .}}", image_id)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            self._config.cleanup()
            raise IsolationUnavailable("cannot inspect Docker runner isolation") from error
        security = info.get("SecurityOptions") or []
        limits = ("CpuCfsQuota", "MemoryLimit", "SwapLimit", "PidsLimit")
        if (
            info.get("OSType") != "linux"
            or not all(info.get(limit) is True for limit in limits)
            or "name=seccomp,profile=builtin" not in security
        ):
            self._config.cleanup()
            raise IsolationUnavailable(
                "Docker must enforce CPU, memory, swap, PID and seccomp limits"
            )
        config = image.get("Config") or {}
        self.architecture = image.get("Architecture")
        if (
            image.get("Id") != image_id
            or image.get("Os") != "linux"
            or config.get("Volumes")
            or self.architecture not in {"amd64", "arm64"}
        ):
            self._config.cleanup()
            raise IsolationUnavailable(
                "runner image must be an approved Linux image without volumes"
            )
        self.image_id = image_id
        self.environment = {
            "image_id": image_id,
            "architecture": self.architecture,
            "daemon_architecture": info.get("Architecture"),
            "kernel": info.get("KernelVersion"),
            "docker_version": info.get("ServerVersion"),
            "runner_version": 1,
        }
        self._healthy = True

    def build(self, source: CandidateSource, resources: ResourceSettings) -> BuildResult:
        result = self._execute(_BUILD, source.contents, resources, MAX_ARTIFACT_BYTES)
        if result.status is not RunStatus.OK:
            return BuildResult(result)
        if not result.stdout:
            return BuildResult(Execution(RunStatus.INFRA_ERROR))
        return BuildResult(result, BuiltCandidate(source, result.stdout, self.image_id))

    def run(
        self, candidate: BuiltCandidate, case_input: bytes, resources: ResourceSettings
    ) -> Execution:
        if candidate.image_id != self.image_id or len(case_input) > MAX_INPUT_BYTES:
            return Execution(RunStatus.INFRA_ERROR)
        payload = len(candidate.artifact).to_bytes(4, "big") + candidate.artifact + case_input
        return self._execute(_RUN, payload, resources, resources.max_output_bytes)

    def _control(
        self, *args: str, timeout: float = _CONTROL_TIMEOUT
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [*self._command, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            cwd="/",
            env={},
        )

    def _inspect(self, *args: str) -> dict:
        result = self._control(*args)
        result.check_returncode()
        values = json.loads(result.stdout)
        if not isinstance(values, dict):
            raise ValueError("unexpected Docker response")
        return values

    def _create_options(self, name: str, resources: ResourceSettings) -> list[str]:
        memory = str(resources.worker_memory_mib * 1024 * 1024)
        return [
            "--name",
            name,
            "--label",
            _LABEL,
            "--pull",
            "never",
            "--interactive",
            "--network",
            "none",
            "--ipc",
            "none",
            "--cgroupns",
            "private",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "10001:10001",
            "--log-driver",
            "none",
            "--restart",
            "no",
            "--cpus",
            f"{resources.worker_cpu_millicores / 1000:.3f}",
            "--memory",
            memory,
            "--memory-swap",
            memory,
            "--pids-limit",
            str(resources.max_processes),
            "--ulimit",
            "nofile=64:64",
            "--ulimit",
            "core=0:0",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=16m,nr_inodes=1024,mode=1777",
            "--workdir",
            "/tmp",
            "--env",
            "HOME=/tmp",
            "--env",
            "PYTHONHASHSEED=0",
            "--env",
            "TZ=UTC",
            "--entrypoint",
            "/usr/bin/timeout",
        ]

    def _execute(
        self, program: str, payload: bytes, resources: ResourceSettings, stdout_limit: int
    ) -> Execution:
        with _LOCK:
            if not self._healthy or resources.max_processes < 2 or resources.worker_memory_mib < 6:
                return Execution(RunStatus.INFRA_ERROR)
            name = "challenge-lab-eval-" + uuid4().hex
            deadline = time.monotonic() + resources.job_timeout_seconds
            result = Execution(RunStatus.INFRA_ERROR)
            try:
                created = self._control(
                    "container",
                    "create",
                    *self._create_options(name, resources),
                    self.image_id,
                    "--signal=KILL",
                    str(resources.job_timeout_seconds + _CONTROL_TIMEOUT),
                    "/usr/local/bin/python3",
                    "-P",
                    "-S",
                    "-s",
                    "-B",
                    "-u",
                    "-c",
                    program,
                    timeout=min(_CONTROL_TIMEOUT, resources.job_timeout_seconds),
                )
                if created.returncode == 0:
                    container_id = created.stdout.decode("ascii").strip()
                    if not _CONTAINER_ID.fullmatch(container_id):
                        raise ValueError("invalid Docker container ID")
                    if time.monotonic() < deadline:
                        result = self._start(
                            container_id,
                            payload,
                            deadline,
                            stdout_limit,
                            resources.max_output_bytes,
                        )
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            finally:
                # Create can be interrupted before its response supplies the ID.
                if not self._remove(name):
                    self._healthy = False
                    result = Execution(RunStatus.INFRA_ERROR)
            return result

    def _start(
        self,
        container_id: str,
        payload: bytes,
        deadline: float,
        stdout_limit: int,
        stderr_limit: int,
    ) -> Execution:
        started = time.monotonic()
        with subprocess.Popen(
            [*self._command, "container", "start", "--attach", "--interactive", container_id],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd="/",
            env={},
        ) as process:
            try:
                status, stdout, stderr = _collect(
                    process,
                    payload,
                    deadline,
                    stdout_limit,
                    stderr_limit,
                )
            finally:
                if process.poll() is None:
                    process.kill()
        elapsed = time.monotonic() - started
        if status is not RunStatus.OK:
            return Execution(status, stdout, stderr, wall_seconds=elapsed)
        state = self._inspect("container", "inspect", "--format", "{{json .State}}", container_id)
        exit_code = state.get("ExitCode")
        if state.get("Status") != "exited" or state.get("Error") or type(exit_code) is not int:
            status = RunStatus.INFRA_ERROR
        elif state.get("OOMKilled"):
            status = RunStatus.OOM
        elif exit_code != 0:
            status = RunStatus.CRASH
        elif process.returncode != 0:
            status = RunStatus.INFRA_ERROR
        return Execution(status, stdout, stderr, exit_code, elapsed)

    def _remove(self, name: str) -> bool:
        try:
            removed = self._control("container", "rm", "--force", name)
            if removed.returncode == 0:
                return True
            found = self._control(
                "container", "ls", "--all", "--quiet", "--filter", f"name=^/{name}$"
            )
            return found.returncode == 0 and not found.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return False


def _collect(
    process: subprocess.Popen,
    payload: bytes,
    deadline: float,
    stdout_limit: int,
    stderr_limit: int,
) -> tuple[RunStatus, bytes, bytes]:
    """Pump three pipes without buffering excess output or waiting on a blocked writer."""
    stdin, stdout, stderr = process.stdin, process.stdout, process.stderr
    assert stdin is not None and stdout is not None and stderr is not None
    output = {stdout: bytearray(), stderr: bytearray()}
    limits = {stdout: stdout_limit, stderr: stderr_limit}
    pending = memoryview(payload)
    status = RunStatus.OK
    with selectors.DefaultSelector() as selector:
        for stream in (stdout, stderr):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ)
        os.set_blocking(stdin.fileno(), False)
        if pending:
            selector.register(stdin, selectors.EVENT_WRITE)
        else:
            stdin.close()

        while selector.get_map() and status is RunStatus.OK:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                status = RunStatus.TIMEOUT
                break
            for key, event in selector.select(remaining):
                stream = key.fileobj
                if event == selectors.EVENT_WRITE:
                    try:
                        pending = pending[os.write(stdin.fileno(), pending[:65536]) :]
                    except BrokenPipeError:
                        pending = pending[:0]
                    if not pending:
                        selector.unregister(stdin)
                        stdin.close()
                    continue

                buffer = output[stream]
                available = limits[stream] - len(buffer)
                chunk = os.read(stream.fileno(), min(65536, available + 1))
                if not chunk:
                    selector.unregister(stream)
                else:
                    buffer.extend(chunk[:available])
                    if len(chunk) > available:
                        status = RunStatus.OUTPUT_LIMIT
                        break
        if status is RunStatus.OK:
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                status = RunStatus.TIMEOUT
    return status, bytes(output[stdout]), bytes(output[stderr])
