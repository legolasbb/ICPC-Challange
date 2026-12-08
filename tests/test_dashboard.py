"""Security and live Unix-socket integration tests for the private loopback dashboard."""

import asyncio
import http.client
import json
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from typing import Any

from challenge_lab.clock import SystemClock
from challenge_lab.dashboard import (
    DashboardConfig,
    DashboardServer,
    load_token_from_file,
    require_loopback,
)
from challenge_lab.ipc import Endpoint, request
from challenge_lab.store import Store, digest, json_text
from challenge_lab.synthetic_worker import SOURCE_FORMAT

TEST_TOKEN = "dashboard-test-token-123456"


class DashboardTests(unittest.TestCase):
    def _start_controller(self, root: Path, campaign_id: str = "toy") -> tuple[Path, Any]:
        state_dir = root / "state"
        socket_path = root / "control.sock"
        ready = threading.Event()
        errors: list[BaseException] = []
        handles: dict[str, Any] = {}

        def run_controller() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            stop = asyncio.Event()
            handles["loop"] = loop
            handles["stop"] = stop
            try:
                clock = SystemClock()
                with Store(state_dir, clock=clock) as store:
                    store.create_campaign(
                        campaign_id,
                        spec_hash=digest("dashboard test spec v1"),
                        evaluation_hash=digest("dashboard test eval v1"),
                        deadline=clock.now() + timedelta(hours=1),
                        families=("greedy", "search"),
                        synthetic=True,
                        baseline=json_text({"format": SOURCE_FORMAT, "score": 10}).encode(),
                    )
                    endpoint = Endpoint(store, socket_path)

                    async def serve() -> None:
                        task = asyncio.create_task(endpoint.serve(stop))
                        while not socket_path.exists():
                            await asyncio.sleep(0.01)
                        ready.set()
                        await task

                    loop.run_until_complete(serve())
            except BaseException as error:  # pragma: no cover
                errors.append(error)
                ready.set()
            finally:
                loop.close()

        thread = threading.Thread(target=run_controller, daemon=True)
        thread.start()
        self.assertTrue(ready.wait(timeout=10.0), "controller did not start")
        if errors:
            raise errors[0]

        def shutdown() -> None:
            handles["loop"].call_soon_threadsafe(handles["stop"].set)
            thread.join(timeout=10.0)

        self.addCleanup(shutdown)
        return socket_path, shutdown

    def _start_dashboard(self, socket_path: Path, campaign_id: str = "toy") -> DashboardServer:
        config = DashboardConfig(
            socket_path=socket_path,
            campaign_id=campaign_id,
            host="127.0.0.1",
            port=0,
            token=TEST_TOKEN,
        )
        server = DashboardServer(config)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop_dash() -> None:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)

        self.addCleanup(stop_dash)
        return server

    def _http(
        self,
        port: int,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        req_headers = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        try:
            conn.request(method, path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def test_loopback_and_token_file_guards(self) -> None:
        self.assertEqual(require_loopback("127.0.0.1"), "127.0.0.1")
        with self.assertRaisesRegex(ValueError, "loopback"):
            require_loopback("0.0.0.0")
        with self.assertRaisesRegex(ValueError, "loopback"):
            DashboardConfig(socket_path=Path("/tmp/x.sock"), host="0.0.0.0", token=TEST_TOKEN)

        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "dash.token"
            token_path.write_text(TEST_TOKEN + "\n", encoding="utf-8")
            token_path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "0600"):
                load_token_from_file(token_path)
            token_path.chmod(0o600)
            self.assertEqual(load_token_from_file(token_path), TEST_TOKEN)

    def test_auth_csrf_origin_method_and_live_controller_steering(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cl-dash-") as tmp:
            socket_path, _ = self._start_controller(Path(tmp))
            server = self._start_dashboard(socket_path)
            port = server.bound_port

            # HTML and JS served with strict CSP; API blocked without auth.
            status, headers, html_bytes = self._http(port, "GET", "/")
            self.assertEqual(status, 200)
            self.assertIn("default-src 'self'", headers["content-security-policy"])
            self.assertIn(b"Challenge Lab", html_bytes)

            status, _, _ = self._http(port, "GET", "/api/state")
            self.assertEqual(status, 401)

            # GET /api/action is forbidden (never mutate via GET).
            status, _, _ = self._http(port, "GET", "/api/action")
            self.assertEqual(status, 405)

            # Invalid token rejected.
            status, _, _ = self._http(port, "POST", "/api/login", body={"token": "wrong-token"})
            self.assertEqual(status, 401)

            # Valid login sets HttpOnly SameSite=Strict cookie + returns CSRF token.
            status, headers, raw = self._http(
                port, "POST", "/api/login", body={"token": TEST_TOKEN}
            )
            self.assertEqual(status, 200)
            cookie_hdr = headers["set-cookie"]
            self.assertIn("HttpOnly", cookie_hdr)
            self.assertIn("SameSite=Strict", cookie_hdr)
            cookie_pair = cookie_hdr.split(";", 1)[0]
            csrf = json.loads(raw)["csrf_token"]

            # Authenticated GET /api/state fetches live snapshot over Unix socket.
            status, _, raw = self._http(port, "GET", "/api/state", headers={"Cookie": cookie_pair})
            self.assertEqual(status, 200)
            state = json.loads(raw)
            self.assertTrue(state["connected"])
            self.assertFalse(state["stale"])
            self.assertEqual(state["snapshot"]["mode"], "paused")
            rev = state["snapshot"]["revision"]

            # Cross-origin mutation rejected (403).
            status, _, _ = self._http(
                port,
                "POST",
                "/api/action",
                body={
                    "action": "set_mode",
                    "payload": {"mode": "benchmark_only"},
                    "expected_revision": rev,
                },
                headers={
                    "Cookie": cookie_pair,
                    "X-CSRF-Token": csrf,
                    "Origin": "https://evil.example",
                },
            )
            self.assertEqual(status, 403)

            # Missing/wrong CSRF token rejected (403).
            status, _, _ = self._http(
                port,
                "POST",
                "/api/action",
                body={
                    "action": "set_mode",
                    "payload": {"mode": "benchmark_only"},
                    "expected_revision": rev,
                },
                headers={"Cookie": cookie_pair, "X-CSRF-Token": "wrong"},
            )
            self.assertEqual(status, 403)

            # Valid mutation switches mode to benchmark_only.
            status, _, raw = self._http(
                port,
                "POST",
                "/api/action",
                body={
                    "action": "set_mode",
                    "payload": {"mode": "benchmark_only"},
                    "expected_revision": rev,
                },
                headers={
                    "Cookie": cookie_pair,
                    "X-CSRF-Token": csrf,
                    "Origin": f"http://127.0.0.1:{port}",
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw)["receipt"]["state"], "accepted")

            # Wait for controller tick to apply mode change.
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                _, _, raw = self._http(port, "GET", "/api/state", headers={"Cookie": cookie_pair})
                state = json.loads(raw)
                if state["snapshot"]["mode"] == "benchmark_only":
                    break
                time.sleep(0.05)
            self.assertEqual(state["snapshot"]["mode"], "benchmark_only")
            new_rev = state["snapshot"]["revision"]
            self.assertGreater(new_rev, rev)

            # Stale revision mutation is rejected by controller.
            status, _, raw = self._http(
                port,
                "POST",
                "/api/action",
                body={
                    "action": "set_mode",
                    "payload": {"mode": "paused"},
                    "expected_revision": rev,
                },
                headers={"Cookie": cookie_pair, "X-CSRF-Token": csrf},
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw)["receipt"]["state"], "rejected")
            self.assertEqual(json.loads(raw)["receipt"]["reason"], "stale_revision")

            # Add note with HTML payload; stored as JSON (JS renders strictly via textContent).
            xss = "<script>alert(1)</script>"
            status, _, raw = self._http(
                port,
                "POST",
                "/api/action",
                body={"action": "add_note", "payload": {"text": xss}, "expected_revision": new_rev},
                headers={"Cookie": cookie_pair, "X-CSRF-Token": csrf},
            )
            self.assertEqual(status, 200)
            time.sleep(0.15)
            _, _, raw = self._http(port, "GET", "/api/state", headers={"Cookie": cookie_pair})
            notes = json.loads(raw)["pages"]["notes"]["items"]
            self.assertTrue(any(item["text"] == xss for item in notes))

            # Stopping dashboard leaves controller healthy and accessible via Unix socket.
            server.shutdown()
            snap = request(socket_path, operation="snapshot", campaign_id="toy")
            self.assertEqual(snap["mode"], "benchmark_only")

    def test_export_solution_and_codeforces_feedback_endpoints(self) -> None:
        from hashlib import sha256

        with tempfile.TemporaryDirectory(prefix="cl-dash-cf-") as tmp:
            socket_path, _ = self._start_controller(Path(tmp))
            server = self._start_dashboard(socket_path)
            port = server.bound_port

            # GET is forbidden on both mutation/export endpoints.
            status, _, _ = self._http(port, "GET", "/api/export")
            self.assertEqual(status, 405)
            status, _, _ = self._http(port, "GET", "/api/cf-feedback")
            self.assertEqual(status, 405)

            # Authenticate.
            status, headers, raw = self._http(
                port, "POST", "/api/login", body={"token": TEST_TOKEN}
            )
            self.assertEqual(status, 200)
            cookie_pair = headers["set-cookie"].split(";", 1)[0]
            csrf = json.loads(raw)["csrf_token"]

            # Missing CSRF rejected on /api/export and /api/cf-feedback.
            status, _, _ = self._http(
                port, "POST", "/api/export", body={}, headers={"Cookie": cookie_pair}
            )
            self.assertEqual(status, 403)
            status, _, _ = self._http(
                port,
                "POST",
                "/api/cf-feedback",
                body={"score": 100.0},
                headers={"Cookie": cookie_pair},
            )
            self.assertEqual(status, 403)

            # Valid POST /api/export returns SHA-256 verified baseline source attachment.
            status, resp_headers, source_bytes = self._http(
                port,
                "POST",
                "/api/export",
                body={},
                headers={"Cookie": cookie_pair, "X-CSRF-Token": csrf},
            )
            self.assertEqual(status, 200)
            source_hash = resp_headers["x-source-hash"]
            self.assertEqual(sha256(source_bytes).hexdigest(), source_hash)
            self.assertIn(
                f'attachment; filename="solution-{source_hash[:12]}.cpp"',
                resp_headers["content-disposition"],
            )
            expected_baseline = json_text({"format": SOURCE_FORMAT, "score": 10}).encode()
            self.assertEqual(source_bytes, expected_baseline)

            # Invalid score rejected with 400.
            status, _, _ = self._http(
                port,
                "POST",
                "/api/cf-feedback",
                body={"score": -5},
                headers={"Cookie": cookie_pair, "X-CSRF-Token": csrf},
            )
            self.assertEqual(status, 400)

            # Valid Codeforces feedback records confirmed [CF] note + active directive.
            status, _, raw = self._http(
                port,
                "POST",
                "/api/cf-feedback",
                body={
                    "candidate_hash": source_hash[:12],
                    "score": 1423.5,
                    "first_failed_test": "Test 7",
                    "verdict": "TLE",
                    "notes": "timeout on N=500",
                    "send_directive": True,
                },
                headers={"Cookie": cookie_pair, "X-CSRF-Token": csrf},
            )
            self.assertEqual(status, 200)
            payload = json.loads(raw)
            self.assertIn("score=1423.5000", payload["summary"])
            self.assertIn("first_failed=Test 7", payload["summary"])
            self.assertEqual(payload["note_receipt"]["state"], "applied")
            self.assertEqual(payload["directive_receipt"]["state"], "applied")

            # Verify note and active Strategist directive appear in /api/state.
            status, _, state_raw = self._http(
                port, "GET", "/api/state", headers={"Cookie": cookie_pair}
            )
            self.assertEqual(status, 200)
            state = json.loads(state_raw)
            notes = state["pages"]["notes"]["items"]
            insts = state["pages"]["instructions"]["items"]
            self.assertTrue(
                any(
                    "[CF]" in n["text"]
                    and "score=1423.5000" in n["text"]
                    and "first_failed=Test 7" in n["text"]
                    and n["status"] == "confirmed"
                    for n in notes
                )
            )
            self.assertTrue(
                any(
                    i["priority"] == "directive"
                    and "first_failed=Test 7" in i["text"]
                    and "TLE" in i["text"]
                    for i in insts
                )
            )
