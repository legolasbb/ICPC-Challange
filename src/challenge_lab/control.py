"""Typed operator commands and local controller protocol values."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from ._wire import (
    ContractError,
    check_fields,
    read_array,
    require_hash,
    require_identifier,
    require_integer,
    require_string_tuple,
    require_text,
    require_version,
)
from .contracts import CampaignMode, Role, _read_time


class Action(StrEnum):
    SET_MODE = "set_mode"
    APPROVE = "approve"
    REJECT = "reject"
    CANCEL = "cancel"
    RETRY = "retry"
    ENQUEUE_EXPERIMENT = "enqueue_experiment"
    PIN = "pin"
    DISABLE_FAMILY = "disable_family"
    ENABLE_FAMILY = "enable_family"
    RESTORE_CANDIDATE = "restore_candidate"
    INSTRUCT = "instruct"
    REVOKE = "revoke"
    REQUEST_REVIEW = "request_review"
    SUGGEST_ANALYSIS = "suggest_analysis"
    UPDATE_LIMITS = "update_limits"
    SET_MODEL = "set_model"
    ADD_NOTE = "add_note"
    SET_NOTE_STATUS = "set_note_status"
    DRAIN = "drain"
    HARD_STOP = "hard_stop"
    EXPORT_BEST = "export_best"


NOTE_STATUSES = {"unreviewed", "investigating", "confirmed", "rejected", "implemented"}
LIMIT_CAPS = {
    "max_active_jobs": (1, 1),
    "worker_cpu_millicores": (1, 2000),
    "worker_memory_mib": (1, 6144),
    "job_timeout_seconds": (1, 3600),
    "max_processes": (1, 256),
    "max_output_bytes": (1, 1048576),
    "max_trials": (0, 100000),
    "max_calls": (0, 10000),
    "max_wall_seconds": (0, 604800),
    "reserve_calls": (0, 10000),
}
DEFAULT_LIMITS = {
    "max_active_jobs": 1,
    "worker_cpu_millicores": 1250,
    "worker_memory_mib": 2048,
    "job_timeout_seconds": 60,
    "max_processes": 64,
    "max_output_bytes": 65536,
    "max_trials": 100,
    "max_calls": 0,
    "max_wall_seconds": 3600,
    "reserve_calls": 0,
}


def unsupported_worker_limits(limits: dict[str, int]) -> bool:
    return any(
        limits.get(key, DEFAULT_LIMITS[key]) != DEFAULT_LIMITS[key]
        for key in ("worker_cpu_millicores", "worker_memory_mib")
    )


class ControlError(ValueError):
    def __init__(self, code: str, message: str, *, current_revision: int | None = None):
        super().__init__(message)
        self.code = code
        self.current_revision = current_revision


def utc_text(instant: datetime) -> str:
    return instant.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _choice(value: object, field: str, choices: set[str] | type[StrEnum]) -> None:
    if not isinstance(value, str) or value not in choices:
        raise ContractError(f"unsupported {field}")


def _confirm(value: object) -> None:
    if value is not True:
        raise ContractError("confirmation must be true")


def _bounded_configuration(value: object) -> None:
    configuration = check_fields(
        value, set(), {"priority", "timeout_seconds", "work", "parameters", "attempt_limit"}
    )
    if "priority" in configuration:
        require_integer(configuration["priority"], "priority", 0, 100)
    if "timeout_seconds" in configuration:
        require_integer(configuration["timeout_seconds"], "timeout_seconds", 1, 3600)
    if "attempt_limit" in configuration:
        require_integer(configuration["attempt_limit"], "attempt_limit", 1, 5)
    if "work" in configuration:
        _choice(configuration["work"], "work", {"local", "provider"})
    parameters = configuration.get("parameters", {})
    if not isinstance(parameters, dict) or len(parameters) > 24:
        raise ContractError("parameters must be an object with at most 24 entries")
    for name, parameter in parameters.items():
        require_identifier(name, "parameter name")
        if type(parameter) is int:
            require_integer(parameter, name, -1_000_000, 1_000_000)
        elif type(parameter) is not bool:
            require_text(parameter, name, 128)


def _linked_experiments(values: dict[str, Any]) -> None:
    require_string_tuple(
        read_array(values.get("experiment_ids", []), "experiment_ids"),
        "experiment_id",
        require_identifier,
    )


def validate_payload(action: Action, payload: object) -> dict[str, Any]:
    match action:
        case Action.SET_MODE:
            values = check_fields(payload, {"mode"})
            _choice(values["mode"], "mode", CampaignMode)
        case Action.APPROVE | Action.REJECT:
            values = check_fields(payload, {"proposal_id", "proposal_hash"})
            require_identifier(values["proposal_id"], "proposal_id")
            require_hash(values["proposal_hash"], "proposal_hash")
        case Action.CANCEL | Action.RETRY:
            values = check_fields(payload, {"job_id"})
            require_identifier(values["job_id"], "job_id")
        case Action.ENQUEUE_EXPERIMENT:
            values = check_fields(
                payload, {"parent_hash", "hypothesis", "family_id", "configuration"}
            )
            require_hash(values["parent_hash"], "parent_hash")
            require_text(values["hypothesis"], "hypothesis", 2048)
            require_identifier(values["family_id"], "family_id")
            _bounded_configuration(values["configuration"])
        case Action.PIN:
            values = check_fields(payload, {"candidate_hash"})
            require_hash(values["candidate_hash"], "candidate_hash")
        case Action.DISABLE_FAMILY | Action.ENABLE_FAMILY:
            values = check_fields(payload, {"family_id"})
            require_identifier(values["family_id"], "family_id")
        case Action.RESTORE_CANDIDATE:
            values = check_fields(payload, {"candidate_hash", "reason", "confirmation"})
            require_hash(values["candidate_hash"], "candidate_hash")
            require_text(values["reason"], "reason", 512)
            _confirm(values["confirmation"])
        case Action.INSTRUCT:
            values = check_fields(payload, {"priority", "text"}, {"expires_at", "confirmation"})
            _choice(values["priority"], "priority", {"suggestion", "directive", "immediate"})
            require_text(values["text"], "text", 2048)
            if "expires_at" in values:
                _read_time(values["expires_at"])
            if values["priority"] == "immediate" or "confirmation" in values:
                _confirm(values.get("confirmation"))
        case Action.REVOKE:
            values = check_fields(payload, {"instruction_id"})
            require_identifier(values["instruction_id"], "instruction_id")
        case Action.REQUEST_REVIEW | Action.SUGGEST_ANALYSIS:
            values = check_fields(payload, {"target", "question"})
            require_identifier(values["target"], "target")
            require_text(values["question"], "question", 2048)
        case Action.UPDATE_LIMITS:
            values = check_fields(payload, set(), set(LIMIT_CAPS))
            if not values:
                raise ContractError("at least one limit is required")
            for name, value in values.items():
                require_integer(value, name, *LIMIT_CAPS[name])
        case Action.SET_MODEL:
            values = check_fields(payload, {"role", "model_id"})
            _choice(values["role"], "role", Role)
            require_text(values["model_id"], "model_id", 128)
        case Action.ADD_NOTE:
            values = check_fields(payload, {"text"}, {"status", "experiment_ids"})
            require_text(values["text"], "text", 2048)
            _choice(values.get("status", "unreviewed"), "status", NOTE_STATUSES)
            _linked_experiments(values)
        case Action.SET_NOTE_STATUS:
            values = check_fields(payload, {"note_id", "status"}, {"experiment_ids"})
            require_identifier(values["note_id"], "note_id")
            _choice(values["status"], "status", NOTE_STATUSES)
            _linked_experiments(values)
        case Action.DRAIN:
            values = check_fields(payload, set())
        case Action.HARD_STOP:
            values = check_fields(payload, {"confirmation"})
            _confirm(values["confirmation"])
        case Action.EXPORT_BEST:
            values = check_fields(payload, set(), {"candidate_hash"})
            if "candidate_hash" in values:
                require_hash(values["candidate_hash"], "candidate_hash")
    return values


@dataclass(frozen=True, slots=True)
class Command:
    request_id: str
    campaign_id: str
    expected_revision: int
    action: Action
    payload: dict[str, Any]

    @classmethod
    def from_mapping(cls, message: object) -> "Command":
        values = check_fields(
            message,
            {"version", "request_id", "campaign_id", "expected_revision", "action", "payload"},
        )
        require_version(values["version"])
        require_identifier(values["request_id"], "request_id")
        require_identifier(values["campaign_id"], "campaign_id")
        require_integer(values["expected_revision"], "expected_revision", 0, 2**63 - 1)
        _choice(values["action"], "action", Action)
        action = Action(values["action"])
        return cls(
            values["request_id"],
            values["campaign_id"],
            values["expected_revision"],
            action,
            validate_payload(action, values["payload"]),
        )
