"""LLM-independent stress testing, extra correctness checks, and weakest-area analysis."""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from .cpp_runner import (
    DEFAULT_MEMORY_MIB,
    DEFAULT_TIME_LIMIT_SECONDS,
    BuiltCppBinary,
    CppRunner,
)
from .icpc_routing import RoutingCase, RoutingSuite, score_routing_output
from .runner import MAX_SOURCE_BYTES, CandidateSource, RunStatus
from .store import Store

REPO_ROOT = Path(__file__).resolve().parents[2]
OFFICIAL_LOCAL_SCORER_CPP = REPO_ROOT / "problems" / "multi_agent_routing" / "local_scorer.cpp"


@dataclass(frozen=True, slots=True)
class ImplementationTarget:
    label: str
    source_bytes: bytes
    source_hash: str
    origin: str


def load_file_targets(paths: Sequence[Path]) -> list[ImplementationTarget]:
    """Load one or more `.cpp` files (or directories containing `.cpp` files)."""
    resolved: list[Path] = []
    for path in paths:
        if path.is_dir():
            found = sorted(p for p in path.iterdir() if p.is_file() and p.suffix == ".cpp")
            if not found:
                raise ValueError(f"no .cpp files found in directory: {path}")
            resolved.extend(found)
        elif path.is_file():
            resolved.append(path)
        else:
            raise ValueError(f"source path does not exist: {path}")
    targets: list[ImplementationTarget] = []
    for path in resolved:
        raw = path.read_bytes()
        targets.append(
            ImplementationTarget(
                label=path.name,
                source_bytes=raw,
                source_hash=sha256(raw).hexdigest(),
                origin=str(path),
            )
        )
    return targets


def load_store_targets(
    state_dir: Path,
    campaign_id: str,
    *,
    all_candidates: bool = True,
    top_k: int | None = None,
) -> list[ImplementationTarget]:
    """Load incumbent and (optionally) all or top-K stored candidates from a campaign Store."""
    with Store(state_dir) as store:
        campaign = store.campaign(campaign_id)
        inc_hash = campaign["incumbent"]
        targets: list[ImplementationTarget] = []
        seen: set[str] = set()

        if inc_hash:
            raw = store.artifacts.read(str(inc_hash))
            targets.append(
                ImplementationTarget(
                    label=f"incumbent:{str(inc_hash)[:10]}",
                    source_bytes=raw,
                    source_hash=str(inc_hash),
                    origin="store_incumbent",
                )
            )
            seen.add(str(inc_hash))

        if all_candidates or top_k is not None:
            rows = store.db.execute(
                "SELECT hash, raw_score, validated FROM candidates "
                "WHERE campaign_id = ? ORDER BY coalesce(raw_score, -1) DESC, rowid DESC",
                (campaign_id,),
            ).fetchall()
            for row in rows:
                h = str(row["hash"])
                if h in seen:
                    continue
                if top_k is not None and len(targets) >= top_k:
                    break
                try:
                    raw = store.artifacts.read(h)
                except FileNotFoundError:
                    continue
                score_note = (
                    f"{float(row['raw_score']):.2f}" if row["raw_score"] is not None else "?"
                )
                targets.append(
                    ImplementationTarget(
                        label=f"cand:{h[:10]}(s={score_note})",
                        source_bytes=raw,
                        source_hash=h,
                        origin="store_candidate",
                    )
                )
                seen.add(h)

    if not targets:
        raise ValueError(f"no candidates found in campaign {campaign_id!r}")
    return targets


@dataclass(frozen=True, slots=True)
class CaseAudit:
    case_id: str
    family: str
    n: int
    m: int
    status: str
    valid: bool
    points: float
    quality_factor: float | None
    cost_ratio: float | None
    cost_factor: float | None
    risk_factor: float | None
    wall_seconds: float
    near_tle: bool
    diagnostic: str
    planted_points: float | None = None
    vs_planted_delta: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "family": self.family,
            "n": self.n,
            "m": self.m,
            "status": self.status,
            "valid": self.valid,
            "points": round(self.points, 6),
            "quality_factor": round(self.quality_factor, 5)
            if self.quality_factor is not None
            else None,
            "cost_ratio": round(self.cost_ratio, 5) if self.cost_ratio is not None else None,
            "cost_factor": round(self.cost_factor, 5) if self.cost_factor is not None else None,
            "risk_factor": round(self.risk_factor, 5) if self.risk_factor is not None else None,
            "wall_seconds": round(self.wall_seconds, 4),
            "near_tle": self.near_tle,
            "diagnostic": self.diagnostic,
            "planted_points": round(self.planted_points, 6)
            if self.planted_points is not None
            else None,
            "vs_planted_delta": round(self.vs_planted_delta, 6)
            if self.vs_planted_delta is not None
            else None,
        }


