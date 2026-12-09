"""C++17/20 compilation, isolated Docker/local execution, and ICPC Routing evaluator."""

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from .evaluation import (
    CaseResult,
    CaseStatus,
    Comparison,
    Decision,
    EvaluationResult,
    PairedEvaluation,
    Stage,
)
from .icpc_routing import POINTS_SCALE, RoutingCase, RoutingSuite, score_routing_output
from .runner import CandidateSource, Execution, IsolationUnavailable, RunStatus, _collect

MAX_CPP_BINARY_BYTES = 16 * 1024 * 1024
DEFAULT_TIME_LIMIT_SECONDS = 5.0
DEFAULT_MEMORY_MIB = 256
DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_CONTAINER_NAME_PREFIX = "challenge-lab-cpp-"


@dataclass(frozen=True, slots=True)
class BuiltCppBinary:
    source: CandidateSource
    binary: bytes
    environment_id: str

    @property
    def artifact_hash(self) -> str:
        return sha256(self.binary).hexdigest()


@dataclass(frozen=True, slots=True)
class CppBuildResult:
    execution: Execution
    built: BuiltCppBinary | None = None


class CppRunner(Protocol):
    @property
    def environment_hash(self) -> str: ...

    def compile(
        self, source: CandidateSource, *, timeout_seconds: float = 30.0
    ) -> CppBuildResult: ...

    def run(
        self,
        built: BuiltCppBinary,
        case_input: bytes,
        *,
        timeout_seconds: float = DEFAULT_TIME_LIMIT_SECONDS,
        memory_mib: int = DEFAULT_MEMORY_MIB,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    ) -> Execution: ...


