"""Deterministic dispatch, bounded synthetic work and crash recovery."""

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from ._wire import check_fields, load_json, require_integer
from .actions import MAINTENANCE_FAMILY, add_job, apply_pending, set_job_cancelled
from .artifacts import atomic_file, sync_directory
from .contracts import CampaignMode, Role, _read_time
from .control import ControlError, unsupported_worker_limits, utc_text
from .store import Row, Store, digest, json_text
from .synthetic_worker import COMPLETION_PROOF, PREPARED_INPUT, SOURCE_FORMAT, START_PROOF

PROVIDER_KINDS = {"provider", "review"}
SYNTHETIC_KINDS = {"local", "restore", "compare"}
JOB_GATE_QUERY = (
    "SELECT jobs.*, families.enabled, families.established, approvals.state AS "
    "approval_state, approvals.bound_scope FROM jobs JOIN families ON "
    "families.campaign_id = jobs.campaign_id AND families.id = jobs.family_id "
    "JOIN approvals ON approvals.job_id = jobs.id "
)
BLOCK_RECOVERY = {
    "paused": "Choose a mode explicitly to begin dispatch.",
    "draining": "Choose a mode explicitly once active work finishes.",
    "campaign_deadline": "Use a campaign with an active deadline.",
    "specification_unavailable": "Install and approve the campaign specification.",
    "host_disk_low": "Restore available disk space.",
    "host_memory_low": "Restore available memory.",
    "host_metrics_unavailable": "Restore host resource monitoring.",
    "evaluator_unavailable": "Configure a verified evaluator and isolated runner.",
    "runner_unavailable": "Configure a verified isolated provider runner.",
    "worker_limit_unsupported": "Restore the default CPU and memory settings.",
    "provider_cooldown": "Wait for the recorded quota reset.",
    "provider_reset_unknown": "Reconcile provider quota with the operator.",
    "provider_auth_missing": "Verify entitlement and authenticate the provider.",
    "provider_credits_blocked": "Verify that paid fallback is disabled.",
    "call_budget_exhausted": "Review the configured call limit and reserve.",
    "trial_budget_exhausted": "Review the configured trial limit.",
    "time_budget_exhausted": "Review the configured wall time limit.",
    "family_disabled": "Enable the family if its queued work is still authorized.",
    "approval_required": "Approve the exact queued proposal.",
    "approval_scope_changed": "Queue work under the current evaluation and approval scope.",
    "benchmark_only": "Choose an inference-permitting mode to schedule provider work.",
    "reconciliation_required": "Reconcile the unfinished attempt before dispatch.",
}


def host_metrics(root: Path) -> dict[str, int | float | None]:
    load = os.getloadavg()[0] if hasattr(os, "getloadavg") else None
    disk_free = shutil.disk_usage(root).free
    try:
        with open("/proc/meminfo", encoding="ascii") as file:
            memory = next(
                int(line.split()[1]) * 1024 for line in file if line.startswith("MemAvailable:")
            )
    except (OSError, StopIteration, ValueError):
        # Linux exposes MemAvailable. Synthetic work uses a small fixed process on macOS.
        memory = None
    return {"load_1m": load, "disk_free_bytes": disk_free, "memory_available_bytes": memory}


@dataclass(slots=True)
class Running:
    attempt_id: str
    process: subprocess.Popen
    deadline_ns: int
    stop_reason: str | None = None
    kill_at: float | None = None

    def stop(self, reason: str) -> None:
        if self.stop_reason is None:
            self.stop_reason = reason
            self.kill_at = time.monotonic() + 0.25
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(self.process.pid, signal.SIGTERM)

    def poll(self) -> int | None:
        if self.kill_at is not None:
            # Give the whole session its grace interval even if the group leader exited.
            if time.monotonic() < self.kill_at:
                return None
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(self.process.pid, signal.SIGKILL)
            self.kill_at = None
        return self.process.poll()


