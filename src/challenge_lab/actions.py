"""Transactional application of operator controls."""

import json
import sqlite3
from datetime import datetime
from typing import Any
from uuid import uuid4

from .contracts import Role
from .control import Action, ControlError, unsupported_worker_limits, utc_text
from .store import Row, Store, digest, json_text

MAINTENANCE_FAMILY = "controller:maintenance"
WORKFLOW_PROPOSAL_KIND = "workflow"


def campaign_item(store: Store, table: str, campaign_id: str, key: str, value: str) -> Row:
    # Only module constants are passed as table and key.
    row = store.row(
        f"SELECT * FROM {table} WHERE campaign_id = ? AND {key} = ?", campaign_id, value
    )
    if row is None:
        raise ControlError("not_found", f"{table} entry not found")
    return row


def add_job(
    store: Store,
    campaign: Row,
    *,
    kind: str,
    role: Role,
    family: str,
    parent_hash: str,
    input_data: dict[str, Any],
    parent_job_id: str | None = None,
    attempt_limit: int = 2,
    attempt_number: int = 1,
    max_calls: int | None = None,
) -> str:
    campaign_id = campaign["id"]
    job_id = uuid4().hex
    configuration = input_data.get("configuration", {})
    input_hash = digest(
        {"input": input_data, "kind": kind, "family": family, "parent": parent_hash}
    )
    duplicate = store.row(
        "SELECT id FROM jobs WHERE campaign_id = ? AND role = ? AND parent_job_id IS ? "
        "AND input_hash = ?",
        campaign_id,
        role,
        parent_job_id,
        input_hash,
    )
    if duplicate is not None:
        raise ControlError("duplicate_job", "equivalent work already exists")
    store.db.execute(
        "INSERT INTO jobs(id, campaign_id, role, parent_job_id, parent_hash, input_hash, priority, "
        "kind, family_id, input, attempt_limit, attempt_number, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            job_id,
            campaign_id,
            role,
            parent_job_id,
            parent_hash,
            input_hash,
            configuration.get("priority", 50),
            kind,
            family,
            json_text(input_data),
            attempt_limit,
            attempt_number,
            store.now(),
        ),
    )
    limits, _ = store.config(campaign_id)
    scope = {
        "job_id": job_id,
        "input_hash": input_hash,
        "parent_hash": parent_hash,
        "evaluation_hash": campaign["evaluation_hash"],
        "family_id": family,
        "kind": kind,
        "role": role,
        "timeout_seconds": min(
            configuration.get("timeout_seconds", limits["job_timeout_seconds"]),
            limits["job_timeout_seconds"],
        ),
        "output_limit": limits["max_output_bytes"],
        "attempt_limit": attempt_limit,
        "attempt_number": attempt_number,
        "max_calls": int(kind in {"provider", "review"}) if max_calls is None else max_calls,
    }
    store.db.execute(
        "INSERT INTO approvals(id, campaign_id, job_id, hash, bound_scope, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (job_id, campaign_id, job_id, digest(scope), json_text(scope), store.now()),
    )
    store.event(campaign_id, "job_queued", job_id=job_id)
    return job_id


def set_job_cancelled(store: Store, job: Row, *, reason: str = "cancelled") -> None:
    store.db.execute(
        "UPDATE jobs SET state = 'cancelled', reason = ?, lease_expiry = NULL WHERE id = ?",
        (reason, job["id"]),
    )
    store.db.execute(
        "UPDATE approvals SET state = 'cancelled' WHERE job_id = ? "
        "AND state IN ('pending', 'approved')",
        (job["id"],),
    )
    store.event(job["campaign_id"], "job_cancelled", job_id=job["id"])


def pause_and_cancel_active(store: Store, campaign_id: str) -> None:
    store.db.execute("UPDATE campaigns SET mode = 'paused' WHERE id = ?", (campaign_id,))
    store.db.execute(
        "UPDATE jobs SET cancel_requested = 1 WHERE campaign_id = ? "
        "AND state IN ('running', 'reconciling')",
        (campaign_id,),
    )


