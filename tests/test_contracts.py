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

    def test_reads_documented_hydrogen_request(self) -> None:
        follow_up = json.loads(
            """{"action":"request_hydrogen",
                "task":"Extract the existing tie-break comparison without changing ordering",
                "allowed_paths":["src/order.cpp"],
                "check":"Run the development ordering fixture","max_calls":1}"""
        )
        allowed_paths = ("src/order.cpp",)
        senior = replace(self.packet, role=Role.SENIOR, allowed_paths=allowed_paths)
        result = json.loads(self.result.to_json())
        result["artifact_paths"] = []
        result["follow_up"] = follow_up
        message = json.dumps(result)

        delegated = JobResult.from_json(message, senior)
        self.assertIsInstance(delegated.follow_up, DelegationRequest)
        self.assertEqual(json.loads(delegated.to_json())["follow_up"], follow_up)
        with self.assertRaisesRegex(ContractError, "only the senior"):
            JobResult.from_json(message, replace(senior, role=Role.ORCHESTRATOR))

    def test_packet_round_trips_utf8_and_paired_escapes(self) -> None:
        packet = json.loads(self.packet.to_json())
        packet["task"] = "Sprawdź 🚀"
        decoded = JobPacket.from_json(json.dumps(packet))
        encoded = decoded.to_json()

        self.assertEqual(decoded.task, packet["task"])
        self.assertIn(packet["task"].encode("utf-8"), encoded)
        self.assertEqual(JobPacket.from_json(encoded), decoded)

    def test_multibyte_result_at_byte_limit(self) -> None:
        result = json.loads(self.result.to_json())
        result["uncertainties"] = [f"{index} {'🚀' * 508}" for index in range(31)]
        base = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        result["summary"] += "x" * (MAX_MESSAGE_BYTES - len(base))
        message = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertEqual(len(message), MAX_MESSAGE_BYTES)

        decoded = JobResult.from_json(message, self.packet)
        serialized = decoded.to_json()
        self.assertEqual(len(serialized), MAX_MESSAGE_BYTES)
        self.assertIn("🚀".encode("utf-8"), serialized)
        self.assertEqual(JobResult.from_json(serialized, self.packet), decoded)

        with self.assertRaisesRegex(ContractError, "message exceeds"):
            JobResult.from_json(message + b" ", self.packet)

    def test_sparse_result_at_byte_limit(self) -> None:
        result = {
            "version": self.result.version,
            "job_id": self.result.job_id,
            "parent_hash": self.result.parent_hash,
            "status": self.result.status,
            "summary": self.result.summary,
            "uncertainties": [f"{index} {'🚀' * 508}" for index in range(31)],
        }
        base = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        for size in (MAX_MESSAGE_BYTES - 1, MAX_MESSAGE_BYTES):
            with self.subTest(size=size):
                result["summary"] = self.result.summary + "x" * (size - len(base))
                message = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode(
                    "utf-8"
                )
                self.assertEqual(len(message), size)
                decoded = JobResult.from_json(message, self.packet)
                self.assertEqual(decoded.evidence_hashes, ())
                self.assertEqual(decoded.artifact_paths, ())
                self.assertIsNone(decoded.follow_up)
                serialized = decoded.to_json()
                self.assertEqual(len(serialized), size)
                self.assertEqual(JobResult.from_json(serialized, self.packet), decoded)
                extra = MAX_MESSAGE_BYTES + 1 - size
                with self.assertRaisesRegex(ContractError, "message exceeds"):
                    JobResult.from_json(message + b" " * extra, self.packet)
                with self.assertRaisesRegex(ContractError, "message exceeds"):
                    replace(decoded, summary=decoded.summary + "x" * extra).to_json()

    def test_packet_with_short_fraction_at_byte_limit(self) -> None:
        packet = json.loads(self.packet.to_json())
        packet["deadline"] = "2026-01-02T03:04:05.1Z"
        packet["allowed_paths"] = [f"src/{index:02}/{'🚀' * 233}" for index in range(64)]
        base = json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        for size in (MAX_MESSAGE_BYTES - 1, MAX_MESSAGE_BYTES):
            with self.subTest(size=size):
                padding = size - len(base)
                packet["task"] = self.packet.task + "🚀" * (padding // 4) + "x" * (padding % 4)
                message = json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode(
                    "utf-8"
                )
                self.assertEqual(len(message), size)
                decoded = JobPacket.from_json(message)
                self.assertEqual(decoded.deadline, self.deadline.replace(microsecond=100_000))
                serialized = decoded.to_json()
                self.assertEqual(len(serialized), size)
                self.assertEqual(JobPacket.from_json(serialized), decoded)
                extra = MAX_MESSAGE_BYTES + 1 - size
                with self.assertRaisesRegex(ContractError, "message exceeds"):
                    JobPacket.from_json(message + b" " * extra)
                with self.assertRaisesRegex(ContractError, "message exceeds"):
                    replace(decoded, task=decoded.task + "x" * extra).to_json()

    def test_rejects_lone_surrogates(self) -> None:
        packet = json.loads(self.packet.to_json())
        result = json.loads(self.result.to_json())
        for surrogate in ("\ud800", "\udfff"):
            with self.subTest(surrogate=surrogate):
                packet["task"] = f"spurious {surrogate}"
                with self.assertRaises(ContractError):
                    JobPacket.from_json(json.dumps(packet).encode("utf-8"))
                with self.assertRaises(ContractError):
                    JobPacket.from_json(json.dumps(packet, ensure_ascii=False))

                result["follow_up"]["question"] = f"spurious {surrogate}"
                with self.assertRaises(ContractError):
                    JobResult.from_json(json.dumps(result), self.packet)
                with self.assertRaises(ContractError):
                    replace(self.result, summary=f"spurious {surrogate}")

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