@contextmanager
def _workspace_lock(workspace: Path):
    fd = os.open(workspace / "worker.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield fd
    finally:
        os.close(fd)


class Scheduler:
    def __init__(self, store: Store):
        self.store = store
        self.running: Running | None = None
        self.stopping = False
        self.heartbeat: str | None = None
        self.metrics = host_metrics(store.root)

    def latest_provider_observation(self, campaign_id: str) -> Row | None:
        return self.store.row(
            "SELECT status, source, observed_at, reset_at FROM provider_observations "
            "WHERE campaign_id = ? ORDER BY observed_at DESC, id DESC LIMIT 1",
            campaign_id,
        )

    def campaign_block(self, campaign: Row) -> str | None:
        if campaign["mode"] == CampaignMode.PAUSED:
            return "paused"
        if campaign["draining"]:
            return "draining"
        if campaign["deadline"] <= self.store.now():
            return "campaign_deadline"
        if campaign["incumbent"] is None:
            return "specification_unavailable"
        if self.metrics["disk_free_bytes"] < 64 * 1024 * 1024:
            return "host_disk_low"
        memory = self.metrics["memory_available_bytes"]
        if memory is not None and memory < 128 * 1024 * 1024:
            return "host_memory_low"
        if not campaign["synthetic"] and memory is None:
            return "host_metrics_unavailable"
        return None

    def _provider_block(self, campaign: Row, limits: dict, usage: Row) -> str:
        if campaign["mode"] == CampaignMode.BENCHMARK_ONLY:
            return "benchmark_only"
        observation = self.latest_provider_observation(campaign["id"])
        if observation is None or observation["status"] == "auth_missing":
            return "provider_auth_missing"
        if observation["status"] == "credits_blocked":
            return "provider_credits_blocked"
        if observation["status"] == "cooldown":
            if observation["reset_at"] is None:
                return "provider_reset_unknown"
            if observation["reset_at"] > self.store.now():
                return "provider_cooldown"
        if usage["calls"] >= limits["max_calls"] - limits["reserve_calls"]:
            return "call_budget_exhausted"
        return "runner_unavailable"

    def usage(self, campaign_id: str, *, excluding_attempt: str | None = None) -> Row:
        return self.store.row(
            "SELECT count(*) FILTER (WHERE jobs.kind IN ('local', 'restore', 'compare')) AS trials,"
            " count(*) FILTER (WHERE jobs.kind IN ('provider', 'review')) AS calls,"
            " coalesce(sum(reserved_wall_seconds), 0) AS reserved_wall_seconds"
            " FROM attempts JOIN jobs ON jobs.id = attempts.job_id WHERE jobs.campaign_id = ?"
            " AND attempts.usage_status != 'not_launched' AND attempts.id IS NOT ?",
            campaign_id,
            excluding_attempt,
        )

    def _job_block(
        self, job: Row, campaign: Row, limits: dict, usage: Row, timeout: int
    ) -> str | None:
        if not job["enabled"]:
            return "family_disabled"
        mode = campaign["mode"]
        needs_approval = (
            mode == CampaignMode.MANUAL
            or (
                mode == CampaignMode.SUPERVISED
                and (not job["established"] or job["kind"] in PROVIDER_KINDS)
            )
            or (mode == CampaignMode.BENCHMARK_ONLY and job["kind"] in SYNTHETIC_KINDS)
        )
        # A consumed approval belongs to this job's unique persisted attempt.
        if needs_approval and job["approval_state"] not in {"approved", "consumed"}:
            return "approval_required"
        scope = json.loads(job["bound_scope"])
        if scope["evaluation_hash"] != campaign["evaluation_hash"]:
            return "approval_scope_changed"
        if job["kind"] in PROVIDER_KINDS:
            return self._provider_block(campaign, limits, usage)
        if not campaign["synthetic"] or job["kind"] not in SYNTHETIC_KINDS:
            return "evaluator_unavailable"
        if unsupported_worker_limits(limits):
            return "worker_limit_unsupported"
        if usage["trials"] >= limits["max_trials"]:
            return "trial_budget_exhausted"
        if usage["reserved_wall_seconds"] + timeout > limits["max_wall_seconds"]:
            return "time_budget_exhausted"
        return None

    def _queued(self, campaign_id: str):
        return self.store.db.execute(
            JOB_GATE_QUERY + "WHERE jobs.campaign_id = ? "
            "AND jobs.state = 'queued' ORDER BY jobs.priority DESC, jobs.sequence",
            (campaign_id,),
        )

    def next_work(self, campaign: Row) -> tuple[Row | None, str | None]:
        blocked = self.campaign_block(campaign)
        if blocked:
            return None, blocked
        limits, _ = self.store.config(campaign["id"])
        usage = self.usage(campaign["id"])
        first_block = None
        for job in self._queued(campaign["id"]):
            scope = json.loads(job["bound_scope"])
            timeout = min(scope["timeout_seconds"], limits["job_timeout_seconds"])
            blocked = self._job_block(job, campaign, limits, usage, timeout)
            if blocked is None:
                return job, None
            if first_block is None:
                first_block = blocked
        return None, first_block

    def _claim(self) -> Row | None:
        with self.store.write():
            eligible = []
            for campaign in self.store.db.execute("SELECT * FROM campaigns"):
                job, _ = self.next_work(campaign)
                if job is not None:
                    eligible.append((campaign, job))
            if not eligible:
                return None
            campaign, job = max(
                eligible, key=lambda pair: (pair[1]["priority"], -pair[1]["sequence"])
            )
            return self._claim_job(campaign, job)

    def _claim_job(self, campaign: Row, job: Row) -> Row:
        attempt_id = uuid4().hex
        limits, models = self.store.config(campaign["id"])
        scope = json.loads(job["bound_scope"])
        now = self.store.clock.now()
        campaign_deadline = datetime.fromisoformat(campaign["deadline"])
        remaining = campaign_deadline - now
        timeout = min(
            scope["timeout_seconds"],
            limits["job_timeout_seconds"],
            max(1, int(remaining.total_seconds())),
        )
        self.store.db.execute(
            "UPDATE jobs SET state = 'running', reason = NULL, lease_expiry = ? WHERE id = ?",
            (utc_text(min(campaign_deadline, now + timedelta(seconds=timeout))), job["id"]),
        )
        self.store.db.execute(
            "INSERT INTO attempts(id, job_id, number, workspace, started_at, usage_status, "
            "evaluation_hash, model_id, reserved_wall_seconds, timeout_seconds, output_limit) "
            "VALUES (?, ?, ?, ?, ?, 'local', ?, ?, ?, ?, ?)",
            (
                attempt_id,
                job["id"],
                job["attempt_number"],
                attempt_id,
                utc_text(now),
                campaign["evaluation_hash"],
                models.get(job["role"]),
                timeout,
                timeout,
                min(scope["output_limit"], limits["max_output_bytes"]),
            ),
        )
        self.store.db.execute(
            "UPDATE approvals SET state = CASE state WHEN 'approved' THEN 'consumed' "
            "ELSE 'superseded' END WHERE job_id = ?",
            (job["id"],),
        )
        self.store.event(campaign["id"], "job_claimed", job_id=job["id"])
        return self.store.row("SELECT * FROM attempts WHERE id = ?", attempt_id)

    def _launch(self, attempt: Row, job: Row, workspace: Path, lock: int) -> None:
        if job["kind"] not in SYNTHETIC_KINDS:
            raise ControlError("runner_unavailable", "no verified executor for the job")
        configuration = json.loads(job["input"])
        source = None
        if job["kind"] in {"restore", "compare"}:
            source = load_json(self.store.artifacts.read(configuration["candidate_hash"]))
        remaining = datetime.fromisoformat(job["lease_expiry"]) - self.store.clock.now()
        deadline_ns = time.monotonic_ns() + int(remaining.total_seconds() * 1_000_000_000)
        packet = {
            "attempt_id": attempt["id"],
            "input_hash": job["input_hash"],
            "lease_expiry": job["lease_expiry"],
            "deadline_ns": deadline_ns,
            "output_limit": attempt["output_limit"],
            "parameters": configuration.get("configuration", {}).get("parameters", {}),
            "source": source,
        }
        atomic_file(workspace / PREPARED_INPUT, json_text(packet).encode())
        if time.monotonic_ns() >= deadline_ns:
            raise TimeoutError("lease expired before launch")
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-m",
                "challenge_lab.synthetic_worker",
                str(workspace),
                str(lock),
            ],
            cwd=workspace,
            env={"PATH": os.defpath, "LANG": "C", "HOME": str(workspace)},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            pass_fds=(lock,),
        )
        self.running = Running(attempt["id"], process, deadline_ns)

    def _establish_family(self, job: Row) -> None:
        self.store.db.execute(
            "UPDATE families SET established = 1 WHERE campaign_id = ? AND id = ?",
            (job["campaign_id"], job["family_id"]),
        )

    def _record_exit(
        self, attempt: Row, job: Row, state: str, reason: str, *, launched: bool | None
    ) -> None:
        with self.store.write():
            if launched:
                self._establish_family(job)
            if state == "cancelled":
                set_job_cancelled(self.store, job)
            else:
                self.store.db.execute(
                    "UPDATE jobs SET state = ?, reason = ?, lease_expiry = NULL WHERE id = ?",
                    (state, reason, job["id"]),
                )
                self.store.event(
                    job["campaign_id"], "job_" + state, reason=reason, job_id=job["id"]
                )
            self.store.db.execute(
                "UPDATE attempts SET finished_at = ?, exit_class = ?, usage_status = ? "
                "WHERE id = ?",
                (
                    self.store.now(),
                    reason,
                    attempt["usage_status"] if launched is not False else "not_launched",
                    attempt["id"],
                ),
            )

    def _persist_output(self, attempt: Row, job: Row, workspace: Path) -> tuple[str, bytes, int]:
        with (workspace / "completed.json").open("rb") as file:
            result = file.read(attempt["output_limit"] + 1)
        if len(result) > attempt["output_limit"]:
            raise ValueError("synthetic result exceeds the output limit")
        fields = check_fields(load_json(result), {"attempt_id", "source"})
        if fields["attempt_id"] != attempt["id"]:
            raise ValueError("synthetic result belongs to a different attempt")
        source = check_fields(fields["source"], {"format", "score"}, {"input_hash"})
        if source["format"] != SOURCE_FORMAT:
            raise ValueError("unsupported synthetic source format")
        require_integer(source["score"], "score", -1_000_000, 1_000_000)
        content = json_text(source).encode()
        if job["kind"] == "local":
            if source.get("input_hash") != job["input_hash"]:
                raise ValueError("synthetic result belongs to a different job")
        else:
            target = json.loads(job["input"])["candidate_hash"]
            if sha256(content).hexdigest() != target:
                raise ValueError("evaluation returned a different candidate")
        return self.store.artifacts.put(content), content, source["score"]

    def _complete(self, attempt: Row, job: Row, output: tuple[str, bytes, int]) -> None:
        source_hash, source, score = output
        campaign_id = job["campaign_id"]
        with self.store.write():
            campaign = self.store.campaign(campaign_id)
            self._establish_family(job)
            self.store.register_artifact(source_hash, len(source))
            matches_evaluation = attempt["evaluation_hash"] == campaign["evaluation_hash"]
            self.store.db.execute(
                "INSERT INTO candidates (campaign_id, hash, spec_hash, evaluation_hash, "
                "raw_score, ranking, validated, created_at) VALUES (?, ?, ?, ?, ?, ?, 1, ?) "
                "ON CONFLICT(campaign_id, hash) DO NOTHING",
                (
                    campaign_id,
                    source_hash,
                    campaign["spec_hash"],
                    attempt["evaluation_hash"],
                    score,
                    score,
                    self.store.now(),
                ),
            )
            if job["kind"] == "local" and source_hash != job["parent_hash"]:
                self.store.db.execute(
                    "INSERT OR IGNORE INTO candidate_parents VALUES (?, ?, ?)",
                    (campaign_id, source_hash, job["parent_hash"]),
                )
            self.store.db.execute(
                "INSERT OR IGNORE INTO trials(campaign_id, candidate_hash, evaluation_hash, "
                "case_manifest_hash, seed, environment_hash, repetition, tier, raw_score, ranking, "
                "valid) VALUES (?, ?, ?, ?, 0, ?, 0, 'development', ?, ?, 1)",
                (
                    campaign_id,
                    source_hash,
                    attempt["evaluation_hash"],
                    digest("synthetic-case-v1"),
                    digest("synthetic-environment-v1"),
                    score,
                    score,
                ),
            )
            reason = self._decide(campaign, job, source_hash, score, matches_evaluation)
            self.store.db.execute(
                "UPDATE jobs SET state = 'completed', reason = ?, lease_expiry = NULL WHERE id = ?",
                (reason, job["id"]),
            )
            self.store.db.execute(
                "UPDATE attempts SET finished_at = ?, exit_class = 'completed', output_hash = ? "
                "WHERE id = ?",
                (self.store.now(), source_hash, attempt["id"]),
            )
            self.store.event(
                campaign_id,
                "job_completed",
                reason=reason,
                artifact_hash=source_hash,
                job_id=job["id"],
            )

    def _decide(
        self, campaign: Row, job: Row, source_hash: str, score: int, matches_evaluation: bool
    ) -> str:
        if not matches_evaluation:
            return "evaluation_changed"
        current = campaign["incumbent"]
        if current != job["parent_hash"]:
            if job["kind"] != "restore":
                with suppress(ControlError):
                    add_job(
                        self.store,
                        campaign,
                        kind="compare",
                        role=Role.IMPLEMENTER,
                        family=MAINTENANCE_FAMILY,
                        parent_hash=current,
                        input_data={"candidate_hash": source_hash},
                        parent_job_id=job["id"],
                    )
            return "stale_parent"
        incumbent = self.store.row(
            "SELECT ranking, evaluation_hash FROM candidates WHERE campaign_id = ? AND hash = ?",
            campaign["id"],
            current,
        )
        if job["kind"] != "restore" and (
            incumbent is None or incumbent["evaluation_hash"] != campaign["evaluation_hash"]
        ):
            return "incumbent_requires_validation"
        if job["kind"] != "restore" and score <= incumbent["ranking"]:
            return "no_improvement"
        changed = self.store.db.execute(
            "UPDATE campaigns SET incumbent = ?, revision = revision + 1 "
            "WHERE id = ? AND incumbent IS ? AND evaluation_hash = ?",
            (source_hash, campaign["id"], current, campaign["evaluation_hash"]),
        )
        if not changed.rowcount:
            return "stale_parent"
        self.store.db.execute(
            "UPDATE candidates SET approved = 1, evaluation_hash = ?, raw_score = ?, ranking = ? "
            "WHERE campaign_id = ? AND hash = ?",
            (campaign["evaluation_hash"], score, score, campaign["id"], source_hash),
        )
        self.store.event(
            campaign["id"], "candidate_promoted", artifact_hash=source_hash, job_id=job["id"]
        )
        return "promoted"

    def active_job(self) -> Row | None:
        return self.store.row("SELECT * FROM jobs WHERE state IN ('running', 'reconciling')")

    def _launch_claimed(self, attempt: Row, job_id: str, workspace: Path, lock: int) -> None:
        job = self.store.row(JOB_GATE_QUERY + "WHERE jobs.id = ?", job_id)
        campaign_id = job["campaign_id"]
        campaign = self.store.campaign(campaign_id)
        limits, models = self.store.config(campaign_id)
        timeout = min(attempt["timeout_seconds"], limits["job_timeout_seconds"])
        shortened_expiry = datetime.fromisoformat(attempt["started_at"]) + timedelta(
            seconds=timeout
        )
        expiry = min(job["lease_expiry"], campaign["deadline"], utc_text(shortened_expiry))
        if expiry <= self.store.now():
            self._record_exit(attempt, job, "timed_out", "timeout", launched=False)
            return
        blocked = self.campaign_block(campaign)
        if blocked is None and campaign["evaluation_hash"] != attempt["evaluation_hash"]:
            blocked = "approval_scope_changed"
        if blocked is None:
            usage = self.usage(campaign_id, excluding_attempt=attempt["id"])
            blocked = self._job_block(job, campaign, limits, usage, timeout)
        if blocked is not None:
            self._record_exit(attempt, job, "failed", blocked, launched=False)
            return
        with self.store.write():
            self.store.db.execute("UPDATE jobs SET lease_expiry = ? WHERE id = ?", (expiry, job_id))
            self.store.db.execute(
                "UPDATE attempts SET reserved_wall_seconds = ?, timeout_seconds = ?, "
                "output_limit = ?, model_id = ? WHERE id = ?",
                (
                    timeout,
                    timeout,
                    min(attempt["output_limit"], limits["max_output_bytes"]),
                    models.get(job["role"]),
                    attempt["id"],
                ),
            )
        job = self.store.row("SELECT * FROM jobs WHERE id = ?", job_id)
        attempt = self.store.row("SELECT * FROM attempts WHERE id = ?", attempt["id"])
        try:
            self._launch(attempt, job, workspace, lock)
        except TimeoutError:
            self._record_exit(attempt, job, "timed_out", "timeout", launched=False)
        except (OSError, ValueError):
            self._record_exit(attempt, job, "failed", "launch_failed", launched=False)

    def _completed_in_time(self, attempt: Row, job: Row, workspace: Path, expired: bool) -> bool:
        proof = workspace / COMPLETION_PROOF
        if proof.exists():
            with proof.open("rb") as file:
                completed_at = utc_text(_read_time(file.read(64).decode("ascii")))
            return attempt["started_at"] <= completed_at < job["lease_expiry"]
        if expired:
            return False
        # A legacy result can only be verified while its lease is still open.
        legacy_input = workspace / "input.json"
        if not legacy_input.exists():
            return False
        with legacy_input.open("rb") as file:
            predates_completion_proof = "deadline_ns" not in load_json(file.read())
        return predates_completion_proof and self.store.now() < job["lease_expiry"]

    def _recover_or_monitor(self, job: Row) -> None:
        attempt = self.store.row("SELECT * FROM attempts WHERE job_id = ?", job["id"])
        paid = job["kind"] in PROVIDER_KINDS or attempt["usage_status"] != "local"
        if paid:
            with self.store.write():
                self.store.db.execute(
                    "UPDATE jobs SET state = 'reconciling', reason = 'reconciliation_required' "
                    "WHERE id = ?",
                    (job["id"],),
                )
            return

        workspace = self.store.workspaces / attempt["workspace"]
        if not workspace.exists():
            workspace.mkdir(mode=0o700)
            sync_directory(workspace.parent)
        stop_reason = None
        stop_flag = workspace / "stop"
        expired = job["lease_expiry"] <= self.store.now()
        monitored_worker = self.running is not None
        if self.running is not None:
            expired = expired or time.monotonic_ns() >= self.running.deadline_ns
            reason = None
            if self.stopping or job["cancel_requested"]:
                reason = "cancelled"
            elif expired and self.running.process.poll() is None:
                reason = "timeout"
            if reason is not None and self.running.stop_reason is None:
                atomic_file(stop_flag, reason.encode("ascii"))
                self.running.stop(reason)
            if self.running.poll() is None:
                return
            stop_reason = self.running.stop_reason
            self.running = None
        with _workspace_lock(workspace) as lock:
            expired = expired or job["lease_expiry"] <= self.store.now()
            if lock is None:
                # The inherited lock identifies a live orphan without trusting a reusable PID.
                if not stop_flag.exists() and (job["cancel_requested"] or self.stopping or expired):
                    reason = "cancelled" if job["cancel_requested"] or self.stopping else "timeout"
                    atomic_file(stop_flag, reason.encode("ascii"))
                return
            if stop_reason is None and stop_flag.exists():
                stop_reason = stop_flag.read_text(encoding="ascii")
            has_output = (workspace / "completed.json").exists()
            launched = has_output or (workspace / START_PROOF).exists()
            if not launched and (workspace / "input.json").exists():
                # Legacy packets cannot distinguish preparation from launch.
                launched = None
            if job["cancel_requested"] or stop_reason == "cancelled":
                self._record_exit(attempt, job, "cancelled", "cancelled", launched=launched)
                return
            expired = expired or stop_reason == "timeout"
            if has_output:
                try:
                    on_time = self._completed_in_time(attempt, job, workspace, expired)
                    output = self._persist_output(attempt, job, workspace) if on_time else None
                except (OSError, ValueError):
                    self._record_exit(attempt, job, "failed", "invalid_output", launched=True)
                    return
                if output is not None:
                    self._complete(attempt, job, output)
                    return
            if expired or job["lease_expiry"] <= self.store.now():
                self._record_exit(attempt, job, "timed_out", "timeout", launched=launched)
            elif launched is not False:
                self._record_exit(
                    attempt, job, "failed", "interrupted_or_invalid_output", launched=launched
                )
            elif self.stopping:
                self._record_exit(
                    attempt, job, "cancelled", "shutdown_before_launch", launched=False
                )
            elif monitored_worker:
                self._record_exit(attempt, job, "failed", "launch_failed", launched=False)
            else:
                self._launch_claimed(attempt, job["id"], workspace, lock)

    def tick(self) -> None:
        now = self.store.now()
        if (
            self.heartbeat is None
            or (
                datetime.fromisoformat(now) - datetime.fromisoformat(self.heartbeat)
            ).total_seconds()
            >= 1
        ):
            self.metrics = host_metrics(self.store.root)
            with self.store.write():
                self.store.db.execute("UPDATE campaigns SET heartbeat = ?", (now,))
                self.store.db.execute(
                    "UPDATE instructions SET state = 'expired' WHERE expires_at <= ? "
                    "AND state IN ('pending', 'delivered', 'acknowledged')",
                    (now,),
                )
            self.heartbeat = now
        if not self.stopping:
            apply_pending(self.store)
        active = self.active_job()
        if active is not None:
            self._recover_or_monitor(active)
        elif not self.stopping:
            claimed = self._claim()
            if claimed is not None:
                self._recover_or_monitor(self.active_job())
