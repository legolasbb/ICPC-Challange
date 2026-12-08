"""Versioned role prompt templates and task builders for unmodified `agy` subagents."""

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ._wire import dump_json

PROMPT_VERSION = 1
MAX_TASK_CHARS = 4096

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


def _format_task_prompt(role_tag: str, role_instructions: str, context: dict[str, Any]) -> str:
    prefix = f"[prompt=v{PROMPT_VERSION} {role_tag}]\n{role_instructions}\n\nContext JSON:\n"
    encoded = dump_json(context).decode("utf-8")
    prompt = prefix + encoded
    if len(prompt) <= MAX_TASK_CHARS:
        return prompt
    trimmed = dict(context)
    if "recent_trials" in trimmed and isinstance(trimmed["recent_trials"], list):
        trimmed["recent_trials"] = trimmed["recent_trials"][-3:]
    for field in ("design_proposal", "strategy_brief"):
        if isinstance(trimmed.get(field), str) and len(trimmed[field]) > 600:
            trimmed[field] = trimmed[field][:600]
    encoded = dump_json(trimmed).decode("utf-8")
    prompt = prefix + encoded
    if len(prompt) > MAX_TASK_CHARS:
        prompt = prompt[: MAX_TASK_CHARS - 1] + "}"
    return prompt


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
        "recent_trials": list(recent_trials[-6:]),
        "operator_instructions": list(active_instructions),
        "remaining_calls": remaining_calls,
    }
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
) -> str:
    """Build the versioned Algorithmic Designer (Carbon, --mode plan) prompt."""
    instructions = load_role_prompt("designer", prompts_dir)
    context: dict[str, Any] = {
        "campaign_id": campaign_id,
        "problem": problem_summary,
        "entrypoint": entrypoint,
        "incumbent_hash": incumbent_hash,
        "incumbent_score": incumbent_score,
        "strategy_brief": strategy_brief[:1024],
        "recent_trials": list(recent_trials[-6:]),
        "operator_instructions": list(active_instructions),
    }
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
    if strategy_brief:
        context["strategy_brief"] = strategy_brief[:1024]
    if design_proposal:
        context["design_proposal"] = design_proposal[:1200]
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
