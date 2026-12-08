import asyncio
import errno
import json
import os
import socket
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from test_controller import initialize

from challenge_lab._wire import MAX_MESSAGE_BYTES, ContractError, dump_json
from challenge_lab.control import ControlError, utc_text
from challenge_lab.evaluation import ToyFixture
from challenge_lab.ipc import Endpoint
from challenge_lab.offline_workflow import OfflineWorkflow
from challenge_lab.store import Store


class ControllerSocketTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix="cl-"))
        self.home = Path(temporary)
        self.socket = self.home / "service.sock"
        self.store = self.enterContext(Store(self.home / "state"))
        self.baseline = initialize(self.store)
        self.endpoint = Endpoint(self.store, self.socket)
        self.stop = asyncio.Event()
        self.named_socket = True
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.bind(str(self.home / "probe.sock"))
            except OSError as error:
                if error.errno not in {errno.EACCES, errno.EPERM}:
                    raise
                self.named_socket = False
        service = (
            self.endpoint.serve(self.stop)
            if self.named_socket
            else self.endpoint._serve_ticks(self.stop)
        )
        self.server = asyncio.create_task(service)
        self.addAsyncCleanup(self.stop_server)
        if self.named_socket:
            async with asyncio.timeout(3):
                while not self.socket.exists():
                    if self.server.done():
                        self.server.result()
                    await asyncio.sleep(0.01)
            self.assertEqual(self.socket.stat().st_mode & 0o777, 0o600)

    async def stop_server(self):
        self.stop.set()
        await asyncio.wait_for(self.server, 3)

    async def connect(self):
        if self.named_socket:
            return await asyncio.open_unix_connection(self.socket)
        client, server = socket.socketpair()
        reader, writer = await asyncio.open_unix_connection(sock=server)
        task = asyncio.create_task(self.endpoint._client(reader, writer))
        self.addAsyncCleanup(self.close_connection, writer, task)
        return await asyncio.open_unix_connection(sock=client)

    async def close_connection(self, writer, task):
        writer.close()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def exchange(self, **body):
        reader, writer = await self.connect()
        request_id = uuid4().hex
        writer.write(
            dump_json(
                {
                    "version": 1,
                    "request_id": request_id,
                    "deadline": utc_text(self.store.clock.now() + timedelta(seconds=5)),
                    **body,
                }
            )
            + b"\n"
        )
        try:
            async with asyncio.timeout(3):
                response = json.loads(await reader.readline())
            self.assertEqual(response["request_id"], request_id)
            if "error" in response:
                error = response["error"]
                raise ControlError(error["code"], error["message"])
            return response["result"]
        finally:
            writer.close()
            await writer.wait_closed()

    async def call(self, operation, **body):
        if operation not in {"health", "readiness"}:
            body.setdefault("campaign_id", "toy")
        return await self.exchange(operation=operation, **body)

    async def command(self, action, payload, *, campaign_id="toy"):
        current = await self.call("snapshot", campaign_id=campaign_id)
        accepted = await self.exchange(
            campaign_id=campaign_id,
            expected_revision=current["revision"],
            action=action,
            payload=payload,
        )
        self.assertEqual(accepted["state"], "accepted")
        async with asyncio.timeout(3):
            while True:
                result = await self.call(
                    "receipt", campaign_id=campaign_id, command_id=accepted["request_id"]
                )
                if result["state"] != "accepted":
                    self.assertEqual(result["state"], "applied", result)
                    return result
                await asyncio.sleep(0.02)

    async def test_hard_stop_applies_while_fake_provider_is_running(self):
        campaign = "workflow"
        offline = OfflineWorkflow(self.store, campaign)
        self.endpoint.workflow = offline
        fixture_path = offline.trace_path.with_name("fake_script.json")
        fixture = json.loads(fixture_path.read_text())
        fixture["responses"][0]["delay_seconds"] = 2
        fixture_path.write_text(json.dumps(fixture))

        await self.command("set_mode", {"mode": "autonomous"}, campaign_id=campaign)
        async with asyncio.timeout(3):
            while '"inference"' not in offline.trace_path.read_text():
                await asyncio.sleep(0.01)

        await self.command("hard_stop", {"confirmation": True}, campaign_id=campaign)
        paused = await self.call("snapshot", campaign_id=campaign)
        self.assertEqual(paused["mode"], "paused")
        self.assertEqual(paused["current_job"]["state"], "running")

        async with asyncio.timeout(3):
            while paused["current_job"] is not None:
                await asyncio.sleep(0.02)
                paused = await self.call("snapshot", campaign_id=campaign)
        self.assertEqual(paused["usage"]["calls"], 1)
        self.assertEqual(paused["usage"]["trials"], 0)
        self.assertEqual(paused["score_provenance"]["hash"], ToyFixture.BASELINE.source.source_hash)
        self.assertEqual(offline.trace_path.read_text().count('"inference"'), 1)

    def test_derives_actor_from_peer_and_rejects_forged_credentials(self):
        message = {
            "version": 1,
            "request_id": uuid4().hex,
            "deadline": utc_text(self.store.clock.now() + timedelta(seconds=5)),
            "campaign_id": "toy",
            "expected_revision": 0,
            "action": "set_mode",
            "payload": {"mode": "paused"},
        }
        dashboard_uid = os.geteuid() + 1
        endpoint = Endpoint(
            self.store, self.socket, dashboard_uid=dashboard_uid, socket_gid=os.getegid()
        )
        for uid, fields in [
            (dashboard_uid + 1, {}),
            (os.geteuid(), {"actor": "invented-owner"}),
        ]:
            with self.assertRaises(ControlError):
                endpoint.dispatch({**message, **fields}, uid)
        with self.assertRaises(ContractError):
            endpoint.dispatch(message, dashboard_uid)
        with self.assertRaises(ContractError):
            endpoint.dispatch({**message, "actor": "owner", "role": "analyst"}, dashboard_uid)
        endpoint.dispatch({**message, "actor": "authenticated-owner"}, dashboard_uid)
        row = self.store.row(
            "SELECT actor FROM commands WHERE request_id = ?", message["request_id"]
        )
        self.assertEqual(row["actor"], "dashboard:authenticated-owner")

    async def test_disconnect_and_slow_request_do_not_delay_dispatch_or_replay(self):
        _, slow_writer = await self.connect()
        slow_writer.write(b'{"version":')
        try:
            revision = (await self.call("snapshot"))["revision"]
            command_id = uuid4().hex
            _, writer = await self.connect()
            writer.write(
                dump_json(
                    {
                        "version": 1,
                        "request_id": command_id,
                        "deadline": utc_text(self.store.clock.now() + timedelta(seconds=5)),
                        "campaign_id": "toy",
                        "expected_revision": revision,
                        "action": "enqueue_experiment",
                        "payload": {
                            "parent_hash": self.baseline,
                            "family_id": "parameters",
                            "hypothesis": "advance while disconnected",
                            "configuration": {"parameters": {"score": 17}},
                        },
                    }
                )
                + b"\n"
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            async with asyncio.timeout(3):
                while True:
                    try:
                        receipt = await self.call("receipt", command_id=command_id)
                    except ControlError as error:
                        self.assertEqual(error.code, "not_found")
                    else:
                        if receipt["state"] == "applied":
                            break
                    await asyncio.sleep(0.02)
            await self.command("set_mode", {"mode": "autonomous"})
            async with asyncio.timeout(3):
                while (await self.call("snapshot"))["score_provenance"]["raw_score"] != 17:
                    await asyncio.sleep(0.02)
            sequence = 0
            seen = []
            while True:
                events = await self.call("events", after=sequence, limit=2)
                seen.extend(event["sequence"] for event in events["items"])
                sequence = events["next_cursor"]
                if not events["has_more"]:
                    break
            self.assertEqual(seen, sorted(set(seen)))
            self.assertGreater(len(seen), 4)
            self.assertEqual((await self.call("events", after=sequence))["items"], [])
        finally:
            slow_writer.close()
            await slow_writer.wait_closed()

    async def test_backpressured_response_does_not_delay_dispatch(self):
        for index in range(20):
            await self.command("add_note", {"text": f"{index}: " + "x" * 1990})
        await self.command(
            "enqueue_experiment",
            {
                "parent_hash": self.baseline,
                "family_id": "parameters",
                "hypothesis": "advance while a response is backed up",
                "configuration": {"parameters": {"score": 19}},
            },
        )
        client, server = socket.socketpair()
        with client:
            client.setblocking(False)
            client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024)
            reader, writer = await asyncio.open_unix_connection(sock=server)
            writer.transport.set_write_buffer_limits(high=1024)
            task = asyncio.create_task(self.endpoint._client(reader, writer))
            self.addAsyncCleanup(self.close_connection, writer, task)
            request_id = uuid4().hex
            await asyncio.get_running_loop().sock_sendall(
                client,
                dump_json(
                    {
                        "version": 1,
                        "request_id": request_id,
                        "deadline": utc_text(self.store.clock.now() + timedelta(seconds=5)),
                        "operation": "page",
                        "campaign_id": "toy",
                        "collection": "notes",
                    }
                )
                + b"\n",
            )
            async with asyncio.timeout(3):
                while writer.transport.get_write_buffer_size() <= 1024:
                    await asyncio.sleep(0.01)
                await self.command("set_mode", {"mode": "autonomous"})
                while (await self.call("snapshot"))["score_provenance"]["raw_score"] != 19:
                    await asyncio.sleep(0.02)
            self.assertFalse(task.done())
            self.assertGreater(writer.transport.get_write_buffer_size(), 1024)
            loop = asyncio.get_running_loop()
            response = bytearray()
            async with asyncio.timeout(3):
                while not response.endswith(b"\n"):
                    chunk = await loop.sock_recv(client, MAX_MESSAGE_BYTES)
                    self.assertTrue(chunk, "response ended without a newline")
                    response.extend(chunk)
            page = json.loads(response)
            self.assertEqual(page["request_id"], request_id)
            self.assertEqual(len(page["result"]["items"]), 20)

    async def test_bounded_frames_reject_oversize_unknown_fields_and_versions(self):
        reader, writer = await self.connect()
        writer.write(b" " * (MAX_MESSAGE_BYTES + 1) + b"\n")
        await writer.drain()
        async with asyncio.timeout(2):
            line = await reader.readline()
        writer.close()
        await writer.wait_closed()
        self.assertEqual(json.loads(line)["error"]["code"], "invalid_request")
        with self.assertRaisesRegex(ControlError, "unknown fields"):
            await self.call("snapshot", role="analyst")
        with self.assertRaisesRegex(ControlError, "unsupported schema version"):
            await self.call("health", version=2)
        with self.assertRaisesRegex(ControlError, "deadline has elapsed"):
            await self.call(
                "health", deadline=utc_text(self.store.clock.now() - timedelta(seconds=1))
            )
        self.assertEqual(await self.call("health"), {"live": True})
        self.assertEqual(await self.call("readiness"), {"ready": True})

    async def test_cli_and_export_use_socket_without_database_access(self):
        if not self.named_socket:
            self.skipTest("host denies Unix pathname socket binding")
        calls = [
            ("status",),
            ("pause",),
            ("replay", "--limit", "1"),
            ("export", "--output", str(self.home / "verified-export")),
        ]
        for command, *args in calls:
            completed = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "challenge_lab.cli",
                command,
                "--socket",
                str(self.socket),
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(completed.communicate(), 5)
            self.assertEqual(completed.returncode, 0, stderr.decode())
            self.assertIsInstance(json.loads(stdout), dict)
        output = self.home / "verified-export"
        source = (output / "source").read_bytes()
        manifest = json.loads((output / "manifest.json").read_bytes())
        self.assertEqual(source, self.store.artifacts.read(self.baseline))
        self.assertEqual(manifest["source_hash"], self.baseline)

    async def test_refuses_to_replace_a_live_or_non_socket_endpoint(self):
        other = self.home / "unrelated.sock"
        other.write_text("preserve", encoding="utf-8")
        with self.assertRaisesRegex(ControlError, "unexpected entry"):
            Endpoint(self.store, other)._prepare_socket()
        self.assertEqual(other.read_text(encoding="utf-8"), "preserve")
        if not self.named_socket:
            self.skipTest("host denies Unix pathname socket binding")
        with self.assertRaisesRegex(ControlError, "another process listens"):
            Endpoint(self.store, self.socket)._prepare_socket()
        stale = self.home / "stale.sock"
        with socket.socket(socket.AF_UNIX) as old:
            old.bind(str(stale))
        Endpoint(self.store, stale)._prepare_socket()
        self.assertFalse(stale.exists())
