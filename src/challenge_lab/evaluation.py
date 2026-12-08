"""Frozen synthetic suites, trusted validation and paired score decisions."""

import inspect
import json
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from hashlib import sha256
from itertools import islice

from ._wire import ContractError, dump_json, load_json, require_integer, require_text
from .config import ResourceSettings
from .runner import (
    BuiltCandidate,
    CandidateSource,
    DockerRunner,
    Execution,
    IsolationUnavailable,
    RunStatus,
)
from .toy import ToyInstance, generate_instance, score_selection

GENERATOR_VERSION = "toy-random-v1"
VALIDATOR_VERSION = "toy-json-indices-v1"
SCORER_VERSION = "toy-sum-v1"
MAX_SUITE_CASES = 128


class Stage(StrEnum):
    SMOKE = "smoke"
    DEVELOPMENT = "development"
    QUALIFICATION = "qualification"
    CONFIRMATION = "confirmation"

    @property
    def protected(self) -> bool:
        return self in (Stage.QUALIFICATION, Stage.CONFIRMATION)


class InvalidOutput(ValueError):
    """The candidate's output violated the toy protocol or selection rules."""


class ToyTaskAdapter:
    @staticmethod
    def encode_input(instance: ToyInstance) -> bytes:
        return dump_json({"values": instance.values, "count_limit": instance.count_limit}) + b"\n"

    @staticmethod
    def score(instance: ToyInstance, output: bytes) -> int:
        try:
            indices = load_json(output)
            if not isinstance(indices, list):
                raise InvalidOutput("expected a JSON array of zero-based indices")
            return score_selection(instance, indices)
        except ContractError as error:
            raise InvalidOutput("invalid JSON selection") from error
        except ValueError as error:
            raise InvalidOutput(str(error)) from error


@dataclass(frozen=True, slots=True)
class CaseDefinition:
    stage: Stage
    seed: int
    size: int
    count_limit: int

    def __post_init__(self) -> None:
        if not isinstance(self.stage, Stage):
            raise ValueError("unsupported toy stage")


@dataclass(frozen=True, slots=True, init=False)
class CaseSpec:
    definition: CaseDefinition = field(repr=False)
    instance: ToyInstance = field(repr=False)

    def __init__(self, definition: CaseDefinition, instance: ToyInstance | None = None) -> None:
        if type(definition) is not CaseDefinition:
            raise ValueError("a case specification requires a CaseDefinition")
        generated = generate_instance(
            seed=definition.seed, size=definition.size, count_limit=definition.count_limit
        )
        if instance is not None and (type(instance) is not ToyInstance or instance != generated):
            raise ValueError("case instance does not match its generation parameters")
        object.__setattr__(self, "definition", definition)
        object.__setattr__(self, "instance", generated)

    @property
    def case_id(self) -> str:
        return self.instance.case_id

    @property
    def input_hash(self) -> str:
        return sha256(ToyTaskAdapter.encode_input(self.instance)).hexdigest()


@dataclass(frozen=True, slots=True)
class FrozenSuite:
    dataset_version: str
    cases: tuple[CaseSpec, ...] = field(repr=False)
    resources: ResourceSettings

    def __post_init__(self) -> None:
        require_text(self.dataset_version, "dataset version", 64)
        if type(self.resources) is not ResourceSettings:
            raise ValueError("a frozen suite requires ResourceSettings")
        if not isinstance(self.cases, tuple) or not 1 <= len(self.cases) <= MAX_SUITE_CASES:
            raise ValueError(f"a frozen suite requires 1–{MAX_SUITE_CASES} cases")
        if any(type(case) is not CaseSpec for case in self.cases):
            raise ValueError("a frozen suite requires generated case specifications")
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("a frozen suite requires distinct inputs across all stages")

    def private_manifest(self) -> bytes:
        """Controller storage only. Protected seed and case data are never agent-facing."""
        return _canonical_json(
            {
                "dataset_version": self.dataset_version,
                "generator_version": GENERATOR_VERSION,
                "validator_version": VALIDATOR_VERSION,
                "scorer_version": SCORER_VERSION,
                "resources": asdict(self.resources),
                "cases": [
                    {
                        **asdict(case.definition),
                        "case_id": case.case_id,
                        "input_hash": case.input_hash,
                    }
                    for case in self.cases
                ],
            }
        )

    @property
    def manifest_hash(self) -> str:
        return sha256(self.private_manifest()).hexdigest()

    @classmethod
    def replay(cls, manifest: bytes) -> "FrozenSuite":
        """Regenerate a private canonical manifest and verify the exact ordered case hashes."""
        if not 1 <= len(manifest) <= 64 * 1024:
            raise ValueError("invalid frozen manifest size")
        try:
            data = json.loads(manifest)
            cases = [
                CaseDefinition(
                    Stage(case["stage"]), case["seed"], case["size"], case["count_limit"]
                )
                for case in data["cases"]
            ]
            suite = freeze_suite(
                data["dataset_version"], cases, ResourceSettings(**data["resources"])
            )
        except (KeyError, TypeError, ValueError, RecursionError) as error:
            raise ValueError("invalid frozen manifest") from error
        if suite.private_manifest() != manifest:
            raise ValueError("manifest versions, cases or hashes do not match regeneration")
        return suite


