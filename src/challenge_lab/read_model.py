"""Bounded public views for the local controller protocol."""

import base64
import json
from typing import Any

from ._wire import ContractError, dump_json
from .actions import campaign_item
from .control import ControlError
from .scheduler import BLOCK_RECOVERY, Scheduler
from .store import Row, Store

MAX_PAGE_SIZE = 50
EXPORT_CHUNK_BYTES = 24 * 1024

# All projections are explicit. Protected trials, executor inputs and internal paths stay private.
COLLECTIONS = {
    "jobs": (
        "jobs",
        "sequence, id, role, parent_job_id, parent_hash, priority, kind, family_id, state, "
        "reason, created_at, lease_expiry, json_extract(input, '$.hypothesis') AS hypothesis",
        "",
    ),
    "experiments": (
        "jobs",
        "sequence, id, parent_job_id, parent_hash, kind, family_id, state, reason, created_at, "
        "json_extract(input, '$.hypothesis') AS hypothesis",
        "AND kind IN ('local', 'provider', 'restore', 'compare')",
    ),
    "candidates": (
        "candidates",
        "rowid AS sequence, hash, spec_hash, evaluation_hash, raw_score, ranking, validated, "
        "approved, pinned, created_at",
        "",
    ),
    "notes": (
        "notes",
        "rowid AS sequence, id, text, status, actor, created_at, updated_at, experiment_ids",
        "",
    ),
    "approvals": (
        "approvals",
        "rowid AS sequence, id, job_id, hash, bound_scope, state, created_at, resolved_at, actor",
        "",
    ),
    "instructions": (
        "instructions",
        "rowid AS sequence, id, actor, priority, text, expires_at, state, created_at",
        "",
    ),
    "history": (
        "events",
        "sequence, actor, action, reason, artifact_hash, request_id, job_id, timestamp",
        "",
    ),
    "trials": (
        "trials",
        "id AS sequence, candidate_hash, evaluation_hash, case_manifest_hash, seed, "
        "environment_hash, repetition, tier, raw_score, ranking, valid",
        "AND tier = 'development'",
    ),
}


def active_job_view(store: Store, job: Row | None) -> dict | None:
    if job is None:
        return None
    attempt = store.row(
        "SELECT started_at, model_id, timeout_seconds FROM attempts WHERE job_id = ?", job["id"]
    )
    inputs = json.loads(job["input"])
    return {
        "id": job["id"],
        "purpose": inputs.get("hypothesis", inputs.get("question")),
        "role": job["role"],
        "kind": job["kind"],
        "family_id": job["family_id"],
        "parent_hash": job["parent_hash"],
        "state": job["state"],
        "reason": job["reason"],
        "lease_expiry": job["lease_expiry"],
        **(dict(attempt) if attempt is not None else {}),
    }


def snapshot(store: Store, scheduler: Scheduler, campaign_id: str) -> dict:
    campaign = store.campaign(campaign_id)
    next_job, block = scheduler.next_work(campaign)
    running = scheduler.active_job()
    running_view = None
    if running is not None:
        if running["state"] == "reconciling":
            block = "reconciliation_required"
        if running["campaign_id"] == campaign_id:
            running_view = active_job_view(store, running)
    observation = scheduler.latest_provider_observation(campaign_id)
    incumbent = store.row(
        "SELECT hash, spec_hash, evaluation_hash, raw_score, ranking, approved "
        "FROM candidates WHERE campaign_id = ? AND hash = ?",
        campaign_id,
        campaign["incumbent"],
    )
    approvals = store.db.execute(
        "SELECT id, job_id, hash, bound_scope, state, created_at FROM approvals "
        "WHERE campaign_id = ? AND state = 'pending' ORDER BY rowid LIMIT 8",
        (campaign_id,),
    )
    latest_event = store.row(
        "SELECT coalesce(max(sequence), 0) AS sequence FROM events WHERE campaign_id = ?",
        campaign_id,
    )
    limits, models = store.config(campaign_id)
    families = [
        dict(row)
        for row in store.db.execute(
            "SELECT id, enabled, established FROM families WHERE campaign_id = ? "
            "AND id != 'controller:maintenance' ORDER BY id LIMIT 64",
            (campaign_id,),
        )
    ]
    return {
        "campaign_id": campaign_id,
        "synthetic": bool(campaign["synthetic"]),
        "mode": campaign["mode"],
        "revision": campaign["revision"],
        "event_cursor": latest_event["sequence"],
        "deadline": campaign["deadline"],
        "draining": bool(campaign["draining"]),
        "blocking_reason": block,
        "recovery_action": BLOCK_RECOVERY.get(block),
        "heartbeat": campaign["heartbeat"],
        "current_job": running_view,
        "next_decision": (
            {"job_id": next_job["id"], "action": "dispatch"} if next_job is not None else None
        ),
        "approvals": [_project(row) for row in approvals],
        "families": families,
        "score_provenance": dict(incumbent) if incumbent is not None else None,
        "usage": dict(scheduler.usage(campaign_id)),
        "usage_timestamp": observation["observed_at"] if observation is not None else None,
        "provider_observation": dict(observation) if observation is not None else None,
        "host_metrics": scheduler.metrics,
        "limits": limits,
        "models": models,
        "config_hash": campaign["config_hash"],
    }


def _project(row: Row) -> dict[str, Any]:
    values = dict(row)
    for field in ("experiment_ids", "bound_scope"):
        if field in values:
            values[field] = json.loads(values[field])
    return values


def page(store: Store, campaign: str, collection: str, after: int, limit: int) -> dict:
    store.campaign(campaign)
    table, columns, predicate = COLLECTIONS[collection]
    rows = store.db.execute(
        f"SELECT {columns} FROM {table} WHERE campaign_id = ? AND sequence > ? "
        f"{predicate} ORDER BY sequence LIMIT ?",
        (campaign, after, limit + 1),
    )
    items = []
    position = after
    remaining_bytes = 48 * 1024
    for row in rows:
        item = _project(row)
        if collection == "candidates":
            item["parents"] = [
                edge["parent_hash"]
                for edge in store.db.execute(
                    "SELECT parent_hash FROM candidate_parents WHERE campaign_id = ? "
                    "AND candidate_hash = ? ORDER BY parent_hash LIMIT 64",
                    (campaign, item["hash"]),
                )
            ]
        size = len(dump_json(item)) + 1
        if size > remaining_bytes and not items:
            raise ControlError("read_model_overflow", "record is too large for the read model")
        if len(items) == limit or size > remaining_bytes:
            return {"items": items, "next_cursor": position, "has_more": True}
        items.append(item)
        position = item["sequence"]
        remaining_bytes -= size
    return {"items": items, "next_cursor": position, "has_more": False}


def export_chunk(store: Store, campaign: str, export_id: str, part: str, offset: int) -> dict:
    export = campaign_item(store, "exports", campaign, "id", export_id)
    artifact_hash = export[f"{part}_hash"]
    try:
        artifact = store.artifacts.read(artifact_hash)
    except (OSError, ValueError) as error:
        raise ControlError("artifact_unavailable", "export failed integrity checks") from error
    if offset > len(artifact):
        raise ContractError("export offset exceeds the artifact size")
    chunk = artifact[offset : offset + EXPORT_CHUNK_BYTES]
    return {
        "hash": artifact_hash,
        "offset": offset,
        "data": base64.b64encode(chunk).decode("ascii"),
        "size": len(artifact),
        "done": offset + len(chunk) == len(artifact),
    }
