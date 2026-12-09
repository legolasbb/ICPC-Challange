"""LLM-independent multi-core C++ parameter discovery and black-box fine-tuning."""

from __future__ import annotations

import json
import math
import random
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .artifacts import atomic_file
from .cpp_runner import (
    DEFAULT_MEMORY_MIB,
    DEFAULT_TIME_LIMIT_SECONDS,
    CppRunner,
    RoutingEvaluator,
)
from .evaluation import CaseStatus, EvaluationResult
from .icpc_routing import POINTS_SCALE, RoutingSuite
from .runner import MAX_SOURCE_BYTES, CandidateSource
from .store import Store

ParamType = Literal["float", "int"]
ParamScale = Literal["linear", "log"]
ParamOrigin = Literal["annotated", "auto", "override"]
TuneStrategy = Literal["hybrid", "coordinate", "random", "evolutionary"]

_NUM_LITERAL = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_TUNE_COMMENT_RE = re.compile(r"//\s*@tune\(([^)]+)\)")
_DEFINE_NUM_RE = re.compile(
    rf"^\s*#define\s+([A-Za-z_][A-Za-z0-9_]*)\s+(?P<val>{_NUM_LITERAL})(?=\s*(?://|/\*|$))"
)
_CONST_DECL_RE = re.compile(
    r"^\s*(?:static\s+)?(?:constexpr|const)\s+"
    r"(?P<ctype>(?:unsigned\s+|signed\s+|long\s+)*(?:double|float|int|long|short|size_t|int64_t|uint64_t|int32_t|uint32_t))\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<val>" + _NUM_LITERAL + r")\s*;"
)
_ANY_ASSIGN_NUM_RE = re.compile(
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<val>" + _NUM_LITERAL + r")\s*[;,)]?"
)

_INT_TYPES = frozenset(
    {
        "int",
        "long",
        "long long",
        "unsigned",
        "unsigned int",
        "unsigned long",
        "unsigned long long",
        "short",
        "size_t",
        "int32_t",
        "uint32_t",
        "int64_t",
        "uint64_t",
    }
)

_EXCLUDED_AUTO_NAMES = frozenset(
    {
        "MAXN",
        "MAX_N",
        "NMAX",
        "MAXM",
        "MAX_M",
        "MMAX",
        "INF",
        "LINF",
        "EPS",
        "MOD",
        "PI",
        "POINTS_SCALE",
        "RISK_COEFF",
        "RISK_DECAY",
        "MAX_GAIN",
        "MAX_SOURCE_BYTES",
        "TL_MS",
        "TIME_LIMIT_MS",
        "TIME_LIMIT",
    }
)


@dataclass(frozen=True, slots=True)
class TunableParam:
    """One tunable numeric literal located by exact character span in C++ source."""

    name: str
    param_type: ParamType
    current: float
    low: float
    high: float
    span_start: int
    span_end: int
    line_number: int
    scale: ParamScale = "linear"
    choices: tuple[float, ...] | None = None
    origin: ParamOrigin = "annotated"

    def __post_init__(self) -> None:
        if self.low > self.high:
            raise ValueError(f"parameter {self.name}: low ({self.low}) > high ({self.high})")
        if self.scale == "log" and self.low <= 0.0:
            raise ValueError(f"parameter {self.name}: log scale requires low > 0")
        if self.choices is not None and not self.choices:
            raise ValueError(f"parameter {self.name}: choices cannot be empty")

    def clamp(self, value: float) -> float:
        if self.choices is not None:
            return min(self.choices, key=lambda c: abs(c - value))
        clamped = max(self.low, min(self.high, float(value)))
        if self.param_type == "int":
            return float(int(round(clamped)))
        return clamped

    def normalize(self, value: float) -> float:
        if self.choices is not None:
            if len(self.choices) == 1:
                return 0.5
            idx = min(range(len(self.choices)), key=lambda i: abs(self.choices[i] - value))
            return idx / (len(self.choices) - 1)
        if self.high <= self.low:
            return 0.5
        clamped = max(self.low, min(self.high, value))
        if self.scale == "log":
            return (math.log(clamped) - math.log(self.low)) / (
                math.log(self.high) - math.log(self.low)
            )
        return (clamped - self.low) / (self.high - self.low)

    def denormalize(self, u: float) -> float:
        u = max(0.0, min(1.0, float(u)))
        if self.choices is not None:
            idx = min(len(self.choices) - 1, max(0, int(round(u * (len(self.choices) - 1)))))
            return self.choices[idx]
        if self.scale == "log":
            val = math.exp(math.log(self.low) + u * (math.log(self.high) - math.log(self.low)))
        else:
            val = self.low + u * (self.high - self.low)
        return self.clamp(val)

    def typed_value(self, value: float) -> int | float:
        clamped = self.clamp(value)
        if self.param_type == "int":
            return int(round(clamped))
        return round(clamped, 8)

    def format_literal(self, value: float) -> str:
        typed = self.typed_value(value)
        if isinstance(typed, int):
            return str(typed)
        text = f"{typed:.6g}"
        if "." not in text and "e" not in text and "E" not in text:
            text += ".0"
        return text

    def to_spec_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.param_type,
            "current": self.typed_value(self.current),
            "low": self.low,
            "high": self.high,
            "scale": self.scale,
            "choices": list(self.choices) if self.choices is not None else None,
            "line_number": self.line_number,
            "origin": self.origin,
        }


