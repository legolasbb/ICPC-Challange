"""Account-bound Antigravity CLI adapter with an explicit worker preflight."""

import json
import math
import os
import re
import selectors
import signal
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import monotonic

from ._wire import (
    ContractError,
    check_fields,
    load_json,
    require_identifier,
    require_integer,
    require_text,
)
from .clock import Clock
from .contracts import CampaignMode, JobPacket, JobResult, ResultStatus, Role
from .provider_budget import (
    BudgetBlocked,
    BudgetReason,
    PendingCall,
    ProviderBudget,
    UsageSnapshot,
    parse_usage,
)

_MODEL_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
_REQUIRED_FLAGS = {
    "--print",
    "--model",
    "--output-format",
    "--mode",
    "--sandbox",
    "--print-timeout",
    "--json-schema",
}
_SESSION_ENV = (
    "HOME",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_RUNTIME_DIR",
    "XDG_STATE_HOME",
)
_PROVIDER_MODES = {CampaignMode.MANUAL, CampaignMode.SUPERVISED, CampaignMode.AUTONOMOUS}


class Status(StrEnum):
    SUCCESS = "success"
    MODE_BLOCKED = "mode_blocked"
    DEADLINE = "deadline"
    PREFLIGHT_REQUIRED = "preflight_required"
    MODEL_UNAVAILABLE = "model_unavailable"
    INVALID_JOB = "invalid_job"
    MALFORMED = "malformed_response"
    TOOL_DENIED = "tool_denied"
    THROTTLED = "throttled"
    AUTH_REQUIRED = "auth_required"
    ENTITLEMENT = "entitlement"
    TIMEOUT = "timeout"
    CRASH = "crash"
    LAUNCH_FAILURE = "launch_failure"
    OUTPUT_LIMIT = "output_limit"


@dataclass(frozen=True, slots=True)
class ModelBinding:
    model: str
    pool: str
    effort: str | None = None

    def __post_init__(self) -> None:
        if _MODEL_ID.fullmatch(self.model) is None:
            raise ValueError("model must be an exact CLI model ID")
        require_identifier(self.pool, "pool")
        if self.effort is not None:
            require_text(self.effort, "effort", 64)


@dataclass(frozen=True, slots=True)
class Attempt:
    status: Status | BudgetReason
    result: JobResult
    model: str | None = None
    effort: str | None = None
    conversation_id: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    observed_at: datetime | None = None
    duration_seconds: float | None = None
    exit_code: int | None = None
    redacted_stderr: str = ""
    result_hash: str | None = None
    resets_at: datetime | None = None
    reconciliation_required: bool = False


class PreflightError(ValueError):
    """The executable, workspace or account has yet to pass a required check."""


@dataclass(frozen=True, slots=True)
class _ProcessResult:
    stdout: bytes
    stderr: bytes
    elapsed: float
    returncode: int | None
    failure: Status | None = None


def redact(output: str) -> str:
    """Remove credential-shaped text and control characters from diagnostics."""
    output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    output = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", output)
    output = re.sub(
        r"(?i)\b(authorization|proxy-authorization)\s*[:=]\s*[^\r\n]+",
        r"\1: [redacted]",
        output,
    )
    output = re.sub(r"(?i)\b(bearer|basic)\s+[a-z0-9._~+/-]+=*", r"\1 [redacted]", output)
    output = re.sub(
        r"""(?ix)
        (["']?\b(?:
            access[_ -]?token|refresh[_ -]?token|id[_ -]?token|oauth[_ -]?token|
            (?:authorization|auth|oauth)[_ -]?code|(?:[a-z]+[_ -])?api[_ -]?key|
            client[_ -]?secret|password|(?:set-)?cookie
        )\b["']?)
        \s*[:=]\s*
        (?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;&}]+)
        """,
        r"\1=[redacted]",
        output,
    )
    output = re.sub(r"(?i)([?&](?:code|key|token|secret|state)=)[^&\s]+", r"\1[redacted]", output)
    output = re.sub(
        r"\b(?:ya29\.[\w.-]+|AIza[\w-]{25,}|1//[\w-]{15,}|4/[\w-]{10,})\b", "[redacted]", output
    )
    return re.sub(r"\b[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}\b", "[redacted]", output)


