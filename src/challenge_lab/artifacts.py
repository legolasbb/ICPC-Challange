"""Immutable local, content-addressed blobs with verified durable publication."""

import os
import tempfile
from hashlib import sha256
from pathlib import Path

from ._wire import require_hash

MAX_ARTIFACT_BYTES = 16 * 1024 * 1024


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_file(path: Path, data: bytes) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


class Artifacts:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(mode=0o700, exist_ok=True)

    def put(self, data: bytes) -> str:
        if len(data) > MAX_ARTIFACT_BYTES:
            raise ValueError("artifact exceeds the size limit")
        digest = sha256(data).hexdigest()
        path = self.root / digest
        if not path.exists():
            atomic_file(path, data)
        self.read(digest)
        return digest

    def read(self, digest: str) -> bytes:
        require_hash(digest, "artifact hash")
        fd = os.open(self.root / digest, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as file:
            content = file.read(MAX_ARTIFACT_BYTES + 1)
        if len(content) > MAX_ARTIFACT_BYTES or sha256(content).hexdigest() != digest:
            raise ValueError("artifact failed integrity verification")
        return content
