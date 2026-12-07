from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol


def require_utc(value: datetime) -> None:
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise ValueError("timestamp must be timezone-aware UTC")


class Clock(Protocol):
    def now(self) -> datetime:
        """Return the current UTC time."""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class FixedClock:
    instant: datetime

    def __post_init__(self) -> None:
        require_utc(self.instant)

    def now(self) -> datetime:
        return self.instant
