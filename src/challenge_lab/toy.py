"""Synthetic instances and an exact reference solver for small cases."""

import json
import random
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from itertools import combinations

from ._wire import require_integer
from .contracts import TOY_CAMPAIGN_PREFIX

MAX_TOY_ITEMS = 10_000
MAX_ORACLE_ITEMS = 16
MAX_GENERATED_VALUE = 100


@dataclass(frozen=True, slots=True)
class ToyInstance:
    values: tuple[int, ...]
    count_limit: int

    def __post_init__(self) -> None:
        if not isinstance(self.values, tuple) or len(self.values) > MAX_TOY_ITEMS:
            raise ValueError(f"values must be a tuple of at most {MAX_TOY_ITEMS} integers")
        for value in self.values:
            if type(value) is not int or value < 1:
                raise ValueError("toy item values must be positive integers")
        require_integer(self.count_limit, "count_limit", 0, len(self.values))

    @property
    def case_id(self) -> str:
        payload = json.dumps(
            {"version": 1, "values": self.values, "count_limit": self.count_limit},
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return TOY_CAMPAIGN_PREFIX + sha256(payload).hexdigest()


def generate_instance(*, seed: int, size: int, count_limit: int) -> ToyInstance:
    require_integer(seed, "seed", 0, 2**64 - 1)
    require_integer(size, "size", 0, MAX_TOY_ITEMS)
    require_integer(count_limit, "count_limit", 0, size)
    rng = random.Random(seed)
    values = tuple(rng.randint(1, MAX_GENERATED_VALUE) for _ in range(size))
    return ToyInstance(values, count_limit)


def score_selection(instance: ToyInstance, indices: Sequence[int]) -> int:
    if len(indices) > instance.count_limit:
        raise ValueError("selection exceeds the count limit")

    seen: set[int] = set()
    for index in indices:
        require_integer(index, "selected index", 0, len(instance.values) - 1)
        if index in seen:
            raise ValueError("selection contains a duplicate index")
        seen.add(index)
    return sum(instance.values[index] for index in seen)


def brute_force_oracle(instance: ToyInstance) -> tuple[int, ...]:
    if len(instance.values) > MAX_ORACLE_ITEMS:
        raise ValueError(f"oracle supports at most {MAX_ORACLE_ITEMS} items")

    # Positive weights let every optimal selection use the full count limit.
    # Combinations are ordered lexicographically, so the first maximum breaks ties.
    return max(
        combinations(range(len(instance.values)), instance.count_limit),
        key=lambda indices: sum(instance.values[index] for index in indices),
    )