@dataclass(frozen=True, slots=True)
class ParamOverride:
    """Explicit CLI/spec override for a parameter's bounds, type, or choices."""

    name: str
    low: float | None = None
    high: float | None = None
    param_type: ParamType | None = None
    scale: ParamScale | None = None
    choices: tuple[float, ...] | None = None


def parse_param_override(spec: str) -> ParamOverride:
    """Parse CLI `--param NAME=low:high[:int|log]` or `--param NAME=[v1,v2,...]`."""
    if "=" not in spec:
        raise ValueError(f"invalid --param {spec!r}; expected NAME=low:high[:int|log]")
    name, rhs = spec.split("=", 1)
    name = name.strip()
    rhs = rhs.strip()
    if not name:
        raise ValueError(f"invalid --param {spec!r}: empty parameter name")
    if rhs.startswith("[") and rhs.endswith("]"):
        raw_items = [item.strip() for item in rhs[1:-1].split(",") if item.strip()]
        if not raw_items:
            raise ValueError(f"invalid --param {spec!r}: empty choices list")
        choices = tuple(float(item) for item in raw_items)
        is_int = all("." not in item and "e" not in item.lower() for item in raw_items)
        return ParamOverride(
            name=name,
            low=min(choices),
            high=max(choices),
            param_type="int" if is_int else "float",
            scale="linear",
            choices=choices,
        )
    parts = [p.strip() for p in rhs.split(":")]
    if len(parts) < 2:
        raise ValueError(f"invalid --param {spec!r}; expected NAME=low:high[:int|log]")
    low = float(parts[0])
    high = float(parts[1])
    ptype: ParamType | None = None
    scale: ParamScale | None = None
    for flag in parts[2:]:
        low_flag = flag.lower()
        if low_flag in {"int", "float"}:
            ptype = low_flag  # type: ignore[assignment]
        elif low_flag in {"linear", "log"}:
            scale = low_flag  # type: ignore[assignment]
        elif low_flag:
            raise ValueError(f"unknown --param flag {flag!r} in {spec!r}")
    return ParamOverride(name=name, low=low, high=high, param_type=ptype, scale=scale)


def _parse_tune_annotation(
    body: str, *, default_type: ParamType
) -> tuple[float, float, ParamType, ParamScale, tuple[float, ...] | None]:
    text = body.strip()
    if text.startswith("[") and "]" in text:
        end = text.index("]")
        items = [x.strip() for x in text[1:end].split(",") if x.strip()]
        if not items:
            raise ValueError("empty @tune choices list")
        choices = tuple(float(x) for x in items)
        rest = [x.strip().lower() for x in text[end + 1 :].split(",") if x.strip()]
        ptype: ParamType = (
            "int" if "int" in rest else ("float" if "float" in rest else default_type)
        )
        return min(choices), max(choices), ptype, "linear", choices

    parts = [p.strip() for p in text.split(",") if p.strip()]
    if len(parts) < 2:
        raise ValueError(f"@tune(...) requires at least low and high: {body!r}")
    low = float(parts[0])
    high = float(parts[1])
    ptype = default_type
    scale: ParamScale = "linear"
    for flag in parts[2:]:
        f = flag.lower()
        if f in {"int", "float"}:
            ptype = f  # type: ignore[assignment]
        elif f in {"linear", "log"}:
            scale = f  # type: ignore[assignment]
        else:
            raise ValueError(f"unknown @tune flag {flag!r}")
    return low, high, ptype, scale, None


def _is_compile_time_size(source_text: str, name: str) -> bool:
    return bool(re.search(rf"[\[<]\s*{re.escape(name)}\s*[\]>]", source_text))


def _infer_auto_bounds(val: float, ptype: ParamType) -> tuple[float, float, ParamScale]:
    if ptype == "int":
        iv = int(round(val))
        if iv > 0:
            low = float(max(1, int(math.floor(iv * 0.25))))
            high = float(max(iv + 4, int(math.ceil(iv * 3.0))))
            scale: ParamScale = "log" if high / max(low, 1.0) >= 16.0 else "linear"
            return low, high, scale
        if iv < 0:
            return float(iv * 3), float(min(-1, int(iv * 0.25))), "linear"
        return 0.0, 10.0, "linear"
    if val > 0.0:
        low = val * 0.2
        high = val * 4.0
        scale = "log" if high / low >= 16.0 else "linear"
        return low, high, scale
    if val < 0.0:
        return val * 4.0, val * 0.2, "linear"
    return -2.0, 2.0, "linear"


