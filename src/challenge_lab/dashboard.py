"""Private loopback-only web dashboard communicating strictly with the controller Unix socket."""

import argparse
import base64
import hmac
import json
import math
import os
import secrets
import sys
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from stat import S_IMODE
from threading import Lock
from typing import Any
from urllib.parse import urlparse

from ._dashboard_ui import APP_JS, INDEX_HTML
from ._wire import ContractError, load_json
from .control import Action, ControlError
from .ipc import request

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
STALE_HEARTBEAT_SECONDS = 15.0
MAX_REQUEST_BYTES = 32 * 1024
LOGIN_WINDOW_SECONDS = 60.0
MAX_LOGIN_FAILURES = 10

ALLOWED_DASHBOARD_ACTIONS = frozenset(
    {
        Action.SET_MODE,
        Action.APPROVE,
        Action.REJECT,
        Action.CANCEL,
        Action.RETRY,
        Action.PIN,
        Action.DISABLE_FAMILY,
        Action.ENABLE_FAMILY,
        Action.INSTRUCT,
        Action.REVOKE,
        Action.ADD_NOTE,
        Action.SET_NOTE_STATUS,
        Action.DRAIN,
        Action.HARD_STOP,
        Action.UPDATE_LIMITS,
        Action.EXPORT_BEST,
    }
)


def require_loopback(host: str) -> str:
    if host not in LOOPBACK_HOSTS:
        raise ValueError(
            "dashboard must bind only to a loopback address (127.0.0.1, ::1, localhost)"
        )
    return host


def load_token_from_file(path: Path) -> str:
    info = path.stat(follow_symlinks=False)
    if path.is_symlink() or not path.is_file():
        raise ValueError("dashboard token file must be a regular file")
    if S_IMODE(info.st_mode) & 0o077:
        raise ValueError("dashboard token file must be mode 0600 (owner-only)")
    token = path.read_text(encoding="utf-8").strip()
    if len(token) < 12:
        raise ValueError("dashboard token must be at least 12 characters")
    return token


@dataclass(frozen=True, slots=True)
class DashboardConfig:
    socket_path: Path
    campaign_id: str = "toy"
    host: str = "127.0.0.1"
    port: int = 8787
    token: str = ""

    def __post_init__(self) -> None:
        require_loopback(self.host)
        if not 0 <= self.port <= 65535:
            raise ValueError("port must be between 0 and 65535")
        if len(self.token) < 12:
            raise ValueError("dashboard token must be at least 12 characters")


class _SessionStore:
    def __init__(self, expected_token: str) -> None:
        self._expected_token = expected_token
        self._sessions: dict[str, str] = {}
        self._failures: deque[float] = deque()
        self._lock = Lock()

    def login(self, supplied: str) -> tuple[str, str] | None:
        now = time.monotonic()
        with self._lock:
            while self._failures and now - self._failures[0] > LOGIN_WINDOW_SECONDS:
                self._failures.popleft()
            if len(self._failures) >= MAX_LOGIN_FAILURES:
                raise PermissionError("too many failed sign-in attempts; wait 60s")
            if not hmac.compare_digest(supplied, self._expected_token):
                self._failures.append(now)
                return None
            sid = secrets.token_urlsafe(24)
            csrf = secrets.token_urlsafe(24)
            self._sessions[sid] = csrf
            return sid, csrf

    def csrf_for(self, sid: str | None) -> str | None:
        if not sid:
            return None
        with self._lock:
            return self._sessions.get(sid)

    def logout(self, sid: str | None) -> None:
        if not sid:
            return
        with self._lock:
            self._sessions.pop(sid, None)


def _is_stale(heartbeat: str | None) -> bool:
    if not heartbeat:
        return True
    try:
        parsed = datetime.fromisoformat(heartbeat)
    except ValueError:
        return True
    return (datetime.now(UTC) - parsed).total_seconds() > STALE_HEARTBEAT_SECONDS


