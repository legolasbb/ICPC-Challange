"""Call accounting for shared quota pools, owned by a single controller."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from threading import RLock
from types import MappingProxyType
from typing import Protocol

from ._wire import ContractError, load_json, require_identifier, require_integer
from .clock import require_utc


@dataclass(frozen=True, slots=True)
class PoolPolicy:
    max_calls: int
    reserve_calls: int = 0
    quota_group: str | None = None

    def __post_init__(self) -> None:
        require_integer(self.max_calls, "max_calls", 1, 100000)
        require_integer(self.reserve_calls, "reserve_calls", 0, self.max_calls)
        if self.quota_group is not None:
            require_identifier(self.quota_group, "quota_group")


@dataclass(frozen=True, slots=True)
class PoolQuota:
    remaining: int
    resets_at: datetime

    def __post_init__(self) -> None:
        require_integer(self.remaining, "remaining", 0, 100000)
        require_utc(self.resets_at)


@dataclass(frozen=True, slots=True)
class UsageSnapshot:
    observed_at: datetime
    quotas: Mapping[str, PoolQuota]
    redacted_output: str = ""

    def __post_init__(self) -> None:
        require_utc(self.observed_at)
        # A reset that has already passed cannot authorize any dispatch.
        quotas = {}
        for pool, quota in self.quotas.items():
            require_identifier(pool, "pool")
            if quota.resets_at > self.observed_at:
                quotas[pool] = quota
        object.__setattr__(self, "quotas", MappingProxyType(quotas))


_QUOTA_ROW = re.compile(
    r"(?P<pool>[a-zA-Z0-9][a-zA-Z0-9_:-]{0,127}): "
    r"(?P<remaining>[0-9]{1,6}) calls remaining; "
    r"resets at (?P<reset>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)"
)
_UTC_RESET = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)"
)


def _parse_json_pool(entry: object) -> PoolQuota | None:
    if not isinstance(entry, dict):
        return None
    remaining = entry.get("remaining", entry.get("calls_remaining"))
    reset_raw = entry.get("resets_at", entry.get("reset_at"))
    if type(remaining) is not int or not isinstance(reset_raw, str):
        return None
    if _UTC_RESET.fullmatch(reset_raw) is None:
        return None
    try:
        return PoolQuota(remaining, datetime.fromisoformat(reset_raw))
    except ValueError:
        return None


_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)


def _parse_agy_usage_groups(
    data: dict[str, object], observed_at: datetime, output: str
) -> UsageSnapshot:
    if data.get("status") != "SUCCESS":
        return UsageSnapshot(observed_at, {}, output)
    command = data.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        return UsageSnapshot(observed_at, {}, output)
    cmd_data = command.get("data")
    groups = cmd_data.get("groups") if isinstance(cmd_data, dict) else None
    if not isinstance(groups, list) or not groups:
        return UsageSnapshot(observed_at, {}, output)

    quotas: dict[str, PoolQuota] = {}
    for group in groups:
        if not isinstance(group, dict):
            return UsageSnapshot(observed_at, {}, output)
        buckets = group.get("buckets")
        if not isinstance(buckets, list) or not buckets:
            return UsageSnapshot(observed_at, {}, output)
        fractions: list[float] = []
        future_resets: list[datetime] = []
        zero_resets: list[datetime] = []
        prefixes: set[str] = set()
        for bucket in buckets:
            if not isinstance(bucket, dict):
                return UsageSnapshot(observed_at, {}, output)
            bucket_id = bucket.get("id")
            frac = bucket.get("remaining_fraction")
            reset_raw = bucket.get("reset_time")
            if (
                not isinstance(bucket_id, str)
                or isinstance(frac, bool)
                or not isinstance(frac, (int, float))
                or not (0.0 <= float(frac) <= 1.0)
                or not isinstance(reset_raw, str)
                or _UTC_RESET.fullmatch(reset_raw) is None
            ):
                return UsageSnapshot(observed_at, {}, output)
            try:
                require_identifier(bucket_id, "pool")
                reset_dt = datetime.fromisoformat(reset_raw)
            except (ContractError, ValueError):
                return UsageSnapshot(observed_at, {}, output)
            if bucket_id in quotas:
                return UsageSnapshot(observed_at, {}, output)
            frac_f = float(frac)
            fractions.append(frac_f)
            if "-" in bucket_id:
                prefixes.add(bucket_id.split("-", 1)[0])
            if reset_dt > observed_at:
                future_resets.append(reset_dt)
                if frac_f <= 0.0:
                    zero_resets.append(reset_dt)
                rem = 0 if frac_f <= 0.0 else max(1, min(100000, int(frac_f * 1000)))
                quotas[bucket_id] = PoolQuota(rem, reset_dt)
            elif reset_dt == _EPOCH_UTC and frac_f >= 1.0:
                default_reset = observed_at + timedelta(hours=5)
                future_resets.append(default_reset)
                quotas[bucket_id] = PoolQuota(1000, default_reset)

        min_frac = min(fractions)
        if zero_resets:
            group_reset = max(zero_resets)
        elif future_resets:
            group_reset = min(future_resets)
        else:
            continue
        group_rem = 0 if min_frac <= 0.0 else max(1, min(100000, int(min_frac * 1000)))
        if len(prefixes) == 1:
            group_key = next(iter(prefixes))
            try:
                require_identifier(group_key, "pool")
            except ContractError:
                return UsageSnapshot(observed_at, {}, output)
            if group_key in quotas:
                return UsageSnapshot(observed_at, {}, output)
            quotas[group_key] = PoolQuota(group_rem, group_reset)
    return UsageSnapshot(observed_at, quotas, output)


def _parse_usage_json(output: str, observed_at: datetime) -> UsageSnapshot:
    try:
        data = load_json(output)
    except (ContractError, ValueError, json.JSONDecodeError):
        return UsageSnapshot(observed_at, {}, output)
    if not isinstance(data, dict):
        return UsageSnapshot(observed_at, {}, output)
    if "command" in data:
        return _parse_agy_usage_groups(data, observed_at, output)
    raw_pools = data.get("pools", data.get("quotas"))
    if raw_pools is None:
        return UsageSnapshot(observed_at, {}, output)
    quotas: dict[str, PoolQuota] = {}
    if isinstance(raw_pools, dict):
        for pool, entry in raw_pools.items():
            quota = _parse_json_pool(entry)
            if quota is None or pool in quotas:
                return UsageSnapshot(observed_at, {}, output)
            try:
                require_identifier(pool, "pool")
            except ContractError:
                return UsageSnapshot(observed_at, {}, output)
            quotas[pool] = quota
    elif isinstance(raw_pools, list):
        for entry in raw_pools:
            if not isinstance(entry, dict):
                return UsageSnapshot(observed_at, {}, output)
            pool = entry.get("pool", entry.get("name", entry.get("id")))
            quota = _parse_json_pool(entry)
            if not isinstance(pool, str) or quota is None or pool in quotas:
                return UsageSnapshot(observed_at, {}, output)
            try:
                require_identifier(pool, "pool")
            except ContractError:
                return UsageSnapshot(observed_at, {}, output)
            quotas[pool] = quota
    else:
        return UsageSnapshot(observed_at, {}, output)
    return UsageSnapshot(observed_at, quotas, output)


def parse_usage(output: str, observed_at: datetime) -> UsageSnapshot:
    """Parse `agy usage --json` or the legacy absolute-reset text format fail-closed."""
    stripped = output.strip()
    if stripped.startswith(("{", "[")):
        return _parse_usage_json(stripped, observed_at)
    quotas = {}
    for line in output.splitlines():
        if line in {"", "Quota pools:", "Account: [redacted]"}:
            continue
        match = _QUOTA_ROW.fullmatch(line)
        if match is None:
            return UsageSnapshot(observed_at, {}, output)
        pool = match["pool"]
        if pool in quotas:
            return UsageSnapshot(observed_at, {}, output)
        try:
            reset = datetime.fromisoformat(match["reset"])
            quotas[pool] = PoolQuota(int(match["remaining"]), reset)
        except ValueError:
            return UsageSnapshot(observed_at, {}, output)
    return UsageSnapshot(observed_at, quotas, output)


class BudgetReason(StrEnum):
    QUOTA_UNKNOWN = "quota_unknown"
    EXHAUSTED = "budget_exhausted"
    RESERVE_REQUIRED = "reserve_required"
    COOLDOWN = "cooldown"
    DUPLICATE = "duplicate_attempt"
    RECONCILE = "reconciliation_required"
    AUTH_REQUIRED = "auth_required"
    ENTITLEMENT = "entitlement"


class BudgetBlocked(ValueError):
    def __init__(self, reason: BudgetReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class PendingCall:
    attempt_id: str
    pool: str
    model: str
    started_at: datetime


@dataclass(frozen=True, slots=True)
class PoolState:
    window_end: datetime | None = None
    used: int = 0
    remaining: int | None = None
    quota_known: bool = False
    cooldown_until: datetime | None = None
    unknown_cooldown: bool = False


@dataclass(frozen=True, slots=True)
class BudgetState:
    pools: Mapping[str, PoolState] = field(default_factory=dict)
    usage: UsageSnapshot | None = None
    pending: PendingCall | None = None
    dispatched: frozenset[str] = frozenset()
    auth_required: bool = False
    disabled_models: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "pools", MappingProxyType(dict(self.pools)))


class BudgetStore(Protocol):
    """The controller persists each state atomically before further dispatch."""

    def load(self) -> BudgetState: ...

    def save(self, state: BudgetState) -> None: ...


@dataclass(slots=True)
class MemoryBudgetStore:
    """Process-local budget storage for fixtures and demonstrations."""

    state: BudgetState = field(default_factory=BudgetState)

    def load(self) -> BudgetState:
        return self.state

    def save(self, state: BudgetState) -> None:
        self.state = state


class ProviderBudget:
    """Reserve one in-flight request, then settle it or keep it for reconciliation."""

    def __init__(self, policies: Mapping[str, PoolPolicy], store: BudgetStore) -> None:
        for pool in policies:
            require_identifier(pool, "pool")
        self._policies = dict(policies)
        self._store = store
        self._state = store.load()
        self._lock = RLock()

    @property
    def state(self) -> BudgetState:
        return self._state

    def _save(self, state: BudgetState) -> None:
        self._store.save(state)
        self._state = state

    def observe(self, snapshot: UsageSnapshot) -> None:
        with self._lock:
            state = self._state
            if state.pending is not None:
                raise BudgetBlocked(BudgetReason.RECONCILE)
            if state.usage is not None and snapshot.observed_at <= state.usage.observed_at:
                return
            pools = {
                name: _apply_quota(
                    state.pools.get(name, PoolState()),
                    snapshot,
                    name,
                    quota_group=policy.quota_group,
                )
                for name, policy in self._policies.items()
            }
            self._save(replace(state, usage=snapshot, pools=pools))

    def reserve(self, call: PendingCall, *, reserve_approved: bool = False) -> None:
        require_identifier(call.attempt_id, "attempt_id")
        require_utc(call.started_at)
        with self._lock:
            state = self._state
            if state.pending is not None:
                raise BudgetBlocked(BudgetReason.RECONCILE)
            if call.attempt_id in state.dispatched:
                raise BudgetBlocked(BudgetReason.DUPLICATE)
            if state.auth_required:
                raise BudgetBlocked(BudgetReason.AUTH_REQUIRED)
            if call.model in state.disabled_models:
                raise BudgetBlocked(BudgetReason.ENTITLEMENT)
            policy = self._policies.get(call.pool)
            pool = state.pools.get(call.pool, PoolState())
            available = _available(policy, pool, call.started_at)
            if policy is not None and available <= policy.reserve_calls and not reserve_approved:
                raise BudgetBlocked(BudgetReason.RESERVE_REQUIRED)

            assert pool.remaining is not None
            self._save(
                replace(
                    state,
                    pending=call,
                    dispatched=state.dispatched | {call.attempt_id},
                    pools={
                        **state.pools,
                        call.pool: replace(pool, used=pool.used + 1, remaining=pool.remaining - 1),
                    },
                )
            )

    def settle(
        self,
        attempt_id: str,
        *,
        reason: BudgetReason | None = None,
        resets_at: datetime | None = None,
    ) -> None:
        with self._lock:
            state = self._state
            call = state.pending
            if call is None or call.attempt_id != attempt_id:
                raise ValueError("the attempt does not hold the current call reservation")
            if reason is BudgetReason.COOLDOWN:
                if resets_at is not None:
                    require_utc(resets_at)
                pool = state.pools[call.pool]
                state = replace(
                    state,
                    pools={
                        **state.pools,
                        call.pool: replace(
                            pool,
                            cooldown_until=resets_at,
                            unknown_cooldown=resets_at is None or resets_at <= call.started_at,
                        ),
                    },
                )
            elif reason is BudgetReason.AUTH_REQUIRED:
                state = replace(state, auth_required=True)
            elif reason is BudgetReason.ENTITLEMENT:
                state = replace(state, disabled_models=state.disabled_models | {call.model})
            self._save(replace(state, pending=None))

    def abort(self, attempt_id: str) -> None:
        """Release accounting only when the executable demonstrably did not start."""
        with self._lock:
            state = self._state
            call = state.pending
            if call is None or call.attempt_id != attempt_id:
                raise ValueError("the attempt does not hold the current call reservation")
            pool = state.pools[call.pool]
            assert pool.remaining is not None
            self._save(
                replace(
                    state,
                    pending=None,
                    dispatched=state.dispatched - {attempt_id},
                    pools={
                        **state.pools,
                        call.pool: replace(pool, used=pool.used - 1, remaining=pool.remaining + 1),
                    },
                )
            )

    def reconcile(self, attempt_id: str) -> None:
        """Release an investigated reservation while retaining the charge and attempt ID."""
        self.settle(attempt_id)

    def restore_access(self, model: str) -> None:
        """Call after an operator has verified OAuth and the model's entitlement."""
        with self._lock:
            state = self._state
            self._save(
                replace(state, auth_required=False, disabled_models=state.disabled_models - {model})
            )


