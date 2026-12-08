"""Versioned task prompts for delegating coding and planning work to unmodified `agy`."""

from collections.abc import Mapping, Sequence
from typing import Any

from ._wire import dump_json

PROMPT_VERSION = 1
MAX_TASK_CHARS = 4096

DEFAULT_PROBLEM_SUMMARY = (
    "Maximize the sum of at most count_limit unique zero-based indices chosen from positive "
    "integer weights read as JSON {values, count_limit} on stdin, printing a JSON array of "
    "selected indices on stdout."
)


def _format_task_prompt(header: str, context: dict[str, Any]) -> str:
    encoded = dump_json(context).decode("utf-8")
    prompt = f"{header}\nContext JSON:\n{encoded}"
    if len(prompt) <= MAX_TASK_CHARS:
        return prompt
    trimmed = dict(context)
    if "recent_trials" in trimmed and isinstance(trimmed["recent_trials"], list):
        trimmed["recent_trials"] = trimmed["recent_trials"][-3:]
    encoded = dump_json(trimmed).decode("utf-8")
    prompt = f"{header}\nContext JSON:\n{encoded}"
    if len(prompt) > MAX_TASK_CHARS:
        prompt = prompt[: MAX_TASK_CHARS - 1] + "}"
    return prompt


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
) -> str:
    """Build a concise versioned coding prompt for `agy --mode accept-edits`."""
    header = (
        f"[prompt=v{PROMPT_VERSION} mode=accept-edits] "
        f"You are working inside an isolated candidate workspace containing `{entrypoint}`. "
        "Edit only the allowed files in this workspace to improve the deterministic evaluation "
        "score over the current incumbent. Respect all active operator instructions, do not "
        "create symlinks or write outside this directory, and briefly summarize your change."
    )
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
    return _format_task_prompt(header, context)


def build_plan_task_prompt(
    *,
    campaign_id: str,
    problem_summary: str,
    entrypoint: str,
    incumbent_hash: str,
    incumbent_score: float | int | None,
    recent_trials: Sequence[Mapping[str, Any]],
    active_instructions: Sequence[Mapping[str, Any]],
) -> str:
    """Build a concise read-only analysis/planning prompt for `agy --mode plan`."""
    header = (
        f"[prompt=v{PROMPT_VERSION} mode=plan] "
        f"Inspect `{entrypoint}` and recent evaluation history in read-only mode. "
        "Propose the highest-leverage algorithmic improvement to test next without modifying files."
    )
    context: dict[str, Any] = {
        "campaign_id": campaign_id,
        "problem": problem_summary,
        "entrypoint": entrypoint,
        "incumbent_hash": incumbent_hash,
        "incumbent_score": incumbent_score,
        "recent_trials": list(recent_trials[-6:]),
        "operator_instructions": list(active_instructions),
    }
    return _format_task_prompt(header, context)