def fetch_campaign_state(socket_path: Path, campaign_id: str) -> dict[str, Any]:
    """Read campaign snapshot and bounded collections exclusively via the Unix socket."""
    try:
        snap = request(socket_path, operation="snapshot", campaign_id=campaign_id)
        pages = {
            collection: request(
                socket_path,
                operation="page",
                campaign_id=campaign_id,
                collection=collection,
                after=0,
                limit=25,
            )
            for collection in ("candidates", "experiments", "instructions", "notes", "history")
        }
    except (OSError, ControlError, ContractError) as error:
        return {"connected": False, "stale": True, "error": str(error)}
    return {
        "connected": True,
        "stale": _is_stale(snap.get("heartbeat")),
        "snapshot": snap,
        "pages": pages,
    }


def _submit_and_wait(
    socket_path: Path, campaign_id: str, action: Action, payload: dict[str, Any]
) -> dict[str, Any]:
    snap = request(socket_path, operation="snapshot", campaign_id=campaign_id)
    receipt = request(
        socket_path,
        campaign_id=campaign_id,
        expected_revision=snap["revision"],
        action=action,
        payload=payload,
    )
    deadline = time.monotonic() + 5.0
    while receipt["state"] == "accepted" and time.monotonic() < deadline:
        time.sleep(0.03)
        receipt = request(
            socket_path,
            operation="receipt",
            campaign_id=campaign_id,
            command_id=receipt["request_id"],
        )
    if receipt["state"] != "applied":
        reason = receipt.get("reason") or receipt["state"]
        raise ControlError("command_failed", f"{action.value} did not apply: {reason}")
    return receipt


def export_candidate_source(
    socket_path: Path, campaign_id: str, candidate_hash: str | None = None
) -> tuple[str, bytes]:
    """Export and SHA-256 verify the approved incumbent (or target) source via Unix socket."""
    payload = {"candidate_hash": candidate_hash} if candidate_hash else {}
    receipt = _submit_and_wait(socket_path, campaign_id, Action.EXPORT_BEST, payload)
    result = receipt["result"]
    data = bytearray()
    while True:
        chunk = request(
            socket_path,
            operation="export_chunk",
            campaign_id=campaign_id,
            export_id=result["export_id"],
            part="source",
            offset=len(data),
        )
        content = base64.b64decode(chunk["data"], validate=True)
        if chunk["offset"] != len(data) or (not content and not chunk["done"]):
            raise ControlError("invalid_response", "export chunks have invalid offsets")
        data.extend(content)
        if chunk["done"]:
            break
    source_hash = result["source_hash"]
    if sha256(data).hexdigest() != source_hash:
        raise ControlError("artifact_unavailable", "exported source hash mismatch")
    return source_hash, bytes(data)


def record_codeforces_feedback(
    socket_path: Path,
    campaign_id: str,
    *,
    score: float,
    first_failed_test: str,
    verdict: str,
    candidate_hash: str | None,
    notes: str,
    send_directive: bool,
) -> dict[str, Any]:
    """Record live Codeforces score + first failed test as a note and optional agent directive."""
    if not isinstance(score, (int, float)) or isinstance(score, bool) or not math.isfinite(score):
        raise ValueError("score must be a finite number")
    if score < 0 or score > 100000:
        raise ValueError("score is out of valid range")
    if candidate_hash is not None and not isinstance(candidate_hash, str):
        raise ValueError("candidate_hash must be a string")
    failed_clean = first_failed_test.strip()[:64] or "none"
    verdict_clean = verdict.strip()[:64] or "reported"
    notes_clean = notes.strip()[:800]
    cand_label = (candidate_hash or "").strip()[:12] or "incumbent"
    summary = (
        f"[CF] candidate={cand_label} score={score:.4f} "
        f"first_failed={failed_clean} verdict={verdict_clean}"
    )
    if notes_clean:
        summary = f"{summary} | {notes_clean}"
    note_receipt = _submit_and_wait(
        socket_path,
        campaign_id,
        Action.ADD_NOTE,
        {"text": summary[:2000], "status": "confirmed"},
    )
    directive_receipt = None
    if send_directive:
        directive_text = (
            f"Codeforces submission feedback: {summary}. "
            "Prioritize fixing the first failed test / verdict while improving total score."
        )
        directive_receipt = _submit_and_wait(
            socket_path,
            campaign_id,
            Action.INSTRUCT,
            {"priority": "directive", "text": directive_text[:2000]},
        )
    return {
        "summary": summary,
        "note_receipt": note_receipt,
        "directive_receipt": directive_receipt,
    }