@dataclass(frozen=True, slots=True)
class FamilySummary:
    family: str
    count: int
    valid_count: int
    valid_rate: float
    total_points: float
    mean_points: float
    min_points: float
    mean_quality_factor: float | None
    mean_cost_ratio: float | None
    mean_cost_factor: float | None
    mean_risk_factor: float | None
    mean_planted_delta: float | None
    max_wall_seconds: float
    near_tle_count: int
    failure_reasons: dict[str, int]
    primary_bottleneck: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "family": self.family,
            "count": self.count,
            "valid_count": self.valid_count,
            "valid_rate": round(self.valid_rate, 4),
            "total_points": round(self.total_points, 6),
            "mean_points": round(self.mean_points, 6),
            "min_points": round(self.min_points, 6),
            "mean_quality_factor": round(self.mean_quality_factor, 5)
            if self.mean_quality_factor is not None
            else None,
            "mean_cost_ratio": round(self.mean_cost_ratio, 5)
            if self.mean_cost_ratio is not None
            else None,
            "mean_cost_factor": round(self.mean_cost_factor, 5)
            if self.mean_cost_factor is not None
            else None,
            "mean_risk_factor": round(self.mean_risk_factor, 5)
            if self.mean_risk_factor is not None
            else None,
            "mean_planted_delta": round(self.mean_planted_delta, 6)
            if self.mean_planted_delta is not None
            else None,
            "max_wall_seconds": round(self.max_wall_seconds, 4),
            "near_tle_count": self.near_tle_count,
            "failure_reasons": self.failure_reasons,
            "primary_bottleneck": self.primary_bottleneck,
        }


@dataclass(frozen=True, slots=True)
class SizeBucketSummary:
    bucket: str
    count: int
    valid_count: int
    valid_rate: float
    mean_points: float
    max_wall_seconds: float
    near_tle_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "count": self.count,
            "valid_count": self.valid_count,
            "valid_rate": round(self.valid_rate, 4),
            "mean_points": round(self.mean_points, 6),
            "max_wall_seconds": round(self.max_wall_seconds, 4),
            "near_tle_count": self.near_tle_count,
        }


@dataclass(frozen=True, slots=True)
class DeterminismCheck:
    checked_cases: int
    consistent_cases: int
    max_score_diff: float
    inconsistent_case_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_cases": self.checked_cases,
            "consistent_cases": self.consistent_cases,
            "max_score_diff": round(self.max_score_diff, 8),
            "inconsistent_case_ids": list(self.inconsistent_case_ids),
        }


@dataclass(frozen=True, slots=True)
class ScorerCrossCheck:
    checked_cases: int
    matched_cases: int
    max_abs_diff: float
    mismatches: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_cases": self.checked_cases,
            "matched_cases": self.matched_cases,
            "max_abs_diff": round(self.max_abs_diff, 10),
            "mismatches": list(self.mismatches),
        }