class AntigravityWorker:
    """Bounded subprocess worker. The caller supplies its reviewed executable and workspace."""

    def __init__(
        self,
        command: tuple[str, ...],
        workspace: Path,
        clock: Clock,
        *,
        timeout_seconds: int = 120,
        max_output_bytes: int = 65536,
    ) -> None:
        if not command or not Path(command[0]).is_absolute():
            raise ValueError("worker command must start with an absolute executable path")
        if not workspace.is_absolute() or not workspace.is_dir():
            raise ValueError("worker workspace must be an existing absolute directory")
        require_integer(timeout_seconds, "timeout_seconds", 1, 3600)
        require_integer(max_output_bytes, "max_output_bytes", 1024, 1048576)
        self._command = command
        self._workspace = workspace
        self._clock = clock
        self._timeout_seconds = timeout_seconds
        self._max_output_bytes = max_output_bytes
        self._environment = {name: os.environ[name] for name in _SESSION_ENV if name in os.environ}
        self._environment.update(PATH="/usr/local/bin:/usr/bin:/bin", LANG="C.UTF-8")
        self._models: frozenset[str] | None = None
        self._settings: Path | None = None

    def verify_binary(self, version: str) -> None:
        require_text(version, "version", 256)
        if self._local_text(("--version",)).strip() != version:
            raise PreflightError("installed Antigravity version does not match the pinned version")
        help_text = self._local_text(("--help",))
        options = set(re.findall(r"(?<![\w-])--[a-z][a-z0-9-]*\b", help_text))
        missing = _REQUIRED_FLAGS - options
        if missing:
            raise PreflightError(f"installed help lacks {', '.join(sorted(missing))}")

    def preflight(
        self,
        *,
        version: str,
        settings: Path,
        tool_policy_verified: bool,
    ) -> frozenset[str]:
        self._models = None
        self._settings = None
        if tool_policy_verified is not True:
            raise PreflightError("verify the worker's deny policy and sandbox first")
        self._verify_settings(settings)
        self.verify_binary(version)
        models = self.discover_models()
        self._settings = settings
        self._models = models
        return models

    @staticmethod
    def _verify_settings(settings: Path) -> None:
        if not settings.is_absolute() or not settings.is_file():
            raise PreflightError("supply the absolute path to the verified worker settings")
        try:
            with settings.open("rb") as file:
                values = load_json(file.read(65537))
        except (OSError, ValueError) as error:
            raise PreflightError("worker settings could not be verified") from error
        if not isinstance(values, dict) or values.get("useG1Credits") is not False:
            raise PreflightError("worker settings must explicitly disable extra credits")

    def discover_models(self) -> frozenset[str]:
        """Accept only exact model IDs reported by the pinned executable."""
        output = self._local_text(("models",))
        models = set()
        for row in output.splitlines():
            row = row.strip()
            if not row or row == "Available models:":
                continue
            if _MODEL_ID.fullmatch(row) is None:
                raise PreflightError("installed model catalogue format is unsupported")
            models.add(row)
        if not models:
            raise PreflightError("installed executable reported no supported model IDs")
        return frozenset(models)

    def supports(self, model: str) -> bool:
        return self._models is not None and model in self._models

    @property
    def ready(self) -> bool:
        return self._models is not None

    def _local_text(self, args: tuple[str, ...]) -> str:
        result = self._execute(args, min(self._timeout_seconds, 10))
        if result.failure or result.returncode != 0:
            raise PreflightError(f"Antigravity {args[0]} check failed")
        try:
            return result.stdout.decode("utf-8", errors="strict")
        except UnicodeDecodeError as error:
            raise PreflightError(f"Antigravity {args[0]} returned invalid text") from error

    def _usage(self) -> UsageSnapshot:
        if self._settings is None:
            raise PreflightError("verify the worker before observing quota")
        self._verify_settings(self._settings)
        result = self._execute(("--print", "/usage"), self._timeout_seconds)
        observed_at = self._clock.now()
        output = redact(result.stdout.decode("utf-8", errors="replace"))
        if result.failure is not None or result.returncode != 0:
            return UsageSnapshot(observed_at, {}, output)
        return parse_usage(output, observed_at)

    def _infer(self, job: JobPacket, binding: ModelBinding) -> Attempt:
        if self._settings is None:
            return _blocked(job, Status.PREFLIGHT_REQUIRED, binding)
        try:
            self._verify_settings(self._settings)
        except PreflightError:
            return _blocked(job, Status.PREFLIGHT_REQUIRED, binding)
        if not self.supports(binding.model):
            return _blocked(job, Status.MODEL_UNAVAILABLE, binding)
        try:
            packet = job.to_json().decode("utf-8")
        except ContractError:
            return _blocked(job, Status.INVALID_JOB, binding)
        prompt = (
            "Return a single JSON object matching the supplied result schema and job packet. "
            "Return data only. Do not use tools, access files, or run commands.\n" + packet
        )
        remaining = (job.deadline - self._clock.now()).total_seconds()
        if remaining <= 0:
            return _blocked(job, Status.DEADLINE, binding)
        timeout = min(self._timeout_seconds, remaining)
        result = self._execute(
            (
                "--print",
                prompt,
                "--model",
                binding.model,
                "--output-format",
                "json",
                "--mode=default",
                "--sandbox",
                "--print-timeout",
                f"{max(1, math.ceil(timeout))}s",
                "--json-schema",
                _RESULT_SCHEMA,
            ),
            timeout,
        )
        return _interpret(job, binding, result, self._clock.now())

    def _execute(self, args: tuple[str, ...], timeout: float) -> _ProcessResult:
        start = monotonic()
        try:
            process = subprocess.Popen(
                (*self._command, *args),
                cwd=self._workspace,
                env=self._environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError:
            return _ProcessResult(b"", b"", monotonic() - start, None, Status.LAUNCH_FAILURE)

        buffers = (bytearray(), bytearray())
        failure = None
        try:
            with selectors.DefaultSelector() as selector:
                assert process.stdout is not None and process.stderr is not None
                selector.register(process.stdout, selectors.EVENT_READ, buffers[0])
                selector.register(process.stderr, selectors.EVENT_READ, buffers[1])
                while selector.get_map() and failure is None:
                    remaining = start + timeout - monotonic()
                    if remaining <= 0:
                        failure = Status.TIMEOUT
                        break
                    for key, _ in selector.select(remaining):
                        buffer = key.data
                        chunk = os.read(key.fd, min(8192, self._max_output_bytes - len(buffer) + 1))
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        available = self._max_output_bytes - len(buffer)
                        buffer.extend(chunk[:available])
                        if len(chunk) > available:
                            failure = Status.OUTPUT_LIMIT
                            break
            if failure is None:
                try:
                    process.wait(timeout=max(0.0, start + timeout - monotonic()))
                except subprocess.TimeoutExpired:
                    failure = Status.TIMEOUT
        finally:
            # Descendants can outlive the parent or keep its capture pipes open.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            assert process.stdout is not None and process.stderr is not None
            process.stdout.close()
            process.stderr.close()
        return _ProcessResult(
            bytes(buffers[0]), bytes(buffers[1]), monotonic() - start, process.returncode, failure
        )


class AntigravityProvider:
    """Provider implementation with account preflight and controller-owned call accounting."""

    def __init__(
        self,
        worker: AntigravityWorker,
        budget: ProviderBudget,
        clock: Clock,
        mode: Callable[[], CampaignMode],
        models: Mapping[Role, ModelBinding],
        record_attempt: Callable[[Attempt], None],
    ) -> None:
        self._worker = worker
        self._budget = budget
        self._clock = clock
        self._mode = mode
        self._models = dict(models)
        self._record_attempt = record_attempt
        self._dispatch = Lock()

    def refresh_usage(self) -> UsageSnapshot:
        with self._dispatch:
            if self._mode() not in _PROVIDER_MODES:
                raise PreflightError("the current campaign mode blocks provider observations")
            if self._budget.state.pending is not None:
                raise PreflightError("reconcile the current request before observing quota")
            if self._budget.state.auth_required:
                raise PreflightError("verify authentication before observing quota")
            snapshot = self._worker._usage()
            self._budget.observe(snapshot)
            return snapshot

    def run(self, job: JobPacket) -> JobResult:
        return self.run_attempt(job).result

    def run_attempt(self, job: JobPacket, *, reserve_approved: bool = False) -> Attempt:
        with self._dispatch:
            return self._run_attempt(job, reserve_approved=reserve_approved)

    def _run_attempt(self, job: JobPacket, *, reserve_approved: bool) -> Attempt:
        if self._mode() not in _PROVIDER_MODES:
            return _blocked(job, Status.MODE_BLOCKED)
        now = self._clock.now()
        if now >= job.deadline:
            return _blocked(job, Status.DEADLINE)
        if not self._worker.ready:
            return _blocked(job, Status.PREFLIGHT_REQUIRED)
        binding = self._models.get(job.role)
        if binding is None or not self._worker.supports(binding.model):
            return _blocked(job, Status.MODEL_UNAVAILABLE, binding)
        try:
            self._budget.reserve(
                PendingCall(job.job_id, binding.pool, binding.model, now),
                reserve_approved=reserve_approved,
            )
        except BudgetBlocked as error:
            return _blocked(job, error.reason, binding)

        if self._mode() not in _PROVIDER_MODES:
            attempt = _blocked(job, Status.MODE_BLOCKED, binding)
        else:
            attempt = self._worker._infer(job, binding)
        self._record_attempt(attempt)
        if attempt.exit_code is None and not attempt.reconciliation_required:
            self._budget.abort(job.job_id)
        elif not attempt.reconciliation_required:
            reason = {
                Status.THROTTLED: BudgetReason.COOLDOWN,
                Status.AUTH_REQUIRED: BudgetReason.AUTH_REQUIRED,
                Status.ENTITLEMENT: BudgetReason.ENTITLEMENT,
            }.get(attempt.status)
            self._budget.settle(job.job_id, reason=reason, resets_at=attempt.resets_at)
        return attempt


def _blocked(
    job: JobPacket,
    status: Status | BudgetReason,
    binding: ModelBinding | None = None,
    **details,
) -> Attempt:
    result = JobResult(
        job_id=job.job_id,
        parent_hash=job.parent_hash,
        status=ResultStatus.BLOCKED,
        summary=f"Provider stopped with {status.value}.",
    )
    return Attempt(
        status,
        result,
        model=binding.model if binding is not None else None,
        effort=binding.effort if binding is not None else None,
        **details,
    )


_ERROR_CODES = {
    "AUTH_REQUIRED": Status.AUTH_REQUIRED,
    "UNAUTHENTICATED": Status.AUTH_REQUIRED,
    "MODEL_NOT_ENTITLED": Status.ENTITLEMENT,
    "MODEL_NOT_FOUND": Status.ENTITLEMENT,
    "RATE_LIMITED": Status.THROTTLED,
    "RESOURCE_EXHAUSTED": Status.THROTTLED,
    "TOOL_DENIED": Status.TOOL_DENIED,
    "TOOL_PERMISSION_DENIED": Status.TOOL_DENIED,
}
_DIAGNOSTIC_CODES = re.compile(
    r"(?im)^\s*(?:error:\s*)?(AUTH_REQUIRED|UNAUTHENTICATED|MODEL_NOT_ENTITLED|MODEL_NOT_FOUND"
    r"|RATE_LIMITED|RESOURCE_EXHAUSTED|TOOL_DENIED|TOOL_PERMISSION_DENIED)\b"
)
_AMBIGUOUS = {Status.CRASH, Status.MALFORMED, Status.TIMEOUT, Status.OUTPUT_LIMIT}


def _interpret(
    job: JobPacket,
    binding: ModelBinding,
    process: _ProcessResult,
    observed_at: datetime,
) -> Attempt:
    stderr = redact(process.stderr.decode("utf-8", errors="replace"))
    details = {
        "observed_at": observed_at,
        "duration_seconds": process.elapsed,
        "exit_code": process.returncode,
        "redacted_stderr": stderr,
    }
    if process.failure is not None or (process.returncode is not None and process.returncode < 0):
        status = process.failure or Status.CRASH
        return _blocked(
            job, status, binding, reconciliation_required=status in _AMBIGUOUS, **details
        )

    diagnostics = [_ERROR_CODES[code.upper()] for code in _DIAGNOSTIC_CODES.findall(stderr)]
    if Status.TOOL_DENIED in diagnostics:
        return _blocked(job, Status.TOOL_DENIED, binding, **details)

    try:
        envelope = check_fields(
            load_json(process.stdout),
            {"status"},
            {"response", "model", "conversation_id", "usage", "error", "tool_calls"},
        )
        error = envelope.get("error")
        if error is not None:
            error = check_fields(error, {"code"}, {"message", "resets_at"})
            if isinstance(error["code"], str) and error["code"] in _ERROR_CODES:
                status = _ERROR_CODES[error["code"]]
                if status is Status.TOOL_DENIED or envelope["status"] != "SUCCESS":
                    return _blocked(
                        job,
                        status,
                        binding,
                        resets_at=_read_reset(error.get("resets_at"), observed_at),
                        **details,
                    )
        if isinstance(envelope.get("tool_calls"), list) and envelope["tool_calls"]:
            return _blocked(job, Status.TOOL_DENIED, binding, **details)
        if envelope.get("tool_calls") != []:
            raise ValueError("invalid tool call evidence")
        if process.returncode != 0 or envelope["status"] != "SUCCESS" or error is not None:
            raise ValueError("unsuccessful provider envelope")
        if envelope["model"] != binding.model:
            return _blocked(job, Status.ENTITLEMENT, binding, **details)
        response = envelope["response"]
        result = JobResult.from_json(
            response if isinstance(response, str) else json.dumps(response), job
        )
        conversation_id = envelope.get("conversation_id")
        if conversation_id is not None:
            require_identifier(conversation_id, "conversation_id")
        tokens = check_fields(envelope.get("usage", {}), set(), {"input_tokens", "output_tokens"})
        for name, value in tokens.items():
            require_integer(value, name, 0, 2**53 - 1)
        result_hash = sha256(result.to_json()).hexdigest()
    except (ValueError, KeyError, TypeError, RecursionError):
        if diagnostics and process.returncode != 0:
            return _blocked(job, diagnostics[0], binding, **details)
        status = Status.MALFORMED if process.returncode == 0 else Status.CRASH
        return _blocked(job, status, binding, reconciliation_required=True, **details)

    return Attempt(
        Status.SUCCESS,
        result,
        model=binding.model,
        effort=binding.effort,
        conversation_id=conversation_id,
        input_tokens=tokens.get("input_tokens"),
        output_tokens=tokens.get("output_tokens"),
        result_hash=result_hash,
        **details,
    )


def _read_reset(value: object, observed_at: datetime) -> datetime | None:
    if (
        not isinstance(value, str)
        or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value) is None
    ):
        return None
    try:
        reset = datetime.fromisoformat(value)
    except ValueError:
        return None
    return reset if reset > observed_at else None


