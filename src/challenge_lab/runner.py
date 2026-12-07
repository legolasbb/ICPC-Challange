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
_CONTAINER_NAME_PREFIX = "challenge-lab-eval-"
_CONTAINER_NAME = re.compile(_CONTAINER_NAME_PREFIX + r"[0-9a-f]{32}")
_LOCK = Lock()
_READY = b"challenge-lab-ready-v1\n"

_BUILD = f"""
import marshal, sys
source = sys.stdin.buffer.read()
sys.stdout.buffer.write({_READY!r})
code = compile(source, '<candidate>', 'exec', dont_inherit=True)
sys.stdout.buffer.write(marshal.dumps(code))
"""
_RUN = f"""
import marshal, sys
length = int.from_bytes(sys.stdin.buffer.read(4), 'big')
code = marshal.loads(sys.stdin.buffer.read(length))
sys.stdout.buffer.write({_READY!r})
exec(code, {{'__name__': '__main__', '__file__': '<candidate>'}})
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
        state_directory: Path | None = None,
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
        daemon_id = info.get("ID")
        if not isinstance(daemon_id, str) or not daemon_id:
            self._config.cleanup()
            raise IsolationUnavailable("Docker must report a stable daemon ID")
        if state_directory is None:
            state_directory = Path.home() / ".local/state/challenge-lab/runner"
        self._state_directory = state_directory.absolute() / sha256(daemon_id.encode()).hexdigest()
        try:
            self._state_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as error:
            self._config.cleanup()
            raise IsolationUnavailable("runner cleanup state directory is unavailable") from error
        self.image_id = image_id
        self.environment = {
            "image_id": image_id,
            "architecture": self.architecture,
            "daemon_architecture": info.get("Architecture"),
            "kernel": info.get("KernelVersion"),
            "docker_version": info.get("ServerVersion"),
            "runner_version": 2,
        }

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
        from fcntl import LOCK_EX, LOCK_NB, flock

        if resources.max_processes < 2 or resources.worker_memory_mib < 6:
            return Execution(RunStatus.INFRA_ERROR)
        try:
            with _LOCK, (self._state_directory / "lock").open("ab") as lock_file:
                flock(lock_file, LOCK_EX | LOCK_NB)
                for marker in self._state_directory.iterdir():
                    if marker.name.startswith(_CONTAINER_NAME_PREFIX) and not self._reconcile(
                        marker
                    ):
                        return Execution(RunStatus.INFRA_ERROR)
                return self._execute_container(program, payload, resources, stdout_limit)
        except OSError:
            return Execution(RunStatus.INFRA_ERROR)

    def _execute_container(
        self, program: str, payload: bytes, resources: ResourceSettings, stdout_limit: int
    ) -> Execution:
        name = _CONTAINER_NAME_PREFIX + uuid4().hex
        marker = self._state_directory / (name + ".pending")
        marker.touch(mode=0o600, exist_ok=False)
        self._sync_state()
        startup_timeout = min(_CONTROL_TIMEOUT, resources.job_timeout_seconds)
        deadline = time.monotonic() + startup_timeout
        result = Execution(RunStatus.INFRA_ERROR)
        try:
            created = self._control(
                "container",
                "create",
                *self._create_options(name, resources),
                self.image_id,
                "--signal=KILL",
                str(resources.job_timeout_seconds + startup_timeout + _CONTROL_TIMEOUT),
                "/usr/local/bin/python3",
                "-P",
                "-S",
                "-s",
                "-B",
                "-u",
                "-c",
                program,
                timeout=startup_timeout,
            )
            if created.returncode == 0:
                container_id = created.stdout.decode("ascii").strip()
                if not _CONTAINER_ID.fullmatch(container_id):
                    raise ValueError("invalid Docker container ID")
                marker = marker.rename(marker.with_suffix(".created"))
                self._sync_state()
                if time.monotonic() < deadline:
                    result = self._start(
                        container_id,
                        payload,
                        deadline,
                        stdout_limit,
                        resources.max_output_bytes,
                        resources.job_timeout_seconds,
                    )
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            if not self._reconcile(marker):
                result = Execution(RunStatus.INFRA_ERROR)
        return result

    def _start(
        self,
        container_id: str,
        payload: bytes,
        deadline: float,
        stdout_limit: int,
        stderr_limit: int,
        work_timeout: float,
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
                    work_timeout=work_timeout,
                )
            finally:
                if process.poll() is None:
                    process.kill()
        elapsed = time.monotonic() - started
        if status in (RunStatus.INFRA_ERROR, RunStatus.OUTPUT_LIMIT):
            return Execution(status, stdout, stderr, wall_seconds=elapsed)
        state = self._inspect("container", "inspect", "--format", "{{json .State}}", container_id)
        if status is RunStatus.TIMEOUT:
            if (
                state.get("Status") != "running"
                or state.get("Running") is not True
                or state.get("Error")
            ):
                status = RunStatus.INFRA_ERROR
            return Execution(status, stdout, stderr, wall_seconds=elapsed)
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

    def _sync_state(self) -> None:
        descriptor = os.open(self._state_directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _reconcile(self, marker: Path) -> bool:
        if not _CONTAINER_NAME.fullmatch(marker.stem) or marker.suffix not in (
            ".pending",
            ".created",
        ):
            return False
        if not self._remove(marker.stem, allow_absent=marker.suffix == ".created"):
            return False
        marker.unlink()
        self._sync_state()
        return True

    def _remove(self, name: str, *, allow_absent: bool) -> bool:
        try:
            removed = self._control("container", "rm", "--force", name)
            if removed.returncode == 0 and removed.stdout == f"{name}\n".encode("ascii"):
                return True
            # Docker can exit successfully when the name is absent. An unacknowledged
            # create can still register after this response or an empty listing.
            if not allow_absent:
                return False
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
    *,
    work_timeout: float | None = None,
) -> tuple[RunStatus, bytes, bytes]:
    """Pump three pipes without buffering excess output or waiting on a blocked writer."""
    stdin, stdout, stderr = process.stdin, process.stdout, process.stderr
    assert stdin is not None and stdout is not None and stderr is not None
    output = {stdout: bytearray(), stderr: bytearray()}
    limits = {stdout: stdout_limit, stderr: stderr_limit}
    pending = memoryview(payload)
    readiness = b"" if work_timeout is None else _READY
    early_stderr_overflow = False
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
                prefix_bytes = len(readiness) if stream is stdout else 0
                read_size = min(65536, available + prefix_bytes + 1)
                if stream is stderr and early_stderr_overflow:
                    read_size = 65536
                chunk = os.read(stream.fileno(), read_size)
                if not chunk:
                    selector.unregister(stream)
                    continue
                if prefix_bytes:
                    prefix = chunk[:prefix_bytes]
                    if not readiness.startswith(prefix):
                        status = RunStatus.INFRA_ERROR
                        break
                    readiness = readiness[len(prefix) :]
                    chunk = chunk[len(prefix) :]
                    if not readiness:
                        assert work_timeout is not None
                        now = time.monotonic()
                        if now >= deadline:
                            status = RunStatus.INFRA_ERROR
                            break
                        deadline = now + work_timeout
                        if early_stderr_overflow:
                            status = RunStatus.OUTPUT_LIMIT
                            break
                buffer.extend(chunk[:available])
                if len(chunk) > available:
                    if readiness:
                        # Drain without storing excess while Docker delivers readiness on stdout.
                        early_stderr_overflow = True
                    else:
                        status = RunStatus.OUTPUT_LIMIT
                        break
        if status is RunStatus.OK:
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                status = RunStatus.TIMEOUT
    if readiness:
        status = RunStatus.INFRA_ERROR
    return status, bytes(output[stdout]), bytes(output[stderr])
