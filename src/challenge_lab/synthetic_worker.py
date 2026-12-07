"""Canned evaluation subprocess used exclusively by synthetic campaigns."""

import os
import signal
import sys
import time
from pathlib import Path

from ._wire import check_fields, dump_json, load_json, require_integer
from .artifacts import atomic_file

SOURCE_FORMAT = "challenge-lab-synthetic-v1"


def main() -> int:
    workspace = Path(sys.argv[1])
    lock_fd = int(sys.argv[2])
    try:
        # Keep the inherited lease lock open until no more output can be written.
        packet = load_json((workspace / "input.json").read_bytes())
        signal.alarm(packet["timeout_seconds"] + 1)
        parameters = packet["parameters"]
        delay_ms = parameters.get("delay_ms", 0)
        require_integer(delay_ms, "delay_ms", 0, 3_600_000)
        finish_at = time.monotonic() + delay_ms / 1000
        while time.monotonic() < finish_at:
            if (workspace / "stop").exists():
                return 1
            time.sleep(min(0.05, max(0, finish_at - time.monotonic())))
        if (workspace / "stop").exists():
            return 1
        if parameters.get("fail") is True:
            return 1
        source = packet["source"]
        if source is None:
            score = parameters.get("score", 1)
            require_integer(score, "score", -1_000_000, 1_000_000)
            source = {"format": SOURCE_FORMAT, "score": score, "input_hash": packet["input_hash"]}
        values = check_fields(source, {"format", "score"}, {"input_hash"})
        if values["format"] != SOURCE_FORMAT:
            return 1
        require_integer(values["score"], "score", -1_000_000, 1_000_000)
        result = dump_json({"attempt_id": packet["attempt_id"], "source": source}) + b"\n"
        if len(result) > packet["output_limit"]:
            return 1
        atomic_file(workspace / "completed.json", result)
    finally:
        # Do not unlock explicitly because the parent may still be closing its duplicate.
        os.close(lock_fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
