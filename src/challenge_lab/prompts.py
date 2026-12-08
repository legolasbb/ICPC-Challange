"""Versioned role prompt templates and task builders for unmodified `agy` subagents."""

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .contracts import MAX_TASK_TEXT_CHARS

PROMPT_VERSION = 1
MAX_TASK_CHARS = MAX_TASK_TEXT_CHARS

DEFAULT_PROBLEM_SUMMARY = (
    "Maximize the sum of at most count_limit unique zero-based indices chosen from positive "
    "integer weights read as JSON {values, count_limit} on stdin, printing a JSON array of "
    "selected indices on stdout."
)

_DEFAULT_ROLE_PROMPTS: dict[str, str] = {
    "strategist": (
        "You are Strategist (Neon) in read-only planning mode (--mode plan). Do NOT modify files. "
        "Review the incumbent file, deterministic score, recent dev trials, stall count, and "
        "active operator instructions. Start with 'ACTION: EXPLORE', 'ACTION: REFINE', or "
        "'ACTION: STOP' followed by HYPOTHESIS and a concise BRIEF."
    ),
    "designer": (
        "You are Algorithmic Designer (Carbon) in read-only planning mode (--mode plan). Do NOT "
        "modify files. Inspect the incumbent file and Strategist's brief, then propose ONE "
        "concrete algorithmic mechanism or hybrid with APPROACH, MECHANISM, EXPECTED_BENEFIT, "
        "and FAILURE_MODE."
    ),
    "implementer": (
        "You are Implementer in an isolated candidate workspace (--mode accept-edits --sandbox). "
        "Implement Strategist's brief (and Carbon's design if provided) directly in the allowed "
        "files only. Respect all operator instructions, create no symlinks or out-of-scope files, "
        "and finish with a brief summary of your change."
    ),
}

_ACTION_LINE = re.compile(r"(?im)^\s*(?:[-*]\s*)?action\s*[:=]\s*(explore|refine|stop)\b")
_REPO_PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"


def load_role_prompt(role_name: str, prompts_dir: Path | None = None) -> str:
    """Load editable `prompts/<role_name>.md` if present, else fall back to built-in default."""
    if role_name not in _DEFAULT_ROLE_PROMPTS:
        raise ValueError(f"unsupported role prompt: {role_name!r}")
    search_dirs = [prompts_dir] if prompts_dir is not None else [_REPO_PROMPTS_DIR]
    for directory in search_dirs:
        if directory is None:
            continue
        candidate = directory / f"{role_name}.md"
        if candidate.is_file() and not candidate.is_symlink():
            text = candidate.read_text(encoding="utf-8").strip()
            if text:
                return text
    return _DEFAULT_ROLE_PROMPTS[role_name]


def parse_strategist_action(
    summary: str, *, stalled_trials: int = 0, explore_after_stalls: int = 2
) -> tuple[str, str]:
    """Extract ACTION (explore|refine|stop) from Strategist prose with safe fallback."""
    match = _ACTION_LINE.search(summary)
    if match is not None:
        return match.group(1).lower(), summary.strip()
    fallback = "explore" if stalled_trials >= explore_after_stalls else "refine"
    return fallback, summary.strip()


def _encode_context(context: dict[str, Any]) -> str:
    return json.dumps(
        context, separators=(",", ":"), sort_keys=True, allow_nan=False, ensure_ascii=False
    )


def _format_task_prompt(role_tag: str, role_instructions: str, context: dict[str, Any]) -> str:
    prefix = f"[prompt=v{PROMPT_VERSION} {role_tag}]\n{role_instructions}\n\nContext JSON:\n"
    encoded = _encode_context(context)
    prompt = prefix + encoded
    if len(prompt) <= MAX_TASK_CHARS:
        return prompt
    # Only drop oldest history entries if an extreme payload exceeds the OS-safe task ceiling;
    # never corrupt JSON or truncate strategy_brief / design_proposal unnecessarily.
    trimmed = dict(context)
    for key in ("recent_trials", "recent_rejections"):
        items = trimmed.get(key)
        if isinstance(items, list) and len(items) > 1:
            while len(items) > 1 and len(prefix + _encode_context(trimmed)) > MAX_TASK_CHARS:
                items = items[1:]
                trimmed[key] = items
    prompt = prefix + _encode_context(trimmed)
    if len(prompt) <= MAX_TASK_CHARS:
        return prompt
    raise ValueError(f"formatted task prompt exceeds {MAX_TASK_CHARS} characters")


def _attach_size_context(
    context: dict[str, Any],
    *,
    incumbent_size_bytes: int | None,
    max_source_bytes: int | None,
    recent_rejections: Sequence[Mapping[str, Any]],
) -> None:
    if incumbent_size_bytes is not None:
        context["incumbent_size_bytes"] = incumbent_size_bytes
    if max_source_bytes is not None:
        context["max_source_bytes"] = max_source_bytes
    if incumbent_size_bytes is not None and max_source_bytes is not None:
        context["remaining_source_bytes"] = max(0, max_source_bytes - incumbent_size_bytes)
    if recent_rejections:
        context["recent_rejections"] = list(recent_rejections)