@dataclass(frozen=True, slots=True)
class ImplementationAudit:
    label: str
    source_hash: str
    origin: str
    size_bytes: int
    within_size_limit: bool
    compiled: bool
    compile_error: str | None
    warning_count: int | None
    total_cases: int
    valid_count: int
    total_points: float
    mean_points: float
    max_wall_seconds: float
    p95_wall_seconds: float
    near_tle_count: int
    failure_reasons: dict[str, int]
    cases: tuple[CaseAudit, ...]
    families: tuple[FamilySummary, ...]
    size_buckets: tuple[SizeBucketSummary, ...]
    worst_cases: tuple[CaseAudit, ...]
    determinism: DeterminismCheck | None = None
    scorer_check: ScorerCrossCheck | None = None

    @property
    def rank_key(self) -> tuple[int, int, float]:
        return (1 if self.compiled else 0, self.valid_count, self.total_points)

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "source_hash": self.source_hash,
            "origin": self.origin,
            "size_bytes": self.size_bytes,
            "within_size_limit": self.within_size_limit,
            "compiled": self.compiled,
            "compile_error": self.compile_error,
            "warning_count": self.warning_count,
            "total_cases": self.total_cases,
            "valid_count": self.valid_count,
            "valid_rate": round(self.valid_count / self.total_cases, 4)
            if self.total_cases
            else 0.0,
            "total_points": round(self.total_points, 6),
            "mean_points": round(self.mean_points, 6),
            "max_wall_seconds": round(self.max_wall_seconds, 4),
            "p95_wall_seconds": round(self.p95_wall_seconds, 4),
            "near_tle_count": self.near_tle_count,
            "failure_reasons": self.failure_reasons,
            "families": [f.to_dict() for f in self.families],
            "size_buckets": [b.to_dict() for b in self.size_buckets],
            "worst_cases": [c.to_dict() for c in self.worst_cases],
            "determinism": self.determinism.to_dict() if self.determinism is not None else None,
            "scorer_check": self.scorer_check.to_dict() if self.scorer_check is not None else None,
            "cases": [c.to_dict() for c in self.cases],
        }


@dataclass(frozen=True, slots=True)
class MultiAuditReport:
    suite_id: str
    total_cases: int
    elapsed_seconds: float
    implementations: tuple[ImplementationAudit, ...]
    virtual_best_points: float
    family_winners: dict[str, dict[str, Any]]
    incumbent_gaps: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite_id": self.suite_id,
            "total_cases": self.total_cases,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "virtual_best_points": round(self.virtual_best_points, 6),
            "family_winners": self.family_winners,
            "incumbent_gaps": list(self.incumbent_gaps),
            "implementations": [impl.to_dict() for impl in self.implementations],
        }


def _size_bucket(n: int) -> str:
    if n <= 10:
        return "tiny (1-10)"
    if n <= 50:
        return "small (11-50)"
    if n <= 200:
        return "medium (51-200)"
    return "large (201-500)"


def _count_compiler_warnings(source_bytes: bytes, std: str = "c++20") -> int | None:
    compiler = shutil.which("g++")
    if compiler is None:
        return None
    with tempfile.TemporaryDirectory(prefix="cl-warn-") as tmp:
        src = Path(tmp) / "solution.cpp"
        src.write_bytes(source_bytes)
        proc = subprocess.run(
            [compiler, "-O2", f"-std={std}", "-Wall", "-Wextra", "-fsyntax-only", str(src)],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        return len(re.findall(r":\s*warning:", proc.stderr))


def _compile_official_scorer(root: Path) -> Path | None:
    compiler = shutil.which("g++")
    if compiler is None or not OFFICIAL_LOCAL_SCORER_CPP.is_file():
        return None
    scorer_bin = root / "local_scorer"
    proc = subprocess.run(
        [compiler, "-O2", "-std=c++17", str(OFFICIAL_LOCAL_SCORER_CPP), "-o", str(scorer_bin)],
        capture_output=True,
        timeout=30,
        check=False,
    )
    return scorer_bin if proc.returncode == 0 and scorer_bin.is_file() else None


def _diagnose_bottleneck(
    *,
    count: int,
    valid_count: int,
    failure_reasons: dict[str, int],
    near_tle_count: int,
    max_wall: float,
    time_limit: float,
    mean_q: float | None,
    mean_cr: float | None,
    mean_cf: float | None,
    mean_rf: float | None,
) -> str:
    if valid_count < count:
        top_reason = (
            max(failure_reasons.items(), key=lambda kv: kv[1])[0] if failure_reasons else "invalid"
        )
        return f"feasibility failures ({count - valid_count}/{count}: {top_reason})"
    if near_tle_count > 0:
        return (
            f"time-limit pressure ({near_tle_count}/{count} near TL, "
            f"max={max_wall:.2f}s/{time_limit:.1f}s)"
        )
    losses: list[tuple[float, str]] = []
    if mean_q is not None:
        losses.append((1.0 - mean_q, f"low gain capture (quality={mean_q:.3f})"))
    if mean_cf is not None and mean_cr is not None:
        losses.append(
            (1.0 - mean_cf, f"high token cost (cost/B={mean_cr:.3f}, factor={mean_cf:.3f})")
        )
    if mean_rf is not None:
        losses.append((1.0 - mean_rf, f"high risk penalty (risk_factor={mean_rf:.3f})"))
    if not losses:
        return "none"
    losses.sort(key=lambda item: item[0], reverse=True)
    return losses[0][1]


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(math.ceil(pct * len(ordered))) - 1))
    return ordered[idx]