def discover_parameters(
    source_text: str,
    *,
    include_auto: bool = True,
    force_auto: bool = False,
    overrides: Sequence[ParamOverride] = (),
) -> list[TunableParam]:
    """Discover tunable numeric parameters in C++ source via `@tune(...)` or auto-detection."""
    override_map = {ov.name: ov for ov in overrides}
    annotated: list[TunableParam] = []
    auto_candidates: list[TunableParam] = []
    seen_names: set[str] = set()

    offset = 0
    for line_no, raw_line in enumerate(source_text.splitlines(keepends=True), start=1):
        line_start = offset
        offset += len(raw_line)
        tune_match = _TUNE_COMMENT_RE.search(raw_line)
        code_part = raw_line[: tune_match.start()] if tune_match else raw_line

        decl_match = _CONST_DECL_RE.match(code_part)
        define_match = _DEFINE_NUM_RE.match(code_part) if decl_match is None else None

        if tune_match is not None:
            m = decl_match or define_match or _ANY_ASSIGN_NUM_RE.search(code_part)
            if m is None:
                continue
            name = m.group("name") if "name" in m.groupdict() else m.group(1)
            val_text = m.group("val")
            val_start = line_start + m.start("val")
            val_end = line_start + m.end("val")
            current = float(val_text)
            if decl_match is not None:
                ctype = " ".join(decl_match.group("ctype").split())
                default_type: ParamType = "int" if ctype in _INT_TYPES else "float"
            else:
                default_type = (
                    "int" if "." not in val_text and "e" not in val_text.lower() else "float"
                )
            low, high, ptype, scale, choices = _parse_tune_annotation(
                tune_match.group(1), default_type=default_type
            )
            if name in override_map:
                ov = override_map[name]
                low = ov.low if ov.low is not None else low
                high = ov.high if ov.high is not None else high
                ptype = ov.param_type or ptype
                scale = ov.scale or scale
                choices = ov.choices if ov.choices is not None else choices
            if name in seen_names:
                continue
            seen_names.add(name)
            annotated.append(
                TunableParam(
                    name=name,
                    param_type=ptype,
                    current=current,
                    low=low,
                    high=high,
                    span_start=val_start,
                    span_end=val_end,
                    line_number=line_no,
                    scale=scale,
                    choices=choices,
                    origin="annotated",
                )
            )
            continue

        if not include_auto and not override_map:
            continue

        m = decl_match or define_match
        if m is None:
            continue
        name = m.group("name") if "name" in m.groupdict() else m.group(1)
        if name in seen_names:
            continue
        val_text = m.group("val")
        val_start = line_start + m.start("val")
        val_end = line_start + m.end("val")
        current = float(val_text)
        if decl_match is not None:
            ctype = " ".join(decl_match.group("ctype").split())
            ptype = "int" if ctype in _INT_TYPES else "float"
        else:
            ptype = "int" if "." not in val_text and "e" not in val_text.lower() else "float"

        if name in override_map:
            ov = override_map[name]
            low, high, scale = _infer_auto_bounds(current, ov.param_type or ptype)
            low = ov.low if ov.low is not None else low
            high = ov.high if ov.high is not None else high
            ptype = ov.param_type or ptype
            scale = ov.scale or scale
            seen_names.add(name)
            auto_candidates.append(
                TunableParam(
                    name=name,
                    param_type=ptype,
                    current=current,
                    low=low,
                    high=high,
                    span_start=val_start,
                    span_end=val_end,
                    line_number=line_no,
                    scale=scale,
                    choices=ov.choices,
                    origin="override",
                )
            )
            continue

        if not include_auto:
            continue
        upper_name = name.upper()
        if (
            upper_name in _EXCLUDED_AUTO_NAMES
            or name.startswith("__")
            or _is_compile_time_size(source_text, name)
        ):
            continue
        # Skip trivial 0/1 integer constants in auto mode (often flags/sentinels).
        if ptype == "int" and abs(current) <= 1.0:
            continue
        # Skip exact problem scoring constants (0.002 risk decay, 100.0 max gain).
        if ptype == "float" and (abs(current - 0.002) < 1e-12 or abs(current - 100.0) < 1e-12):
            continue
        low, high, scale = _infer_auto_bounds(current, ptype)
        seen_names.add(name)
        auto_candidates.append(
            TunableParam(
                name=name,
                param_type=ptype,
                current=current,
                low=low,
                high=high,
                span_start=val_start,
                span_end=val_end,
                line_number=line_no,
                scale=scale,
                origin="auto",
            )
        )

    if annotated and not force_auto:
        # Keep annotated params plus any explicit CLI overrides that weren't annotated.
        extra_overrides = [p for p in auto_candidates if p.origin == "override"]
        return annotated + extra_overrides
    if annotated and force_auto:
        return annotated + auto_candidates
    return auto_candidates


