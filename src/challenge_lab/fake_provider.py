"""Scriptable offline fake Antigravity CLI executable for tests, verify, and demo.

Never authenticates, never touches live credentials, and never accesses the network.
"""

import json
import os
import sys
from pathlib import Path
from typing import Any

FAKE_AGY_VERSION = "agy fake-workflow-1.0"
DEFAULT_MODELS = ("fixture-neon", "fixture-carbon", "fixture-hydrogen")
DEFAULT_USAGE_LINES = (
    "Account: user@example.invalid",
    "shared: 50 calls remaining; resets at 2050-01-01T04:00:00Z",
    "hydrogen: 50 calls remaining; resets at 2050-01-01T04:00:00Z",
)


def _load_script(workspace: Path) -> dict[str, Any]:
    path = workspace / "fake_script.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _next_response(workspace: Path, script: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    cursor_file = workspace / "fake_cursor.txt"
    index = int(cursor_file.read_text(encoding="utf-8").strip()) if cursor_file.is_file() else 0
    responses = script.get("responses", [])
    cursor_file.write_text(str(index + 1), encoding="utf-8")
    if not responses:
        return index, {"summary": "READY"}
    entry = responses[index] if index < len(responses) else responses[-1]
    return index, entry


def _extract_prompt_context(task: str) -> dict[str, Any]:
    lines = task.splitlines()
    if len(lines) < 2:
        return {}
    try:
        data = json.loads(lines[-1])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _resolve_placeholders(value: Any, *, parent_hash: str, directive_ids: list[str]) -> Any:
    if value == "$PARENT_HASH":
        return parent_hash
    if value == "$DIRECTIVE_IDS":
        return directive_ids
    if isinstance(value, dict):
        return {
            key: _resolve_placeholders(item, parent_hash=parent_hash, directive_ids=directive_ids)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _resolve_placeholders(item, parent_hash=parent_hash, directive_ids=directive_ids)
            for item in value
        ]
    return value


def _append_trace(workspace: Path, record: dict[str, Any]) -> None:
    trace = workspace / "trace.jsonl"
    with trace.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    workspace = Path.cwd()
    script = _load_script(workspace)
    if not args:
        print("missing command", file=sys.stderr)
        return 2

    command = args[0]
    if command == "--print":
        command = "/usage" if len(args) > 1 and args[1] == "/usage" else "inference"

    api_credentials = any(
        name in os.environ
        for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS")
    )

    if command == "--version":
        _append_trace(workspace, {"command": "--version", "api_credentials": api_credentials})
        print(script.get("version", FAKE_AGY_VERSION))
        return 0

    if command == "--help":
        _append_trace(workspace, {"command": "--help", "api_credentials": api_credentials})
        print("--print --model --output-format --mode --sandbox --print-timeout --json-schema")
        return 0

    if command == "models":
        _append_trace(workspace, {"command": "models", "api_credentials": api_credentials})
        models = script.get("models", list(DEFAULT_MODELS))
        print("Available models:")
        for model in models:
            print(model)
        return 0

    if command == "/usage":
        _append_trace(workspace, {"command": "/usage", "api_credentials": api_credentials})
        for line in script.get("usage_lines", list(DEFAULT_USAGE_LINES)):
            print(line)
        return 0

    if command == "inference":
        prompt = args[1]
        job = json.loads(prompt.split("\n")[-1])
        model = args[args.index("--model") + 1]
        assert args[args.index("--output-format") + 1] == "json"
        assert "--sandbox" in args
        assert "--mode=default" in args
        assert "--dangerously-skip-permissions" not in args

        index, entry = _next_response(workspace, script)
        _append_trace(
            workspace,
            {
                "command": "inference",
                "index": index,
                "job_id": job["job_id"],
                "role": job["role"],
                "model": model,
                "api_credentials": api_credentials,
            },
        )

        if entry.get("kind") == "error":
            error: dict[str, Any] = {"code": entry["code"]}
            if "resets_at" in entry:
                error["resets_at"] = entry["resets_at"]
            print(json.dumps({"status": "FAILED", "error": error}))
            return 42

        context = _extract_prompt_context(job.get("task", ""))
        directive_ids = [
            item["id"]
            for item in context.get("instructions", [])
            if isinstance(item, dict) and item.get("priority") == "directive" and "id" in item
        ]
        summary_payload = _resolve_placeholders(
            entry["summary"],
            parent_hash=job["parent_hash"],
            directive_ids=directive_ids,
        )
        summary_text = (
            summary_payload
            if isinstance(summary_payload, str)
            else json.dumps(summary_payload, separators=(",", ":"), sort_keys=True)
        )
        result: dict[str, Any] = {
            "version": 1,
            "job_id": job["job_id"],
            "parent_hash": job["parent_hash"],
            "status": entry.get("status", "ready"),
            "summary": summary_text,
        }
        artifact_paths = entry.get("artifact_paths")
        if artifact_paths:
            result["artifact_paths"] = artifact_paths

        envelope = {
            "status": "SUCCESS",
            "response": json.dumps(result, separators=(",", ":"), sort_keys=True),
            "conversation_id": f"fake:conv:{index}",
            "model": model,
            "usage": {"input_tokens": 120, "output_tokens": 60},
            "tool_calls": [],
        }
        print(json.dumps(envelope, separators=(",", ":"), sort_keys=True))
        return 0

    print(f"unexpected fake provider command: {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
