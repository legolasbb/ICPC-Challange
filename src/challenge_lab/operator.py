"""CLI commands that operate a controller through its Unix socket."""

import argparse
import asyncio
import base64
import time
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from ._wire import check_fields, load_json
from .artifacts import atomic_file
from .contracts import CampaignMode
from .control import Action, ControlError
from .ipc import Endpoint, request
from .offline_workflow import OfflineWorkflow
from .store import Store, digest, json_text
from .synthetic_worker import SOURCE_FORMAT


def register(commands: argparse._SubParsersAction) -> None:
    serve = commands.add_parser("serve", help="Run the local controller")
    serve.add_argument("--state-dir", type=Path, required=True)
    serve.add_argument("--socket", type=Path, required=True)
    runtime = serve.add_mutually_exclusive_group()
    runtime.add_argument("--synthetic", action="store_true", help="Initialize a synthetic campaign")
    runtime.add_argument(
        "--fake-workflow", action="store_true", help="Run the persistent offline toy campaign"
    )
    serve.add_argument("--campaign", default="toy")
    serve.add_argument("--dashboard-uid", type=int)
    serve.add_argument("--socket-gid", type=int)
    for name in (
        "status",
        "health",
        "readiness",
        "pause",
        "resume",
        "set-mode",
        "drain",
        "stop",
        "replay",
        "page",
        "receipt",
        "command",
        "export",
    ):
        subcommand = commands.add_parser(name)
        subcommand.add_argument("--socket", type=Path, required=True)
        if name not in {"health", "readiness"}:
            subcommand.add_argument("--campaign", default="toy")
        if name in {"pause", "resume", "set-mode", "drain", "stop", "command", "export"}:
            subcommand.add_argument("--revision", type=int)
            subcommand.add_argument("--request-id")
        if name == "resume":
            subcommand.add_argument("mode", choices=[m for m in CampaignMode if m != "paused"])
        if name == "set-mode":
            subcommand.add_argument("mode", choices=list(CampaignMode))
        if name == "stop":
            subcommand.add_argument("--confirm", action="store_true", required=True)
        if name in {"page", "replay"}:
            subcommand.add_argument("--after", type=int, default=0)
            subcommand.add_argument("--limit", type=int, default=20)
        if name == "page":
            subcommand.add_argument("collection")
        if name == "receipt":
            subcommand.add_argument("command_id")
        if name == "command":
            subcommand.add_argument("action", choices=list(Action))
            subcommand.add_argument("payload", help="JSON object")
        if name == "export":
            subcommand.add_argument("--candidate-hash")
            subcommand.add_argument("--output", type=Path, required=True)


def _serve(args: argparse.Namespace) -> None:
    with Store(args.state_dir.absolute()) as store:
        if args.synthetic:
            current = store.row("SELECT synthetic FROM campaigns WHERE id = ?", args.campaign)
            if current is None:
                store.create_campaign(
                    args.campaign,
                    spec_hash=digest("challenge-lab synthetic spec v1"),
                    evaluation_hash=digest("challenge-lab synthetic evaluation v1"),
                    deadline=store.clock.now() + timedelta(days=1),
                    families=("parameters", "baseline"),
                    synthetic=True,
                    baseline=json_text({"format": SOURCE_FORMAT, "score": 0}).encode(),
                )
            elif not current["synthetic"]:
                raise ControlError("campaign_exists", "campaign ID is already bound")
        workflow = OfflineWorkflow(store, args.campaign) if args.fake_workflow else None
        asyncio.run(
            Endpoint(
                store,
                args.socket.absolute(),
                dashboard_uid=args.dashboard_uid,
                socket_gid=args.socket_gid,
                workflow=workflow,
            ).serve()
        )


def _submit(args: argparse.Namespace, action: str, payload: dict) -> dict:
    revision = args.revision
    if revision is None:
        revision = request(args.socket, operation="snapshot", campaign_id=args.campaign)["revision"]
    return request(
        args.socket,
        request_id=args.request_id or uuid4().hex,
        campaign_id=args.campaign,
        expected_revision=revision,
        action=action,
        payload=payload,
    )


def _export(args: argparse.Namespace) -> dict:
    payload = {"candidate_hash": args.candidate_hash} if args.candidate_hash else {}
    receipt = _submit(args, Action.EXPORT_BEST, payload)
    deadline = time.monotonic() + 5
    while receipt["state"] == "accepted" and time.monotonic() < deadline:
        time.sleep(0.05)
        receipt = request(
            args.socket,
            operation="receipt",
            campaign_id=args.campaign,
            command_id=receipt["request_id"],
        )
    if receipt["state"] != "applied":
        return receipt
    result = receipt["result"]
    artifacts = {}
    for part in ("source", "manifest"):
        data = bytearray()
        while True:
            chunk = request(
                args.socket,
                operation="export_chunk",
                campaign_id=args.campaign,
                export_id=result["export_id"],
                part=part,
                offset=len(data),
            )
            content = base64.b64decode(chunk["data"], validate=True)
            if chunk["offset"] != len(data) or (not content and not chunk["done"]):
                raise ControlError("invalid_response", "export chunks have invalid offsets")
            data.extend(content)
            if chunk["done"]:
                break
        if sha256(data).hexdigest() != result[f"{part}_hash"]:
            raise ControlError("artifact_unavailable", "received export hash did not verify")
        artifacts[part] = data
    output = args.output.absolute()
    try:
        output.mkdir(mode=0o700)
    except FileExistsError as error:
        raise ControlError("export_exists", "export output path already exists") from error
    # A verified manifest is the completion marker, published after the source.
    atomic_file(output / "source", artifacts["source"])
    atomic_file(output / "manifest.json", artifacts["manifest"])
    return receipt


def run(args: argparse.Namespace) -> dict | None:
    match args.command:
        case "serve":
            _serve(args)
            return None
        case "health" | "readiness":
            return request(args.socket, operation=args.command)
        case "status":
            return request(args.socket, operation="snapshot", campaign_id=args.campaign)
        case "replay" | "page":
            parameters = {"collection": args.collection} if args.command == "page" else {}
            return request(
                args.socket,
                operation="page" if args.command == "page" else "events",
                campaign_id=args.campaign,
                after=args.after,
                limit=args.limit,
                **parameters,
            )
        case "receipt":
            return request(
                args.socket,
                operation="receipt",
                campaign_id=args.campaign,
                command_id=args.command_id,
            )
        case "pause":
            return _submit(args, Action.SET_MODE, {"mode": "paused"})
        case "resume" | "set-mode":
            return _submit(args, Action.SET_MODE, {"mode": args.mode})
        case "drain":
            return _submit(args, Action.DRAIN, {})
        case "stop":
            return _submit(args, Action.HARD_STOP, {"confirmation": args.confirm})
        case "command":
            payload = load_json(args.payload)
            if not isinstance(payload, dict):
                check_fields(payload, set())
            return _submit(args, args.action, payload)
        case "export":
            return _export(args)
    raise ValueError("unsupported operator command")