def _canonical_json(data: object) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def freeze_suite(
    dataset_version: str,
    cases: Iterable[CaseDefinition],
    resources: ResourceSettings = ResourceSettings(),
) -> FrozenSuite:
    return FrozenSuite(
        dataset_version,
        tuple(CaseSpec(case) for case in islice(cases, MAX_SUITE_CASES + 1)),
        resources,
    )


def default_toy_suite() -> FrozenSuite:
    return freeze_suite(
        "toy-v1",
        (
            CaseDefinition(Stage.SMOKE, 0, 0, 0),
            CaseDefinition(Stage.SMOKE, 42, 5, 2),
            CaseDefinition(Stage.DEVELOPMENT, 17, 16, 5),
            CaseDefinition(Stage.DEVELOPMENT, 32, 96, 12),
        ),
    )


def _baseline(values: tuple[int, ...], count_limit: int) -> list[int]:
    return list(range(count_limit))


def _challenger(values: tuple[int, ...], count_limit: int) -> list[int]:
    return sorted(sorted(range(len(values)), key=lambda index: -values[index])[:count_limit])


class ToyFixture(StrEnum):
    BASELINE = "baseline"
    CHALLENGER = "challenger"

    @property
    def source(self) -> CandidateSource:
        solver = _FIXTURES[self]
        implementation = inspect.getsource(solver)
        source = (
            f"import json, sys\n{implementation}\n"
            "case = json.load(sys.stdin)\n"
            f"print(json.dumps({solver.__name__}(case['values'], case['count_limit'])))\n"
        )
        return CandidateSource(source.encode("utf-8"))


_FIXTURES = {ToyFixture.BASELINE: _baseline, ToyFixture.CHALLENGER: _challenger}


class CaseStatus(StrEnum):
    OK = "ok"
    INVALID = "invalid"
    TIMEOUT = "timeout"
    OOM = "oom"
    CRASH = "crash"
    OUTPUT_LIMIT = "output_limit"
    INFRA_ERROR = "infra_error"


@dataclass(frozen=True, slots=True)
class CaseResult:
    case_id: str = field(repr=False)
    stage: Stage
    repetition: int
    status: CaseStatus
    toy_score: int | None
    stdout_hash: str = field(repr=False)
    stderr_hash: str = field(repr=False)
    wall_seconds: float | None = field(repr=False)
    exit_code: int | None = field(repr=False)
    diagnostic: str | None = field(default=None, repr=False)
    official_score: None = field(default=None, init=False)


def score_case(
    case: CaseSpec,
    execution: Execution,
    *,
    repetition: int = 0,
    score: Callable[[ToyInstance, bytes], int] = ToyTaskAdapter.score,
) -> CaseResult:
    status = CaseStatus(execution.status.value)
    toy_score = None
    diagnostic = None
    if status is CaseStatus.OK:
        try:
            toy_score = score(case.instance, execution.stdout)
            if type(toy_score) is not int or toy_score < 0:
                raise ValueError("unexpected trusted score")
        except InvalidOutput:
            status = CaseStatus.INVALID
            diagnostic = "candidate output violated the toy selection protocol"
        except Exception:
            status = CaseStatus.INFRA_ERROR
            diagnostic = "trusted scorer failed"
    return CaseResult(
        case.case_id,
        case.definition.stage,
        repetition,
        status,
        toy_score if status is CaseStatus.OK else None,
        sha256(execution.stdout).hexdigest(),
        sha256(execution.stderr).hexdigest(),
        execution.wall_seconds,
        execution.exit_code,
        diagnostic,
    )


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    candidate_hash: str
    artifact_hash: str | None
    manifest_hash: str = field(repr=False)
    environment_hash: str
    cases: tuple[CaseResult, ...] = field(repr=False)

    @property
    def has_protected_cases(self) -> bool:
        return any(case.stage.protected for case in self.cases)

    @property
    def aggregate(self) -> int | None:
        scores = [case.toy_score for case in self.cases if case.toy_score is not None]
        return sum(scores) if scores and len(scores) == len(self.cases) else None

    def agent_summary(self) -> dict:
        return {
            "candidate_hash": self.candidate_hash,
            "development_cases": [
                {
                    "case_id": case.case_id,
                    "repetition": case.repetition,
                    "status": case.status.value,
                    "toy_score": case.toy_score,
                }
                for case in self.cases
                if not case.stage.protected
            ],
        }