class LocalCppRunner:
    """Host g++ runner for offline tests and explicit --local-cpp runs."""

    def __init__(self, compiler: str | None = None, std: str = "c++20") -> None:
        resolved = compiler or shutil.which("g++")
        if resolved is None:
            raise IsolationUnavailable("g++ compiler not found on PATH")
        self._compiler = resolved
        self._std = std
        version = subprocess.run(
            [self._compiler, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.splitlines()[0]
        self._env_id = f"local-cpp:{self._std}:{version}"
        self._env_hash = sha256(self._env_id.encode("utf-8")).hexdigest()

    @property
    def environment_hash(self) -> str:
        return self._env_hash

    def compile(self, source: CandidateSource, *, timeout_seconds: float = 30.0) -> CppBuildResult:
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="cl-cpp-build-") as tmp:
            root = Path(tmp)
            src_path = root / "solution.cpp"
            bin_path = root / "solution"
            src_path.write_bytes(source.contents)
            try:
                proc = subprocess.run(
                    [
                        self._compiler,
                        "-O2",
                        f"-std={self._std}",
                        "-pipe",
                        str(src_path),
                        "-o",
                        str(bin_path),
                    ],
                    capture_output=True,
                    timeout=timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return CppBuildResult(
                    Execution(RunStatus.TIMEOUT, wall_seconds=time.monotonic() - started)
                )
            elapsed = time.monotonic() - started
            if proc.returncode != 0 or not bin_path.is_file():
                return CppBuildResult(
                    Execution(
                        RunStatus.CRASH,
                        stdout=proc.stdout[:4096],
                        stderr=proc.stderr[:4096],
                        exit_code=proc.returncode,
                        wall_seconds=elapsed,
                    )
                )
            binary = bin_path.read_bytes()
            if len(binary) > MAX_CPP_BINARY_BYTES:
                return CppBuildResult(Execution(RunStatus.OUTPUT_LIMIT, wall_seconds=elapsed))
            return CppBuildResult(
                Execution(RunStatus.OK, exit_code=0, wall_seconds=elapsed),
                BuiltCppBinary(source=source, binary=binary, environment_id=self._env_id),
            )

    def run(
        self,
        built: BuiltCppBinary,
        case_input: bytes,
        *,
        timeout_seconds: float = DEFAULT_TIME_LIMIT_SECONDS,
        memory_mib: int = DEFAULT_MEMORY_MIB,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    ) -> Execution:
        del memory_mib  # Host local runner enforces wall-clock and output limits only.
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="cl-cpp-run-") as tmp:
            bin_path = Path(tmp) / "solution"
            bin_path.write_bytes(built.binary)
            bin_path.chmod(0o700)
            with subprocess.Popen(
                [str(bin_path)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=tmp,
                env={"PATH": os.defpath, "LC_ALL": "C"},
                start_new_session=True,
            ) as proc:
                try:
                    status, stdout, stderr = _collect(
                        proc,
                        case_input,
                        time.monotonic() + timeout_seconds,
                        max_output_bytes,
                        max_output_bytes,
                    )
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
            elapsed = time.monotonic() - started
            if status is RunStatus.OK and proc.returncode != 0:
                status = RunStatus.CRASH
            return Execution(
                status=status,
                stdout=stdout,
                stderr=stderr,
                exit_code=proc.returncode,
                wall_seconds=elapsed,
            )


class DockerCppRunner:
    """Isolated disposable Docker runner enforcing 5s TL and 256 MiB ML for C++ candidates."""

    def __init__(
        self,
        image_id: str,
        *,
        socket: Path = Path("/var/run/docker.sock"),
        executable: Path = Path("/usr/bin/docker"),
        std: str = "c++20",
        cpus: float = 1.25,
    ) -> None:
        if not _IMAGE_ID.fullmatch(image_id):
            raise IsolationUnavailable("DockerCppRunner requires an immutable sha256 image ID")
        if not executable.is_absolute() or not socket.is_absolute():
            raise IsolationUnavailable("Docker executable and socket paths must be absolute")
        try:
            if not stat.S_ISSOCK(socket.stat().st_mode):
                raise IsolationUnavailable("Docker endpoint must be a local Unix socket")
        except OSError as error:
            raise IsolationUnavailable("Docker Unix socket is unavailable") from error
        self._command = [str(executable), "--host", f"unix://{socket}"]
        self.image_id = image_id
        self._std = std
        self._cpus = f"{cpus:.2f}"
        env_meta = {"runner": "docker-cpp-v1", "image_id": image_id, "std": std}
        self._env_hash = sha256(
            json.dumps(env_meta, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    @property
    def environment_hash(self) -> str:
        return self._env_hash

    def _run_container(
        self,
        shell_cmd: str,
        payload: bytes,
        *,
        timeout_seconds: float,
        memory_mib: int,
        stdout_limit: int,
        stderr_limit: int,
    ) -> Execution:
        name = _CONTAINER_NAME_PREFIX + uuid4().hex[:16]
        memory_bytes = str(memory_mib * 1024 * 1024)
        docker_args = [
            *self._command,
            "run",
            "--rm",
            "--name",
            name,
            "--interactive",
            "--network",
            "none",
            "--ipc",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "10001:10001",
            "--cpus",
            self._cpus,
            "--memory",
            memory_bytes,
            "--memory-swap",
            memory_bytes,
            "--pids-limit",
            "64",
            "--tmpfs",
            "/tmp:rw,exec,nosuid,nodev,size=64m",
            "--workdir",
            "/tmp",
            "--entrypoint",
            "/usr/bin/timeout",
            self.image_id,
            "--signal=KILL",
            f"{timeout_seconds:.2f}",
            "/bin/sh",
            "-c",
            shell_cmd,
        ]
        started = time.monotonic()
        try:
            with subprocess.Popen(
                docker_args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd="/",
                env={},
            ) as proc:
                try:
                    status, stdout, stderr = _collect(
                        proc,
                        payload,
                        time.monotonic() + timeout_seconds + 5.0,
                        stdout_limit,
                        stderr_limit,
                    )
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
            elapsed = time.monotonic() - started
            if status is RunStatus.OK:
                if proc.returncode == 124 or proc.returncode == 137:
                    status = RunStatus.TIMEOUT
                elif proc.returncode != 0:
                    status = RunStatus.CRASH
            return Execution(
                status=status,
                stdout=stdout,
                stderr=stderr,
                exit_code=proc.returncode,
                wall_seconds=elapsed,
            )
        finally:
            subprocess.run(
                [*self._command, "rm", "--force", name],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
                check=False,
            )

    def compile(self, source: CandidateSource, *, timeout_seconds: float = 30.0) -> CppBuildResult:
        cmd = (
            f"cat > /tmp/sol.cpp && g++ -O2 -std={self._std} -pipe /tmp/sol.cpp -o /tmp/sol "
            "&& cat /tmp/sol"
        )
        result = self._run_container(
            cmd,
            source.contents,
            timeout_seconds=timeout_seconds,
            memory_mib=768,
            stdout_limit=MAX_CPP_BINARY_BYTES,
            stderr_limit=65536,
        )
        if result.status is not RunStatus.OK or not result.stdout:
            return CppBuildResult(result)
        return CppBuildResult(
            Execution(RunStatus.OK, exit_code=0, wall_seconds=result.wall_seconds),
            BuiltCppBinary(source=source, binary=result.stdout, environment_id=self.image_id),
        )

    def run(
        self,
        built: BuiltCppBinary,
        case_input: bytes,
        *,
        timeout_seconds: float = DEFAULT_TIME_LIMIT_SECONDS,
        memory_mib: int = DEFAULT_MEMORY_MIB,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    ) -> Execution:
        payload = len(built.binary).to_bytes(4, "big") + built.binary + case_input
        return self._run_container(
            "exec /usr/local/bin/run-cpp-payload",
            payload,
            timeout_seconds=timeout_seconds,
            memory_mib=memory_mib,
            stdout_limit=max_output_bytes,
            stderr_limit=max_output_bytes,
        )


class RoutingEvaluator:
    """CandidateEvaluator for Multi-Agent Collaboration Routing (C++17/20)."""

    def __init__(
        self,
        suite: RoutingSuite,
        cpp_runner: CppRunner,
        *,
        time_limit_seconds: float = DEFAULT_TIME_LIMIT_SECONDS,
        memory_mib: int = DEFAULT_MEMORY_MIB,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        max_workers: int = 1,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be >= 1")
        self.suite = suite
        self.cpp_runner = cpp_runner
        self.time_limit_seconds = time_limit_seconds
        self.memory_mib = memory_mib
        self.max_output_bytes = max_output_bytes
        self.max_workers = max_workers
        self._build_cache: dict[str, BuiltCppBinary] = {}
        self._cache_lock = threading.Lock()
        self.last_report: str = ""

    def _compile_cached(self, source: CandidateSource) -> CppBuildResult:
        with self._cache_lock:
            cached = self._build_cache.get(source.source_hash)
        if cached is not None:
            return CppBuildResult(Execution(RunStatus.OK, exit_code=0), cached)
        built_res = self.cpp_runner.compile(source)
        if built_res.built is not None:
            with self._cache_lock:
                self._build_cache[source.source_hash] = built_res.built
        return built_res

    def _failed_eval(
        self, source: CandidateSource, status: CaseStatus, diagnostic: str
    ) -> EvaluationResult:
        cases = tuple(
            CaseResult(
                case_id=case.case_id,
                stage=Stage.DEVELOPMENT,
                repetition=0,
                status=status,
                toy_score=0,
                stdout_hash=sha256(b"").hexdigest(),
                stderr_hash=sha256(diagnostic.encode("utf-8", errors="replace")).hexdigest(),
                wall_seconds=None,
                exit_code=None,
                diagnostic=diagnostic,
            )
            for case in self.suite.cases
        )
        return EvaluationResult(
            source.source_hash,
            None,
            self.suite.manifest_hash,
            self.cpp_runner.environment_hash,
            cases,
        )

    def evaluate_baseline(self, source: CandidateSource) -> EvaluationResult:
        built_res = self._compile_cached(source)
        if built_res.built is None:
            err = built_res.execution.stderr.decode("utf-8", errors="replace")[:512]
            raise ValueError(f"baseline C++ compilation failed: {err}")
        return self._evaluate_built(built_res.built)

    def _run_one_case(self, built: BuiltCppBinary, case: RoutingCase) -> tuple[CaseResult, bool]:
        execution = self.cpp_runner.run(
            built,
            case.raw_input,
            timeout_seconds=self.time_limit_seconds,
            memory_mib=self.memory_mib,
            max_output_bytes=self.max_output_bytes,
        )
        valid = False
        if execution.status is RunStatus.OK:
            scored = score_routing_output(case.instance, execution.stdout)
            if scored.valid:
                valid = True
                status = CaseStatus.OK
                micro = scored.micro_points
                diag = f"pts={scored.points:.4f} cost={scored.cost}/{scored.budget}"
            else:
                status = CaseStatus.INVALID
                micro = 0
                diag = scored.reason or "invalid output"
        else:
            status = CaseStatus(execution.status.value)
            micro = 0
            diag = execution.status.value
        return (
            CaseResult(
                case_id=case.case_id,
                stage=Stage.DEVELOPMENT,
                repetition=0,
                status=status,
                toy_score=micro,
                stdout_hash=sha256(execution.stdout).hexdigest(),
                stderr_hash=sha256(execution.stderr).hexdigest(),
                wall_seconds=execution.wall_seconds,
                exit_code=execution.exit_code,
                diagnostic=diag,
            ),
            valid,
        )

    def _evaluate_built(self, built: BuiltCppBinary) -> EvaluationResult:
        if self.max_workers > 1 and len(self.suite.cases) > 1:
            workers = min(self.max_workers, len(self.suite.cases))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                outcomes = list(pool.map(lambda c: self._run_one_case(built, c), self.suite.cases))
        else:
            outcomes = [self._run_one_case(built, case) for case in self.suite.cases]

        results: list[CaseResult] = []
        valid_count = 0
        total_points = 0.0
        worst_case = ("", float("inf"), "")
        for case_result, is_valid in outcomes:
            results.append(case_result)
            if is_valid:
                valid_count += 1
            pts = (case_result.toy_score or 0) / POINTS_SCALE
            total_points += pts
            if pts < worst_case[1]:
                worst_case = (case_result.case_id, pts, case_result.diagnostic or "")
        self.last_report = (
            f"valid={valid_count}/{len(self.suite.cases)} "
            f"total_points={total_points:.4f} "
            f"worst={worst_case[0]}({worst_case[1]:.2f}:{worst_case[2]})"
        )
        return EvaluationResult(
            built.source.source_hash,
            built.artifact_hash,
            self.suite.manifest_hash,
            self.cpp_runner.environment_hash,
            tuple(results),
        )

    def evaluate_pair(
        self, baseline: CandidateSource, challenger: CandidateSource
    ) -> PairedEvaluation:
        base_build = self._compile_cached(baseline)
        if base_build.built is None:
            base_eval = self._failed_eval(baseline, CaseStatus.INFRA_ERROR, "baseline build failed")
            chal_eval = self._failed_eval(challenger, CaseStatus.INFRA_ERROR, "skipped")
            return PairedEvaluation(
                base_eval,
                chal_eval,
                Comparison(Decision.INCONCLUSIVE, "baseline build failed", (), False),
                0,
            )

        chal_build = self._compile_cached(challenger)
        base_eval = self._evaluate_built(base_build.built)
        if chal_build.built is None:
            err = chal_build.execution.stderr.decode("utf-8", errors="replace")[:300]
            chal_eval = self._failed_eval(challenger, CaseStatus.CRASH, f"compile_error: {err}")
            self.last_report = f"compile_error: {err[:160]}"
            return PairedEvaluation(
                base_eval,
                chal_eval,
                Comparison(Decision.INVALID_CHALLENGER, "C++ compilation failed", (), False),
                0,
            )

        chal_eval = self._evaluate_built(chal_build.built)
        if any(c.status is CaseStatus.INFRA_ERROR for c in base_eval.cases + chal_eval.cases):
            return PairedEvaluation(
                base_eval,
                chal_eval,
                Comparison(Decision.INCONCLUSIVE, "evaluation infrastructure failed", (), False),
                0,
            )
        if not any(c.status is CaseStatus.OK for c in chal_eval.cases):
            return PairedEvaluation(
                base_eval,
                chal_eval,
                Comparison(
                    Decision.INVALID_CHALLENGER, "challenger scored 0 valid tests", (), False
                ),
                0,
            )
        diffs = tuple(
            (after.toy_score or 0) - (before.toy_score or 0)
            for before, after in zip(base_eval.cases, chal_eval.cases, strict=True)
        )
        gain = sum(diffs)
        decision = (
            Decision.IMPROVED if gain > 0 else Decision.REGRESSED if gain < 0 else Decision.TIE
        )
        return PairedEvaluation(
            base_eval,
            chal_eval,
            Comparison(
                decision, f"paired routing points delta={gain / POINTS_SCALE:+.6f}", diffs, False
            ),
            0,
        )
