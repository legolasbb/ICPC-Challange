"""Account-bound Antigravity CLI (v1.5.25) adapter with ToS-compliant subagent delegation."""

import asyncio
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
from functools import partial
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import monotonic

from ._wire import (
    MAX_MESSAGE_BYTES,
    ContractError,
    check_fields,
    load_json,
    require_identifier,
    require_integer,
    require_text,
)
from .clock import Clock
from .contracts import (
    MAX_SUMMARY_TEXT_CHARS,
    CampaignMode,
    JobPacket,
    JobResult,
    ResultStatus,
    Role,
)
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
    "--settings",
    "--effort",
    "--disable-slash-commands",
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


class AgentMode(StrEnum):
    ACCEPT_EDITS = "accept-edits"
    PLAN = "plan"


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


def _default_agent_mode(role: Role) -> AgentMode:
    if role in {Role.IMPLEMENTER, Role.SENIOR}:
        return AgentMode.ACCEPT_EDITS
    return AgentMode.PLAN


class AntigravityWorker:
    """Bounded subprocess worker delegating coding/planning tasks to unmodified `agy`."""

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
        help_text = self._local_text(("--help",), include_stderr=True)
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
        """Extract exact CLI model IDs from `agy models`, tolerating headers/markers/notes."""
        output = self._local_text(("models",))
        models = set()
        for raw_row in output.splitlines():
            row = raw_row.strip()
            if not row or row.endswith(":") or set(row) <= {"-", "=", "─", " "}:
                continue
            cleaned = re.sub(r"^(?:[*•>+-]|\[[^\]]*\])\s*", "", row).strip()
            if not cleaned:
                continue
            token = cleaned.split()[0].strip(",()")
            if _MODEL_ID.fullmatch(token) is None:
                continue
            # Require at least one letter so bare numbers or separator tokens are skipped.
            if not any("a" <= ch <= "z" for ch in token):
                continue
            models.add(token)
        if not models:
            raise PreflightError("installed executable reported no supported model IDs")
        return frozenset(models)

    def supports(self, model: str) -> bool:
        return self._models is not None and model in self._models

    @property
    def ready(self) -> bool:
        return self._models is not None

    def _local_text(self, args: tuple[str, ...], *, include_stderr: bool = False) -> str:
        result = self._execute(args, min(self._timeout_seconds, 30))
        if result.failure or result.returncode != 0:
            raise PreflightError(f"Antigravity {args[0]} check failed")
        try:
            text = result.stdout.decode("utf-8", errors="strict")
            if include_stderr and result.stderr:
                stderr_text = result.stderr.decode("utf-8", errors="strict")
                text = f"{text}\n{stderr_text}" if text else stderr_text
            return text
        except UnicodeDecodeError as error:
            raise PreflightError(f"Antigravity {args[0]} returned invalid text") from error

    def _usage(self) -> UsageSnapshot:
        if self._settings is None:
            raise PreflightError("verify the worker before observing quota")
        self._verify_settings(self._settings)
        result = self._execute(("usage", "--json"), self._timeout_seconds)
        observed_at = self._clock.now()
        output = redact(result.stdout.decode("utf-8", errors="replace"))
        if result.failure is not None or result.returncode != 0:
            return UsageSnapshot(observed_at, {}, output)
        return parse_usage(output, observed_at)

    def _infer(
        self,
        job: JobPacket,
        binding: ModelBinding,
        *,
        workspace: Path | None = None,
        agent_mode: AgentMode | None = None,
    ) -> Attempt:
        if self._settings is None:
            return _blocked(job, Status.PREFLIGHT_REQUIRED, binding)
        try:
            self._verify_settings(self._settings)
        except PreflightError:
            return _blocked(job, Status.PREFLIGHT_REQUIRED, binding)
        if not self.supports(binding.model):
            return _blocked(job, Status.MODEL_UNAVAILABLE, binding)
        cwd = self._workspace if workspace is None else workspace
        if not cwd.is_absolute() or cwd.is_symlink() or not cwd.is_dir():
            return _blocked(job, Status.INVALID_JOB, binding)
        mode = _default_agent_mode(job.role) if agent_mode is None else agent_mode
        if not isinstance(mode, AgentMode):
            return _blocked(job, Status.INVALID_JOB, binding)

        remaining = (job.deadline - self._clock.now()).total_seconds()
        if remaining <= 0:
            return _blocked(job, Status.DEADLINE, binding)
        timeout = min(self._timeout_seconds, remaining)

        cli_args: list[str] = [
            "--print",
            job.task,
            "--model",
            binding.model,
            "--output-format",
            "json",
            "--mode",
            mode.value,
            "--sandbox",
            "--settings",
            str(self._settings),
            "--print-timeout",
            f"{max(1, math.ceil(timeout))}s",
            "--disable-slash-commands",
        ]
        if binding.effort is not None:
            cli_args.extend(["--effort", binding.effort])

        result = self._execute(tuple(cli_args), timeout, cwd=cwd)
        return _interpret(
            job,
            binding,
            result,
            self._clock.now(),
            max_output_bytes=self._max_output_bytes,
        )

    def _execute(
        self, args: tuple[str, ...], timeout: float, *, cwd: Path | None = None
    ) -> _ProcessResult:
        start = monotonic()
        try:
            process = subprocess.Popen(
                (*self._command, *args),
                cwd=self._workspace if cwd is None else cwd,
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

    def has_role(self, role: Role) -> bool:
        binding = self._models.get(role)
        return binding is not None and (
            not self._worker.ready or self._worker.supports(binding.model)
        )

    def refresh_usage(self) -> UsageSnapshot:
        with self._dispatch:
            self._check_usage()
            snapshot = self._worker._usage()
            self._budget.observe(snapshot)
            return snapshot

    async def refresh_usage_async(self) -> UsageSnapshot:
        if not self._dispatch.acquire(blocking=False):
            raise PreflightError("the provider already has an active request")
        try:
            self._check_usage()
            snapshot = await asyncio.to_thread(self._worker._usage)
            self._budget.observe(snapshot)
            return snapshot
        finally:
            self._dispatch.release()

    def _check_usage(self) -> None:
        if self._mode() not in _PROVIDER_MODES:
            raise PreflightError("the current campaign mode blocks provider observations")
        if self._budget.state.pending is not None:
            raise PreflightError("reconcile the current request before observing quota")
        if self._budget.state.auth_required:
            raise PreflightError("verify authentication before observing quota")

    def run(self, job: JobPacket) -> JobResult:
        return self.run_attempt(job).result

    def run_attempt(
        self,
        job: JobPacket,
        *,
        reserve_approved: bool = False,
        workspace: Path | None = None,
        agent_mode: AgentMode | None = None,
    ) -> Attempt:
        with self._dispatch:
            run = self._prepare_attempt(
                job,
                reserve_approved=reserve_approved,
                workspace=workspace,
                agent_mode=agent_mode,
            )
            return run if isinstance(run, Attempt) else self._finish_attempt(job, run())

    async def run_attempt_async(
        self,
        job: JobPacket,
        *,
        workspace: Path,
        agent_mode: AgentMode,
    ) -> Attempt:
        if not self._dispatch.acquire(blocking=False):
            raise RuntimeError("the provider already has an active request")
        try:
            run = self._prepare_attempt(
                job, reserve_approved=False, workspace=workspace, agent_mode=agent_mode
            )
            if isinstance(run, Attempt):
                return run
            # Mode, quota, and audit callbacks stay on the controller thread.
            attempt = await asyncio.to_thread(run)
            return self._finish_attempt(job, attempt)
        finally:
            self._dispatch.release()

    def _prepare_attempt(
        self,
        job: JobPacket,
        *,
        reserve_approved: bool,
        workspace: Path | None,
        agent_mode: AgentMode | None,
    ) -> Attempt | Callable[[], Attempt]:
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
            return self._finish_attempt(job, _blocked(job, Status.MODE_BLOCKED, binding))
        return partial(
            self._worker._infer, job, binding, workspace=workspace, agent_mode=agent_mode
        )

    def _finish_attempt(self, job: JobPacket, attempt: Attempt) -> Attempt:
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
    "QUOTA_EXCEEDED": Status.THROTTLED,
    "QUOTA_EXHAUSTED": Status.THROTTLED,
    "LIMIT_EXCEEDED": Status.THROTTLED,
    "TOO_MANY_REQUESTS": Status.THROTTLED,
    "TOOL_DENIED": Status.TOOL_DENIED,
    "TOOL_PERMISSION_DENIED": Status.TOOL_DENIED,
}
_DIAGNOSTIC_CODES = re.compile(
    r"(?im)^\s*(?:error:\s*)?(AUTH_REQUIRED|UNAUTHENTICATED|MODEL_NOT_ENTITLED|MODEL_NOT_FOUND"
    r"|RATE_LIMITED|RESOURCE_EXHAUSTED|QUOTA_EXCEEDED|QUOTA_EXHAUSTED|LIMIT_EXCEEDED"
    r"|TOO_MANY_REQUESTS|TOOL_DENIED|TOOL_PERMISSION_DENIED)\b"
)
_QUOTA_LIMIT_TEXT = re.compile(
    r"(?i)(?:\b(?:5-hour|five[- ]hour|weekly|usage|rate)\s+limit\b"
    r"|\bhit\s+your\b.{0,40}\blimit\b"
    r"|\blimit\s+(?:reached|exceeded|exhausted|will\s+refresh)\b"
    r"|\bquota\s+(?:exceeded|exhausted|limit|reached)\b"
    r"|\btoo\s+many\s+requests\b"
    r"|\bresource[_ ]exhausted\b"
    r"|\b(?:http|status)\s*429\b)"
)
_ISO_UTC_TS = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)"
)
_AMBIGUOUS = {Status.CRASH, Status.MALFORMED, Status.TIMEOUT, Status.OUTPUT_LIMIT}


