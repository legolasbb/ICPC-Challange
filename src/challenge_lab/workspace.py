"""Isolated candidate workspace preparation and post-edit security verification."""

import os
import stat
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath

from ._wire import ContractError, dump_json, require_path
from .artifacts import atomic_file
from .runner import MAX_SOURCE_BYTES, CandidateSource


class WorkspaceSecurityError(ContractError):
    """A candidate workspace violated path confinement, symlink, or scope rules."""


@dataclass(frozen=True, slots=True)
class VerifiedCandidate:
    workspace: Path
    entrypoint: str
    source: CandidateSource
    source_hash: str
    file_hashes: dict[str, str]
    workspace_hash: str


def _validate_relative_path(
    path: str, allowed_paths: Collection[str] | None = None
) -> PurePosixPath:
    if not isinstance(path, str):
        raise WorkspaceSecurityError("workspace path must be a string")
    try:
        require_path(path, "workspace path")
    except ContractError as error:
        raise WorkspaceSecurityError(str(error)) from error
    relative = PurePosixPath(path)
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        raise WorkspaceSecurityError(f"unsafe workspace path: {path!r}")
    if allowed_paths is not None and path not in allowed_paths:
        raise WorkspaceSecurityError(f"file outside allowed workspace scope: {path!r}")
    return relative


def _ensure_real_directory(root: Path, *, create: bool) -> Path:
    if root.is_symlink():
        raise WorkspaceSecurityError("candidate workspace root must not be a symlink")
    if root.exists():
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise WorkspaceSecurityError("candidate workspace root must be a directory")
    elif create:
        root.mkdir(mode=0o700, parents=True, exist_ok=False)
    else:
        raise WorkspaceSecurityError("candidate workspace does not exist")
    return root.resolve(strict=True)


def _read_regular_nofollow(path: Path) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        raise WorkspaceSecurityError(f"cannot safely read file: {path.name}") from error
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise WorkspaceSecurityError(f"workspace entry is not a regular file: {path.name}")
        if info.st_nlink != 1:
            raise WorkspaceSecurityError(f"hardlinked file rejected: {path.name}")
        actual_size = info.st_size
        data = file.read(MAX_SOURCE_BYTES + 1)
    if not 1 <= len(data) <= MAX_SOURCE_BYTES:
        raise WorkspaceSecurityError(
            f"candidate file must be 1..{MAX_SOURCE_BYTES} bytes "
            f"(got {actual_size} bytes; 64 KB limit): {path.name}"
        )
    return data


def prepare_candidate_workspace(base_files: Mapping[str, bytes], destination: Path) -> Path:
    """Create a fresh private candidate directory seeded with regular base files."""
    root_resolved = _ensure_real_directory(destination, create=True)
    for raw_path, content in sorted(base_files.items()):
        rel = _validate_relative_path(raw_path)
        if not 1 <= len(content) <= MAX_SOURCE_BYTES:
            raise WorkspaceSecurityError(f"base file size invalid: {raw_path}")
        current = destination
        for part in rel.parts[:-1]:
            current = current / part
            if current.is_symlink():
                raise WorkspaceSecurityError(f"symlink directory rejected: {part!r}")
            current.mkdir(mode=0o700, exist_ok=True)
        target = current / rel.parts[-1]
        if target.is_symlink():
            raise WorkspaceSecurityError(f"symlink target rejected: {raw_path}")
        if not target.resolve(strict=False).is_relative_to(root_resolved):
            raise WorkspaceSecurityError(f"base path escapes workspace: {raw_path}")
        atomic_file(target, content)
    return destination


def verify_candidate_workspace(
    workspace: Path,
    *,
    entrypoint: str,
    allowed_paths: Collection[str] | None = None,
    parent_hash: str | None = None,
) -> VerifiedCandidate:
    """Inspect a candidate workspace after `agy` exits, rejecting symlinks and escapes."""
    entry_rel = _validate_relative_path(entrypoint, allowed_paths=allowed_paths)
    root_resolved = _ensure_real_directory(workspace, create=False)

    file_hashes: dict[str, str] = {}
    for current_dir, dirnames, filenames in os.walk(workspace, followlinks=False):
        current = Path(current_dir)
        for dirname in list(dirnames):
            candidate_dir = current / dirname
            if candidate_dir.is_symlink():
                raise WorkspaceSecurityError(f"symlink directory rejected: {dirname!r}")
            if dirname.casefold() == ".git":
                raise WorkspaceSecurityError("disallowed .git directory in candidate workspace")
            if not candidate_dir.resolve(strict=True).is_relative_to(root_resolved):
                raise WorkspaceSecurityError(f"directory escapes candidate workspace: {dirname!r}")
        for filename in sorted(filenames):
            candidate_file = current / filename
            if candidate_file.is_symlink():
                raise WorkspaceSecurityError(f"symlink file rejected: {filename!r}")
            resolved = candidate_file.resolve(strict=True)
            if not resolved.is_relative_to(root_resolved):
                raise WorkspaceSecurityError(f"file escapes candidate workspace: {filename!r}")
            rel_posix = candidate_file.relative_to(workspace).as_posix()
            _validate_relative_path(rel_posix, allowed_paths=allowed_paths)
            content = _read_regular_nofollow(candidate_file)
            file_hashes[rel_posix] = sha256(content).hexdigest()

    entry_key = entry_rel.as_posix()
    if entry_key not in file_hashes:
        raise WorkspaceSecurityError(f"entrypoint missing from candidate workspace: {entrypoint}")

    entry_target = workspace / entry_rel
    entry_bytes = _read_regular_nofollow(entry_target)
    source = CandidateSource(entry_bytes, parent_hash=parent_hash)
    sorted_hashes = dict(sorted(file_hashes.items()))
    workspace_hash = sha256(dump_json(sorted_hashes)).hexdigest()
    return VerifiedCandidate(
        workspace=workspace,
        entrypoint=entrypoint,
        source=source,
        source_hash=source.source_hash,
        file_hashes=sorted_hashes,
        workspace_hash=workspace_hash,
    )
