"""Version 1 job packets and role-bound result payloads."""

import re
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import StrEnum

from ._wire import (
    SCHEMA_VERSION,
    ContractError,
    check_fields,
    dump_json,
    load_json,
    read_array,
    require_hash,
    require_identifier,
    require_integer,
    require_path,
    require_string_tuple,
    require_text,
    require_version,
)
from .clock import require_utc

TOY_CAMPAIGN_PREFIX = "toy:"
MAX_TASK_TEXT_CHARS = 100_000
MAX_SUMMARY_TEXT_CHARS = 65_536


class CampaignMode(StrEnum):
    MANUAL = "manual"
    SUPERVISED = "supervised"
    AUTONOMOUS = "autonomous"
    BENCHMARK_ONLY = "benchmark_only"
    PAUSED = "paused"


class Role(StrEnum):
    ORCHESTRATOR = "orchestrator"
    RESEARCHER = "researcher"
    CRITIC = "critic"
    SENIOR = "senior"
    IMPLEMENTER = "implementer"
    REVIEWER = "reviewer"
    ANALYST = "analyst"


class ResultStatus(StrEnum):
    READY = "ready"
    BLOCKED = "blocked"
    REJECTED = "rejected"


def _read_time(value: object) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)",
        value,
    ):
        raise ContractError("deadline must be an ISO 8601 UTC timestamp")
    try:
        deadline = datetime.fromisoformat(value)
        require_utc(deadline)
    except ValueError as error:
        raise ContractError("deadline must be an ISO 8601 UTC timestamp") from error
    return deadline


@dataclass(frozen=True, slots=True, kw_only=True)
class JobPacket:
    job_id: str
    campaign_id: str
    role: Role
    parent_hash: str
    spec_hash: str
    task: str
    deadline: datetime
    evidence_hashes: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        require_version(self.version)
        require_identifier(self.job_id, "job_id")
        require_identifier(self.campaign_id, "campaign_id")
        if not isinstance(self.role, Role):
            raise ContractError("unsupported job role")
        require_hash(self.parent_hash, "parent_hash")
        require_hash(self.spec_hash, "spec_hash")
        require_text(self.task, "task", MAX_TASK_TEXT_CHARS)
        require_utc(self.deadline)
        require_string_tuple(self.evidence_hashes, "evidence_hashes", require_hash)
        require_string_tuple(self.allowed_paths, "allowed_paths", require_path)

    def to_json(self) -> bytes:
        values = asdict(self)
        deadline = self.deadline.isoformat().removesuffix("+00:00")
        if self.deadline.microsecond:
            deadline = deadline.rstrip("0")
        values["deadline"] = deadline + "Z"
        for field in ("evidence_hashes", "allowed_paths"):
            if not values[field]:
                del values[field]
        return dump_json(values)

    @classmethod
    def from_json(cls, message: bytes | str) -> "JobPacket":
        values = check_fields(
            load_json(message),
            {
                "version",
                "job_id",
                "campaign_id",
                "role",
                "parent_hash",
                "spec_hash",
                "task",
                "deadline",
            },
            {"evidence_hashes", "allowed_paths"},
        )
        try:
            values["role"] = Role(values["role"])
        except ValueError as error:
            raise ContractError("unsupported job role") from error
        values["deadline"] = _read_time(values["deadline"])
        values["evidence_hashes"] = read_array(values.get("evidence_hashes", []), "evidence_hashes")
        values["allowed_paths"] = read_array(values.get("allowed_paths", []), "allowed_paths")
        return cls(**values)


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalystRequest:
    question: str
    trial_ids: tuple[str, ...]
    max_calls: int

    def __post_init__(self) -> None:
        require_text(self.question, "question", 2048)
        require_string_tuple(self.trial_ids, "trial_ids", require_identifier)
        require_integer(self.max_calls, "max_calls", 1, 64)


@dataclass(frozen=True, slots=True, kw_only=True)
class DelegationRequest:
    task: str
    allowed_paths: tuple[str, ...]
    check: str
    max_calls: int

    def __post_init__(self) -> None:
        require_text(self.task, "task", 2048)
        require_text(self.check, "check", 2048)
        require_string_tuple(self.allowed_paths, "allowed_paths", require_path)
        require_integer(self.max_calls, "max_calls", 1, 64)


