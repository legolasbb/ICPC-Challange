"""Peer-authenticated, bounded JSON messages over a local Unix socket."""

import asyncio
import ctypes
import errno
import os
import signal
import socket
import stat
import struct
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from ._wire import (
    MAX_MESSAGE_BYTES,
    SCHEMA_VERSION,
    ContractError,
    check_fields,
    dump_json,
    load_json,
    require_identifier,
    require_integer,
    require_version,
)
from .artifacts import MAX_ARTIFACT_BYTES
from .clock import SystemClock
from .contracts import _read_time
from .control import Command, ControlError, utc_text
from .read_model import COLLECTIONS, MAX_PAGE_SIZE, export_chunk, page, snapshot
from .scheduler import BLOCK_RECOVERY, SYNTHETIC_KINDS, Scheduler
from .store import Store

if TYPE_CHECKING:
    from .offline_workflow import OfflineWorkflow

TRANSPORT_TIMEOUT = 5
MAX_CLIENTS = 32


def peer_uid(peer: socket.socket) -> int:
    if hasattr(socket, "SO_PEERCRED"):
        credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", credentials)[1]
    # Python does not expose getpeereid on macOS and BSD.
    getpeereid = ctypes.CDLL(None, use_errno=True).getpeereid
    getpeereid.argtypes = [
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_uint),
        ctypes.POINTER(ctypes.c_uint),
    ]
    getpeereid.restype = ctypes.c_int
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    if getpeereid(peer.fileno(), ctypes.byref(uid), ctypes.byref(gid)):
        raise OSError(ctypes.get_errno(), "cannot authenticate local peer")
    return uid.value


