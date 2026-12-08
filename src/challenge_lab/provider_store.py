"""SQLite storage for provider accounting on the controller's existing connection."""

import json
import sqlite3
from dataclasses import asdict
from datetime import datetime

from ._wire import check_fields, require_identifier, require_version
from .clock import require_utc
from .provider_budget import BudgetState, PendingCall, PoolQuota, PoolState, UsageSnapshot


class SQLiteBudgetStore:
    """Persist state before the next subprocess launch using the sole writer."""

    def __init__(self, connection: sqlite3.Connection, account_slot: str) -> None:
        require_identifier(account_slot, "account_slot")
        self._connection = connection
        self._account_slot = account_slot
        self._generation: int | None = None
        self._require_transaction_boundary()
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS provider_budget_state (
                account_slot TEXT PRIMARY KEY,
                generation INTEGER NOT NULL,
                state_json TEXT NOT NULL
            )
            """
        )

    def _require_transaction_boundary(self) -> None:
        if self._connection.in_transaction:
            raise RuntimeError("provider budget writes require a committed controller connection")

    def load(self) -> BudgetState:
        row = self._connection.execute(
            "SELECT generation, state_json FROM provider_budget_state WHERE account_slot = ?",
            (self._account_slot,),
        ).fetchone()
        if row is None:
            self._generation = None
            return BudgetState()
        self._generation = row[0]
        return _decode(row[1])

    def save(self, state: BudgetState) -> None:
        self._require_transaction_boundary()
        value = _encode(state)
        with self._connection:
            if self._generation is None:
                cursor = self._connection.execute(
                    """
                    INSERT INTO provider_budget_state (account_slot, generation, state_json)
                    VALUES (?, 1, ?) ON CONFLICT(account_slot) DO NOTHING
                    """,
                    (self._account_slot, value),
                )
            else:
                cursor = self._connection.execute(
                    """
                    UPDATE provider_budget_state SET generation = generation + 1, state_json = ?
                    WHERE account_slot = ? AND generation = ?
                    """,
                    (value, self._account_slot, self._generation),
                )
            if cursor.rowcount != 1:
                raise RuntimeError("provider budget changed through another store instance")
        self._generation = (self._generation or 0) + 1


def _encode(state: BudgetState) -> str:
    usage = state.usage
    value = {
        "version": 1,
        "pools": {name: asdict(pool) for name, pool in state.pools.items()},
        "usage": None
        if usage is None
        else {
            "observed_at": usage.observed_at,
            "quotas": {name: asdict(quota) for name, quota in usage.quotas.items()},
            "redacted_output": usage.redacted_output,
        },
        "pending": asdict(state.pending) if state.pending is not None else None,
        "dispatched": sorted(state.dispatched),
        "auth_required": state.auth_required,
        "disabled_models": sorted(state.disabled_models),
    }
    return json.dumps(value, default=datetime.isoformat, separators=(",", ":"), sort_keys=True)


def _timestamp(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    require_utc(timestamp)
    return timestamp


def _decode(message: str) -> BudgetState:
    value = check_fields(
        json.loads(message),
        {"version", "pools", "usage", "pending", "dispatched", "auth_required", "disabled_models"},
    )
    require_version(value["version"])
    pools = {}
    for name, pool in value["pools"].items():
        for key in ("window_end", "cooldown_until"):
            if pool[key] is not None:
                pool[key] = _timestamp(pool[key])
        pools[name] = PoolState(**pool)

    pending = value["pending"]
    if pending is not None:
        pending["started_at"] = _timestamp(pending["started_at"])

    usage = value["usage"]
    if usage is not None:
        for quota in usage["quotas"].values():
            quota["resets_at"] = _timestamp(quota["resets_at"])
        usage = UsageSnapshot(
            _timestamp(usage["observed_at"]),
            {name: PoolQuota(**quota) for name, quota in usage["quotas"].items()},
            usage["redacted_output"],
        )

    return BudgetState(
        pools=pools,
        usage=usage,
        pending=PendingCall(**pending) if pending is not None else None,
        dispatched=frozenset(value["dispatched"]),
        auth_required=value["auth_required"],
        disabled_models=frozenset(value["disabled_models"]),
    )