def _origin_is_allowed(origin: str | None, host_header: str | None, port: int) -> bool:
    allowed_hosts = {
        f"127.0.0.1:{port}",
        f"localhost:{port}",
        f"[::1]:{port}",
    }
    if host_header and host_header not in allowed_hosts:
        return False
    if origin is None:
        return True
    parsed = urlparse(origin)
    return parsed.scheme in {"http", "https"} and parsed.netloc in allowed_hosts


class DashboardServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, config: DashboardConfig) -> None:
        self.config = config
        self.sessions = _SessionStore(config.token)
        super().__init__((config.host, config.port), _DashboardHandler)
        self.bound_port = self.server_address[1]


class _DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _session_id(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        cookie = SimpleCookie()
        cookie.load(raw)
        morsel = cookie.get("cl_session")
        return morsel.value if morsel is not None else None

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "object-src 'none'; frame-ancestors 'none'",
        )

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, content_type: str, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self._send_security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise ValueError("missing Content-Length")
        length = int(raw_len)
        if not 0 <= length <= MAX_REQUEST_BYTES:
            raise ValueError("request body exceeds size limit")
        raw = self.rfile.read(length)
        data = load_json(raw)
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _check_origin(self) -> bool:
        return _origin_is_allowed(
            self.headers.get("Origin"),
            self.headers.get("Host"),
            self.server.bound_port,
        )

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/":
            self._send_static("text/html; charset=utf-8", INDEX_HTML)
            return
        if path == "/app.js":
            self._send_static("application/javascript; charset=utf-8", APP_JS)
            return
        if path in {"/api/action", "/api/export", "/api/cf-feedback"}:
            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "use POST for mutations"})
            return
        csrf = self.server.sessions.csrf_for(self._session_id())
        if csrf is None:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "authentication required"})
            return
        if path == "/api/csrf":
            self._send_json(HTTPStatus.OK, {"csrf_token": csrf})
            return
        if path == "/api/state":
            state = fetch_campaign_state(
                self.server.config.socket_path, self.server.config.campaign_id
            )
            self._send_json(HTTPStatus.OK, state)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if not self._check_origin():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid origin or host"})
            return
        if path == "/api/login":
            try:
                body = self._read_json_body()
                supplied = body.get("token")
                if not isinstance(supplied, str):
                    raise ValueError("token must be a string")
                result = self.server.sessions.login(supplied)
            except PermissionError as error:
                self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"error": str(error)})
                return
            except (ValueError, ContractError) as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            if result is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "invalid token"})
                return
            sid, csrf = result
            cookie = f"cl_session={sid}; HttpOnly; SameSite=Strict; Path=/"
            self._send_json(
                HTTPStatus.OK,
                {"authenticated": True, "csrf_token": csrf},
                extra_headers={"Set-Cookie": cookie},
            )
            return

        sid = self._session_id()
        expected_csrf = self.server.sessions.csrf_for(sid)
        if expected_csrf is None:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "authentication required"})
            return
        supplied_csrf = self.headers.get("X-CSRF-Token", "")
        if not hmac.compare_digest(supplied_csrf, expected_csrf):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid CSRF token"})
            return

        if path == "/api/logout":
            self.server.sessions.logout(sid)
            self._send_json(
                HTTPStatus.OK,
                {"authenticated": False},
                extra_headers={
                    "Set-Cookie": "cl_session=; HttpOnly; SameSite=Strict; Max-Age=0; Path=/"
                },
            )
            return

        if path == "/api/export":
            try:
                body = self._read_json_body()
                cand_hash = body.get("candidate_hash")
                if cand_hash is not None and not isinstance(cand_hash, str):
                    raise ValueError("candidate_hash must be a string")
                source_hash, source_bytes = export_candidate_source(
                    self.server.config.socket_path,
                    self.server.config.campaign_id,
                    cand_hash or None,
                )
            except (ValueError, ContractError) as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            except (OSError, ControlError) as error:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(error)})
                return
            filename = f"solution-{source_hash[:12]}.cpp"
            self.send_response(HTTPStatus.OK)
            self._send_security_headers()
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("X-Source-Hash", source_hash)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(source_bytes)))
            self.end_headers()
            self.wfile.write(source_bytes)
            return

        if path == "/api/cf-feedback":
            try:
                body = self._read_json_body()
                result = record_codeforces_feedback(
                    self.server.config.socket_path,
                    self.server.config.campaign_id,
                    score=body.get("score"),
                    first_failed_test=str(body.get("first_failed_test") or ""),
                    verdict=str(body.get("verdict") or ""),
                    candidate_hash=body.get("candidate_hash"),
                    notes=str(body.get("notes") or ""),
                    send_directive=bool(body.get("send_directive", True)),
                )
            except (ValueError, ContractError) as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            except (OSError, ControlError) as error:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(error)})
                return
            self._send_json(HTTPStatus.OK, result)
            return

        if path == "/api/action":
            try:
                body = self._read_json_body()
                action_raw = body.get("action")
                payload = body.get("payload")
                expected_revision = body.get("expected_revision")
                if not isinstance(action_raw, str) or action_raw not in ALLOWED_DASHBOARD_ACTIONS:
                    raise ValueError("unsupported dashboard action")
                if not isinstance(payload, dict):
                    raise ValueError("payload must be a JSON object")
                if type(expected_revision) is not int or expected_revision < 0:
                    raise ValueError("expected_revision must be a non-negative integer")
                receipt = request(
                    self.server.config.socket_path,
                    campaign_id=self.server.config.campaign_id,
                    expected_revision=expected_revision,
                    action=action_raw,
                    payload=payload,
                )
            except (ValueError, ContractError) as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            except (OSError, ControlError) as error:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(error)})
                return
            self._send_json(HTTPStatus.OK, {"receipt": receipt})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the private loopback-only Challenge Lab dashboard."
    )
    parser.add_argument("--socket", type=Path, required=True, help="Controller Unix socket path")
    parser.add_argument("--campaign", default="toy", help="Campaign ID to display")
    parser.add_argument("--host", default="127.0.0.1", help="Loopback bind host")
    parser.add_argument("--port", type=int, default=8787, help="Loopback bind port")
    parser.add_argument(
        "--token-file",
        type=Path,
        help="Path to mode-0600 file containing the dashboard sign-in token",
    )
    args = parser.parse_args(argv)
    try:
        if args.token_file is not None:
            token = load_token_from_file(args.token_file)
            generated = False
        elif os.environ.get("CHALLENGE_LAB_DASHBOARD_TOKEN"):
            token = os.environ["CHALLENGE_LAB_DASHBOARD_TOKEN"].strip()
            generated = False
        else:
            token = secrets.token_urlsafe(24)
            generated = True
        config = DashboardConfig(
            socket_path=args.socket.absolute(),
            campaign_id=args.campaign,
            host=args.host,
            port=args.port,
            token=token,
        )
        server = DashboardServer(config)
    except (OSError, ValueError) as error:
        print(f"dashboard: {error}", file=sys.stderr)
        return 2

    print(
        f"Challenge Lab dashboard listening on http://{config.host}:{server.bound_port} "
        f"(campaign={config.campaign_id})",
        file=sys.stderr,
    )
    if generated:
        print(f"Generated one-time dashboard token: {token}", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
