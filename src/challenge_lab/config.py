import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from ._wire import SCHEMA_VERSION, ContractError, check_fields, require_integer, require_version


@dataclass(frozen=True, slots=True, kw_only=True)
class ResourceSettings:
    max_active_jobs: int = 1
    worker_cpu_millicores: int = 1250
    worker_memory_mib: int = 2048
    job_timeout_seconds: int = 60
    max_processes: int = 64
    max_output_bytes: int = 65536

    def __post_init__(self) -> None:
        require_integer(self.max_active_jobs, "max_active_jobs", 1, 1)
        require_integer(self.worker_cpu_millicores, "worker_cpu_millicores", 1, 2000)
        require_integer(self.worker_memory_mib, "worker_memory_mib", 1, 6144)
        require_integer(self.job_timeout_seconds, "job_timeout_seconds", 1, 3600)
        require_integer(self.max_processes, "max_processes", 1, 256)
        require_integer(self.max_output_bytes, "max_output_bytes", 1, 1048576)

    @classmethod
    def from_mapping(cls, value: object) -> "ResourceSettings":
        fields = {
            "max_active_jobs",
            "worker_cpu_millicores",
            "worker_memory_mib",
            "job_timeout_seconds",
            "max_processes",
            "max_output_bytes",
        }
        return cls(**check_fields(value, set(), fields))


@dataclass(frozen=True, slots=True, kw_only=True)
class Settings:
    resources: ResourceSettings = field(default_factory=ResourceSettings)
    provider: Literal["mock"] = "mock"
    version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        require_version(self.version)
        if self.provider != "mock":
            raise ContractError("provider must be 'mock'")
        if not isinstance(self.resources, ResourceSettings):
            raise ContractError("resources must be validated resource settings")

    @classmethod
    def load(cls, path: Path) -> "Settings":
        with path.open("rb") as file:
            data = tomllib.load(file)
        values = check_fields(data, {"version", "provider"}, {"resources"})
        values["resources"] = ResourceSettings.from_mapping(values.get("resources", {}))
        return cls(**values)
