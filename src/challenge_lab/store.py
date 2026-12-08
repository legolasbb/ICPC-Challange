"""SQLite ownership, durable audit and command receipt persistence."""

import fcntl
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from stat import S_IMODE
from typing import Any

from ._schema import MIGRATIONS
from ._wire import dump_json, require_hash, require_identifier, require_text
from .artifacts import Artifacts
from .clock import Clock, SystemClock, require_utc
from .contracts import Role
from .control import DEFAULT_LIMITS, Command, ControlError, utc_text

Row = sqlite3.Row


def json_text(value: object) -> str:
    return dump_json(value).decode()


def digest(value: object) -> str:
    return sha256(dump_json(value)).hexdigest()


class Store:
    def __init__(self, root: Path, clock: Clock | None = None):
        self.root = root
        self.clock = clock if clock is not None else SystemClock()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        status = root.stat(follow_symlinks=False)
        if not root.is_dir() or root.is_symlink() or status.st_uid != os.geteuid():
            raise ControlError("unsafe_state_directory", "state directory must be controller-owned")
        if S_IMODE(status.st_mode) & 0o077:
            raise ControlError("unsafe_state_directory", "state directory must be private")
        self.lock_fd = os.open(
            root / "supervisor.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            os.close(self.lock_fd)
            raise ControlError("supervisor_busy", "another supervisor owns this state") from error
        try:
            self.db = sqlite3.connect(root / "controller.sqlite3", isolation_level=None)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys = ON")
            if self.db.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
                raise ControlError("storage_unavailable", "SQLite WAL is unavailable")
            self.db.execute("PRAGMA synchronous = FULL")
            self._migrate()
            self.artifacts = Artifacts(root / "artifacts")
            self.workspaces = root / "attempts"
            self.workspaces.mkdir(mode=0o700, exist_ok=True)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        try:
            if hasattr(self, "db"):
                self.db.close()
        finally:
            os.close(self.lock_fd)

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _migrate(self) -> None:
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > len(MIGRATIONS):
            raise ControlError(
                "unsupported_schema", "database schema is newer than this controller"
            )
        for index, migration in enumerate(MIGRATIONS[version:], start=version + 1):
            self.db.executescript(
                f"BEGIN IMMEDIATE;\n{migration}\nPRAGMA user_version = {index};\nCOMMIT;"
            )

    @contextmanager
    def write(self) -> Iterator[None]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def now(self) -> str:
        return utc_text(self.clock.now())

    def row(self, sql: str, *parameters: object) -> Row | None:
        return self.db.execute(sql, parameters).fetchone()

    def campaign(self, campaign_id: str) -> Row:
        row = self.row("SELECT * FROM campaigns WHERE id = ?", campaign_id)
        if row is None:
            raise ControlError("not_found", "campaign not found")
        return row

    def config(self, campaign_id: str) -> tuple[dict[str, int], dict[str, str]]:
        row = self.row(
            "SELECT limits, models FROM config_revisions WHERE campaign_id = ? "
            "ORDER BY revision DESC LIMIT 1",
            campaign_id,
        )
        if row is None:
            raise ControlError("not_found", "campaign configuration not found")
        return json.loads(row["limits"]), json.loads(row["models"])

    def campaign_usage(self, campaign_id: str, *, excluding_attempt: str | None = None) -> Row:
        return self.row(
            "SELECT count(*) FILTER (WHERE jobs.kind IN ('local', 'restore', 'compare')) AS trials,"
            " count(*) FILTER (WHERE jobs.kind IN ('provider', 'review')) AS calls,"
            " coalesce(sum(reserved_wall_seconds), 0) AS reserved_wall_seconds"
            " FROM attempts JOIN jobs ON jobs.id = attempts.job_id WHERE jobs.campaign_id = ?"
            " AND attempts.usage_status != 'not_launched' AND attempts.id IS NOT ?",
            campaign_id,
            excluding_attempt,
        )

    def save_config(
        self, campaign_id: str, revision: int, limits: dict[str, int], models: dict[str, str]
    ) -> None:
        config_hash = digest({"limits": limits, "models": models})
        self.db.execute(
            "INSERT INTO config_revisions VALUES (?, ?, ?, ?, ?, ?)",
            (campaign_id, revision, config_hash, json_text(limits), json_text(models), self.now()),
        )
        self.db.execute(
            "UPDATE campaigns SET config_hash = ? WHERE id = ?", (config_hash, campaign_id)
        )

    def register_artifact(self, artifact_hash: str, size: int) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO artifacts(hash, size, created_at) VALUES (?, ?, ?)",
            (artifact_hash, size, self.now()),
        )

    def create_campaign(
        self,
        campaign_id: str,
        *,
        spec_hash: str,
        evaluation_hash: str,
        deadline: datetime,
        families: tuple[str, ...],
        synthetic: bool = False,
        baseline: bytes | None = None,
        limits: dict[str, int] | None = None,
    ) -> None:
        require_identifier(campaign_id, "campaign_id")
        require_hash(spec_hash, "spec_hash")
        require_hash(evaluation_hash, "evaluation_hash")
        require_utc(deadline)
        for family in families:
            require_identifier(family, "family_id")
        if baseline is not None and not synthetic:
            raise ControlError(
                "evaluator_unavailable", "baseline requires an independent evaluator"
            )
        baseline_hash = None if baseline is None else self.artifacts.put(baseline)
        with self.write():
            self.db.execute(
                "INSERT INTO campaigns(id, spec_hash, evaluation_hash, config_hash, deadline, "
                "synthetic, heartbeat) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    campaign_id,
                    spec_hash,
                    evaluation_hash,
                    "",
                    utc_text(deadline),
                    int(synthetic),
                    self.now(),
                ),
            )
            self.db.executemany(
                "INSERT INTO families(campaign_id, id) VALUES (?, ?)",
                [(campaign_id, family) for family in (*families, "controller:maintenance")],
            )
            self.save_config(campaign_id, 0, {**DEFAULT_LIMITS, **(limits or {})}, {})
            if baseline_hash is not None and baseline is not None:
                self.register_artifact(baseline_hash, len(baseline))
                self.db.execute(
                    "INSERT INTO candidates (campaign_id, hash, spec_hash, evaluation_hash, "
                    "raw_score, ranking, validated, approved, created_at) "
                    "VALUES (?, ?, ?, ?, 0, 0, 1, 1, ?)",
                    (campaign_id, baseline_hash, spec_hash, evaluation_hash, self.now()),
                )
                self.db.execute(
                    "UPDATE campaigns SET incumbent = ? WHERE id = ?", (baseline_hash, campaign_id)
                )
            self.event(campaign_id, "campaign_created", artifact_hash=baseline_hash)

    def record_provider_observation(
        self,
        campaign_id: str,
        status: str,
        *,
        source: str,
        observed_at: datetime,
        reset_at: datetime | None = None,
    ) -> None:
        """Accept sanitized availability observations from trusted controller integrations."""
        if status not in {"available", "auth_missing", "credits_blocked", "cooldown"}:
            raise ValueError("unsupported provider status")
        require_identifier(source, "provider observation source")
        require_utc(observed_at)
        if reset_at is not None:
            require_utc(reset_at)
            if status != "cooldown" or reset_at <= observed_at:
                raise ValueError("reset time must follow the cooldown observation")
        with self.write():
            self.campaign(campaign_id)
            self.db.execute(
                "INSERT INTO provider_observations("
                "campaign_id, status, source, observed_at, reset_at) VALUES (?, ?, ?, ?, ?)",
                (
                    campaign_id,
                    status,
                    source,
                    utc_text(observed_at),
                    None if reset_at is None else utc_text(reset_at),
                ),
            )
            self.event(campaign_id, "provider_observed", reason=status)

    def replace_discovered_models(
        self, campaign_id: str, role: Role, discovered: tuple[str, ...]
    ) -> None:
        if not isinstance(role, Role) or len(discovered) > 256:
            raise ValueError("invalid discovered model list")
        for model in discovered:
            require_text(model, "model_id", 128)
        with self.write():
            self.campaign(campaign_id)
            self.db.execute(
                "DELETE FROM discovered_models WHERE campaign_id = ? AND role = ?",
                (campaign_id, role),
            )
            self.db.executemany(
                "INSERT INTO discovered_models VALUES (?, ?, ?)",
                [(campaign_id, role, model) for model in sorted(set(discovered))],
            )
            self.event(campaign_id, "models_discovered", reason=role)

    def event(
        self,
        campaign_id: str,
        action: str,
        *,
        actor: str = "controller",
        reason: str | None = None,
        artifact_hash: str | None = None,
        request_id: str | None = None,
        job_id: str | None = None,
    ) -> None:
        self.db.execute(
            "INSERT INTO events(campaign_id, actor, action, reason, artifact_hash, request_id, "
            "job_id, timestamp) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (campaign_id, actor, action, reason, artifact_hash, request_id, job_id, self.now()),
        )

    def submit(self, command: Command, actor: str, deadline: datetime) -> dict[str, Any]:
        payload_hash = digest(
            {
                "campaign_id": command.campaign_id,
                "expected_revision": command.expected_revision,
                "action": command.action,
                "payload": command.payload,
            }
        )
        with self.write():
            previous = self.row(
                "SELECT payload_hash, actor, initial_receipt FROM commands WHERE request_id = ?",
                command.request_id,
            )
            if previous is not None:
                if previous["payload_hash"] != payload_hash or previous["actor"] != actor:
                    raise ControlError("request_conflict", "request ID is already bound")
                return json.loads(previous["initial_receipt"])
            campaign = self.campaign(command.campaign_id)
            revision = campaign["revision"]
            if deadline <= self.clock.now():
                raise ControlError("deadline_exceeded", "request deadline has elapsed")
            stale = command.expected_revision != revision
            state = "rejected" if stale else "accepted"
            receipt = {
                "request_id": command.request_id,
                "campaign_id": command.campaign_id,
                "state": state,
                "revision": revision,
                "reason": "stale_revision" if stale else None,
                "effective_at": self.now() if stale else None,
                "accepted_at": self.now() if not stale else None,
            }
            encoded = json_text(receipt)
            self.db.execute(
                "INSERT INTO commands VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    command.request_id,
                    command.campaign_id,
                    actor,
                    command.action,
                    json_text(command.payload),
                    payload_hash,
                    command.expected_revision,
                    state,
                    encoded,
                    encoded,
                ),
            )
            self.event(
                command.campaign_id,
                f"command_{state}",
                actor=actor,
                reason=receipt["reason"],
                request_id=command.request_id,
            )
            return receipt

    def receipt(self, campaign_id: str, request_id: str) -> dict[str, Any]:
        row = self.row(
            "SELECT receipt FROM commands WHERE campaign_id = ? AND request_id = ?",
            campaign_id,
            request_id,
        )
        if row is None:
            raise ControlError("not_found", "command receipt not found")
        return json.loads(row["receipt"])