def _apply_quota(
    pool: PoolState,
    snapshot: UsageSnapshot,
    name: str,
    *,
    quota_group: str | None = None,
) -> PoolState:
    quota = snapshot.quotas.get(name)
    if quota is None and quota_group is not None:
        quota = snapshot.quotas.get(quota_group)
    if quota is None:
        return replace(pool, quota_known=False)
    if pool.cooldown_until is not None and snapshot.observed_at >= pool.cooldown_until:
        pool = replace(pool, cooldown_until=None)
    if pool.window_end is None or snapshot.observed_at >= pool.window_end:
        return replace(
            pool,
            window_end=quota.resets_at,
            used=0,
            remaining=quota.remaining,
            quota_known=True,
            unknown_cooldown=False,
        )

    # Do not restore calls on a stale or repeated observation in the current window.
    remaining = quota.remaining if pool.remaining is None else min(pool.remaining, quota.remaining)
    return replace(
        pool,
        window_end=min(pool.window_end, quota.resets_at),
        remaining=remaining,
        quota_known=True,
        unknown_cooldown=False,
    )


def _available(policy: PoolPolicy | None, pool: PoolState, now: datetime) -> int:
    if pool.unknown_cooldown:
        raise BudgetBlocked(BudgetReason.QUOTA_UNKNOWN)
    if pool.cooldown_until is not None:
        reason = BudgetReason.COOLDOWN if now < pool.cooldown_until else BudgetReason.QUOTA_UNKNOWN
        raise BudgetBlocked(reason)
    if (
        policy is None
        or pool.remaining is None
        or not pool.quota_known
        or pool.window_end is None
        or now >= pool.window_end
    ):
        raise BudgetBlocked(BudgetReason.QUOTA_UNKNOWN)
    available = min(policy.max_calls - pool.used, pool.remaining)
    if available <= 0:
        raise BudgetBlocked(BudgetReason.EXHAUSTED)
    return available
