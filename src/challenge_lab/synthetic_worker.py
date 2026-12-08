"""Canned evaluation subprocess used exclusively by synthetic campaigns."""

import os
import signal
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from ._wire import check_fields, dump_json, load_json, require_integer
from .artifacts import atomic_file
from .control import utc_text

SOURCE_FORMAT = "challenge-lab-synthetic-v1"
PREPARED_INPUT = "prepared-input.json"
START_PROOF = "started"
COMPLETION_PROOF = "completed-at"


def main() -> int:
    workspace = Path(sys.argv[1])
    lock_fd = int(sys.argv[2])
    try:
        # Keep the inherited lease lock open until no more output can be written.
        packet = load_json((workspace / PREPARED_INPUT).read_bytes())
        deadline_ns = packet["deadline_ns"]
        remaining_ns = deadline_ns - time.monotonic_ns()
        if remaining_ns <= 0 or (workspace / "stop").exists():
            return 1
        signal.setitimer(signal.ITIMER_REAL, remaining_ns / 1_000_000_000)
        # Recovery can resume a prepared packet until the worker durably starts it.
        atomic_file(workspace / START_PROOF, b"")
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
        # Attest only after the result and its directory entry are durable.
        completed_at = utc_text(datetime.now(UTC))
        if completed_at >= packet["lease_expiry"] or time.monotonic_ns() >= deadline_ns:
            return 1
        atomic_file(workspace / COMPLETION_PROOF, completed_at.encode("ascii"))
    finally:
        # Do not unlock explicitly because the parent may still be closing its duplicate.
        os.close(lock_fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