_PATHS = {"type": "array", "items": {"type": "string"}, "maxItems": 64, "uniqueItems": True}
_FOLLOW_UP = [
    {
        "type": "object",
        "properties": {
            "action": {"const": action},
            label: {"type": "string", "maxLength": 2048},
            paths: _PATHS,
            "max_calls": {"type": "integer", "minimum": 1, "maximum": 64},
            **extra,
        },
        "required": ["action", label, paths, "max_calls", *extra],
        "additionalProperties": False,
    }
    for action, label, paths, extra in (
        ("request_analyst", "question", "trial_ids", {}),
        ("request_hydrogen", "task", "allowed_paths", {"check": {"type": "string"}}),
    )
]
_RESULT_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "version": {"const": 1},
            "job_id": {"type": "string"},
            "parent_hash": {"type": "string"},
            "status": {"enum": [status.value for status in ResultStatus]},
            "summary": {"type": "string", "maxLength": 4096},
            "evidence_hashes": _PATHS,
            "uncertainties": _PATHS,
            "artifact_paths": _PATHS,
            "follow_up": {"oneOf": [*_FOLLOW_UP, {"type": "null"}]},
        },
        "required": ["version", "job_id", "parent_hash", "status", "summary"],
        "additionalProperties": False,
    },
    separators=(",", ":"),
)
