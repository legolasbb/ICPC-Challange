#!/usr/local/bin/python3
"""Standalone fake `agy` v1.5.25 CLI fixture. Never authenticates or uses the network."""

import json
import os
import signal
import sys
import time
from pathlib import Path

args = sys.argv[1:]
mode_file = Path("fixture-mode")
case = mode_file.read_text().strip() if mode_file.is_file() else "success"
command = args[0]
if command == "--print":
    command = "inference"
elif command == "usage":
    command = "usage"

trace = Path("trace.jsonl")
if trace.exists():
    with trace.open("a") as log:
        api_credentials = any(
            name in os.environ
            for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS")
        )
        record = {"command": command, "api_credentials": api_credentials}
        if command == "inference":
            record["mode"] = args[args.index("--mode") + 1]
            if "--effort" in args:
                record["effort"] = args[args.index("--effort") + 1]
            record["settings"] = args[args.index("--settings") + 1]
        log.write(json.dumps(record) + "\n")

if command == "--version":
    print("agy test-1.0")
elif command == "--help":
    timeout = "--print-timeout-hint" if case == "unsupported" else "--print-timeout"
    print(
        f"--print --model --output-format --mode --sandbox {timeout} "
        "--settings --effort --disable-slash-commands"
    )
elif command == "models":
    print("Available models:")
    print("  MODEL              DESCRIPTION")
    print("  -----------------  -------------------------")
    print("  * fixture-neon     (default) Strategist/coding model")
    print("  - fixture-carbon   Design/research model")
    print("  • fixture-hydrogen Fast coding model")
elif command == "usage":
    assert "--json" in args
    if case == "unknown_quota":
        print(
            json.dumps(
                {
                    "account": "user@example.invalid",
                    "note": "Shared credits reset later today",
                }
            )
        )
    else:
        print(
            json.dumps(
                {
                    "account": "user@example.invalid",
                    "pools": {
                        "shared": {
                            "remaining": 50,
                            "resets_at": "2050-01-01T04:00:00Z",
                        },
                        "hydrogen": {
                            "remaining": 5,
                            "resets_at": "2050-01-01T04:00:00Z",
                        },
                    },
                }
            )
        )
elif command == "inference":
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
    assert args[args.index("--print-timeout") + 1].endswith("s")
    print("Authorization: Bearer synthetic-secret", file=sys.stderr)
    print("refresh_token=synthetic-refresh user@example.invalid", file=sys.stderr)
    if case == "timeout":
        time.sleep(20)
    if case == "crash":
        print('{"status":', flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
    if case == "output_limit":
        print("x" * 80000)
        raise SystemExit(0)
    if case == "malformed":
        print('{"status":')
        raise SystemExit(0)
    if case in {"throttle", "unknown_throttle", "auth", "entitlement"}:
        code = {
            "throttle": "RATE_LIMITED",
            "unknown_throttle": "RATE_LIMITED",
            "auth": "UNAUTHENTICATED",
            "entitlement": "MODEL_NOT_ENTITLED",
        }[case]
        error = {"code": code}
        if case == "throttle":
            error["resets_at"] = "2050-01-01T01:00:00Z"
        print(json.dumps({"status": "FAILED", "error": error}))
        raise SystemExit(42)

    if case == "unbound":
        response = json.dumps(
            {
                "version": 1,
                "job_id": "unbound:result",
                "parent_hash": "a" * 64,
                "status": "ready",
                "summary": "READY",
            }
        )
    else:
        response = "READY"

    tool_calls = (
        [{"name": "edit_file", "status": "DENIED"}]
        if case == "tool_denial"
        else [{"name": "read_file", "status": "OK"}]
    )
    envelope = {
        "status": "SUCCESS",
        "response": response,
        "conversation_id": "fixture:conversation",
        "model": "unexpected-model" if case == "model_mismatch" else model,
        "usage": {"input_tokens": 12, "output_tokens": 3},
        "tool_calls": tool_calls,
    }
    if case == "stderr_denial":
        print("Error: TOOL_PERMISSION_DENIED fixture denied a tool", file=sys.stderr)
    if case == "missing_model":
        del envelope["model"]
    print(json.dumps(envelope))
else:
    raise SystemExit(f"unexpected fake CLI command: {command}")
