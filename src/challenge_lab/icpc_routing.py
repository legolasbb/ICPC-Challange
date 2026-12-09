"""Official ICPC Multi-Agent Collaboration Routing scorer, parser, and benchmark generator."""

import math
import random
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

SCORER_VERSION = "icpc-multi-agent-routing-v1"
POINTS_SCALE = 1_000_000  # Convert [0, 100] points to exact micro-points for integer ranking.

PROBLEM_SUMMARY = (
    "ICPC Challenge A: Multi-Agent Collaboration Routing (C++17/20, solution.cpp). "
    "Output a permutation pi_1..pi_N of 1..N satisfying DAG precedence u->v, position intervals "
    "[l_i, r_i], and Cost <= B where T_k = L0 + sum_{h<k} O[pi_h] and "
    "Cost = sum_k (p_in[pi_k]*T_k + p_out[pi_k]*O[pi_k]). "
    "Maximize Points = 100 * ((Q + G) / (Q + 100*(N-1))) * exp(-Cost/B) * exp(-0.002*E) "
    "where G = sum S[pi_k][pi_{k+1}] and E = sum R[pi_k][pi_{k+1}]. "
    "TL=5s, ML=256MiB, Codeforces source size limit <= 64 KB (65,536 bytes)."
)

EXAMPLE_1_INPUT = """\
4 10 150
20.0 4 1 2
18.0 2 3 1
25.0 6 2 1
15.0 1 1 1
0 3 15 2
8 0 7 1
4 5 0 12
1 1 1 0
0 0.08 0.04 0.10
0.03 0 0.06 0.09
0.07 0.05 0 0.02
0.10 0.10 0.10 0
2
1 3
3 4
1 3
1 2
2 3
4 4
"""

EXAMPLE_2_INPUT = """\
3 1 302
1 100 1 1
0 0 100 1
0 0 100 1
0 0 0
0 0 0
0 0 0
0 0 0
0 0 0
0 0 0
0
1 3
1 3
1 3
"""


@dataclass(frozen=True, slots=True)
class RoutingInstance:
    n: int
    initial: int
    budget: int
    q: tuple[float, ...]  # 1-indexed (index 0 unused)
    length: tuple[int, ...]
    pin: tuple[int, ...]
    pout: tuple[int, ...]
    gain: tuple[tuple[float, ...], ...]  # (n+1) x (n+1)
    risk: tuple[tuple[float, ...], ...]  # (n+1) x (n+1)
    edges: tuple[tuple[int, int], ...]
    left: tuple[int, ...]
    right: tuple[int, ...]
    qsum: float


STANDARD_FAMILIES: tuple[str, ...] = (
    "tight_budget",
    "gain_dominant",
    "risk_dominant",
    "constrained_dag",
    "mixed_large",
)
STRESS_FAMILIES: tuple[str, ...] = (
    "ultra_tight_budget",
    "narrow_intervals",
    "dense_dag",
    "high_risk_traps",
    "extreme_scale",
)
ALL_FAMILIES: tuple[str, ...] = STANDARD_FAMILIES + STRESS_FAMILIES


@dataclass(frozen=True, slots=True)
class RoutingScore:
    valid: bool
    points: float
    cost: int | None = None
    budget: int | None = None
    gain: float | None = None
    risk: float | None = None
    reason: str | None = None
    quality_factor: float | None = None
    cost_ratio: float | None = None
    cost_factor: float | None = None
    risk_factor: float | None = None

    @property
    def micro_points(self) -> int:
        return round(self.points * POINTS_SCALE)


@dataclass(frozen=True, slots=True)
class RoutingCase:
    case_id: str
    family: str
    raw_input: bytes
    instance: RoutingInstance
    planted_points: float | None = None

    @property
    def input_hash(self) -> str:
        return sha256(self.raw_input).hexdigest()


