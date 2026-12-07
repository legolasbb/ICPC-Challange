import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from challenge_lab._wire import MAX_MESSAGE_BYTES, ContractError
from challenge_lab.clock import FixedClock
from challenge_lab.contracts import (
    AnalystRequest,
    DelegationRequest,
    JobPacket,
    JobResult,
    ResultStatus,
    Role,
)
from challenge_lab.provider import MockProvider


class ContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.deadline = datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=UTC)
        self.packet = JobPacket(
            job_id="sample-job",
            campaign_id="toy:sample",
            role=Role.ORCHESTRATOR,
            parent_hash="0" * 64,
            spec_hash="1" * 64,
            task="Inspect the development evidence.",
            deadline=self.deadline,
            allowed_paths=("src/solver.py",),
            evidence_hashes=("2" * 64,),
        )
        self.result = JobResult(
            job_id="sample-job",
            parent_hash="0" * 64,
            status=ResultStatus.READY,
            summary="Synthetic result.",
            evidence_hashes=("2" * 64,),
            uncertainties=("Synthetic cases only.",),
            artifact_paths=("src/solver.py",),
            follow_up=AnalystRequest(question="What changed?", trial_ids=("trial1",), max_calls=1),
        )

    def test_round_trips_preserve_types_and_encoding(self) -> None:
        packet = JobPacket.from_json(self.packet.to_json())
        self.assertEqual(packet, self.packet)
        self.assertIs(packet.role, Role.ORCHESTRATOR)
        self.assertEqual(packet.to_json(), self.packet.to_json())

        result = JobResult.from_json(self.result.to_json(), packet)
        self.assertEqual(result, self.result)
        self.assertIsInstance(result.follow_up, AnalystRequest)
        self.assertEqual(result.to_json(), self.result.to_json())

        senior = replace(packet, role=Role.SENIOR)
        delegated = replace(
            result,
            follow_up=DelegationRequest(
                task="Update the solver",
                allowed_paths=("src/solver.py",),
                check="Run development cases",
                max_calls=1,
            ),
        )
        self.assertEqual(JobResult.from_json(delegated.to_json(), senior), delegated)

    def test_rejects_bad_job_packets(self) -> None:
        packet = json.loads(self.packet.to_json())
        cases = {
            "unknown field": {"role_name": "Neon"},
            "unknown role": {"role": "owner"},
            "unknown version": {"version": 2},
            "boolean version": {"version": True},
            "naive deadline": {"deadline": "2026-01-02T03:04:05"},
            "non-UTC deadline": {"deadline": "2026-01-02T03:04:05+03:00"},
            "invalid path": {"allowed_paths": ["src/../solver.py"]},
            "absolute path": {"allowed_paths": ["/src/solver.py"]},
            "git metadata": {"allowed_paths": [".GiT/config"]},
        }
        for label, change in cases.items():
            with self.subTest(label=label), self.assertRaises(ContractError):
                JobPacket.from_json(json.dumps(packet | change))

    def test_rejects_invalid_json_and_oversize_packets(self) -> None:
        for message in (
            b'{"version":1,"version":1}',
            b'{"version":NaN}',
            b'"\xff"',
            b" " * (MAX_MESSAGE_BYTES + 1),
        ):
            with self.subTest(message=message[:64]), self.assertRaises(ContractError):
                JobPacket.from_json(message)

    def test_rejects_extra_action_in_valid_result(self) -> None:
        result = json.loads(self.result.to_json())
        result["follow_up"]["extra_action"] = "run_command"
        with self.assertRaisesRegex(ContractError, "unknown fields"):
            JobResult.from_json(json.dumps(result), self.packet)

    def test_rejects_untrusted_result_authority(self) -> None:
        malformed = (
            replace(self.result, job_id="different-job"),
            replace(self.result, parent_hash="3" * 64),
            replace(self.result, evidence_hashes=("3" * 64,)),
            replace(self.result, artifact_paths=("src/other.py",)),
        )
        for result in malformed:
            with self.subTest(result=result), self.assertRaises(ContractError):
                JobResult.from_json(result.to_json(), self.packet)

        senior = replace(self.packet, role=Role.SENIOR)
        with self.assertRaisesRegex(ContractError, "only the orchestrator"):
            JobResult.from_json(self.result.to_json(), senior)

        delegated = replace(
            self.result,
            follow_up=DelegationRequest(
                task="Change a different file",
                allowed_paths=("src/other.py",),
                check="Run development cases",
                max_calls=1,
            ),
        )
        with self.assertRaisesRegex(ContractError, "delegation path"):
            JobResult.from_json(delegated.to_json(), senior)

    def test_mock_observes_injected_clock_and_job_identity(self) -> None:
        before_deadline = FixedClock(self.deadline - timedelta(microseconds=1))
        provider = MockProvider(before_deadline)
        result = provider.run(self.packet)
        self.assertEqual(result.status, ResultStatus.READY)
        self.assertEqual(JobResult.from_json(result.to_json(), self.packet), result)
        self.assertEqual(provider.run(self.packet), result)

        at_deadline = MockProvider(FixedClock(self.deadline))
        self.assertEqual(at_deadline.run(self.packet).status, ResultStatus.BLOCKED)