def load_param_spec(source_text: str, spec_path: Path) -> list[TunableParam]:
    """Load a JSON parameter spec file and bind each entry to its exact span in `source_text`."""
    data = json.loads(spec_path.read_text(encoding="utf-8"))
    entries = data["parameters"] if isinstance(data, dict) else data
    overrides: list[ParamOverride] = []
    wanted_names: list[str] = []
    for item in entries:
        name = str(item["name"])
        wanted_names.append(name)
        choices = tuple(float(c) for c in item["choices"]) if item.get("choices") else None
        overrides.append(
            ParamOverride(
                name=name,
                low=float(item["low"]) if item.get("low") is not None else None,
                high=float(item["high"]) if item.get("high") is not None else None,
                param_type=item.get("type"),
                scale=item.get("scale"),
                choices=choices,
            )
        )
    discovered = discover_parameters(
        source_text, include_auto=False, force_auto=True, overrides=overrides
    )
    by_name = {p.name: p for p in discovered}
    missing = [n for n in wanted_names if n not in by_name]
    if missing:
        raise ValueError(f"parameters in spec not found in source: {', '.join(missing)}")
    return [by_name[n] for n in wanted_names]


def apply_parameters(
    source_text: str,
    params: Sequence[TunableParam],
    values: Mapping[str, float | int],
) -> str:
    """Surgically patch parameter literals in `source_text` and validate <= 64 KB."""
    replacements: list[tuple[int, int, str]] = []
    for p in params:
        if p.name not in values:
            continue
        replacements.append((p.span_start, p.span_end, p.format_literal(float(values[p.name]))))
    # Apply from end to start so earlier offsets remain exact.
    replacements.sort(key=lambda item: item[0], reverse=True)
    patched = source_text
    for start, end, literal in replacements:
        patched = patched[:start] + literal + patched[end:]
    encoded = patched.encode("utf-8")
    if len(encoded) > MAX_SOURCE_BYTES:
        raise ValueError(
            f"patched C++ source exceeds 64 KB limit ({len(encoded)} > {MAX_SOURCE_BYTES} bytes)"
        )
    return patched


@dataclass(frozen=True, slots=True)
class TrialRecord:
    eval_index: int
    params: dict[str, int | float]
    source_hash: str
    compiled: bool
    valid_count: int
    total_cases: int
    total_points: float
    mean_points: float
    max_wall_seconds: float
    wall_seconds: float
    origin: str
    error: str | None = None

    @property
    def rank_key(self) -> tuple[int, int, float]:
        return (1 if self.compiled else 0, self.valid_count, self.total_points)

    def to_dict(self) -> dict[str, Any]:
        return {
            "eval_index": self.eval_index,
            "params": self.params,
            "source_hash": self.source_hash,
            "compiled": self.compiled,
            "valid_count": self.valid_count,
            "total_cases": self.total_cases,
            "total_points": round(self.total_points, 6),
            "mean_points": round(self.mean_points, 6),
            "max_wall_seconds": round(self.max_wall_seconds, 4),
            "wall_seconds": round(self.wall_seconds, 4),
            "origin": self.origin,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class HoldoutSummary:
    suite_id: str
    total_cases: int
    baseline_valid: int
    baseline_points: float
    tuned_valid: int
    tuned_points: float
    points_delta: float
    improved: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite_id": self.suite_id,
            "total_cases": self.total_cases,
            "baseline_valid": self.baseline_valid,
            "baseline_points": round(self.baseline_points, 6),
            "tuned_valid": self.tuned_valid,
            "tuned_points": round(self.tuned_points, 6),
            "points_delta": round(self.points_delta, 6),
            "improved": self.improved,
        }


@dataclass(frozen=True, slots=True)
class TuneResult:
    suite_id: str
    strategy: TuneStrategy
    seed: int
    parameters: tuple[TunableParam, ...]
    baseline: TrialRecord
    best: TrialRecord
    best_source: bytes
    best_eval: EvaluationResult | None
    trials: tuple[TrialRecord, ...]
    elapsed_seconds: float
    improved: bool
    holdout: HoldoutSummary | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite_id": self.suite_id,
            "strategy": self.strategy,
            "seed": self.seed,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "evaluations": len(self.trials),
            "improved": self.improved,
            "points_delta": round(self.best.total_points - self.baseline.total_points, 6),
            "parameters": [p.to_spec_dict() for p in self.parameters],
            "baseline": self.baseline.to_dict(),
            "best": self.best.to_dict(),
            "holdout": self.holdout.to_dict() if self.holdout is not None else None,
            "trials": [t.to_dict() for t in self.trials],
        }