@dataclass(frozen=True, slots=True)
class RoutingSuite:
    suite_id: str
    cases: tuple[RoutingCase, ...]

    @property
    def manifest_hash(self) -> str:
        payload = "|".join(
            [SCORER_VERSION, self.suite_id, *(f"{c.case_id}:{c.input_hash}" for c in self.cases)]
        )
        return sha256(payload.encode("utf-8")).hexdigest()


def parse_routing_instance(text: str) -> RoutingInstance:
    """Parse one Multi-Agent Collaboration Routing instance matching local_scorer.cpp."""
    tokens = text.split()
    pos = 0

    def next_int() -> int:
        nonlocal pos
        val = int(tokens[pos])
        pos += 1
        return val

    def next_float() -> float:
        nonlocal pos
        val = float(tokens[pos])
        pos += 1
        return val

    n = next_int()
    initial = next_int()
    budget = next_int()
    q = [0.0] * (n + 1)
    length = [0] * (n + 1)
    pin = [0] * (n + 1)
    pout = [0] * (n + 1)
    qsum = 0.0
    for i in range(1, n + 1):
        q[i] = next_float()
        length[i] = next_int()
        pin[i] = next_int()
        pout[i] = next_int()
        qsum += q[i]
    gain = [[0.0] * (n + 1) for _ in range(n + 1)]
    risk = [[0.0] * (n + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        for j in range(1, n + 1):
            gain[i][j] = next_float()
    for i in range(1, n + 1):
        for j in range(1, n + 1):
            risk[i][j] = next_float()
    m = next_int()
    edges = tuple((next_int(), next_int()) for _ in range(m))
    left = [0] * (n + 1)
    right = [0] * (n + 1)
    for i in range(1, n + 1):
        left[i] = next_int()
        right[i] = next_int()
    if pos != len(tokens):
        raise ValueError("unexpected trailing tokens in routing instance")
    return RoutingInstance(
        n=n,
        initial=initial,
        budget=budget,
        q=tuple(q),
        length=tuple(length),
        pin=tuple(pin),
        pout=tuple(pout),
        gain=tuple(tuple(row) for row in gain),
        risk=tuple(tuple(row) for row in risk),
        edges=edges,
        left=tuple(left),
        right=tuple(right),
        qsum=qsum,
    )


def score_routing_output(instance: RoutingInstance, output: bytes | str) -> RoutingScore:
    """Validate and score a permutation output identically to files/local_scorer.cpp."""
    try:
        text = output.decode("ascii") if isinstance(output, bytes) else output
    except UnicodeDecodeError:
        return RoutingScore(False, 0.0, reason="non-ASCII output")

    tokens = text.split()
    n = instance.n
    if len(tokens) < n:
        return RoutingScore(False, 0.0, reason="not enough agent identifiers")
    if len(tokens) > n:
        return RoutingScore(False, 0.0, reason="extra output token")

    order = [0] * (n + 1)
    position = [0] * (n + 1)
    for k, token in enumerate(tokens, start=1):
        if not token or len(token) > 10 or not all("0" <= ch <= "9" for ch in token):
            return RoutingScore(False, 0.0, reason="agent identifier is not a decimal integer")
        value = int(token)
        if value < 1 or value > n:
            return RoutingScore(False, 0.0, reason="agent identifier outside [1,N]")
        if position[value]:
            return RoutingScore(False, 0.0, reason="duplicate agent")
        if k < instance.left[value] or k > instance.right[value]:
            return RoutingScore(False, 0.0, reason="position interval violated")
        order[k] = value
        position[value] = k

    for u, v in instance.edges:
        if position[u] >= position[v]:
            return RoutingScore(False, 0.0, reason="precedence constraint violated")

    context = instance.initial
    cost = 0
    total_gain = 0.0
    total_risk = 0.0
    for k in range(1, n + 1):
        a = order[k]
        cost += instance.pin[a] * context + instance.pout[a] * instance.length[a]
        context += instance.length[a]
        if k < n:
            nxt = order[k + 1]
            total_gain += instance.gain[a][nxt]
            total_risk += instance.risk[a][nxt]

    if cost > instance.budget:
        return RoutingScore(
            False,
            0.0,
            cost=cost,
            budget=instance.budget,
            gain=total_gain,
            risk=total_risk,
            reason="token-cost budget exceeded",
        )

    upper = instance.qsum + 100.0 * (n - 1)
    quality = 1.0 if upper == 0.0 else (instance.qsum + total_gain) / upper
    cost_ratio = cost / instance.budget
    cost_factor = math.exp(-cost_ratio)
    risk_factor = math.exp(-0.002 * total_risk)
    points = 100.0 * quality * cost_factor * risk_factor
    return RoutingScore(
        True,
        points,
        cost=cost,
        budget=instance.budget,
        gain=total_gain,
        risk=total_risk,
        quality_factor=quality,
        cost_ratio=cost_ratio,
        cost_factor=cost_factor,
        risk_factor=risk_factor,
    )


def _fmt_real(value: float, decimals: int) -> str:
    formatted = f"{value:.{decimals}f}"
    return formatted


def generate_routing_instance(*, seed: int, family: str, n: int) -> RoutingCase:
    """Generate a deterministic planted-feasible routing instance for a controlled family."""
    if not 1 <= n <= 500:
        raise ValueError("n must be in 1..500")
    rng = random.Random(seed)
    planted = list(range(1, n + 1))
    rng.shuffle(planted)
    pos = [0] * (n + 1)
    for k, agent in enumerate(planted, start=1):
        pos[agent] = k

    if family == "extreme_scale":
        initial = rng.randint(50000, 200000)
    elif family in {"tight_budget", "ultra_tight_budget"}:
        initial = rng.randint(500, 50000)
    else:
        initial = rng.randint(50, 20000)
    q = [0.0] * (n + 1)
    length = [0] * (n + 1)
    pin = [0] * (n + 1)
    pout = [0] * (n + 1)

    for i in range(1, n + 1):
        q[i] = round(rng.uniform(5.0, 95.0), 2)
        if family in {"tight_budget", "ultra_tight_budget"}:
            # Strong variance in O_i / p_in[i] so Smith ordering matters heavily.
            if rng.random() < 0.35:
                length[i] = rng.randint(1000, 8000)
                pin[i] = rng.randint(1, 30)
            else:
                length[i] = rng.randint(5, 250)
                pin[i] = rng.randint(100, 2000)
            pout[i] = rng.randint(1, 500)
        elif family == "extreme_scale":
            length[i] = rng.randint(5000, 50000)
            pin[i] = rng.randint(1000, 10000)
            pout[i] = rng.randint(1000, 10000)
        else:
            length[i] = rng.randint(10, 4000)
            pin[i] = rng.randint(1, 1000)
            pout[i] = rng.randint(1, 1000)

    # For tight budget families, plant a low-cost permutation (sorted by Smith ratio).
    if family in {"tight_budget", "ultra_tight_budget"}:
        planted = sorted(range(1, n + 1), key=lambda i: length[i] / pin[i])
        for k, agent in enumerate(planted, start=1):
            pos[agent] = k

    gain = [[0.0] * (n + 1) for _ in range(n + 1)]
    risk = [[0.0] * (n + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        for j in range(1, n + 1):
            if i == j:
                continue
            if family == "gain_dominant":
                base_g = rng.uniform(0.0, 20.0)
                if rng.random() < 0.08:
                    base_g = rng.uniform(70.0, 100.0)
                gain[i][j] = round(base_g, 2)
                risk[i][j] = round(rng.uniform(0.0, 0.15), 3)
            elif family == "risk_dominant":
                gain[i][j] = round(rng.uniform(10.0, 60.0), 2)
                risk[i][j] = round(
                    rng.uniform(0.65, 1.0) if rng.random() < 0.55 else rng.uniform(0.0, 0.15), 3
                )
            elif family == "high_risk_traps":
                # Mostly high-risk traps with sparse safe transitions.
                gain[i][j] = round(rng.uniform(20.0, 90.0), 2)
                risk[i][j] = round(
                    rng.uniform(0.0, 0.05) if rng.random() < 0.08 else rng.uniform(0.75, 1.0), 3
                )
            else:
                gain[i][j] = round(rng.uniform(0.0, 100.0), 2)
                risk[i][j] = round(rng.uniform(0.0, 1.0), 3)

    # Boost some consecutive planted edges in gain_dominant so high-gain chains exist.
    if family == "gain_dominant":
        for k in range(1, n):
            if rng.random() < 0.45:
                u, v = planted[k - 1], planted[k]
                gain[u][v] = round(rng.uniform(80.0, 100.0), 2)
    elif family == "high_risk_traps":
        # Guarantee at least a low-risk path along planted edges.
        for k in range(1, n):
            if rng.random() < 0.85:
                u, v = planted[k - 1], planted[k]
                risk[u][v] = round(rng.uniform(0.0, 0.04), 3)

    if family == "dense_dag":
        edge_target = min(5000, max(0, n * 8), n * (n - 1) // 2)
    elif family == "constrained_dag":
        edge_target = min(5000, max(0, n * 4))
    elif family == "extreme_scale":
        edge_target = min(5000, max(0, n * 6), n * (n - 1) // 2)
    else:
        edge_target = min(5000, max(0, int(n * 1.2)))
    edge_set: set[tuple[int, int]] = set()
    attempts = edge_target * 6 + 20
    for _ in range(attempts):
        if len(edge_set) >= edge_target or n < 2:
            break
        k1 = rng.randint(1, n - 1)
        if family in {"constrained_dag", "dense_dag"}:
            span = min(n - k1, max(3, n // 4))
        else:
            span = n - k1
        k2 = rng.randint(k1 + 1, k1 + span)
        edge_set.add((planted[k1 - 1], planted[k2 - 1]))
    edges = sorted(edge_set)

    left = [1] * (n + 1)
    right = [n] * (n + 1)
    for i in range(1, n + 1):
        p = pos[i]
        if family == "narrow_intervals":
            radius = 0 if rng.random() < 0.15 else rng.randint(1, min(4, max(1, n // 12)))
            left[i] = max(1, p - rng.randint(0, radius))
            right[i] = min(n, p + rng.randint(0, radius))
        elif family == "constrained_dag":
            radius = max(2, n // 8)
            left[i] = max(1, p - rng.randint(0, radius))
            right[i] = min(n, p + rng.randint(0, radius))
        elif family == "dense_dag":
            radius = max(2, n // 6)
            left[i] = max(1, p - rng.randint(0, radius))
            right[i] = min(n, p + rng.randint(0, radius))
        elif rng.random() < 0.5:
            radius = max(3, n // 3)
            left[i] = max(1, p - rng.randint(0, radius))
            right[i] = min(n, p + rng.randint(0, radius))

    # Compute exact planted cost and set budget with family-appropriate slack.
    ctx = initial
    planted_cost = 0
    for agent in planted:
        planted_cost += pin[agent] * ctx + pout[agent] * length[agent]
        ctx += length[agent]
    slack = {
        "tight_budget": rng.uniform(1.03, 1.12),
        "ultra_tight_budget": rng.uniform(1.001, 1.025),
        "gain_dominant": rng.uniform(1.4, 2.2),
        "risk_dominant": rng.uniform(1.4, 2.2),
        "high_risk_traps": rng.uniform(1.3, 1.9),
        "constrained_dag": rng.uniform(1.25, 1.8),
        "narrow_intervals": rng.uniform(1.15, 1.5),
        "dense_dag": rng.uniform(1.2, 1.7),
        "mixed_large": rng.uniform(1.15, 1.6),
        "extreme_scale": rng.uniform(1.08, 1.35),
    }.get(family, 1.35)
    budget = min(10**15, max(planted_cost, math.ceil(planted_cost * slack)))

    lines: list[str] = [f"{n} {initial} {budget}"]
    for i in range(1, n + 1):
        lines.append(f"{_fmt_real(q[i], 2)} {length[i]} {pin[i]} {pout[i]}")
    for i in range(1, n + 1):
        lines.append(" ".join(_fmt_real(gain[i][j], 2) for j in range(1, n + 1)))
    for i in range(1, n + 1):
        lines.append(" ".join(_fmt_real(risk[i][j], 3) for j in range(1, n + 1)))
    lines.append(str(len(edges)))
    for u, v in edges:
        lines.append(f"{u} {v}")
    for i in range(1, n + 1):
        lines.append(f"{left[i]} {right[i]}")
    raw = ("\n".join(lines) + "\n").encode("ascii")
    inst = parse_routing_instance(raw.decode("ascii"))
    planted_score = score_routing_output(inst, " ".join(str(a) for a in planted))
    return RoutingCase(
        case_id=f"{family}:n{n}:s{seed}",
        family=family,
        raw_input=raw,
        instance=inst,
        planted_points=planted_score.points if planted_score.valid else None,
    )


def example_cases() -> tuple[RoutingCase, RoutingCase]:
    return (
        RoutingCase(
            case_id="example:1",
            family="example",
            raw_input=EXAMPLE_1_INPUT.encode("ascii"),
            instance=parse_routing_instance(EXAMPLE_1_INPUT),
        ),
        RoutingCase(
            case_id="example:2",
            family="example",
            raw_input=EXAMPLE_2_INPUT.encode("ascii"),
            instance=parse_routing_instance(EXAMPLE_2_INPUT),
        ),
    )


def _make_raw_case(
    *,
    case_id: str,
    family: str,
    n: int,
    initial: int,
    budget: int,
    q: list[float],
    length: list[int],
    pin: list[int],
    pout: list[int],
    gain: list[list[float]],
    risk: list[list[float]],
    edges: list[tuple[int, int]],
    left: list[int],
    right: list[int],
    planted: list[int],
) -> RoutingCase:
    lines: list[str] = [f"{n} {initial} {budget}"]
    for i in range(1, n + 1):
        lines.append(f"{_fmt_real(q[i], 2)} {length[i]} {pin[i]} {pout[i]}")
    for i in range(1, n + 1):
        lines.append(" ".join(_fmt_real(gain[i][j], 2) for j in range(1, n + 1)))
    for i in range(1, n + 1):
        lines.append(" ".join(_fmt_real(risk[i][j], 3) for j in range(1, n + 1)))
    lines.append(str(len(edges)))
    for u, v in edges:
        lines.append(f"{u} {v}")
    for i in range(1, n + 1):
        lines.append(f"{left[i]} {right[i]}")
    raw = ("\n".join(lines) + "\n").encode("ascii")
    inst = parse_routing_instance(raw.decode("ascii"))
    planted_score = score_routing_output(inst, " ".join(str(a) for a in planted))
    if not planted_score.valid:
        raise ValueError(f"planted order invalid for {case_id}: {planted_score.reason}")
    return RoutingCase(
        case_id=case_id,
        family=family,
        raw_input=raw,
        instance=inst,
        planted_points=planted_score.points,
    )


def edge_cases() -> tuple[RoutingCase, ...]:
    """Return deterministic boundary/edge-case instances testing corner conditions."""
    cases: list[RoutingCase] = []

    # 1. N=1 with Q=0 (tests U=0 special case where quality_factor=1.0).
    cases.append(
        _make_raw_case(
            case_id="edge:n1_zero_q",
            family="edge_case",
            n=1,
            initial=100,
            budget=1000,
            q=[0.0, 0.0],
            length=[0, 5],
            pin=[0, 1],
            pout=[0, 1],
            gain=[[0.0, 0.0], [0.0, 0.0]],
            risk=[[0.0, 0.0], [0.0, 0.0]],
            edges=[],
            left=[0, 1],
            right=[0, 1],
            planted=[1],
        )
    )

    # 2. N=1 with max input/output/prices (64-bit arithmetic check).
    cases.append(
        _make_raw_case(
            case_id="edge:n1_max_values",
            family="edge_case",
            n=1,
            initial=200000,
            budget=3_000_000_000,
            q=[0.0, 100.0],
            length=[0, 50000],
            pin=[0, 10000],
            pout=[0, 10000],
            gain=[[0.0, 0.0], [0.0, 0.0]],
            risk=[[0.0, 0.0], [0.0, 0.0]],
            edges=[],
            left=[0, 1],
            right=[0, 1],
            planted=[1],
        )
    )

    # 3. N=2 exact-budget zero-slack where only order [2, 1] is valid.
    # Order [2, 1]: ctx=100 -> 100*100 + 1*0 = 10000; ctx=100 -> 1*100 + 1*5000 = 5100; total=15100.
    # Order [1, 2]: ctx=100 -> 1*100 + 1*5000 = 5100; ctx=5100 -> 100*5100 = 510000; total=515100.
    cases.append(
        _make_raw_case(
            case_id="edge:n2_exact_budget",
            family="edge_case",
            n=2,
            initial=100,
            budget=15100,
            q=[0.0, 50.0, 50.0],
            length=[0, 5000, 0],
            pin=[0, 1, 100],
            pout=[0, 1, 1],
            gain=[[0.0, 0.0, 0.0], [0.0, 0.0, 100.0], [0.0, 10.0, 0.0]],
            risk=[[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.5, 0.0]],
            edges=[],
            left=[0, 1, 1],
            right=[0, 2, 2],
            planted=[2, 1],
        )
    )

    # 4. Zero output lengths (O_i=0 for all agents, max L0=200000).
    rng = random.Random(9001)
    n4 = 15
    q4 = [0.0] + [round(rng.uniform(0.0, 100.0), 2) for _ in range(n4)]
    len4 = [0] * (n4 + 1)
    pin4 = [0] + [rng.randint(1, 500) for _ in range(n4)]
    pout4 = [0] + [rng.randint(1, 500) for _ in range(n4)]
    g4 = [[0.0] * (n4 + 1) for _ in range(n4 + 1)]
    r4 = [[0.0] * (n4 + 1) for _ in range(n4 + 1)]
    for i in range(1, n4 + 1):
        for j in range(1, n4 + 1):
            if i != j:
                g4[i][j] = round(rng.uniform(0.0, 100.0), 2)
                r4[i][j] = round(rng.uniform(0.0, 1.0), 3)
    cost4 = sum(pin4[i] * 200000 for i in range(1, n4 + 1))
    cases.append(
        _make_raw_case(
            case_id="edge:zero_output_lengths",
            family="edge_case",
            n=n4,
            initial=200000,
            budget=cost4,
            q=q4,
            length=len4,
            pin=pin4,
            pout=pout4,
            gain=g4,
            risk=r4,
            edges=[],
            left=[0] + [1] * n4,
            right=[0] + [n4] * n4,
            planted=list(range(1, n4 + 1)),
        )
    )

    # 5. Pinned chain (zero degrees of freedom: l_i = r_i = pos[i] + chain edges).
    n5 = 20
    planted5 = list(range(1, n5 + 1))
    rng.shuffle(planted5)
    pos5 = [0] * (n5 + 1)
    for k, a in enumerate(planted5, start=1):
        pos5[a] = k
    q5 = [0.0] + [50.0] * n5
    len5 = [0] + [100] * n5
    pin5 = [0] + [10] * n5
    pout5 = [0] + [10] * n5
    g5 = [[0.0 if i == j else 25.0 for j in range(n5 + 1)] for i in range(n5 + 1)]
    r5 = [[0.0 if i == j else 0.1 for j in range(n5 + 1)] for i in range(n5 + 1)]
    edges5 = [(planted5[k], planted5[k + 1]) for k in range(n5 - 1)]
    ctx5 = 500
    cost5 = 0
    for a in planted5:
        cost5 += pin5[a] * ctx5 + pout5[a] * len5[a]
        ctx5 += len5[a]
    cases.append(
        _make_raw_case(
            case_id="edge:pinned_chain",
            family="edge_case",
            n=n5,
            initial=500,
            budget=cost5,
            q=q5,
            length=len5,
            pin=pin5,
            pout=pout5,
            gain=g5,
            risk=r5,
            edges=edges5,
            left=pos5,
            right=pos5,
            planted=planted5,
        )
    )

    # 6. All-zero S and R matrices (pure cost minimization).
    n6 = 30
    q6 = [0.0] + [10.0] * n6
    len6 = [0] + [rng.randint(10, 2000) for _ in range(n6)]
    pin6 = [0] + [rng.randint(1, 500) for _ in range(n6)]
    pout6 = [0] + [rng.randint(1, 500) for _ in range(n6)]
    planted6 = sorted(range(1, n6 + 1), key=lambda i: len6[i] / pin6[i])
    ctx6 = 1000
    cost6 = 0
    for a in planted6:
        cost6 += pin6[a] * ctx6 + pout6[a] * len6[a]
        ctx6 += len6[a]
    cases.append(
        _make_raw_case(
            case_id="edge:all_zero_matrices",
            family="edge_case",
            n=n6,
            initial=1000,
            budget=math.ceil(cost6 * 1.01),
            q=q6,
            length=len6,
            pin=pin6,
            pout=pout6,
            gain=[[0.0] * (n6 + 1) for _ in range(n6 + 1)],
            risk=[[0.0] * (n6 + 1) for _ in range(n6 + 1)],
            edges=[],
            left=[0] + [1] * n6,
            right=[0] + [n6] * n6,
            planted=planted6,
        )
    )

    return tuple(cases)


def build_routing_suite(preset: str = "dev") -> RoutingSuite:
    """Return a frozen deterministic benchmark suite ('quick', 'dev', 'full', or 'stress')."""
    ex1, ex2 = example_cases()
    cases: list[RoutingCase] = [ex1, ex2]

    if preset == "quick":
        specs = (
            (101, "tight_budget", 25),
            (102, "gain_dominant", 40),
            (103, "risk_dominant", 50),
            (104, "constrained_dag", 40),
            (105, "mixed_large", 80),
            (106, "mixed_large", 120),
        )
    elif preset == "dev":
        specs = (
            (201, "tight_budget", 30),
            (202, "tight_budget", 120),
            (203, "tight_budget", 250),
            (204, "gain_dominant", 50),
            (205, "gain_dominant", 180),
            (206, "gain_dominant", 300),
            (207, "risk_dominant", 80),
            (208, "risk_dominant", 250),
            (209, "risk_dominant", 400),
            (210, "constrained_dag", 60),
            (211, "constrained_dag", 180),
            (212, "mixed_large", 150),
            (213, "mixed_large", 300),
            (214, "mixed_large", 450),
        )
    elif preset == "full":
        specs = (
            (301, "tight_budget", 20),
            (302, "tight_budget", 60),
            (303, "tight_budget", 150),
            (304, "tight_budget", 300),
            (305, "tight_budget", 500),
            (306, "gain_dominant", 30),
            (307, "gain_dominant", 100),
            (308, "gain_dominant", 220),
            (309, "gain_dominant", 380),
            (310, "gain_dominant", 500),
            (311, "risk_dominant", 40),
            (312, "risk_dominant", 120),
            (313, "risk_dominant", 250),
            (314, "risk_dominant", 400),
            (315, "risk_dominant", 500),
            (316, "constrained_dag", 30),
            (317, "constrained_dag", 100),
            (318, "constrained_dag", 220),
            (319, "constrained_dag", 350),
            (320, "mixed_large", 80),
            (321, "mixed_large", 200),
            (322, "mixed_large", 350),
            (323, "mixed_large", 500),
        )
    elif preset == "stress":
        cases.extend(edge_cases())
        specs = (
            (401, "tight_budget", 100),
            (402, "tight_budget", 400),
            (403, "ultra_tight_budget", 60),
            (404, "ultra_tight_budget", 200),
            (405, "ultra_tight_budget", 450),
            (406, "gain_dominant", 150),
            (407, "gain_dominant", 450),
            (408, "risk_dominant", 200),
            (409, "high_risk_traps", 100),
            (410, "high_risk_traps", 350),
            (411, "high_risk_traps", 500),
            (412, "constrained_dag", 150),
            (413, "narrow_intervals", 80),
            (414, "narrow_intervals", 250),
            (415, "narrow_intervals", 450),
            (416, "dense_dag", 100),
            (417, "dense_dag", 300),
            (418, "mixed_large", 300),
            (419, "extreme_scale", 250),
            (420, "extreme_scale", 500),
        )
    else:
        raise ValueError(f"unsupported routing suite preset: {preset!r}")

    for seed, family, n in specs:
        cases.append(generate_routing_instance(seed=seed, family=family, n=n))
    return RoutingSuite(suite_id=f"icpc-routing-{preset}-v1", cases=tuple(cases))


def generate_randomized_suite(
    *,
    seed: int,
    count: int = 30,
    families: tuple[str, ...] | None = None,
    min_n: int = 10,
    max_n: int = 500,
    include_examples: bool = False,
    include_edge_cases: bool = True,
) -> RoutingSuite:
    """Generate a reproducible randomized test suite spanning families and sizes."""
    if count < 0:
        raise ValueError("count must be non-negative")
    if not 1 <= min_n <= max_n <= 500:
        raise ValueError("min_n and max_n must satisfy 1 <= min_n <= max_n <= 500")
    chosen_families = families if families else ALL_FAMILIES
    unknown = [f for f in chosen_families if f not in ALL_FAMILIES]
    if unknown:
        raise ValueError(f"unknown routing families: {', '.join(unknown)}")

    rng = random.Random(seed)
    cases: list[RoutingCase] = []
    if include_examples:
        cases.extend(example_cases())
    if include_edge_cases:
        cases.extend(edge_cases())

    for idx in range(count):
        family = chosen_families[idx % len(chosen_families)]
        # Log-uniform-ish size sampling so small, medium, and large N are all well represented.
        if min_n == max_n:
            n = min_n
        else:
            u = rng.random()
            n = int(round(math.exp(math.log(min_n) + u * (math.log(max_n) - math.log(min_n)))))
            n = max(min_n, min(max_n, n))
        case_seed = rng.randint(10_000, 999_999_999)
        cases.append(generate_routing_instance(seed=case_seed, family=family, n=n))

    if not cases:
        raise ValueError("randomized suite must contain at least one case")
    return RoutingSuite(suite_id=f"icpc-routing-random-s{seed}-c{count}-v1", cases=tuple(cases))


def load_cases_from_dir(cases_dir: Path, suite_id: str = "icpc-routing-custom-v1") -> RoutingSuite:
    """Load custom .in/.txt test instances from a directory in deterministic sorted order."""
    files = sorted(p for p in cases_dir.iterdir() if p.is_file() and p.suffix in {".in", ".txt"})
    if not files:
        raise ValueError(f"no .in or .txt instance files found in {cases_dir}")
    cases: list[RoutingCase] = []
    for path in files:
        raw = path.read_bytes()
        inst = parse_routing_instance(raw.decode("ascii"))
        cases.append(RoutingCase(case_id=path.stem, family="custom", raw_input=raw, instance=inst))
    return RoutingSuite(suite_id=suite_id, cases=tuple(cases))