def _has_denied_tool_call(tool_calls: object) -> bool:
    if tool_calls is None:
        return False
    if not isinstance(tool_calls, list):
        raise ValueError("invalid tool call evidence")
    for call in tool_calls:
        if not isinstance(call, dict):
            raise ValueError("invalid tool call record")
        if str(call.get("status", "")).upper() in {"DENIED", "TOOL_DENIED", "PERMISSION_DENIED"}:
            return True
    return False


def _fit_summary_to_wire(job: JobPacket, text: str) -> JobResult:
    summary = text[:MAX_SUMMARY_TEXT_CHARS]
    result = JobResult(
        job_id=job.job_id,
        parent_hash=job.parent_hash,
        status=ResultStatus.READY,
        summary=summary,
    )
    try:
        result.to_json()
        return result
    except ContractError:
        pass
    lo, hi = 1, len(summary)
    best = result
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = JobResult(
            job_id=job.job_id,
            parent_hash=job.parent_hash,
            status=ResultStatus.READY,
            summary=summary[:mid],
        )
        try:
            candidate.to_json()
        except ContractError:
            hi = mid - 1
        else:
            best = candidate
            lo = mid + 1
    return best


def _build_job_result(response: object, job: JobPacket) -> JobResult:
    if isinstance(response, dict):
        return JobResult.from_json(json.dumps(response), job)
    if not isinstance(response, str) or not response.strip():
        raise ValueError("empty provider response")
    stripped = response.strip()
    if stripped.startswith("{"):
        return JobResult.from_json(stripped, job)
    return _fit_summary_to_wire(job, redact(stripped))