def _evaluate_source_bytes(
    source_bytes: bytes,
    suite: RoutingSuite,
    cpp_runner: CppRunner,
    *,
    case_workers: int,
    time_limit_seconds: float,
    memory_mib: int,
) -> tuple[bool, EvaluationResult | None, float, str | None]:
    started = time.monotonic()
    source = CandidateSource(source_bytes)
    evaluator = RoutingEvaluator(
        suite,
        cpp_runner,
        time_limit_seconds=time_limit_seconds,
        memory_mib=memory_mib,
        max_workers=case_workers,
    )
    built = evaluator._compile_cached(source)
    if built.built is None:
        err = built.execution.stderr.decode("utf-8", errors="replace").strip()[:300]
        return False, None, time.monotonic() - started, err or "compilation failed"
    ev = evaluator._evaluate_built(built.built)
    return True, ev, time.monotonic() - started, None


def _summarize_eval(
    eval_index: int,
    params: dict[str, int | float],
    source_bytes: bytes,
    compiled: bool,
    ev: EvaluationResult | None,
    wall_seconds: float,
    origin: str,
    error: str | None,
    total_cases: int,
) -> TrialRecord:
    source_hash = CandidateSource(source_bytes).source_hash
    if not compiled or ev is None:
        return TrialRecord(
            eval_index=eval_index,
            params=params,
            source_hash=source_hash,
            compiled=False,
            valid_count=0,
            total_cases=total_cases,
            total_points=0.0,
            mean_points=0.0,
            max_wall_seconds=0.0,
            wall_seconds=wall_seconds,
            origin=origin,
            error=error,
        )
    valid_count = sum(1 for c in ev.cases if c.status is CaseStatus.OK)
    total_points = sum((c.toy_score or 0) / POINTS_SCALE for c in ev.cases)
    mean_points = total_points / len(ev.cases) if ev.cases else 0.0
    max_wall = max((c.wall_seconds or 0.0) for c in ev.cases) if ev.cases else 0.0
    return TrialRecord(
        eval_index=eval_index,
        params=params,
        source_hash=source_hash,
        compiled=True,
        valid_count=valid_count,
        total_cases=len(ev.cases),
        total_points=total_points,
        mean_points=mean_points,
        max_wall_seconds=max_wall,
        wall_seconds=wall_seconds,
        origin=origin,
    )


def _lhs_samples(
    rng: random.Random, params: Sequence[TunableParam], count: int
) -> list[dict[str, int | float]]:
    if count <= 0:
        return []
    dim = len(params)
    strata = [list(range(count)) for _ in range(dim)]
    for col in strata:
        rng.shuffle(col)
    samples: list[dict[str, int | float]] = []
    for i in range(count):
        cfg: dict[str, int | float] = {}
        for d, p in enumerate(params):
            u = (strata[d][i] + rng.random()) / count
            cfg[p.name] = p.typed_value(p.denormalize(u))
        samples.append(cfg)
    return samples


def _config_key(params: Sequence[TunableParam], cfg: Mapping[str, float | int]) -> tuple[str, ...]:
    return tuple(p.format_literal(float(cfg[p.name])) for p in params)


