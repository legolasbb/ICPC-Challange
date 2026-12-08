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


@dataclass(frozen=True, slots=True)
class RoutingScore:
    valid: bool
    points: float
    cost: int | None = None
    budget: int | None = None
    gain: float | None = None
    risk: float | None = None
    reason: str | None = None

    @property
    def micro_points(self) -> int:
        return round(self.points * POINTS_SCALE)


@dataclass(frozen=True, slots=True)
class RoutingCase:
    case_id: str
    family: str
    raw_input: bytes
    instance: RoutingInstance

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
    points = 100.0 * quality * math.exp(-cost / instance.budget) * math.exp(-0.002 * total_risk)
    return RoutingScore(
        True,
        points,
        cost=cost,
        budget=instance.budget,
        gain=total_gain,
        risk=total_risk,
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

    initial = rng.randint(50, 20000) if family != "tight_budget" else rng.randint(500, 50000)
    q = [0.0] * (n + 1)
    length = [0] * (n + 1)
    pin = [0] * (n + 1)
    pout = [0] * (n + 1)

    for i in range(1, n + 1):
        q[i] = round(rng.uniform(5.0, 95.0), 2)
        if family == "tight_budget":
            # Strong variance in O_i / p_in[i] so Smith ordering matters heavily.
            if rng.random() < 0.35:
                length[i] = rng.randint(1000, 8000)
                pin[i] = rng.randint(1, 30)
            else:
                length[i] = rng.randint(5, 250)
                pin[i] = rng.randint(100, 2000)
            pout[i] = rng.randint(1, 500)
        else:
            length[i] = rng.randint(10, 4000)
            pin[i] = rng.randint(1, 1000)
            pout[i] = rng.randint(1, 1000)

    # For tight_budget, plant a low-cost permutation (sorted by Smith ratio) so budget is realistic.
    if family == "tight_budget":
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
            else:
                gain[i][j] = round(rng.uniform(0.0, 100.0), 2)
                risk[i][j] = round(rng.uniform(0.0, 1.0), 3)

    # Boost some consecutive planted edges in gain_dominant so high-gain chains exist.
    if family == "gain_dominant":
        for k in range(1, n):
            if rng.random() < 0.45:
                u, v = planted[k - 1], planted[k]
                gain[u][v] = round(rng.uniform(80.0, 100.0), 2)

    edge_target = (
        min(5000, max(0, n * 4)) if family == "constrained_dag" else min(5000, max(0, int(n * 1.2)))
    )
    edge_set: set[tuple[int, int]] = set()
    attempts = edge_target * 6 + 20
    for _ in range(attempts):
        if len(edge_set) >= edge_target or n < 2:
            break
        k1 = rng.randint(1, n - 1)
        span = min(n - k1, max(3, n // 4)) if family == "constrained_dag" else n - k1
        k2 = rng.randint(k1 + 1, k1 + span)
        edge_set.add((planted[k1 - 1], planted[k2 - 1]))
    edges = sorted(edge_set)

    left = [1] * (n + 1)
    right = [n] * (n + 1)
    for i in range(1, n + 1):
        p = pos[i]
        if family == "constrained_dag":
            radius = max(2, n // 8)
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
        "gain_dominant": rng.uniform(1.4, 2.2),
        "risk_dominant": rng.uniform(1.4, 2.2),
        "constrained_dag": rng.uniform(1.25, 1.8),
        "mixed_large": rng.uniform(1.15, 1.6),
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
    return RoutingCase(
        case_id=f"{family}:n{n}:s{seed}",
        family=family,
        raw_input=raw,
        instance=inst,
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


def build_routing_suite(preset: str = "dev") -> RoutingSuite:
    """Return a frozen deterministic benchmark suite ('quick', 'dev', or 'full')."""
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
    else:
        raise ValueError(f"unsupported routing suite preset: {preset!r}")

    for seed, family, n in specs:
        cases.append(generate_routing_instance(seed=seed, family=family, n=n))
    return RoutingSuite(suite_id=f"icpc-routing-{preset}-v1", cases=tuple(cases))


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