def _classify_non_success_text(
    text: str, observed_at: datetime
) -> tuple[Status, datetime | None] | None:
    if not text:
        return None
    matches = [_ERROR_CODES[code.upper()] for code in _DIAGNOSTIC_CODES.findall(text)]
    if matches:
        return matches[0], _extract_reset(text, observed_at)
    if _QUOTA_LIMIT_TEXT.search(text):
        return Status.THROTTLED, _extract_reset(text, observed_at)
    return None


def _interpret(
    job: JobPacket,
    binding: ModelBinding,
    process: _ProcessResult,
    observed_at: datetime,
    *,
    max_output_bytes: int = MAX_MESSAGE_BYTES,
) -> Attempt:
    stderr = redact(process.stderr.decode("utf-8", errors="replace"))
    stdout_text = redact(process.stdout.decode("utf-8", errors="replace"))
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
        envelope = load_json(process.stdout, max_bytes=max(MAX_MESSAGE_BYTES, max_output_bytes))
        if not isinstance(envelope, dict):
            raise ValueError("provider envelope must be a JSON object")
        error = envelope.get("error")
        if error is not None:
            if isinstance(error, dict):
                code = error.get("code")
                if isinstance(code, str) and code.upper() in _ERROR_CODES:
                    status = _ERROR_CODES[code.upper()]
                    if status is Status.TOOL_DENIED or envelope.get("status") != "SUCCESS":
                        reset_raw = error.get("resets_at") or error.get("reset_time")
                        resets_at = _read_reset(reset_raw, observed_at) or _extract_reset(
                            f"{error.get('message', '')}\n{stderr}", observed_at
                        )
                        return _blocked(
                            job,
                            status,
                            binding,
                            resets_at=resets_at,
                            **details,
                        )
                if envelope.get("status") != "SUCCESS":
                    classified = _classify_non_success_text(
                        f"{json.dumps(error, ensure_ascii=False)}\n{stderr}", observed_at
                    )
                    if classified is not None:
                        return _blocked(
                            job, classified[0], binding, resets_at=classified[1], **details
                        )
            elif isinstance(error, str) and envelope.get("status") != "SUCCESS":
                classified = _classify_non_success_text(f"{error}\n{stderr}", observed_at)
                if classified is not None:
                    return _blocked(job, classified[0], binding, resets_at=classified[1], **details)
        if _has_denied_tool_call(envelope.get("tool_calls")):
            return _blocked(job, Status.TOOL_DENIED, binding, **details)
        status_field = envelope.get("status")
        if isinstance(status_field, str) and status_field.upper() in {"CANCELLED", "CANCELED"}:
            return _blocked(job, Status.TOOL_DENIED, binding, **details)
        if isinstance(status_field, str) and status_field.upper() in _ERROR_CODES:
            status = _ERROR_CODES[status_field.upper()]
            resets_at = _extract_reset(f"{envelope.get('response', '')}\n{stderr}", observed_at)
            return _blocked(job, status, binding, resets_at=resets_at, **details)
        if process.returncode != 0 or status_field != "SUCCESS" or error is not None:
            response_text = envelope.get("response") or envelope.get("result") or ""
            combined = f"{response_text if isinstance(response_text, str) else ''}\n{stderr}"
            classified = _classify_non_success_text(combined, observed_at)
            if classified is not None:
                return _blocked(job, classified[0], binding, resets_at=classified[1], **details)
            raise ValueError("unsuccessful provider envelope")
        if "model" in envelope:
            if not isinstance(envelope["model"], str):
                raise ValueError("invalid model in provider envelope")
            if envelope["model"] != binding.model:
                return _blocked(job, Status.ENTITLEMENT, binding, **details)
        elif not (
            isinstance(envelope.get("num_turns"), int)
            and not isinstance(envelope.get("num_turns"), bool)
            and isinstance(envelope.get("duration_seconds"), (int, float))
            and not isinstance(envelope.get("duration_seconds"), bool)
        ):
            raise ValueError("missing model in provider envelope")
        response = envelope["response"] if "response" in envelope else envelope.get("result")
        result = _build_job_result(response, job)
        conversation_id = envelope.get("conversation_id", envelope.get("session_id"))
        if conversation_id is not None:
            require_identifier(conversation_id, "conversation_id")
        usage_raw = envelope.get("usage", {})
        tokens = (
            check_fields(
                usage_raw,
                set(),
                {
                    "input_tokens",
                    "output_tokens",
                    "thinking_tokens",
                    "cache_read_tokens",
                    "cache_write_tokens",
                    "cache_creation_tokens",
                    "total_tokens",
                },
            )
            if isinstance(usage_raw, dict)
            else {}
        )
        for name, value in tokens.items():
            require_integer(value, name, 0, 2**53 - 1)
        result_hash = sha256(result.to_json()).hexdigest()
    except (ValueError, KeyError, TypeError, RecursionError):
        if diagnostics and process.returncode != 0:
            return _blocked(
                job,
                diagnostics[0],
                binding,
                resets_at=_extract_reset(stderr, observed_at),
                **details,
            )
        if process.returncode != 0:
            classified = _classify_non_success_text(f"{stderr}\n{stdout_text}", observed_at)
            if classified is not None:
                return _blocked(job, classified[0], binding, resets_at=classified[1], **details)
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
    if not isinstance(value, str) or _ISO_UTC_TS.fullmatch(value) is None:
        return None
    try:
        reset = datetime.fromisoformat(value)
    except ValueError:
        return None
    return reset if reset > observed_at else None


def _extract_reset(text: str, observed_at: datetime) -> datetime | None:
    candidates: list[datetime] = []
    for match in _ISO_UTC_TS.findall(text):
        parsed = _read_reset(match, observed_at)
        if parsed is not None:
            candidates.append(parsed)
    return min(candidates) if candidates else None