def tune_parameters(
    source_text: str,
    params: Sequence[TunableParam],
    suite: RoutingSuite,
    cpp_runner: CppRunner,
    *,
    strategy: TuneStrategy = "hybrid",
    max_evals: int = 30,
    time_budget_seconds: float | None = None,
    workers: int = 1,
    seed: int = 42,
    time_limit_seconds: float = DEFAULT_TIME_LIMIT_SECONDS,
    memory_mib: int = DEFAULT_MEMORY_MIB,
    holdout_suite: RoutingSuite | None = None,
    output_path: Path | None = None,
    report_path: Path | None = None,
    progress_callback: Callable[[TrialRecord, bool], None] | None = None,
) -> TuneResult:
    """Run LLM-independent parallel parameter fine-tuning on `source_text`."""
    if not params:
        raise ValueError("no tunable parameters provided")
    if max_evals < 1:
        raise ValueError("max_evals must be >= 1")
    if workers < 1:
        raise ValueError("workers must be >= 1")

    started = time.monotonic()
    deadline = started + time_budget_seconds if time_budget_seconds is not None else None
    rng = random.Random(seed)
    param_list = tuple(params)
    baseline_cfg: dict[str, int | float] = {p.name: p.typed_value(p.current) for p in param_list}
    total_cases = len(suite.cases)

    seen_keys: set[tuple[str, ...]] = set()
    trials: list[TrialRecord] = []
    best_record: TrialRecord | None = None
    best_source_bytes = source_text.encode("utf-8")
    best_eval_result: EvaluationResult | None = None

    def budget_remaining() -> int:
        if deadline is not None and time.monotonic() >= deadline:
            return 0
        return max(0, max_evals - len(trials))

    def save_checkpoint(best_bytes: bytes) -> None:
        if output_path is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_file(output_path, best_bytes)

    def evaluate_batch(
        items: Sequence[tuple[dict[str, int | float], str]],
    ) -> list[tuple[TrialRecord, bytes, EvaluationResult | None]]:
        nonlocal best_record, best_source_bytes, best_eval_result
        rem = budget_remaining()
        if rem <= 0 or not items:
            return []

        deduped: list[tuple[dict[str, int | float], str, bytes]] = []
        for cfg, origin in items:
            if len(deduped) >= rem:
                break
            key = _config_key(param_list, cfg)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            if origin == "baseline":
                patched_bytes = source_text.encode("utf-8")
            else:
                patched_bytes = apply_parameters(source_text, param_list, cfg).encode("utf-8")
            deduped.append((cfg, origin, patched_bytes))

        if not deduped:
            return []

        cand_workers = min(workers, len(deduped))
        case_workers = max(1, workers // cand_workers)

        def _run_item(
            entry: tuple[dict[str, int | float], str, bytes],
        ) -> tuple[
            dict[str, int | float], str, bytes, bool, EvaluationResult | None, float, str | None
        ]:
            cfg, origin, src_bytes = entry
            compiled, ev, elapsed, err = _evaluate_source_bytes(
                src_bytes,
                suite,
                cpp_runner,
                case_workers=case_workers,
                time_limit_seconds=time_limit_seconds,
                memory_mib=memory_mib,
            )
            return cfg, origin, src_bytes, compiled, ev, elapsed, err

        if cand_workers > 1:
            with ThreadPoolExecutor(max_workers=cand_workers) as pool:
                raw_results = list(pool.map(_run_item, deduped))
        else:
            raw_results = [_run_item(entry) for entry in deduped]

        batch_out: list[tuple[TrialRecord, bytes, EvaluationResult | None]] = []
        for cfg, origin, src_bytes, compiled, ev, elapsed, err in raw_results:
            rec = _summarize_eval(
                eval_index=len(trials),
                params=cfg,
                source_bytes=src_bytes,
                compiled=compiled,
                ev=ev,
                wall_seconds=elapsed,
                origin=origin,
                error=err,
                total_cases=total_cases,
            )
            trials.append(rec)
            is_new_best = best_record is None or rec.rank_key > best_record.rank_key
            if is_new_best:
                best_record = rec
                best_source_bytes = src_bytes
                best_eval_result = ev
                save_checkpoint(best_source_bytes)
            if progress_callback is not None:
                progress_callback(rec, is_new_best)
            batch_out.append((rec, src_bytes, ev))
        return batch_out

    # Step 0: Evaluate exact unmodified baseline.
    base_batch = evaluate_batch([(baseline_cfg, "baseline")])
    baseline_record = base_batch[0][0]
    assert best_record is not None

    def run_coordinate_search(
        start_cfg: dict[str, int | float], initial_step: float = 0.25
    ) -> None:
        current_cfg = dict(start_cfg)
        current_best = best_record
        assert current_best is not None
        step = initial_step
        while budget_remaining() > 0 and step >= 0.005:
            neighbors: list[tuple[dict[str, int | float], str]] = []
            for p in param_list:
                if p.choices is not None:
                    for c in p.choices:
                        cand = dict(current_cfg)
                        cand[p.name] = p.typed_value(c)
                        neighbors.append((cand, "coord"))
                else:
                    u0 = p.normalize(float(current_cfg[p.name]))
                    for sign in (1.0, -1.0):
                        u1 = max(0.0, min(1.0, u0 + sign * step))
                        cand = dict(current_cfg)
                        cand[p.name] = p.typed_value(p.denormalize(u1))
                        neighbors.append((cand, "coord"))
            prev_best = best_record
            assert prev_best is not None
            evaluate_batch(neighbors)
            assert best_record is not None
            if best_record.rank_key > prev_best.rank_key:
                # Pattern extrapolation in normalized space.
                extrap: dict[str, int | float] = {}
                for p in param_list:
                    u_old = p.normalize(float(current_cfg[p.name]))
                    u_new = p.normalize(float(best_record.params[p.name]))
                    u_ext = max(0.0, min(1.0, u_new + (u_new - u_old)))
                    extrap[p.name] = p.typed_value(p.denormalize(u_ext))
                current_cfg = dict(best_record.params)
                if budget_remaining() > 0:
                    evaluate_batch([(extrap, "extrap")])
                    if best_record.rank_key > current_best.rank_key:
                        current_cfg = dict(best_record.params)
                current_best = best_record
            else:
                step *= 0.5

    def run_random_search(count: int) -> None:
        if count <= 0:
            return
        # Mix global LHS with local perturbations around baseline.
        local_count = min(count // 3, max(1, len(param_list)))
        lhs_count = max(0, count - local_count)
        proposals: list[tuple[dict[str, int | float], str]] = [
            (cfg, "lhs") for cfg in _lhs_samples(rng, param_list, lhs_count)
        ]
        for _ in range(local_count):
            cand: dict[str, int | float] = {}
            for p in param_list:
                u0 = p.normalize(float(baseline_cfg[p.name]))
                u1 = max(0.0, min(1.0, u0 + rng.gauss(0.0, 0.15)))
                cand[p.name] = p.typed_value(p.denormalize(u1))
            proposals.append((cand, "perturb"))
        # Evaluate in waves of max(workers, 4) so deadline checks are responsive.
        wave_size = max(workers, 4)
        for i in range(0, len(proposals), wave_size):
            if budget_remaining() <= 0:
                break
            evaluate_batch(proposals[i : i + wave_size])

    def run_evolutionary() -> None:
        rem = budget_remaining()
        if rem <= 0:
            return
        pop_size = min(max(4, workers * 2), max(4, rem // 2))
        elite_size = max(2, pop_size // 3)
        run_random_search(min(pop_size, rem))
        sigma = 0.22
        while budget_remaining() > 0:
            elites = sorted(trials, key=lambda t: t.rank_key, reverse=True)[:elite_size]
            offspring: list[tuple[dict[str, int | float], str]] = []
            batch_n = min(pop_size, budget_remaining())
            for _ in range(batch_n):
                if len(elites) >= 2 and rng.random() < 0.45:
                    p1, p2 = rng.sample(elites, 2)
                    cand: dict[str, int | float] = {}
                    for p in param_list:
                        alpha = rng.uniform(-0.2, 1.2)
                        u = (
                            alpha * p.normalize(float(p1.params[p.name]))
                            + (1.0 - alpha) * p.normalize(float(p2.params[p.name]))
                            + rng.gauss(0.0, sigma * 0.5)
                        )
                        cand[p.name] = p.typed_value(p.denormalize(u))
                    offspring.append((cand, "evo_cross"))
                else:
                    parent = rng.choice(elites)
                    cand = {}
                    for p in param_list:
                        u = p.normalize(float(parent.params[p.name])) + rng.gauss(0.0, sigma)
                        cand[p.name] = p.typed_value(p.denormalize(u))
                    offspring.append((cand, "evo_mut"))
            prev_best = best_record
            assert prev_best is not None
            evaluate_batch(offspring)
            assert best_record is not None
            if best_record.rank_key <= prev_best.rank_key:
                sigma = max(0.02, sigma * 0.72)

    if strategy == "random":
        run_random_search(budget_remaining())
    elif strategy == "coordinate":
        run_coordinate_search(baseline_cfg)
    elif strategy == "evolutionary":
        run_evolutionary()
    elif strategy == "hybrid":
        rem = budget_remaining()
        explore_n = min(rem // 2, max(4, min(16, 2 * len(param_list))))
        run_random_search(explore_n)
        if budget_remaining() > 0:
            run_coordinate_search(dict(best_record.params), initial_step=0.25)
        # If budget remains after convergence, refine from diverse runner-up or fresh random burst.
        if budget_remaining() > 0:
            run_random_search(budget_remaining())
    else:
        raise ValueError(f"unsupported tuning strategy: {strategy!r}")

    improved = best_record.rank_key > baseline_record.rank_key

    holdout_summary: HoldoutSummary | None = None
    if holdout_suite is not None:
        _, base_hold_ev, _, _ = _evaluate_source_bytes(
            source_text.encode("utf-8"),
            holdout_suite,
            cpp_runner,
            case_workers=workers,
            time_limit_seconds=time_limit_seconds,
            memory_mib=memory_mib,
        )
        base_h_valid = (
            sum(1 for c in base_hold_ev.cases if c.status is CaseStatus.OK)
            if base_hold_ev is not None
            else 0
        )
        base_h_pts = (
            sum((c.toy_score or 0) / POINTS_SCALE for c in base_hold_ev.cases)
            if base_hold_ev is not None
            else 0.0
        )
        if best_source_bytes == source_text.encode("utf-8"):
            tuned_h_valid, tuned_h_pts = base_h_valid, base_h_pts
        else:
            _, tuned_hold_ev, _, _ = _evaluate_source_bytes(
                best_source_bytes,
                holdout_suite,
                cpp_runner,
                case_workers=workers,
                time_limit_seconds=time_limit_seconds,
                memory_mib=memory_mib,
            )
            tuned_h_valid = (
                sum(1 for c in tuned_hold_ev.cases if c.status is CaseStatus.OK)
                if tuned_hold_ev is not None
                else 0
            )
            tuned_h_pts = (
                sum((c.toy_score or 0) / POINTS_SCALE for c in tuned_hold_ev.cases)
                if tuned_hold_ev is not None
                else 0.0
            )
        holdout_summary = HoldoutSummary(
            suite_id=holdout_suite.suite_id,
            total_cases=len(holdout_suite.cases),
            baseline_valid=base_h_valid,
            baseline_points=base_h_pts,
            tuned_valid=tuned_h_valid,
            tuned_points=tuned_h_pts,
            points_delta=tuned_h_pts - base_h_pts,
            improved=(tuned_h_valid, tuned_h_pts) > (base_h_valid, base_h_pts),
        )

    result = TuneResult(
        suite_id=suite.suite_id,
        strategy=strategy,
        seed=seed,
        parameters=param_list,
        baseline=baseline_record,
        best=best_record,
        best_source=best_source_bytes,
        best_eval=best_eval_result,
        trials=tuple(trials),
        elapsed_seconds=time.monotonic() - started,
        improved=improved,
        holdout=holdout_summary,
    )
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_file(report_path, (json.dumps(result.to_dict(), indent=2) + "\n").encode("utf-8"))
    return result


def load_incumbent_from_store(state_dir: Path, campaign_id: str) -> tuple[str, bytes]:
    """Read the current incumbent C++ source bytes from a controller Store."""
    with Store(state_dir) as store:
        campaign = store.campaign(campaign_id)
        inc_hash = campaign["incumbent"]
        if not inc_hash:
            raise ValueError(f"campaign {campaign_id!r} has no incumbent")
        return str(inc_hash), store.artifacts.read(str(inc_hash))


def promote_tuned_candidate_to_store(
    state_dir: Path,
    campaign_id: str,
    source_bytes: bytes,
    evaluation: EvaluationResult,
    *,
    reason: str = "offline parameter tuning",
) -> str:
    """Persist and promote a verified tuned C++ candidate into a controller Store."""
    with Store(state_dir) as store:
        campaign = store.campaign(campaign_id)
        inc_hash = campaign["incumbent"]
        source_hash = store.artifacts.put(source_bytes)
        pts = sum((c.toy_score or 0) / POINTS_SCALE for c in evaluation.cases)
        all_valid = all(c.status is CaseStatus.OK for c in evaluation.cases)
        with store.write():
            store.register_artifact(source_hash, len(source_bytes))
            store.db.execute(
                "INSERT INTO candidates (campaign_id, hash, spec_hash, evaluation_hash, "
                "raw_score, ranking, validated, approved, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?) "
                "ON CONFLICT(campaign_id, hash) DO UPDATE SET "
                "raw_score = excluded.raw_score, ranking = excluded.ranking, "
                "validated = excluded.validated, approved = 1",
                (
                    campaign_id,
                    source_hash,
                    campaign["spec_hash"],
                    campaign["evaluation_hash"],
                    pts,
                    pts,
                    int(all_valid),
                    store.now(),
                ),
            )
            if inc_hash and inc_hash != source_hash:
                store.db.execute(
                    "INSERT OR IGNORE INTO candidate_parents"
                    "(campaign_id, candidate_hash, parent_hash) VALUES (?, ?, ?)",
                    (campaign_id, source_hash, inc_hash),
                )
            for idx, case in enumerate(evaluation.cases):
                store.db.execute(
                    "INSERT OR REPLACE INTO trials(campaign_id, candidate_hash, evaluation_hash, "
                    "case_manifest_hash, seed, environment_hash, repetition, tier, raw_score, "
                    "ranking, valid) VALUES (?, ?, ?, ?, ?, ?, ?, 'development', ?, ?, ?)",
                    (
                        campaign_id,
                        source_hash,
                        campaign["evaluation_hash"],
                        evaluation.manifest_hash,
                        idx,
                        evaluation.environment_hash,
                        case.repetition,
                        case.toy_score,
                        case.toy_score,
                        int(case.status is CaseStatus.OK),
                    ),
                )
            store.db.execute(
                "UPDATE campaigns SET incumbent = ?, revision = revision + 1 WHERE id = ?",
                (source_hash, campaign_id),
            )
            store.event(
                campaign_id,
                "candidate_promoted",
                artifact_hash=source_hash,
                reason=f"{reason} (points={pts:.4f})",
            )
        return source_hash


def default_progress_logger(rec: TrialRecord, is_new_best: bool) -> None:
    """Print concise progress lines to stderr during CLI tuning."""
    star = " *NEW BEST*" if is_new_best else ""
    status = f"valid={rec.valid_count}/{rec.total_cases}" if rec.compiled else "COMPILE_ERR"
    print(
        f"[tune #{rec.eval_index:03d}] ({rec.origin}) {status} "
        f"pts={rec.total_points:.4f} max_t={rec.max_wall_seconds:.2f}s{star}",
        file=sys.stderr,
        flush=True,
    )