def candidate(store: Store, campaign: Row, candidate_hash: str) -> Row:
    row = campaign_item(store, "candidates", campaign["id"], "hash", candidate_hash)
    if not row["validated"] or row["spec_hash"] != campaign["spec_hash"]:
        raise ControlError("candidate_unvalidated", "candidate requires a compatible validation")
    store.artifacts.read(candidate_hash)
    return row


def _resolve_approval(store: Store, campaign_id: str, command: Row, data: dict) -> dict:
    approval = campaign_item(store, "approvals", campaign_id, "id", data["proposal_id"])
    if approval["hash"] != data["proposal_hash"]:
        raise ControlError("proposal_conflict", "proposal hash does not match stored work")
    if approval["state"] != "pending":
        raise ControlError("proposal_closed", "proposal is no longer awaiting a decision")
    job = campaign_item(store, "jobs", campaign_id, "id", approval["job_id"])
    if job["state"] != "queued":
        raise ControlError("proposal_closed", "proposal job is no longer queued")
    state = "approved" if command["action"] == Action.APPROVE else "rejected"
    store.db.execute(
        "UPDATE approvals SET state = ?, resolved_at = ?, actor = ? WHERE id = ?",
        (state, store.now(), command["actor"], approval["id"]),
    )
    if state == "rejected":
        store.db.execute(
            "UPDATE jobs SET state = 'rejected', reason = 'proposal_rejected' WHERE id = ?",
            (job["id"],),
        )
        store.event(campaign_id, "job_rejected", reason="proposal_rejected", job_id=job["id"])
    return {"job_id": job["id"], "proposal_id": approval["id"]}


def _cancel(store: Store, campaign_id: str, job_id: str) -> dict:
    job = campaign_item(store, "jobs", campaign_id, "id", job_id)
    if job["state"] == "queued":
        set_job_cancelled(store, job)
    elif job["state"] in {"running", "reconciling"}:
        store.db.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (job_id,))
    else:
        raise ControlError("job_not_active", "job cannot be cancelled in its current state")
    return {"job_id": job_id}


def _retry(store: Store, campaign: Row, job_id: str) -> dict:
    job = campaign_item(store, "jobs", campaign["id"], "id", job_id)
    if job["kind"] == WORKFLOW_PROPOSAL_KIND or job["state"] not in {
        "failed",
        "timed_out",
        "cancelled",
    }:
        raise ControlError("job_not_retryable", "job cannot be retried in its current state")
    attempt = store.row("SELECT * FROM attempts WHERE job_id = ?", job_id)
    if attempt is not None and attempt["usage_status"] not in {"local", "not_launched"}:
        raise ControlError("usage_unreconciled", "provider usage requires reconciliation")
    attempt_number = job["attempt_number"] + int(attempt is not None)
    if attempt_number > job["attempt_limit"]:
        raise ControlError("attempt_limit", "job attempt limit is exhausted")
    if store.row("SELECT id FROM jobs WHERE parent_job_id = ? AND kind = ?", job_id, job["kind"]):
        raise ControlError("already_retried", "a linked retry already exists")
    return {
        "job_id": add_job(
            store,
            campaign,
            kind=job["kind"],
            role=Role(job["role"]),
            family=job["family_id"],
            parent_hash=job["parent_hash"],
            input_data=json.loads(job["input"]),
            parent_job_id=job_id,
            attempt_limit=job["attempt_limit"],
            attempt_number=attempt_number,
        )
    }


