"""Scoped patch materializer with strict path confinement and symlink rejection."""

import os
import stat
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath

from ._wire import ContractError, dump_json, require_path
from .artifacts import atomic_file
from .prompts import FileEdit
from .runner import MAX_SOURCE_BYTES, CandidateSource


class PatchSecurityError(ContractError):
    """A patch attempted path traversal, symlink escape, or an out-of-scope write."""


@dataclass(frozen=True, slots=True)
class MaterializedCandidate:
    workspace: Path
    entrypoint: str
    source: CandidateSource
    source_hash: str
    file_hashes: dict[str, str]
    workspace_hash: str
    modified_paths: tuple[str, ...]


def validate_relative_path(
    path: str, allowed_paths: Collection[str] | None = None
) -> PurePosixPath:
    """Reject absolute paths, traversal, backslashes, .git, and out-of-scope paths."""
    if not isinstance(path, str):
        raise PatchSecurityError("patch path must be a string")
    try:
        require_path(path, "patch path")
    except ContractError as error:
        raise PatchSecurityError(str(error)) from error
    relative = PurePosixPath(path)
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        raise PatchSecurityError(f"unsafe patch path: {path!r}")
    if allowed_paths is not None and path not in allowed_paths:
        raise PatchSecurityError(f"patch path outside allowed scope: {path!r}")
    return relative


def _ensure_safe_root(root: Path) -> Path:
    if root.is_symlink():
        raise PatchSecurityError("candidate workspace root must not be a symlink")
    if root.exists():
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise PatchSecurityError("candidate workspace root must be a directory")
    else:
        root.mkdir(mode=0o700, parents=True, exist_ok=False)
    return root.resolve(strict=True)


def _resolve_confined_target(
    root: Path, root_resolved: Path, relative: PurePosixPath, *, create_parents: bool
) -> Path:
    current = root
    for part in relative.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise PatchSecurityError(f"symlink directory rejected: {part!r}")
        if current.exists():
            if not stat.S_ISDIR(current.lstat().st_mode):
                raise PatchSecurityError(f"parent component is not a directory: {part!r}")
        elif create_parents:
            current.mkdir(mode=0o700)
        else:
            raise PatchSecurityError(f"missing parent directory for patch target: {relative}")
    target = current / relative.parts[-1]
    if target.is_symlink():
        raise PatchSecurityError(f"symlink target rejected: {relative}")
    if target.exists() and stat.S_ISDIR(target.lstat().st_mode):
        raise PatchSecurityError(f"patch target is a directory: {relative}")
    resolved = target.resolve(strict=False)
    if not resolved.is_relative_to(root_resolved):
        raise PatchSecurityError(f"patch target escapes candidate workspace: {relative}")
    return target


def _read_regular_nofollow(path: Path) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        raise PatchSecurityError(f"cannot safely read target file: {path.name}") from error
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise PatchSecurityError(f"target is not a regular file: {path.name}")
        data = file.read(MAX_SOURCE_BYTES + 1)
    if len(data) > MAX_SOURCE_BYTES:
        raise PatchSecurityError(f"file exceeds {MAX_SOURCE_BYTES} bytes: {path.name}")
    return data


def _write_confined_file(
    root: Path, root_resolved: Path, relative: PurePosixPath, data: bytes
) -> None:
    if not 1 <= len(data) <= MAX_SOURCE_BYTES:
        raise PatchSecurityError(
            f"materialized file must be 1..{MAX_SOURCE_BYTES} bytes: {relative}"
        )
    target = _resolve_confined_target(root, root_resolved, relative, create_parents=True)
    # Re-verify immediately before atomic replacement.
    if target.is_symlink() or target.parent.is_symlink():
        raise PatchSecurityError(f"symlink detected during write: {relative}")
    atomic_file(target, data)


def _hash_workspace(root: Path, root_resolved: Path) -> dict[str, str]:
    file_hashes: dict[str, str] = {}
    for current_dir, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(current_dir)
        for dirname in list(dirnames):
            candidate_dir = current / dirname
            if candidate_dir.is_symlink():
                raise PatchSecurityError(f"symlink directory found in workspace: {dirname!r}")
        for filename in sorted(filenames):
            candidate_file = current / filename
            if candidate_file.is_symlink():
                raise PatchSecurityError(f"symlink file found in workspace: {filename!r}")
            resolved = candidate_file.resolve(strict=True)
            if not resolved.is_relative_to(root_resolved):
                raise PatchSecurityError("workspace file escapes root")
            rel = candidate_file.relative_to(root).as_posix()
            content = _read_regular_nofollow(candidate_file)
            file_hashes[rel] = sha256(content).hexdigest()
    return dict(sorted(file_hashes.items()))


def materialize_patch(
    base_files: Mapping[str, bytes],
    edits: Sequence[FileEdit],
    *,
    destination: Path,
    entrypoint: str,
    parent_hash: str | None = None,
    allowed_paths: Collection[str] | None = None,
) -> MaterializedCandidate:
    """Materialize base files and scoped edits in an isolated directory and hash the result."""
    if not edits:
        raise PatchSecurityError("at least one file edit is required")
    entry_rel = validate_relative_path(entrypoint)
    root_resolved = _ensure_safe_root(destination)

    # Seed isolated workspace from trusted base files.
    for raw_path, content in sorted(base_files.items()):
        rel = validate_relative_path(raw_path)
        _write_confined_file(destination, root_resolved, rel, content)

    modified: list[str] = []
    for edit in edits:
        rel = validate_relative_path(edit.path, allowed_paths=allowed_paths)
        if edit.operation == "replace":
            assert edit.content is not None
            updated = edit.content.encode("utf-8")
            _write_confined_file(destination, root_resolved, rel, updated)
        else:
            assert edit.old_text is not None and edit.new_text is not None
            target = _resolve_confined_target(destination, root_resolved, rel, create_parents=False)
            if not target.exists():
                raise PatchSecurityError(f"patch target does not exist: {edit.path}")
            original = _read_regular_nofollow(target).decode("utf-8")
            occurrences = original.count(edit.old_text)
            if occurrences != 1:
                raise PatchSecurityError(
                    f"patch old_text must match exactly once in {edit.path} (found {occurrences})"
                )
            updated = original.replace(edit.old_text, edit.new_text, 1).encode("utf-8")
            _write_confined_file(destination, root_resolved, rel, updated)
        if edit.path not in modified:
            modified.append(edit.path)

    file_hashes = _hash_workspace(destination, root_resolved)
    entry_target = _resolve_confined_target(
        destination, root_resolved, entry_rel, create_parents=False
    )
    if not entry_target.exists():
        raise PatchSecurityError(f"entrypoint missing after patch: {entrypoint}")
    entry_bytes = _read_regular_nofollow(entry_target)
    source = CandidateSource(entry_bytes, parent_hash=parent_hash)
    workspace_hash = sha256(dump_json(file_hashes)).hexdigest()
    return MaterializedCandidate(
        workspace=destination,
        entrypoint=entrypoint,
        source=source,
        source_hash=source.source_hash,
        file_hashes=file_hashes,
        workspace_hash=workspace_hash,
        modified_paths=tuple(modified),
    )
