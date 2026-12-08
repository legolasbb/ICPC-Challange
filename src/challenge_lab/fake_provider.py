"""Scriptable offline fake `agy` v1.5.25 CLI executable for workflow tests, verify, and demo.

Simulates an unmodified `agy` coding subagent editing files directly inside its isolated
candidate working directory (`Path.cwd()`). Never authenticates or accesses the network.
"""

import json
import os
import sys
from pathlib import Path
from time import sleep
from typing import Any

from .artifacts import atomic_file

FAKE_AGY_VERSION = "agy 1.5.25-fake"
DEFAULT_MODELS = (
    "  * fixture-neon     (default) Primary coding & planning model",
    "  - fixture-carbon   Research & design model",
    "  • fixture-hydrogen Fast coding model",
)
DEFAULT_USAGE: dict[str, Any] = {
    "account": "user@example.invalid",
    "pools": {
        "shared": {"remaining": 50, "resets_at": "2050-01-01T04:00:00Z"},
        "hydrogen": {"remaining": 50, "resets_at": "2050-01-01T04:00:00Z"},
    },
}


def _parse_fixture_dir(argv: list[str]) -> tuple[Path, list[str]]:
    if len(argv) >= 2 and argv[0] == "--fixture-dir":
        return Path(argv[1]), argv[2:]
    return Path.cwd(), argv


def _load_script(fixture_dir: Path) -> dict[str, Any]:
    path = fixture_dir / "fake_script.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _next_step(fixture_dir: Path, script: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    cursor_file = fixture_dir / "fake_cursor.txt"
    index = int(cursor_file.read_text(encoding="utf-8").strip()) if cursor_file.is_file() else 0
    responses = script.get("responses", [])
    atomic_file(cursor_file, str(index + 1).encode())
    if not responses:
        return index, {"summary": "No changes made."}
    entry = responses[index] if index < len(responses) else responses[-1]
    return index, entry


def _append_trace(fixture_dir: Path, record: dict[str, Any]) -> None:
    trace = fixture_dir / "trace.jsonl"
    with trace.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    fixture_dir, args = _parse_fixture_dir(raw_args)
    script = _load_script(fixture_dir)
    if not args:
        print("missing command", file=sys.stderr)
        return 2

    command = args[0]
    if command == "--print":
        command = "inference"
    elif command == "usage":
        command = "usage"

    api_credentials = any(
        name in os.environ
        for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS")
    )

    if command == "--version":
        _append_trace(fixture_dir, {"command": "--version", "api_credentials": api_credentials})
        print(script.get("version", FAKE_AGY_VERSION))
        return 0

    if command == "--help":
        _append_trace(fixture_dir, {"command": "--help", "api_credentials": api_credentials})
        print(
            "--print --model --output-format --mode --sandbox --print-timeout "
            "--settings --effort --disable-slash-commands"
        )
        return 0

    if command == "models":
        _append_trace(fixture_dir, {"command": "models", "api_credentials": api_credentials})
        print("Available models:")
        print("  MODEL              DESCRIPTION")
        print("  -----------------  ----------------------------")
        for line in script.get("models", list(DEFAULT_MODELS)):
            print(line)
        return 0

    if command == "usage":
        assert "--json" in args
        _append_trace(fixture_dir, {"command": "usage", "api_credentials": api_credentials})
        print(json.dumps(script.get("usage", DEFAULT_USAGE), sort_keys=True))
        return 0

    if command == "inference":
        prompt = args[1]
        model = args[args.index("--model") + 1]
        mode = args[args.index("--mode") + 1]
        assert mode in {"accept-edits", "plan"}
        assert args[args.index("--output-format") + 1] == "json"
        assert "--sandbox" in args
        assert "--settings" in args
        assert "--disable-slash-commands" in args
        assert "--mode=default" not in args
        assert "--json-schema" not in args
        assert "--dangerously-skip-permissions" not in args

        effort = args[args.index("--effort") + 1] if "--effort" in args else None
        index, entry = _next_step(fixture_dir, script)
        workspace = Path.cwd()
        _append_trace(
            fixture_dir,
            {
                "command": "inference",
                "index": index,
                "model": model,
                "mode": mode,
                "effort": effort,
                "cwd": str(workspace),
                "has_instructions": "operator_instructions" in prompt,
                "api_credentials": api_credentials,
            },
        )
        if delay := entry.get("delay_seconds", 0):
            sleep(delay)

        if entry.get("kind") == "error":
            error: dict[str, Any] = {"code": entry["code"]}
            if "resets_at" in entry:
                error["resets_at"] = entry["resets_at"]
            print(json.dumps({"status": "FAILED", "error": error}))
            return 42

        tool_calls: list[dict[str, str]] = []
        if mode == "accept-edits":
            for rel_path, content in entry.get("write_files", {}).items():
                target = workspace / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                tool_calls.append({"name": "edit_file", "path": rel_path, "status": "OK"})
            symlink_spec = entry.get("create_symlink")
            if isinstance(symlink_spec, dict):
                link_path = workspace / symlink_spec["path"]
                if link_path.exists() or link_path.is_symlink():
                    link_path.unlink()
                link_path.parent.mkdir(parents=True, exist_ok=True)
                link_path.symlink_to(symlink_spec["target"])
                tool_calls.append({"name": "shell", "status": "OK"})

        envelope = {
            "status": "SUCCESS",
            "response": entry.get("summary", "Updated candidate workspace."),
            "conversation_id": f"fake:conv:{index}",
            "model": model,
            "usage": {"input_tokens": 180, "output_tokens": 90},
            "tool_calls": tool_calls,
        }
        print(json.dumps(envelope, separators=(",", ":"), sort_keys=True))
        return 0

    print(f"unexpected fake provider command: {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