def _restore(store: Store, campaign: Row, data: dict) -> dict:
    target = candidate(store, campaign, data["candidate_hash"])
    campaign_id = campaign["id"]
    if target["evaluation_hash"] != campaign["evaluation_hash"]:
        if not campaign["synthetic"]:
            raise ControlError("evaluator_unavailable", "restore requires revalidation")
        job_id = add_job(
            store,
            campaign,
            kind="restore",
            role=Role.IMPLEMENTER,
            family=MAINTENANCE_FAMILY,
            parent_hash=campaign["incumbent"],
            input_data={"candidate_hash": target["hash"], "reason": data["reason"]},
        )
        store.db.execute(
            "UPDATE approvals SET state = 'approved', actor = 'controller:restore', "
            "resolved_at = ? WHERE job_id = ?",
            (store.now(), job_id),
        )
        return {"job_id": job_id, "revalidation_required": True}
    store.db.execute(
        "UPDATE campaigns SET incumbent = ? WHERE id = ?", (target["hash"], campaign_id)
    )
    store.db.execute(
        "UPDATE candidates SET approved = 1 WHERE campaign_id = ? AND hash = ?",
        (campaign_id, target["hash"]),
    )
    store.event(campaign_id, "candidate_restored", artifact_hash=target["hash"])
    return {"candidate_hash": target["hash"]}


def _export(store: Store, campaign: Row, data: dict) -> dict:
    candidate_hash = data.get("candidate_hash", campaign["incumbent"])
    if candidate_hash is None:
        raise ControlError("candidate_unvalidated", "no eligible candidate is available to export")
    target = candidate(store, campaign, candidate_hash)
    if not target["approved"] or target["evaluation_hash"] != campaign["evaluation_hash"]:
        raise ControlError("candidate_unapproved", "export requires current validated approval")
    manifest = json_text(
        {
            "version": 1,
            "source_hash": target["hash"],
            "campaign_id": campaign["id"],
            "spec_hash": target["spec_hash"],
            "evaluation_hash": target["evaluation_hash"],
            "raw_score": target["raw_score"],
            "synthetic": bool(campaign["synthetic"]),
        }
    ).encode()
    manifest_hash = store.artifacts.put(manifest)
    store.register_artifact(manifest_hash, len(manifest))
    export_id = uuid4().hex
    store.db.execute(
        "INSERT INTO exports VALUES (?, ?, ?, ?, ?, ?)",
        (export_id, campaign["id"], target["hash"], target["hash"], manifest_hash, store.now()),
    )
    return {"export_id": export_id, "source_hash": target["hash"], "manifest_hash": manifest_hash}


def _note(store: Store, campaign_id: str, command: Row, data: dict) -> dict:
    for experiment in data.get("experiment_ids", []):
        job = campaign_item(store, "jobs", campaign_id, "id", experiment)
        if job["kind"] not in {"local", "provider", "compare", "restore"}:
            raise ControlError("invalid_experiment", "link target is not an experiment")
    if command["action"] == Action.ADD_NOTE:
        note_id = uuid4().hex
        store.db.execute(
            "INSERT INTO notes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                note_id,
                campaign_id,
                data["text"],
                data.get("status", "unreviewed"),
                command["actor"],
                store.now(),
                store.now(),
                json_text(data.get("experiment_ids", [])),
            ),
        )
    else:
        note_id = data["note_id"]
        note = campaign_item(store, "notes", campaign_id, "id", note_id)
        links = (
            json_text(data["experiment_ids"])
            if "experiment_ids" in data
            else note["experiment_ids"]
        )
        store.db.execute(
            "UPDATE notes SET status = ?, updated_at = ?, experiment_ids = ? WHERE id = ?",
            (data["status"], store.now(), links, note_id),
        )
    return {"note_id": note_id}


