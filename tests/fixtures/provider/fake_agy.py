#!/usr/local/bin/python3
"""Standalone CLI fixture. Never authenticates or uses the network."""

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
    command = "/usage" if args[1] == "/usage" else "inference"
trace = Path("trace.jsonl")
if trace.exists():
    with trace.open("a") as log:
        api_credentials = any(
            name in os.environ
            for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS")
        )
        log.write(json.dumps({"command": command, "api_credentials": api_credentials}) + "\n")

if command == "--version":
    print("agy test-1.0")
elif command == "--help":
    timeout = "--print-timeout-hint" if case == "unsupported" else "--print-timeout"
    print(f"--print --model --output-format --mode --sandbox {timeout} --json-schema")
elif command == "models":
    print("Available models:\nfixture-neon\nfixture-carbon\nfixture-hydrogen")
elif command == "/usage":
    print("Account: user@example.invalid")
    if case == "unknown_quota":
        print("Shared credits reset later today")
    else:
        print("shared: 50 calls remaining; resets at 2050-01-01T04:00:00Z")
        print("hydrogen: 5 calls remaining; resets at 2050-01-01T04:00:00Z")
elif command == "inference":
    job = json.loads(args[1].split("\n")[-1])
    model = args[args.index("--model") + 1]
    schema = json.loads(args[args.index("--json-schema") + 1])
    assert "summary" in schema["required"]
    assert args[args.index("--output-format") + 1] == "json"
    assert "--sandbox" in args
    assert "--mode=default" in args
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

    result = {
        "version": 1,
        "job_id": "unbound:result" if case == "unbound" else job["job_id"],
        "parent_hash": job["parent_hash"],
        "status": "ready",
        "summary": "READY",
    }
    envelope = {
        "status": "SUCCESS",
        "response": json.dumps(result),
        "conversation_id": "fixture:conversation",
        "model": "unexpected-model" if case == "model_mismatch" else model,
        "usage": {"input_tokens": 12, "output_tokens": 3},
        "tool_calls": [{"status": "DENIED"}] if case == "tool_denial" else [],
    }
    if case == "stderr_denial":
        print("Error: TOOL_PERMISSION_DENIED fixture denied a tool", file=sys.stderr)
    if case == "missing_model":
        del envelope["model"]
    print(json.dumps(envelope))
else:
    raise SystemExit(f"unexpected fake CLI command: {command}")