class Decision(StrEnum):
    IMPROVED = "improved"
    TIE = "tie"
    REGRESSED = "regressed"
    INVALID_CHALLENGER = "invalid_challenger"
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True, slots=True)
class Comparison:
    decision: Decision
    reason: str
    paired_differences: tuple[int, ...] = field(repr=False)
    protected: bool

    def agent_summary(self) -> dict:
        if self.protected:
            return {"decision": self.decision.value}
        return {
            "decision": self.decision.value,
            "reason": self.reason,
            "score_difference": sum(self.paired_differences) if self.paired_differences else None,
        }


def compare_evaluations(baseline: EvaluationResult, challenger: EvaluationResult) -> Comparison:
    def case_keys(result: EvaluationResult) -> tuple:
        return tuple((case.case_id, case.stage, case.repetition) for case in result.cases)

    if (
        baseline.manifest_hash != challenger.manifest_hash
        or baseline.environment_hash != challenger.environment_hash
        or not baseline.cases
        or case_keys(baseline) != case_keys(challenger)
    ):
        raise ValueError("paired results require the same suite, environment and ordered cases")
    protected = baseline.has_protected_cases
    if any(case.status is CaseStatus.INFRA_ERROR for case in baseline.cases + challenger.cases):
        return Comparison(Decision.INCONCLUSIVE, "evaluation infrastructure failed", (), protected)
    if baseline.aggregate is None:
        return Comparison(Decision.INCONCLUSIVE, "baseline failed validation", (), protected)
    if challenger.aggregate is None:
        return Comparison(
            Decision.INVALID_CHALLENGER, "challenger failed validation", (), protected
        )
    differences = tuple(
        after.toy_score - before.toy_score
        for before, after in zip(baseline.cases, challenger.cases, strict=True)
    )
    gain = sum(differences)
    decision = Decision.IMPROVED if gain > 0 else Decision.REGRESSED if gain < 0 else Decision.TIE
    return Comparison(decision, "comparison of paired toy score sums", differences, protected)


@dataclass(frozen=True, slots=True)
class PairedEvaluation:
    baseline: EvaluationResult
    challenger: EvaluationResult
    comparison: Comparison
    order_seed: int


def evaluate_pair(
    suite: FrozenSuite,
    baseline: ToyFixture | BuiltCandidate,
    challenger: ToyFixture | BuiltCandidate,
    *,
    runner: DockerRunner | None = None,
    repetitions: int = 1,
    order_seed: int = 0,
) -> PairedEvaluation:
    require_integer(repetitions, "repetitions", 1, 64)
    require_integer(order_seed, "order seed", 0, 2**64 - 1)
    if type(baseline) is ToyFixture and type(challenger) is ToyFixture:
        environment = {"runner": "trusted-toy-fixtures-v1"}
    elif isinstance(baseline, BuiltCandidate) and isinstance(challenger, BuiltCandidate):
        if type(runner) is not DockerRunner:
            raise IsolationUnavailable("arbitrary candidates require an isolated Docker runner")
        if baseline.image_id != runner.image_id or challenger.image_id != runner.image_id:
            raise ValueError("both build artifacts must match the runner image")
        environment = runner.environment
    else:
        raise ValueError("pair must contain two trusted fixtures or two isolated build artifacts")

    def run(candidate: ToyFixture | BuiltCandidate, instance: ToyInstance) -> Execution:
        if type(candidate) is ToyFixture:
            output = dump_json(_FIXTURES[candidate](instance.values, instance.count_limit)) + b"\n"
            limit = suite.resources.max_output_bytes
            if len(output) > limit:
                return Execution(RunStatus.OUTPUT_LIMIT, output[:limit])
            return Execution(RunStatus.OK, output, exit_code=0)
        assert runner is not None
        return runner.run(candidate, ToyTaskAdapter.encode_input(instance), suite.resources)

    paired_cases = ([], [])
    candidates = (baseline, challenger)
    for repetition in range(repetitions):
        for index, case in enumerate(suite.cases):
            first = (order_seed + index + repetition) % 2
            for position in (first, 1 - first):
                execution = run(candidates[position], case.instance)
                paired_cases[position].append(score_case(case, execution, repetition=repetition))

    manifest_hash = suite.manifest_hash
    environment_hash = sha256(_canonical_json(environment)).hexdigest()

    def result(candidate: ToyFixture | BuiltCandidate, cases: list[CaseResult]) -> EvaluationResult:
        return EvaluationResult(
            candidate.source.source_hash,
            candidate.artifact_hash if isinstance(candidate, BuiltCandidate) else None,
            manifest_hash,
            environment_hash,
            tuple(cases),
        )

    before, after = (result(candidate, cases) for candidate, cases in zip(candidates, paired_cases))
    return PairedEvaluation(before, after, compare_evaluations(before, after), order_seed)