def apply_action(store: Store, campaign: Row, command: Row) -> dict:
    campaign_id = campaign["id"]
    data = json.loads(command["payload"])
    match Action(command["action"]):
        case Action.SET_MODE:
            store.db.execute(
                "UPDATE campaigns SET mode = ?, draining = 0 WHERE id = ?",
                (data["mode"], campaign_id),
            )
        case Action.APPROVE | Action.REJECT:
            return _resolve_approval(store, campaign_id, command, data)
        case Action.CANCEL:
            return _cancel(store, campaign_id, data["job_id"])
        case Action.RETRY:
            return _retry(store, campaign, data["job_id"])
        case Action.ENQUEUE_EXPERIMENT:
            family = campaign_item(store, "families", campaign_id, "id", data["family_id"])
            if not family["enabled"] or family["id"] == MAINTENANCE_FAMILY:
                raise ControlError("family_unavailable", "experiment family is unavailable")
            target = candidate(store, campaign, data["parent_hash"])
            if target["evaluation_hash"] != campaign["evaluation_hash"]:
                raise ControlError("evaluation_mismatch", "experiment parent requires revalidation")
            kind = data["configuration"].get("work", "local")
            limits, _ = store.config(campaign_id)
            if data["configuration"].get("timeout_seconds", 1) > limits["job_timeout_seconds"]:
                raise ControlError("limit_exceeded", "timeout exceeds the current job limit")
            return {
                "job_id": add_job(
                    store,
                    campaign,
                    kind=kind,
                    role=Role.IMPLEMENTER,
                    family=family["id"],
                    parent_hash=target["hash"],
                    input_data=data,
                    attempt_limit=data["configuration"].get("attempt_limit", 2),
                )
            }
        case Action.PIN:
            target = campaign_item(store, "candidates", campaign_id, "hash", data["candidate_hash"])
            store.db.execute(
                "UPDATE candidates SET pinned = 1 WHERE campaign_id = ? AND hash = ?",
                (campaign_id, target["hash"]),
            )
        case Action.ENABLE_FAMILY | Action.DISABLE_FAMILY:
            family = campaign_item(store, "families", campaign_id, "id", data["family_id"])
            if family["id"] == MAINTENANCE_FAMILY:
                raise ControlError("family_unavailable", "controller family is reserved")
            store.db.execute(
                "UPDATE families SET enabled = ? WHERE campaign_id = ? AND id = ?",
                (int(command["action"] == Action.ENABLE_FAMILY), campaign_id, family["id"]),
            )
        case Action.RESTORE_CANDIDATE:
            return _restore(store, campaign, data)
        case Action.INSTRUCT:
            expiry = data.get("expires_at")
            expiry = utc_text(datetime.fromisoformat(expiry)) if expiry else None
            if expiry is not None and expiry <= store.now():
                raise ControlError("instruction_expired", "instruction expiry has elapsed")
            instruction_id = uuid4().hex
            store.db.execute(
                "INSERT INTO instructions VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
                (
                    instruction_id,
                    campaign_id,
                    command["actor"],
                    data["priority"],
                    data["text"],
                    expiry,
                    store.now(),
                ),
            )
            if data["priority"] == "immediate":
                pause_and_cancel_active(store, campaign_id)
            return {"instruction_id": instruction_id}
        case Action.REVOKE:
            instruction = campaign_item(
                store, "instructions", campaign_id, "id", data["instruction_id"]
            )
            if instruction["state"] in {"revoked", "expired"}:
                raise ControlError("instruction_inactive", "instruction is no longer active")
            store.db.execute(
                "UPDATE instructions SET state = 'revoked' WHERE id = ?", (instruction["id"],)
            )
        case Action.REQUEST_REVIEW:
            target = store.row(
                "SELECT hash FROM candidates WHERE campaign_id = ? AND hash = ?",
                campaign_id,
                data["target"],
            )
            if target is None:
                job = campaign_item(store, "jobs", campaign_id, "id", data["target"])
                parent_hash = job["parent_hash"]
            else:
                parent_hash = target["hash"]
            return {
                "job_id": add_job(
                    store,
                    campaign,
                    kind="review",
                    role=Role.REVIEWER,
                    family=MAINTENANCE_FAMILY,
                    parent_hash=parent_hash,
                    input_data=data,
                )
            }
        case Action.SUGGEST_ANALYSIS:
            inbox_id = uuid4().hex
            store.db.execute(
                "INSERT INTO inbox(id, campaign_id, kind, target, question, created_at) "
                "VALUES (?, ?, 'suggest_analysis', ?, ?, ?)",
                (inbox_id, campaign_id, data["target"], data["question"], store.now()),
            )
            return {"inbox_id": inbox_id}
        case Action.UPDATE_LIMITS | Action.SET_MODEL:
            limits, models = store.config(campaign_id)
            if command["action"] == Action.UPDATE_LIMITS:
                if unsupported_worker_limits(data):
                    raise ControlError(
                        "worker_limit_unsupported", "no executor can enforce worker CPU or RAM caps"
                    )
                limits.update(data)
                if limits["reserve_calls"] > limits["max_calls"]:
                    raise ControlError("invalid_limits", "reserve exceeds the total call limit")
            else:
                if not store.row(
                    "SELECT 1 FROM discovered_models WHERE campaign_id = ? AND role = ? "
                    "AND model_id = ?",
                    campaign_id,
                    data["role"],
                    data["model_id"],
                ):
                    raise ControlError("model_unavailable", "model not discovered for this role")
                models[data["role"]] = data["model_id"]
            store.save_config(campaign_id, campaign["revision"] + 1, limits, models)
            if store.campaign(campaign_id)["config_hash"] != campaign["config_hash"]:
                stale = store.db.execute(
                    "SELECT * FROM jobs WHERE campaign_id = ? AND kind = ? AND state = 'queued'",
                    (campaign_id, WORKFLOW_PROPOSAL_KIND),
                ).fetchall()
                for proposal in stale:
                    set_job_cancelled(store, proposal, reason="approval_scope_changed")
        case Action.ADD_NOTE | Action.SET_NOTE_STATUS:
            return _note(store, campaign_id, command, data)
        case Action.DRAIN:
            store.db.execute("UPDATE campaigns SET draining = 1 WHERE id = ?", (campaign_id,))
        case Action.HARD_STOP:
            pause_and_cancel_active(store, campaign_id)
        case Action.EXPORT_BEST:
            return _export(store, campaign, data)
    return {}