def build_strategist_prompt(
    *,
    campaign_id: str,
    problem_summary: str,
    entrypoint: str,
    allowed_paths: Sequence[str],
    incumbent_hash: str,
    incumbent_score: float | int | None,
    recent_trials: Sequence[Mapping[str, Any]],
    active_instructions: Sequence[Mapping[str, Any]],
    stalled_trials: int = 0,
    remaining_calls: int | None = None,
    prompts_dir: Path | None = None,
    incumbent_size_bytes: int | None = None,
    max_source_bytes: int | None = None,
    recent_rejections: Sequence[Mapping[str, Any]] = (),
    last_attempt_improved: bool = False,
    explore_after_stalls: int = 2,
) -> str:
    """Build the versioned Strategist (Neon, --mode plan) prompt."""
    instructions = load_role_prompt("strategist", prompts_dir)
    context: dict[str, Any] = {
        "campaign_id": campaign_id,
        "problem": problem_summary,
        "entrypoint": entrypoint,
        "allowed_paths": list(allowed_paths),
        "incumbent_hash": incumbent_hash,
        "incumbent_score": incumbent_score,
        "stalled_trials": stalled_trials,
        "last_attempt_improved": last_attempt_improved,
        "explore_after_stalls": explore_after_stalls,
        "recent_trials": list(recent_trials[-6:]),
        "operator_instructions": list(active_instructions),
        "remaining_calls": remaining_calls,
    }
    _attach_size_context(
        context,
        incumbent_size_bytes=incumbent_size_bytes,
        max_source_bytes=max_source_bytes,
        recent_rejections=recent_rejections,
    )
    return _format_task_prompt("role=strategist mode=plan", instructions, context)


def build_designer_prompt(
    *,
    campaign_id: str,
    problem_summary: str,
    entrypoint: str,
    incumbent_hash: str,
    incumbent_score: float | int | None,
    strategy_brief: str,
    recent_trials: Sequence[Mapping[str, Any]],
    active_instructions: Sequence[Mapping[str, Any]],
    prompts_dir: Path | None = None,
    incumbent_size_bytes: int | None = None,
    max_source_bytes: int | None = None,
    recent_rejections: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Build the versioned Algorithmic Designer (Carbon, --mode plan) prompt."""
    instructions = load_role_prompt("designer", prompts_dir)
    context: dict[str, Any] = {
        "campaign_id": campaign_id,
        "problem": problem_summary,
        "entrypoint": entrypoint,
        "incumbent_hash": incumbent_hash,
        "incumbent_score": incumbent_score,
        "strategy_brief": strategy_brief,
        "recent_trials": list(recent_trials[-6:]),
        "operator_instructions": list(active_instructions),
    }
    _attach_size_context(
        context,
        incumbent_size_bytes=incumbent_size_bytes,
        max_source_bytes=max_source_bytes,
        recent_rejections=recent_rejections,
    )
    return _format_task_prompt("role=designer mode=plan", instructions, context)


def build_coding_task_prompt(
    *,
    campaign_id: str,
    problem_summary: str,
    entrypoint: str,
    allowed_paths: Sequence[str],
    incumbent_hash: str,
    incumbent_score: float | int | None,
    recent_trials: Sequence[Mapping[str, Any]],
    active_instructions: Sequence[Mapping[str, Any]],
    remaining_calls: int | None = None,
    strategy_brief: str | None = None,
    design_proposal: str | None = None,
    prompts_dir: Path | None = None,
    incumbent_size_bytes: int | None = None,
    max_source_bytes: int | None = None,
    recent_rejections: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Build the versioned Implementer (--mode accept-edits) prompt."""
    instructions = load_role_prompt("implementer", prompts_dir)
    context: dict[str, Any] = {
        "campaign_id": campaign_id,
        "problem": problem_summary,
        "entrypoint": entrypoint,
        "allowed_paths": list(allowed_paths),
        "incumbent_hash": incumbent_hash,
        "incumbent_score": incumbent_score,
        "recent_trials": list(recent_trials[-6:]),
        "operator_instructions": list(active_instructions),
        "remaining_calls": remaining_calls,
    }
    _attach_size_context(
        context,
        incumbent_size_bytes=incumbent_size_bytes,
        max_source_bytes=max_source_bytes,
        recent_rejections=recent_rejections,
    )
    if strategy_brief:
        context["strategy_brief"] = strategy_brief
    if design_proposal:
        context["design_proposal"] = design_proposal
    return _format_task_prompt("role=implementer mode=accept-edits", instructions, context)


def build_plan_task_prompt(
    *,
    campaign_id: str,
    problem_summary: str,
    entrypoint: str,
    incumbent_hash: str,
    incumbent_score: float | int | None,
    recent_trials: Sequence[Mapping[str, Any]],
    active_instructions: Sequence[Mapping[str, Any]],
    prompts_dir: Path | None = None,
) -> str:
    """Build a concise read-only analysis/planning prompt for `agy --mode plan`."""
    return build_strategist_prompt(
        campaign_id=campaign_id,
        problem_summary=problem_summary,
        entrypoint=entrypoint,
        allowed_paths=(entrypoint,),
        incumbent_hash=incumbent_hash,
        incumbent_score=incumbent_score,
        recent_trials=recent_trials,
        active_instructions=active_instructions,
        prompts_dir=prompts_dir,
    )
