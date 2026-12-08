"""Validation and JSON framing shared by the versioned payloads."""

import json
import re
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any

SCHEMA_VERSION = 1
MAX_MESSAGE_BYTES = 64 * 1024


class ContractError(ValueError):
    """A value falls outside the supported wire contract."""


def require_version(value: object) -> None:
    if type(value) is not int or value != SCHEMA_VERSION:
        raise ContractError(f"unsupported schema version: {value!r}")


def check_fields(
    value: object, required: set[str], optional: set[str] | None = None
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ContractError("expected an object")

    unknown = value.keys() - required - (optional or set())
    if unknown:
        raise ContractError(f"unknown fields: {', '.join(sorted(map(str, unknown)))}")
    missing = required - value.keys()
    if missing:
        raise ContractError(f"missing fields: {', '.join(sorted(missing))}")
    return value


def require_integer(value: object, name: str, minimum: int, maximum: int) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ContractError(f"{name} must be an integer between {minimum} and {maximum}")


def require_text(value: object, name: str, limit: int) -> None:
    if not isinstance(value, str) or not value.strip() or "\0" in value or len(value) > limit:
        raise ContractError(f"{name} must be nonempty text of at most {limit} characters")
    if re.search(r"[\ud800-\udfff]", value):
        raise ContractError(f"{name} must be valid UTF-8 text")


def require_identifier(value: object, name: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_:-]{0,127}", value):
        raise ContractError(f"{name} must be a valid identifier")


def require_hash(value: object, name: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ContractError(f"{name} must be a lowercase SHA-256 digest")


def require_path(value: str, name: str) -> None:
    require_text(value, name, 240)
    path = PurePosixPath(value)
    if (
        not path.parts
        or path.is_absolute()
        or str(path) != value
        or any(part.casefold() in {"..", ".git"} for part in path.parts)
        or any(character in value for character in "\\:\n\r")
    ):
        raise ContractError(f"{name} must be a normalized repository-relative POSIX path")


def require_string_tuple(
    values: tuple[str, ...], name: str, validate: Callable[[str, str], None]
) -> None:
    if not isinstance(values, tuple) or len(values) > 64:
        raise ContractError(f"{name} must be a tuple of at most 64 items")
    for value in values:
        validate(value, name)
    if len(set(values)) != len(values):
        raise ContractError(f"{name} must not contain duplicates")


def read_array(value: object, name: str) -> tuple[Any, ...]:
    if not isinstance(value, list):
        raise ContractError(f"{name} must be an array")
    return tuple(value)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ContractError(f"duplicate JSON field: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ContractError(f"invalid JSON constant: {value}")


def load_json(message: bytes | str, *, max_bytes: int = MAX_MESSAGE_BYTES) -> object:
    try:
        encoded = message.encode("utf-8") if isinstance(message, str) else message
        if len(encoded) > max_bytes:
            raise ContractError(f"message exceeds {max_bytes} bytes")
        return json.loads(
            encoded.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except ContractError:
        raise
    except (ValueError, RecursionError) as error:
        raise ContractError("message must be valid UTF-8 JSON") from error


def dump_json(value: object) -> bytes:
    try:
        encoded = json.dumps(
            value, separators=(",", ":"), sort_keys=True, allow_nan=False, ensure_ascii=False
        ).encode("utf-8")
    except UnicodeEncodeError as error:
        raise ContractError("message must be valid UTF-8 JSON") from error
    if len(encoded) > MAX_MESSAGE_BYTES:
        raise ContractError(f"message exceeds {MAX_MESSAGE_BYTES} bytes")
    return encoded
