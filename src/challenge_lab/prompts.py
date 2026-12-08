"""Versioned prompts and structured JSON schemas for the three core workflow roles."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ._wire import (
    ContractError,
    check_fields,
    dump_json,
    load_json,
    read_array,
    require_hash,
    require_identifier,
    require_path,
    require_string_tuple,
    require_text,
    require_version,
)
from .actions import MAINTENANCE_FAMILY

PROMPT_PACK_VERSION = 1
MAX_TASK_CHARS = 4096
MAX_EDITS = 16
MAX_TARGET_PATHS = 16
MAX_EDIT_TEXT_CHARS = 32 * 1024

STRATEGIST_ACTIONS = ("explore", "refine", "stop")
EDIT_OPERATIONS = ("replace", "patch")

STRATEGIST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "version": {"const": PROMPT_PACK_VERSION},
        "role": {"const": "strategist"},
        "action": {"enum": list(STRATEGIST_ACTIONS)},
        "family_id": {"type": "string", "maxLength": 128},
        "parent_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "hypothesis": {"type": "string", "minLength": 1, "maxLength": 512},
        "design_brief": {"type": "string", "minLength": 1, "maxLength": 1024},
        "target_paths": {
            "type": "array",
            "items": {"type": "string", "maxLength": 240},
            "minItems": 1,
            "maxItems": MAX_TARGET_PATHS,
            "uniqueItems": True,
        },
        "acknowledged_instructions": {
            "type": "array",
            "items": {"type": "string", "maxLength": 128},
            "maxItems": 32,
            "uniqueItems": True,
        },
    },
    "required": [
        "version",
        "role",
        "action",
        "family_id",
        "parent_hash",
        "hypothesis",
        "design_brief",
        "target_paths",
    ],
    "additionalProperties": False,
}

DESIGNER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "version": {"const": PROMPT_PACK_VERSION},
        "role": {"const": "designer"},
        "parent_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "approach_name": {"type": "string", "minLength": 1, "maxLength": 128},
        "mechanism": {"type": "string", "minLength": 1, "maxLength": 1024},
        "expected_benefit": {"type": "string", "minLength": 1, "maxLength": 512},
        "failure_mode": {"type": "string", "minLength": 1, "maxLength": 512},
        "target_paths": {
            "type": "array",
            "items": {"type": "string", "maxLength": 240},
            "minItems": 1,
            "maxItems": MAX_TARGET_PATHS,
            "uniqueItems": True,
        },
    },
    "required": [
        "version",
        "role",
        "parent_hash",
        "approach_name",
        "mechanism",
        "expected_benefit",
        "failure_mode",
        "target_paths",
    ],
    "additionalProperties": False,
}

IMPLEMENTER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "version": {"const": PROMPT_PACK_VERSION},
        "role": {"const": "implementer"},
        "parent_hash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "summary": {"type": "string", "minLength": 1, "maxLength": 512},
        "edits": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_EDITS,
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "maxLength": 240},
                    "operation": {"enum": list(EDIT_OPERATIONS)},
                    "content": {"type": "string", "maxLength": MAX_EDIT_TEXT_CHARS},
                    "old_text": {"type": "string", "maxLength": MAX_EDIT_TEXT_CHARS},
                    "new_text": {"type": "string", "maxLength": MAX_EDIT_TEXT_CHARS},
                },
                "required": ["path", "operation"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["version", "role", "parent_hash", "summary", "edits"],
    "additionalProperties": False,
}

ROLE_SCHEMAS: dict[str, dict[str, Any]] = {
    "strategist": STRATEGIST_SCHEMA,
    "designer": DESIGNER_SCHEMA,
    "implementer": IMPLEMENTER_SCHEMA,
}


@dataclass(frozen=True, slots=True, kw_only=True)
class StrategistDecision:
    action: str
    family_id: str
    parent_hash: str
    hypothesis: str
    design_brief: str
    target_paths: tuple[str, ...]
    acknowledged_instructions: tuple[str, ...] = ()
    version: int = PROMPT_PACK_VERSION

    def __post_init__(self) -> None:
        require_version(self.version)
        if self.action not in STRATEGIST_ACTIONS:
            raise ContractError("unsupported strategist action")
        require_identifier(self.family_id, "family_id")
        require_hash(self.parent_hash, "parent_hash")
        require_text(self.hypothesis, "hypothesis", 512)
        require_text(self.design_brief, "design_brief", 1024)
        require_string_tuple(self.target_paths, "target_paths", require_path)
        if not 1 <= len(self.target_paths) <= MAX_TARGET_PATHS:
            raise ContractError(f"target_paths must contain 1..{MAX_TARGET_PATHS} paths")
        require_string_tuple(
            self.acknowledged_instructions, "acknowledged_instructions", require_identifier
        )

    def to_json(self) -> str:
        payload: dict[str, Any] = {
            "version": self.version,
            "role": "strategist",
            "action": self.action,
            "family_id": self.family_id,
            "parent_hash": self.parent_hash,
            "hypothesis": self.hypothesis,
            "design_brief": self.design_brief,
            "target_paths": list(self.target_paths),
        }
        if self.acknowledged_instructions:
            payload["acknowledged_instructions"] = list(self.acknowledged_instructions)
        return dump_json(payload).decode("utf-8")


@dataclass(frozen=True, slots=True, kw_only=True)
class DesignerProposal:
    parent_hash: str
    approach_name: str
    mechanism: str
    expected_benefit: str
    failure_mode: str
    target_paths: tuple[str, ...]
    version: int = PROMPT_PACK_VERSION

    def __post_init__(self) -> None:
        require_version(self.version)
        require_hash(self.parent_hash, "parent_hash")
        require_text(self.approach_name, "approach_name", 128)
        require_text(self.mechanism, "mechanism", 1024)
        require_text(self.expected_benefit, "expected_benefit", 512)
        require_text(self.failure_mode, "failure_mode", 512)
        require_string_tuple(self.target_paths, "target_paths", require_path)
        if not 1 <= len(self.target_paths) <= MAX_TARGET_PATHS:
            raise ContractError(f"target_paths must contain 1..{MAX_TARGET_PATHS} paths")

    def to_json(self) -> str:
        payload = {
            "version": self.version,
            "role": "designer",
            "parent_hash": self.parent_hash,
            "approach_name": self.approach_name,
            "mechanism": self.mechanism,
            "expected_benefit": self.expected_benefit,
            "failure_mode": self.failure_mode,
            "target_paths": list(self.target_paths),
        }
        return dump_json(payload).decode("utf-8")


@dataclass(frozen=True, slots=True, kw_only=True)
class FileEdit:
    path: str
    operation: str
    content: str | None = None
    old_text: str | None = None
    new_text: str | None = None

    def __post_init__(self) -> None:
        require_path(self.path, "edit path")
        if self.operation not in EDIT_OPERATIONS:
            raise ContractError("unsupported edit operation")
        if self.operation == "replace":
            if self.old_text is not None or self.new_text is not None:
                raise ContractError("replace edit must not include old_text or new_text")
            require_text(self.content, "content", MAX_EDIT_TEXT_CHARS)
        else:
            if self.content is not None:
                raise ContractError("patch edit must not include content")
            require_text(self.old_text, "old_text", MAX_EDIT_TEXT_CHARS)
            if (
                not isinstance(self.new_text, str)
                or "\0" in self.new_text
                or len(self.new_text) > MAX_EDIT_TEXT_CHARS
            ):
                raise ContractError("new_text must be bounded UTF-8 text")

    def to_mapping(self) -> dict[str, str]:
        if self.operation == "replace":
            assert self.content is not None
            return {"path": self.path, "operation": "replace", "content": self.content}
        assert self.old_text is not None and self.new_text is not None
        return {
            "path": self.path,
            "operation": "patch",
            "old_text": self.old_text,
            "new_text": self.new_text,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class ImplementerPatch:
    parent_hash: str
    summary: str
    edits: tuple[FileEdit, ...]
    version: int = PROMPT_PACK_VERSION

    def __post_init__(self) -> None:
        require_version(self.version)
        require_hash(self.parent_hash, "parent_hash")
        require_text(self.summary, "summary", 512)
        if not isinstance(self.edits, tuple) or not 1 <= len(self.edits) <= MAX_EDITS:
            raise ContractError(f"edits must contain 1..{MAX_EDITS} entries")
        if any(not isinstance(edit, FileEdit) for edit in self.edits):
            raise ContractError("edits must contain FileEdit items")

    @property
    def touched_paths(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(edit.path for edit in self.edits))

    def to_json(self) -> str:
        payload = {
            "version": self.version,
            "role": "implementer",
            "parent_hash": self.parent_hash,
            "summary": self.summary,
            "edits": [edit.to_mapping() for edit in self.edits],
        }
        return dump_json(payload).decode("utf-8")


def _fit_prompt(header: str, context: dict[str, Any]) -> str:
    encoded = dump_json(context).decode("utf-8")
    prompt = f"{header}\n{encoded}"
    if len(prompt) <= MAX_TASK_CHARS:
        return prompt
    # Trim optional bulky fields deterministically so JobPacket.task stays within 4096 chars.
    trimmed = dict(context)
    if "recent_trials" in trimmed and isinstance(trimmed["recent_trials"], list):
        trimmed["recent_trials"] = trimmed["recent_trials"][-3:]
    if "files" in trimmed and isinstance(trimmed["files"], dict):
        budget = max(256, MAX_TASK_CHARS - len(header) - 512)
        per_file = max(128, budget // max(1, len(trimmed["files"])))
        trimmed["files"] = {
            path: text[:per_file] for path, text in sorted(trimmed["files"].items())
        }
    encoded = dump_json(trimmed).decode("utf-8")
    prompt = f"{header}\n{encoded}"
    if len(prompt) > MAX_TASK_CHARS:
        prompt = prompt[: MAX_TASK_CHARS - 1] + "}"
    return prompt


def build_strategist_prompt(
    *,
    campaign_id: str,
    incumbent_hash: str,
    incumbent_score: float | int | None,
    enabled_families: Sequence[str],
    allowed_paths: Sequence[str],
    recent_trials: Sequence[Mapping[str, Any]],
    active_instructions: Sequence[Mapping[str, Any]],
    remaining_calls: int | None = None,
) -> str:
    """Build the versioned Strategist (Neon) prompt for selecting the next experiment."""
    header = (
        f"[prompt_pack=v{PROMPT_PACK_VERSION} role=strategist] "
        "Choose the next hypothesis or stop. Return a JobResult whose summary is one JSON "
        "object matching STRATEGIST_SCHEMA (version=1, role='strategist'). Acknowledge active "
        "operator directives by ID."
    )
    context: dict[str, Any] = {
        "campaign_id": campaign_id,
        "incumbent_hash": incumbent_hash,
        "incumbent_score": incumbent_score,
        "enabled_families": list(enabled_families),
        "allowed_paths": list(allowed_paths),
        "recent_trials": list(recent_trials[-6:]),
        "instructions": list(active_instructions),
        "remaining_calls": remaining_calls,
    }
    return _fit_prompt(header, context)


def build_designer_prompt(
    *,
    decision: StrategistDecision,
    incumbent_score: float | int | None,
    recent_trials: Sequence[Mapping[str, Any]],
    incumbent_files: Mapping[str, str],
) -> str:
    """Build the versioned Designer (Carbon) prompt for proposing an algorithmic idea or hybrid."""
    header = (
        f"[prompt_pack=v{PROMPT_PACK_VERSION} role=designer] "
        "Propose one concrete algorithmic idea or hybrid for this brief. Return a JobResult "
        "whose summary is one JSON object matching DESIGNER_SCHEMA (version=1, role='designer')."
    )
    context: dict[str, Any] = {
        "parent_hash": decision.parent_hash,
        "family_id": decision.family_id,
        "hypothesis": decision.hypothesis,
        "design_brief": decision.design_brief,
        "incumbent_score": incumbent_score,
        "target_paths": list(decision.target_paths),
        "recent_trials": list(recent_trials[-5:]),
        "files": dict(incumbent_files),
    }
    return _fit_prompt(header, context)


def build_implementer_prompt(
    *,
    decision: StrategistDecision,
    proposal: DesignerProposal | None,
    incumbent_files: Mapping[str, str],
) -> str:
    """Build the versioned Implementer (Neon senior / Hydrogen) prompt for scoped file patches."""
    header = (
        f"[prompt_pack=v{PROMPT_PACK_VERSION} role=implementer] "
        "Emit a scoped file patch for the allowed paths only. Return a JobResult whose summary "
        "is one JSON object matching IMPLEMENTER_SCHEMA (version=1, role='implementer') and "
        "set artifact_paths to the edited paths."
    )
    context: dict[str, Any] = {
        "parent_hash": decision.parent_hash,
        "family_id": decision.family_id,
        "hypothesis": decision.hypothesis,
        "design_brief": decision.design_brief,
        "target_paths": list(
            proposal.target_paths if proposal is not None else decision.target_paths
        ),
        "files": dict(incumbent_files),
    }
    if proposal is not None:
        context["proposal"] = {
            "approach_name": proposal.approach_name,
            "mechanism": proposal.mechanism,
            "expected_benefit": proposal.expected_benefit,
            "failure_mode": proposal.failure_mode,
        }
    return _fit_prompt(header, context)


def parse_strategist_decision(
    message: bytes | str,
    *,
    incumbent_hash: str,
    enabled_families: Collection[str],
    allowed_paths: Collection[str],
    active_instruction_ids: Collection[str] = (),
    required_directive_ids: Collection[str] = (),
) -> StrategistDecision:
    """Validate Strategist JSON output against schema and current controller state."""
    values = check_fields(
        load_json(message),
        {
            "version",
            "role",
            "action",
            "family_id",
            "parent_hash",
            "hypothesis",
            "design_brief",
            "target_paths",
        },
        {"acknowledged_instructions"},
    )
    if values.pop("role") != "strategist":
        raise ContractError("strategist decision role mismatch")
    values["target_paths"] = read_array(values["target_paths"], "target_paths")
    values["acknowledged_instructions"] = read_array(
        values.get("acknowledged_instructions", []), "acknowledged_instructions"
    )
    decision = StrategistDecision(**values)

    if decision.parent_hash != incumbent_hash:
        raise ContractError("strategist parent_hash does not match current incumbent")
    if decision.family_id == MAINTENANCE_FAMILY or decision.family_id not in enabled_families:
        raise ContractError("strategist family_id is disabled or unknown")
    if not set(decision.target_paths).issubset(allowed_paths):
        raise ContractError("strategist target_paths exceed allowed workspace paths")
    acknowledged = set(decision.acknowledged_instructions)
    if not acknowledged.issubset(active_instruction_ids):
        raise ContractError("strategist acknowledged an unknown or inactive instruction")
    missing_directives = set(required_directive_ids) - acknowledged
    if missing_directives:
        raise ContractError("strategist must acknowledge active operator directives")
    return decision


def parse_designer_proposal(
    message: bytes | str,
    *,
    incumbent_hash: str,
    allowed_paths: Collection[str],
) -> DesignerProposal:
    """Validate Designer JSON output against schema and current controller state."""
    values = check_fields(
        load_json(message),
        {
            "version",
            "role",
            "parent_hash",
            "approach_name",
            "mechanism",
            "expected_benefit",
            "failure_mode",
            "target_paths",
        },
    )
    if values.pop("role") != "designer":
        raise ContractError("designer proposal role mismatch")
    values["target_paths"] = read_array(values["target_paths"], "target_paths")
    proposal = DesignerProposal(**values)

    if proposal.parent_hash != incumbent_hash:
        raise ContractError("designer parent_hash does not match current incumbent")
    if not set(proposal.target_paths).issubset(allowed_paths):
        raise ContractError("designer target_paths exceed allowed workspace paths")
    return proposal


def parse_implementer_patch(
    message: bytes | str,
    *,
    incumbent_hash: str,
    allowed_paths: Collection[str],
    artifact_paths: Collection[str] | None = None,
) -> ImplementerPatch:
    """Validate Implementer JSON output against schema and current controller state."""
    values = check_fields(
        load_json(message),
        {"version", "role", "parent_hash", "summary", "edits"},
    )
    if values.pop("role") != "implementer":
        raise ContractError("implementer patch role mismatch")
    raw_edits = read_array(values["edits"], "edits")
    edits: list[FileEdit] = []
    for raw_edit in raw_edits:
        edit_fields = check_fields(
            raw_edit,
            {"path", "operation"},
            {"content", "old_text", "new_text"},
        )
        edits.append(FileEdit(**edit_fields))
    values["edits"] = tuple(edits)
    patch = ImplementerPatch(**values)

    if patch.parent_hash != incumbent_hash:
        raise ContractError("implementer parent_hash does not match current incumbent")
    touched = set(patch.touched_paths)
    if not touched.issubset(allowed_paths):
        raise ContractError("implementer patch path exceeds allowed workspace paths")
    if artifact_paths is not None and set(artifact_paths) and touched != set(artifact_paths):
        raise ContractError("implementer artifact_paths do not match patched files")
    return patch