def _read_follow_up(value: object) -> AnalystRequest | DelegationRequest | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ContractError("follow_up must be an object or null")

    match value.get("action"):
        case "request_analyst":
            fields = check_fields(value, {"action", "question", "trial_ids", "max_calls"})
            return AnalystRequest(
                question=fields["question"],
                trial_ids=read_array(fields["trial_ids"], "trial_ids"),
                max_calls=fields["max_calls"],
            )
        case "request_hydrogen":
            fields = check_fields(value, {"action", "task", "allowed_paths", "check", "max_calls"})
            return DelegationRequest(
                task=fields["task"],
                allowed_paths=read_array(fields["allowed_paths"], "allowed_paths"),
                check=fields["check"],
                max_calls=fields["max_calls"],
            )
        case _:
            raise ContractError("unsupported follow_up action")


@dataclass(frozen=True, slots=True, kw_only=True)
class JobResult:
    job_id: str
    parent_hash: str
    status: ResultStatus
    summary: str
    evidence_hashes: tuple[str, ...] = ()
    uncertainties: tuple[str, ...] = ()
    artifact_paths: tuple[str, ...] = ()
    follow_up: AnalystRequest | DelegationRequest | None = None
    version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        require_version(self.version)
        require_identifier(self.job_id, "job_id")
        require_hash(self.parent_hash, "parent_hash")
        if not isinstance(self.status, ResultStatus):
            raise ContractError("unsupported result status")
        require_text(self.summary, "summary", MAX_SUMMARY_TEXT_CHARS)
        require_string_tuple(self.evidence_hashes, "evidence_hashes", require_hash)
        require_string_tuple(self.uncertainties, "uncertainties", _require_uncertainty)
        require_string_tuple(self.artifact_paths, "artifact_paths", require_path)
        if not isinstance(self.follow_up, (AnalystRequest, DelegationRequest, type(None))):
            raise ContractError("unsupported follow_up")
        if self.follow_up is not None and self.status is not ResultStatus.READY:
            raise ContractError("only a ready result may request a follow-up")

    def validate_for(self, job: JobPacket) -> None:
        """Bind the untrusted result to the original packet and its trusted role."""
        if (self.job_id, self.parent_hash) != (job.job_id, job.parent_hash):
            raise ContractError("result does not match the job and parent")
        if not set(self.evidence_hashes).issubset(job.evidence_hashes):
            raise ContractError("result refers to evidence outside the job packet")
        if not set(self.artifact_paths).issubset(job.allowed_paths):
            raise ContractError("artifact path is outside the job allowlist")
        if isinstance(self.follow_up, AnalystRequest) and job.role is not Role.ORCHESTRATOR:
            raise ContractError("only the orchestrator may request an analyst")
        if isinstance(self.follow_up, DelegationRequest):
            if job.role is not Role.SENIOR:
                raise ContractError("only the senior may request Hydrogen")
            if not set(self.follow_up.allowed_paths).issubset(job.allowed_paths):
                raise ContractError("delegation path is outside the job allowlist")

    def to_json(self) -> bytes:
        values = asdict(self)
        for field in ("evidence_hashes", "uncertainties", "artifact_paths"):
            if not values[field]:
                del values[field]
        if isinstance(self.follow_up, AnalystRequest):
            values["follow_up"]["action"] = "request_analyst"
        elif isinstance(self.follow_up, DelegationRequest):
            values["follow_up"]["action"] = "request_hydrogen"
        else:
            del values["follow_up"]
        return dump_json(values)

    @classmethod
    def from_json(cls, message: bytes | str, job: JobPacket) -> "JobResult":
        values = check_fields(
            load_json(message),
            {"version", "job_id", "parent_hash", "status", "summary"},
            {"evidence_hashes", "uncertainties", "artifact_paths", "follow_up"},
        )
        try:
            values["status"] = ResultStatus(values["status"])
        except ValueError as error:
            raise ContractError("unsupported result status") from error
        for field in ("evidence_hashes", "uncertainties", "artifact_paths"):
            values[field] = read_array(values.get(field, []), field)
        values["follow_up"] = _read_follow_up(values.get("follow_up"))
        result = cls(**values)
        result.validate_for(job)
        return result


def _require_uncertainty(value: str, name: str) -> None:
    require_text(value, name, 512)