def audit_implementation(
    target: ImplementationTarget,
    suite: RoutingSuite,
    cpp_runner: CppRunner,
    *,
    workers: int = 1,
    time_limit_seconds: float = DEFAULT_TIME_LIMIT_SECONDS,
    memory_mib: int = DEFAULT_MEMORY_MIB,
    check_warnings: bool = False,
    determinism_checks: int = 0,
    scorer_bin: Path | None = None,
    verify_scorer_limit: int = 10,
) -> ImplementationAudit:
    """Run full correctness, performance, and weakest-area audit on one C++ implementation."""
    size_bytes = len(target.source_bytes)
    within_size = size_bytes <= MAX_SOURCE_BYTES
    warning_count = _count_compiler_warnings(target.source_bytes) if check_warnings else None

    source = CandidateSource(target.source_bytes)
    build_res = cpp_runner.compile(source)
    if build_res.built is None:
        err = build_res.execution.stderr.decode("utf-8", errors="replace").strip()[:400]
        return ImplementationAudit(
            label=target.label,
            source_hash=target.source_hash,
            origin=target.origin,
            size_bytes=size_bytes,
            within_size_limit=within_size,
            compiled=False,
            compile_error=err or "compilation failed",
            warning_count=warning_count,
            total_cases=len(suite.cases),
            valid_count=0,
            total_points=0.0,
            mean_points=0.0,
            max_wall_seconds=0.0,
            p95_wall_seconds=0.0,
            near_tle_count=0,
            failure_reasons={"compile_error": len(suite.cases)},
            cases=(),
            families=(),
            size_buckets=(),
            worst_cases=(),
        )

    built: BuiltCppBinary = build_res.built

    def run_case(case: RoutingCase) -> tuple[CaseAudit, bytes]:
        execution = cpp_runner.run(
            built,
            case.raw_input,
            timeout_seconds=time_limit_seconds,
            memory_mib=memory_mib,
        )
        wall = execution.wall_seconds or 0.0
        near_tle = wall >= 0.8 * time_limit_seconds
        if execution.status is RunStatus.OK:
            scored = score_routing_output(case.instance, execution.stdout)
            if scored.valid:
                vs_planted = (
                    scored.points - case.planted_points if case.planted_points is not None else None
                )
                return (
                    CaseAudit(
                        case_id=case.case_id,
                        family=case.family,
                        n=case.instance.n,
                        m=len(case.instance.edges),
                        status="ok",
                        valid=True,
                        points=scored.points,
                        quality_factor=scored.quality_factor,
                        cost_ratio=scored.cost_ratio,
                        cost_factor=scored.cost_factor,
                        risk_factor=scored.risk_factor,
                        wall_seconds=wall,
                        near_tle=near_tle,
                        diagnostic=f"pts={scored.points:.4f} cost={scored.cost}/{scored.budget}",
                        planted_points=case.planted_points,
                        vs_planted_delta=vs_planted,
                    ),
                    execution.stdout,
                )
            return (
                CaseAudit(
                    case_id=case.case_id,
                    family=case.family,
                    n=case.instance.n,
                    m=len(case.instance.edges),
                    status="invalid",
                    valid=False,
                    points=0.0,
                    quality_factor=None,
                    cost_ratio=None,
                    cost_factor=None,
                    risk_factor=None,
                    wall_seconds=wall,
                    near_tle=near_tle,
                    diagnostic=scored.reason or "invalid output",
                    planted_points=case.planted_points,
                    vs_planted_delta=(
                        -case.planted_points if case.planted_points is not None else None
                    ),
                ),
                execution.stdout,
            )
        return (
            CaseAudit(
                case_id=case.case_id,
                family=case.family,
                n=case.instance.n,
                m=len(case.instance.edges),
                status=execution.status.value,
                valid=False,
                points=0.0,
                quality_factor=None,
                cost_ratio=None,
                cost_factor=None,
                risk_factor=None,
                wall_seconds=wall,
                near_tle=near_tle or execution.status is RunStatus.TIMEOUT,
                diagnostic=execution.status.value,
                planted_points=case.planted_points,
                vs_planted_delta=(
                    -case.planted_points if case.planted_points is not None else None
                ),
            ),
            execution.stdout,
        )

    if workers > 1 and len(suite.cases) > 1:
        with ThreadPoolExecutor(max_workers=min(workers, len(suite.cases))) as pool:
            paired_outputs = list(pool.map(run_case, suite.cases))
    else:
        paired_outputs = [run_case(case) for case in suite.cases]

    case_audits = tuple(item[0] for item in paired_outputs)
    raw_outputs = [item[1] for item in paired_outputs]

    # Optional official local_scorer.cpp cross-check.
    scorer_check: ScorerCrossCheck | None = None
    if scorer_bin is not None and suite.cases:
        checked = min(verify_scorer_limit, len(suite.cases))
        matched = 0
        max_diff = 0.0
        mismatches: list[str] = []
        with tempfile.TemporaryDirectory(prefix="cl-xcheck-") as tmp:
            root = Path(tmp)
            for idx in range(checked):
                case = suite.cases[idx]
                audit = case_audits[idx]
                if audit.status not in {"ok", "invalid"}:
                    matched += 1
                    continue
                in_file = root / f"in_{idx}.txt"
                out_file = root / f"out_{idx}.txt"
                in_file.write_bytes(case.raw_input)
                out_file.write_bytes(raw_outputs[idx])
                proc = subprocess.run(
                    [str(scorer_bin), str(in_file), str(out_file)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                cpp_valid = "valid: yes" in proc.stdout
                pts_match = re.search(r"points:\s*([0-9.]+)", proc.stdout)
                cpp_pts = float(pts_match.group(1)) if pts_match else 0.0
                diff = abs(audit.points - cpp_pts)
                max_diff = max(max_diff, diff)
                if cpp_valid == audit.valid and diff < 1e-6:
                    matched += 1
                else:
                    mismatches.append(
                        f"{case.case_id}: py=({audit.valid},{audit.points:.6f}) "
                        f"cpp=({cpp_valid},{cpp_pts:.6f})"
                    )
        scorer_check = ScorerCrossCheck(
            checked_cases=checked,
            matched_cases=matched,
            max_abs_diff=max_diff,
            mismatches=tuple(mismatches),
        )

    # Optional determinism / stability check.
    determinism: DeterminismCheck | None = None
    if determinism_checks > 0 and suite.cases:
        k = min(determinism_checks, len(suite.cases))
        inconsistent: list[str] = []
        max_diff = 0.0
        for idx in range(k):
            second, _ = run_case(suite.cases[idx])
            first = case_audits[idx]
            diff = abs(first.points - second.points)
            max_diff = max(max_diff, diff)
            if first.valid != second.valid or diff > 1e-6:
                inconsistent.append(first.case_id)
        determinism = DeterminismCheck(
            checked_cases=k,
            consistent_cases=k - len(inconsistent),
            max_score_diff=max_diff,
            inconsistent_case_ids=tuple(inconsistent),
        )

    # Aggregate overall & per-family metrics.
    valid_count = sum(1 for c in case_audits if c.valid)
    total_points = sum(c.points for c in case_audits)
    mean_points = total_points / len(case_audits) if case_audits else 0.0
    walls = [c.wall_seconds for c in case_audits]
    max_wall = max(walls) if walls else 0.0
    p95_wall = _percentile(walls, 0.95)
    near_tle_count = sum(1 for c in case_audits if c.near_tle)
    overall_failures = Counter(c.diagnostic for c in case_audits if not c.valid)

    by_family: dict[str, list[CaseAudit]] = defaultdict(list)
    for c in case_audits:
        by_family[c.family].append(c)

    family_summaries: list[FamilySummary] = []
    for fam, items in by_family.items():
        fam_valid = [c for c in items if c.valid]
        fam_fail = dict(Counter(c.diagnostic for c in items if not c.valid))
        v_count = len(fam_valid)
        v_rate = v_count / len(items)
        f_total = sum(c.points for c in items)
        f_mean = f_total / len(items)
        f_min = min(c.points for c in items)
        mean_q = (
            sum(c.quality_factor for c in fam_valid if c.quality_factor is not None) / v_count
            if v_count
            else None
        )
        mean_cr = (
            sum(c.cost_ratio for c in fam_valid if c.cost_ratio is not None) / v_count
            if v_count
            else None
        )
        mean_cf = (
            sum(c.cost_factor for c in fam_valid if c.cost_factor is not None) / v_count
            if v_count
            else None
        )
        mean_rf = (
            sum(c.risk_factor for c in fam_valid if c.risk_factor is not None) / v_count
            if v_count
            else None
        )
        planted_deltas = [c.vs_planted_delta for c in items if c.vs_planted_delta is not None]
        mean_pd = sum(planted_deltas) / len(planted_deltas) if planted_deltas else None
        f_max_wall = max(c.wall_seconds for c in items)
        f_near_tle = sum(1 for c in items if c.near_tle)
        bottleneck = _diagnose_bottleneck(
            count=len(items),
            valid_count=v_count,
            failure_reasons=fam_fail,
            near_tle_count=f_near_tle,
            max_wall=f_max_wall,
            time_limit=time_limit_seconds,
            mean_q=mean_q,
            mean_cr=mean_cr,
            mean_cf=mean_cf,
            mean_rf=mean_rf,
        )
        family_summaries.append(
            FamilySummary(
                family=fam,
                count=len(items),
                valid_count=v_count,
                valid_rate=v_rate,
                total_points=f_total,
                mean_points=f_mean,
                min_points=f_min,
                mean_quality_factor=mean_q,
                mean_cost_ratio=mean_cr,
                mean_cost_factor=mean_cf,
                mean_risk_factor=mean_rf,
                mean_planted_delta=mean_pd,
                max_wall_seconds=f_max_wall,
                near_tle_count=f_near_tle,
                failure_reasons=fam_fail,
                primary_bottleneck=bottleneck,
            )
        )
    # Sort weakest families first: lowest valid_rate, most near-TLE, lowest mean_points.
    family_summaries.sort(key=lambda f: (f.valid_rate, -f.near_tle_count, f.mean_points))

    # Aggregate by size bucket.
    by_bucket: dict[str, list[CaseAudit]] = defaultdict(list)
    for c in case_audits:
        by_bucket[_size_bucket(c.n)].append(c)
    bucket_order = ("tiny (1-10)", "small (11-50)", "medium (51-200)", "large (201-500)")
    bucket_summaries = tuple(
        SizeBucketSummary(
            bucket=b,
            count=len(by_bucket[b]),
            valid_count=sum(1 for c in by_bucket[b] if c.valid),
            valid_rate=sum(1 for c in by_bucket[b] if c.valid) / len(by_bucket[b]),
            mean_points=sum(c.points for c in by_bucket[b]) / len(by_bucket[b]),
            max_wall_seconds=max(c.wall_seconds for c in by_bucket[b]),
            near_tle_count=sum(1 for c in by_bucket[b] if c.near_tle),
        )
        for b in bucket_order
        if b in by_bucket
    )

    worst_cases = tuple(
        sorted(case_audits, key=lambda c: (1 if c.valid else 0, c.points, -c.wall_seconds))[:10]
    )

    return ImplementationAudit(
        label=target.label,
        source_hash=target.source_hash,
        origin=target.origin,
        size_bytes=size_bytes,
        within_size_limit=within_size,
        compiled=True,
        compile_error=None,
        warning_count=warning_count,
        total_cases=len(case_audits),
        valid_count=valid_count,
        total_points=total_points,
        mean_points=mean_points,
        max_wall_seconds=max_wall,
        p95_wall_seconds=p95_wall,
        near_tle_count=near_tle_count,
        failure_reasons=dict(overall_failures),
        cases=case_audits,
        families=tuple(family_summaries),
        size_buckets=bucket_summaries,
        worst_cases=worst_cases,
        determinism=determinism,
        scorer_check=scorer_check,
    )


def audit_implementations(
    targets: Sequence[ImplementationTarget],
    suite: RoutingSuite,
    cpp_runner: CppRunner,
    *,
    workers: int = 1,
    time_limit_seconds: float = DEFAULT_TIME_LIMIT_SECONDS,
    memory_mib: int = DEFAULT_MEMORY_MIB,
    check_warnings: bool = False,
    determinism_checks: int = 0,
    verify_scorer: bool = False,
    verify_scorer_limit: int = 10,
) -> MultiAuditReport:
    """Audit C++ implementations on `suite` and produce a weakness and comparison report."""
    if not targets:
        raise ValueError("no implementation targets provided")
    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="cl-scorer-") as tmp:
        scorer_bin = _compile_official_scorer(Path(tmp)) if verify_scorer else None
        audits = [
            audit_implementation(
                target,
                suite,
                cpp_runner,
                workers=workers,
                time_limit_seconds=time_limit_seconds,
                memory_mib=memory_mib,
                check_warnings=check_warnings,
                determinism_checks=determinism_checks,
                scorer_bin=scorer_bin,
                verify_scorer_limit=verify_scorer_limit,
            )
            for target in targets
        ]

    # Compute virtual best (oracle portfolio across all audited implementations).
    compiled_audits = [a for a in audits if a.compiled and len(a.cases) == len(suite.cases)]
    virtual_best = 0.0
    if compiled_audits:
        for idx in range(len(suite.cases)):
            virtual_best += max(a.cases[idx].points for a in compiled_audits)

    # Per-family winner across implementations.
    family_winners: dict[str, dict[str, Any]] = {}
    all_families = sorted({c.family for c in suite.cases})
    for fam in all_families:
        best_label = ""
        best_mean = -1.0
        best_valid = -1
        for a in compiled_audits:
            fs = next((f for f in a.families if f.family == fam), None)
            if fs is None:
                continue
            if (fs.valid_count, fs.mean_points) > (best_valid, best_mean):
                best_valid = fs.valid_count
                best_mean = fs.mean_points
                best_label = a.label
        if best_label:
            family_winners[fam] = {
                "winner": best_label,
                "valid_count": best_valid,
                "mean_points": round(best_mean, 4),
            }

    # Cases where another implementation beats the primary (first) target.
    incumbent_gaps: list[dict[str, Any]] = []
    if len(compiled_audits) >= 2:
        primary = compiled_audits[0]
        others = compiled_audits[1:]
        for idx, base_case in enumerate(primary.cases):
            best_other = max(others, key=lambda a: a.cases[idx].points)
            other_case = best_other.cases[idx]
            gap = other_case.points - base_case.points
            if gap > 0.05:
                incumbent_gaps.append(
                    {
                        "case_id": base_case.case_id,
                        "family": base_case.family,
                        "primary_points": round(base_case.points, 4),
                        "best_other_label": best_other.label,
                        "best_other_points": round(other_case.points, 4),
                        "gap": round(gap, 4),
                    }
                )
        incumbent_gaps.sort(key=lambda item: item["gap"], reverse=True)

    return MultiAuditReport(
        suite_id=suite.suite_id,
        total_cases=len(suite.cases),
        elapsed_seconds=time.monotonic() - started,
        implementations=tuple(audits),
        virtual_best_points=virtual_best,
        family_winners=family_winners,
        incumbent_gaps=tuple(incumbent_gaps[:15]),
    )


def format_audit_report(report: MultiAuditReport) -> str:
    """Format a MultiAuditReport as a concise, actionable plain-text terminal report."""
    lines: list[str] = []
    lines.append(
        f"=== ICPC Routing Audit Report | suite={report.suite_id} "
        f"| cases={report.total_cases} | elapsed={report.elapsed_seconds:.2f}s ==="
    )
    lines.append("")
    lines.append("1. Implementation Leaderboard & Extra Checks")
    ranked = sorted(report.implementations, key=lambda a: a.rank_key, reverse=True)
    for rank, impl in enumerate(ranked, start=1):
        size_flag = "OK" if impl.within_size_limit else "OVER_64KB"
        warn_str = f" warn={impl.warning_count}" if impl.warning_count is not None else ""
        if not impl.compiled:
            lines.append(
                f"  #{rank} {impl.label} | COMPILE_ERROR | size={impl.size_bytes}B ({size_flag})"
                f"{warn_str} | {impl.compile_error}"
            )
            continue
        extra_bits: list[str] = []
        if impl.scorer_check is not None:
            sc = impl.scorer_check
            extra_bits.append(f"scorer_xcheck={sc.matched_cases}/{sc.checked_cases}")
        if impl.determinism is not None:
            dt = impl.determinism
            extra_bits.append(f"det={dt.consistent_cases}/{dt.checked_cases}")
        extra_str = (" | " + " ".join(extra_bits)) if extra_bits else ""
        lines.append(
            f"  #{rank} {impl.label} | valid={impl.valid_count}/{impl.total_cases} "
            f"| total={impl.total_points:.4f} (mean={impl.mean_points:.2f}) "
            f"| max_t={impl.max_wall_seconds:.2f}s p95={impl.p95_wall_seconds:.2f}s "
            f"near_tle={impl.near_tle_count} | size={impl.size_bytes}B ({size_flag})"
            f"{warn_str}{extra_str}"
        )

    if len(report.implementations) > 1 and ranked and ranked[0].compiled:
        oracle_gap = report.virtual_best_points - ranked[0].total_points
        lines.append(
            f"  Virtual-Best Oracle Portfolio: {report.virtual_best_points:.4f} pts "
            f"(+{oracle_gap:.4f} over #1)"
        )

    # Detailed weakest-areas breakdown for the primary implementation (first in list, or #1).
    primary = report.implementations[0]
    if primary.compiled:
        lines.append("")
        lines.append(f"2. Weakest Areas by Family ({primary.label}, worst first)")
        for fs in primary.families:
            q_s = f"{fs.mean_quality_factor:.3f}" if fs.mean_quality_factor is not None else "-"
            cr_s = f"{fs.mean_cost_ratio:.3f}" if fs.mean_cost_ratio is not None else "-"
            rf_s = f"{fs.mean_risk_factor:.3f}" if fs.mean_risk_factor is not None else "-"
            lines.append(
                f"  - {fs.family:20s} valid={fs.valid_count:2d}/{fs.count:<2d} "
                f"mean={fs.mean_points:6.2f} min={fs.min_points:6.2f} "
                f"q={q_s} cost/B={cr_s} risk_f={rf_s} max_t={fs.max_wall_seconds:.2f}s "
                f"| bottleneck: {fs.primary_bottleneck}"
            )

        lines.append("")
        lines.append(f"3. Breakdown by Instance Size ({primary.label})")
        for sb in primary.size_buckets:
            lines.append(
                f"  - {sb.bucket:16s} valid={sb.valid_count:2d}/{sb.count:<2d} "
                f"mean={sb.mean_points:6.2f} max_t={sb.max_wall_seconds:.2f}s "
                f"near_tle={sb.near_tle_count}"
            )

        lines.append("")
        lines.append(f"4. Worst Individual Cases ({primary.label})")
        for c in primary.worst_cases[:8]:
            lines.append(
                f"  - {c.case_id:34s} n={c.n:3d} status={c.status:7s} "
                f"pts={c.points:6.2f} t={c.wall_seconds:.2f}s | {c.diagnostic}"
            )

    if report.incumbent_gaps:
        lines.append("")
        lines.append(f"5. Cases Where Other Implementations Beat {primary.label}")
        for gap in report.incumbent_gaps[:8]:
            lines.append(
                f"  - {gap['case_id']:34s} primary={gap['primary_points']:.2f} "
                f"vs {gap['best_other_label']}={gap['best_other_points']:.2f} "
                f"(+{gap['gap']:.2f})"
            )

    return "\n".join(lines) + "\n"
