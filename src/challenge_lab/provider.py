from dataclasses import dataclass
from typing import Protocol

from .clock import Clock
from .contracts import JobPacket, JobResult, ResultStatus


class Provider(Protocol):
    def run(self, job: JobPacket) -> JobResult:
        """Return a result bound to the supplied job."""
        ...


@dataclass(frozen=True, slots=True)
class MockProvider:
    clock: Clock

    def run(self, job: JobPacket) -> JobResult:
        if self.clock.now() >= job.deadline:
            status = ResultStatus.BLOCKED
            summary = "Synthetic job deadline reached."
        else:
            status = ResultStatus.READY
            summary = "Synthetic job completed by the mock provider."

        return JobResult(
            job_id=job.job_id,
            parent_hash=job.parent_hash,
            status=status,
            summary=summary,
        )