class Endpoint:
    def __init__(
        self,
        store: Store,
        path: Path,
        *,
        dashboard_uid: int | None = None,
        socket_gid: int | None = None,
        workflow: "OfflineWorkflow | None" = None,
    ):
        self.store = store
        self.scheduler = Scheduler(store)
        self.path = path
        self.dashboard_uid = dashboard_uid
        self.socket_gid = socket_gid
        self.workflow = workflow
        self.clients: set[asyncio.Task] = set()
        self.ident = os.geteuid()
        if (dashboard_uid is None) != (socket_gid is None) or (
            dashboard_uid is not None
            and (
                dashboard_uid == self.ident
                or not 1 <= dashboard_uid < 2**32 - 1
                or not 0 <= socket_gid < 2**32 - 1
            )
        ):
            raise ControlError(
                "invalid_peer_configuration", "dashboard requires a distinct UID and socket group"
            )

    def _actor(self, uid: int, assertion: object) -> str:
        if uid == self.ident:
            if assertion is not None:
                raise ControlError("peer_denied", "actor is assigned by the controller")
            return f"operator:{uid}"
        if uid == self.dashboard_uid:
            require_identifier(assertion, "authenticated dashboard actor")
            return f"dashboard:{assertion}"
        raise ControlError("peer_denied", "peer is not permitted")

    def dispatch(self, message: object, uid: int) -> dict:
        if not isinstance(message, dict):
            raise ContractError("expected an object")
        fields = dict(message)
        if uid not in {self.ident, self.dashboard_uid}:
            raise ControlError("peer_denied", "peer is not permitted")
        require_version(fields.get("version"))
        require_identifier(fields.get("request_id"), "request_id")
        deadline = _read_time(fields.pop("deadline", None))
        now = self.store.clock.now()
        if deadline > now + timedelta(seconds=60):
            raise ContractError("request deadline exceeds the protocol window")
        assertion = fields.pop("actor", None)

        if "action" in fields:
            actor = self._actor(uid, assertion)
            return self.store.submit(Command.from_mapping(fields), actor, deadline)
        if deadline <= now:
            raise ControlError("deadline_exceeded", "request deadline has elapsed")
        if assertion is not None:
            raise ContractError("actor is only accepted on an authenticated command")
        operation = fields.get("operation")
        common = {"version", "request_id", "operation"}
        if operation in ("health", "readiness"):
            check_fields(fields, common)
            if operation == "health":
                return {"live": True}
            reconciling = (
                self.store.row("SELECT 1 FROM jobs WHERE state = 'reconciling' LIMIT 1") is not None
            )
            return {"ready": self.scheduler.heartbeat is not None and not reconciling}
        check_fields(
            fields,
            common | {"campaign_id"},
            {"after", "limit", "collection", "command_id", "export_id", "part", "offset"},
        )
        campaign = fields["campaign_id"]
        require_identifier(campaign, "campaign_id")
        common.add("campaign_id")
        if operation == "snapshot":
            check_fields(fields, common)
            result = snapshot(self.store, self.scheduler, campaign)
            if result["blocking_reason"] is None and self.workflow is not None:
                block = self.workflow.block(campaign)
                result["blocking_reason"] = block
                result["recovery_action"] = BLOCK_RECOVERY.get(block)
            return result
        if operation in ("events", "page"):
            collection = "history"
            if operation == "page":
                check_fields(fields, common | {"collection"}, {"after", "limit"})
                collection = fields["collection"]
                if not isinstance(collection, str) or collection not in COLLECTIONS:
                    raise ContractError("unsupported collection")
            else:
                check_fields(fields, common, {"after", "limit"})
            after, limit = fields.get("after", 0), fields.get("limit", 20)
            require_integer(after, "after", 0, 2**63 - 1)
            require_integer(limit, "limit", 1, MAX_PAGE_SIZE)
            return page(self.store, campaign, collection, after, limit)
        if operation == "receipt":
            check_fields(fields, common | {"command_id"})
            require_identifier(fields["command_id"], "command_id")
            return self.store.receipt(campaign, fields["command_id"])
        if operation == "export_chunk":
            check_fields(fields, common | {"export_id", "part", "offset"})
            require_identifier(fields["export_id"], "export_id")
            require_integer(fields["offset"], "offset", 0, MAX_ARTIFACT_BYTES)
            if fields["part"] not in ("source", "manifest"):
                raise ContractError("unsupported export part")
            return export_chunk(
                self.store, campaign, fields["export_id"], fields["part"], fields["offset"]
            )
        raise ContractError("unsupported operation")

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if len(self.clients) >= MAX_CLIENTS:
            writer.close()
            return
        task = asyncio.current_task()
        self.clients.add(task)
        try:
            response = await self._receive(reader, writer)
            if response is not None:
                writer.write(response + b"\n")
                await asyncio.wait_for(writer.drain(), TRANSPORT_TIMEOUT)
        except (OSError, TimeoutError):
            pass
        finally:
            self.clients.discard(task)
            writer.close()

    async def _receive(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> bytes | None:
        request_id = None
        try:
            peer = writer.get_extra_info("socket")
            uid = peer_uid(peer)
            if uid not in {self.ident, self.dashboard_uid}:
                raise ControlError("peer_denied", "peer is not permitted")
            line = await asyncio.wait_for(reader.readuntil(b"\n"), TRANSPORT_TIMEOUT)
            incoming = load_json(line.removesuffix(b"\n"))
            if isinstance(incoming, dict):
                candidate = incoming.get("request_id")
                require_identifier(candidate, "request_id")
                request_id = candidate
            result = self.dispatch(incoming, uid)
            return dump_json(
                {"version": SCHEMA_VERSION, "request_id": request_id, "result": result}
            )
        except (ConnectionError, asyncio.IncompleteReadError):
            return None
        except (asyncio.LimitOverrunError, TimeoutError, ContractError) as error:
            message = (
                str(error).encode("utf-8", errors="replace").decode("utf-8")[:256]
                if isinstance(error, ContractError)
                else "invalid request frame"
            )
            return self._error(request_id, ControlError("invalid_request", message))
        except ControlError as error:
            return self._error(request_id, error)
        except OSError:
            return self._error(
                request_id, ControlError("storage_unavailable", "controller I/O failed")
            )

    @staticmethod
    def _error(request_id: str | None, error: ControlError) -> bytes:
        details = {"code": error.code, "message": str(error)}
        if error.current_revision is not None:
            details["current_revision"] = error.current_revision
        return dump_json({"version": SCHEMA_VERSION, "request_id": request_id, "error": details})

    def _prepare_socket(self) -> None:
        parent = self.path.parent
        metadata = parent.stat(follow_symlinks=False)
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != self.ident
            or metadata.st_mode & 0o022
        ):
            raise ControlError(
                "unsafe_socket_directory", "socket directory must be controller-owned and protected"
            )
        if not self.path.exists() and not self.path.is_symlink():
            return
        previous = self.path.stat(follow_symlinks=False)
        if not stat.S_ISSOCK(previous.st_mode) or previous.st_uid != self.ident:
            raise ControlError("socket_in_use", "socket path contains an unexpected entry")
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(0.25)
            try:
                probe.connect(str(self.path))
            except OSError as error:
                if error.errno != errno.ECONNREFUSED:
                    raise ControlError("socket_in_use", "cannot verify stale socket") from error
            else:
                raise ControlError("socket_in_use", "another process listens on this socket")
        self.path.unlink()

    async def _serve_ticks(self, stop: asyncio.Event) -> None:
        workflow_task: asyncio.Task[None] | None = None
        try:
            while not stop.is_set():
                if workflow_task is not None and workflow_task.done():
                    workflow_task.result()
                    workflow_task = None
                owned_job = self.workflow.active_provider_job if self.workflow is not None else None
                self.scheduler.tick(active_provider_job=owned_job)
                if self.workflow is not None and workflow_task is None:
                    workflow_task = asyncio.create_task(self.workflow.tick_async(stop.is_set))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=0.05)
                except TimeoutError:
                    pass
        finally:
            stop.set()
            if workflow_task is not None:
                # Settle the bounded subprocess before releasing the SQLite supervisor lock.
                await workflow_task

    async def serve(self, stop: asyncio.Event | None = None) -> None:
        owned_stop = stop is None
        stop = asyncio.Event() if stop is None else stop
        self._prepare_socket()
        listener = socket.socket(socket.AF_UNIX)
        bound = None
        try:
            # Bind without yielding before setting ownership and permissions.
            previous_umask = os.umask(0o177)
            try:
                listener.bind(str(self.path))
            finally:
                os.umask(previous_umask)
            bound = self.path.stat(follow_symlinks=False)
            if self.socket_gid is not None:
                os.chown(self.path, -1, self.socket_gid)
                self.path.chmod(0o660)
            self.scheduler.tick()
            server = await asyncio.start_unix_server(
                self._client,
                sock=listener,
                limit=MAX_MESSAGE_BYTES,
                cleanup_socket=False,
            )
            loop = asyncio.get_running_loop()
            if owned_stop:
                for sig in (signal.SIGINT, signal.SIGTERM):
                    loop.add_signal_handler(sig, stop.set)
            try:
                async with server:
                    await self._serve_ticks(stop)
            finally:
                clients = tuple(self.clients)
                for client in clients:
                    client.cancel()
                await asyncio.gather(*clients, return_exceptions=True)
                if owned_stop:
                    for sig in (signal.SIGINT, signal.SIGTERM):
                        loop.remove_signal_handler(sig)
                self.scheduler.stopping = True
                self.scheduler.tick()
                while True:
                    active = self.scheduler.active_job()
                    if active is None or active["kind"] not in SYNTHETIC_KINDS:
                        break
                    await asyncio.sleep(0.05)
                    self.scheduler.tick()
        finally:
            listener.close()
            if bound is not None:
                try:
                    current = self.path.stat(follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    if (current.st_dev, current.st_ino) == (bound.st_dev, bound.st_ino):
                        self.path.unlink()


def request(
    path: Path,
    *,
    request_id: str | None = None,
    deadline_seconds: int = TRANSPORT_TIMEOUT,
    **body: object,
) -> dict:
    request_id = request_id or uuid4().hex
    deadline = SystemClock().now() + timedelta(seconds=deadline_seconds)
    payload = dump_json(
        {
            "version": SCHEMA_VERSION,
            "request_id": request_id,
            "deadline": utc_text(deadline),
            **body,
        }
    )
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(deadline_seconds)
        client.connect(str(path))
        client.sendall(payload + b"\n")
        with client.makefile("rb") as stream:
            response = stream.readline(MAX_MESSAGE_BYTES + 2)
    if not response.endswith(b"\n"):
        raise ControlError("invalid_response", "controller returned an incomplete response")
    fields = check_fields(
        load_json(response.removesuffix(b"\n")), {"version", "request_id"}, {"result", "error"}
    )
    require_version(fields["version"])
    if fields["request_id"] != request_id:
        raise ControlError("invalid_response", "controller returned a different request ID")
    if "error" in fields:
        error = check_fields(fields["error"], {"code", "message"}, {"current_revision"})
        raise ControlError(
            error["code"], error["message"], current_revision=error.get("current_revision")
        )
    result = fields.get("result")
    if not isinstance(result, dict):
        raise ControlError("invalid_response", "controller returned a malformed result")
    return result