def apply_pending(store: Store, limit: int = 16) -> None:
    commands = store.db.execute(
        "SELECT * FROM commands WHERE state = 'accepted' ORDER BY rowid LIMIT ?", (limit,)
    ).fetchall()
    for command in commands:
        with store.write():
            campaign = store.campaign(command["campaign_id"])
            revision = campaign["revision"]
            state = "rejected"
            reason = "stale_revision"
            result = {}
            if command["expected_revision"] == revision:
                store.db.execute("SAVEPOINT apply_command")
                try:
                    result = apply_action(store, campaign, command)
                except ControlError as error:
                    store.db.execute("ROLLBACK TO apply_command")
                    reason = error.code
                except (OSError, ValueError, sqlite3.IntegrityError):
                    store.db.execute("ROLLBACK TO apply_command")
                    state, reason = "failed", "application_failed"
                else:
                    state, reason = "applied", None
                    revision += 1
                    store.db.execute(
                        "UPDATE campaigns SET revision = ? WHERE id = ?",
                        (revision, campaign["id"]),
                    )
                store.db.execute("RELEASE apply_command")
            receipt = json.loads(command["initial_receipt"])
            receipt.update(state=state, revision=revision, reason=reason, effective_at=store.now())
            if result:
                receipt["result"] = result
            store.db.execute(
                "UPDATE commands SET state = ?, receipt = ? WHERE request_id = ?",
                (state, json_text(receipt), command["request_id"]),
            )
            store.event(
                campaign["id"],
                "command_" + state,
                actor=command["actor"],
                reason=reason,
                request_id=command["request_id"],
            )
