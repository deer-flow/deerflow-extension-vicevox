# Copyright (c) 2026 zhom
# SPDX-License-Identifier: MIT

"""Backend actions behind the conversation menu entry.

``proposals`` reads the proposals of one conversation back from its thread
state. ``send`` is the only code path that writes to ViceVox: it runs only for
an authenticated browser session (``interaction == "session"``), reads each
file with the host's ``read_artifact`` (outputs of that thread only, 2 MiB),
puts it in the ViceVox media library and creates the post.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import posixpath
from typing import Any

from deerflow_extension_api import AgentRunError, BackendAction

from . import client
from .proposals import MAX_FILE_BYTES, ProposalError, from_state, mime_type, normalize, request_key, sniffed_type

logger = logging.getLogger(__name__)

READY_POLLS = 6
READY_POLL_S = 0.5
BUSY = ("uploading", "processing")
_THREAD_ID_CHARS = 128


def _thread_id(payload) -> str:
    thread_id = payload.get("thread_id")
    if not isinstance(thread_id, str) or not thread_id.strip() or len(thread_id) > _THREAD_ID_CHARS:
        raise ValueError("thread_id is required")
    return thread_id.strip()


def _runs(context):
    if context.agent_runs is None:
        raise RuntimeError("This host does not support Agent run control")
    return context.agent_runs


async def _proposals(context, thread_id: str) -> list[dict[str, Any]]:
    state = await _runs(context).get_state(thread_id=thread_id)
    return from_state(state, allow_schedule=context.settings.get("allow_schedule") is True)


async def list_proposals(payload, context) -> dict[str, Any]:
    proposals = await _proposals(context, _thread_id(payload))
    return {"proposals": proposals[:10]}


def _asset(response: object) -> dict[str, Any]:
    if not isinstance(response, dict) or not isinstance(response.get("id"), str):
        raise client.ViceVoxError("ViceVox returned an unexpected response format")
    return response


async def _upload(vicevox: client.ViceVox, workspace: str, path: str, data: bytes) -> str:
    name = posixpath.basename(path)[:240]
    intent = await vicevox.request(
        "POST",
        f"/v1/workspaces/{workspace}/media",
        json={"filename": name, "mime_type": mime_type(path), "bytes": len(data), "checksum_sha256": hashlib.sha256(data).hexdigest()},
    )
    asset = _asset(intent.get("asset") if isinstance(intent, dict) else None)
    if intent.get("outcome") == "upload_required":
        upload_url = intent.get("upload_url")
        if not isinstance(upload_url, str) or not upload_url.startswith("https://"):
            raise client.ViceVoxError("ViceVox returned an unexpected response format")
        headers = intent.get("required_headers") if isinstance(intent.get("required_headers"), dict) else {}
        await vicevox.put_upload(upload_url, data, {str(k): str(v) for k, v in headers.items()})
        finalize = intent.get("finalize_url")
        if not isinstance(finalize, str) or not finalize.startswith("/v1/"):
            finalize = f"/v1/workspaces/{workspace}/media/{asset['id']}/finalize"
        asset = _asset(await vicevox.request("POST", finalize))
    for _ in range(READY_POLLS):
        if asset.get("status") not in BUSY:
            break
        await asyncio.sleep(READY_POLL_S)
        asset = _asset(await vicevox.request("GET", f"/v1/workspaces/{workspace}/media/{asset['id']}"))
    status = asset.get("status")
    if status in BUSY:
        raise client.ViceVoxError(f"ViceVox is still processing {name}. Send it again in a moment.")
    if status == "failed":
        raise client.ViceVoxError(f"ViceVox could not process {name}")
    if status == "archived":
        raise client.ViceVoxError(f"{name} matches an archived file in the ViceVox media library; restore it there and send again")
    return asset["id"]


def _account_name(variant: dict[str, Any]) -> str:
    if variant.get("platform") and variant.get("handle"):
        return f"{variant['platform']} @{variant['handle']}"
    return variant["account_id"]


async def _send(context, thread_id: str, proposal: dict[str, Any], key: str, progress: dict[str, bool]) -> dict[str, Any]:
    runs = _runs(context)
    files = []
    for path in proposal["files"]:
        try:
            data = await runs.read_artifact(thread_id=thread_id, path=path)
        except AgentRunError as exc:
            logger.warning("ViceVox could not read an output file: HTTP %s", exc.status_code)
            raise ProposalError(f"Could not read {posixpath.basename(path)} from this conversation's outputs (2 MiB at most)") from None
        if len(data) > MAX_FILE_BYTES or sniffed_type(data) != mime_type(path):
            raise ProposalError(f"{posixpath.basename(path)} is not a valid {mime_type(path)} file of at most 2 MiB")
        files.append((path, data))
    async with client.session(key) as vicevox:
        workspace = await vicevox.workspace(context.settings.get("workspace_id"))
        # The settings or the workspace may have changed since the proposal was made.
        if client.uuid_text(proposal["workspace_id"]) != workspace:
            raise ProposalError("This proposal was made for another ViceVox workspace. Ask the agent to propose it again.")
        membership = await vicevox.workspace_accounts(workspace, [variant["account_id"] for variant in proposal["variants"]])
        names = {variant["account_id"]: _account_name(variant) for variant in proposal["variants"]}
        problem = membership.problem(names.__getitem__)
        if problem:
            raise ProposalError(f"{problem} Ask the agent to propose it again.")
        idempotency_key = request_key(context.principal.user_id, thread_id, workspace, proposal, [hashlib.sha256(data).hexdigest() for _, data in files])
        media = [await _upload(vicevox, workspace, path, data) for path, data in files]
        body: dict[str, Any] = {
            "title": proposal["title"],
            "timezone": proposal["timezone"],
            "variants": [
                {
                    "social_account_id": variant["account_id"],
                    "body": variant["body"],
                    "first_comment": variant["first_comment"],
                    "media_asset_ids": media,
                }
                for variant in proposal["variants"]
            ],
        }
        if proposal["scheduled_at"]:
            body["scheduled_at"] = proposal["scheduled_at"]
        progress["posting"] = True
        created = await vicevox.request("POST", f"/v1/workspaces/{workspace}/content", json=body, headers={"Idempotency-Key": idempotency_key})
    if not isinstance(created, dict) or not isinstance(created.get("id"), str):
        raise client.ViceVoxError("ViceVox returned an unexpected response format")
    accounts = len(proposal["variants"])
    where = f"scheduled for {proposal['scheduled_at']}" if proposal["scheduled_at"] else "a draft in the ViceVox calendar"
    return {
        "content_id": created["id"],
        "status": created.get("status"),
        "message": f"Sent to ViceVox: {where}, for {accounts} account{'s' if accounts != 1 else ''}.",
    }


async def send_proposal(payload, context) -> dict[str, Any]:
    # Session provenance is the consent check: a model tool, a PAT or an
    # internal caller never reaches the upload.
    if context.interaction != "session":
        return {"error": "Send proposals from the DeerFlow web app."}
    thread_id = _thread_id(payload)
    proposal_id = payload.get("proposal_id")
    if not isinstance(proposal_id, str):
        raise ValueError("proposal_id is required")
    proposal = next((item for item in await _proposals(context, thread_id) if item["id"] == proposal_id), None)
    if proposal is None:
        return {"error": "This proposal is no longer in the conversation."}
    key = client.api_key()
    if not key:
        return {"error": f"{client.API_KEY_ENV} is not configured on the Gateway."}
    progress = {"posting": False}
    try:
        if not proposal["schedule_allowed"]:
            raise ProposalError("Scheduling is off in this deployment. Ask for a draft instead.")
        # Check the schedule again: it may have passed since the proposal was made.
        normalize(proposal, allow_schedule=True)
        async with asyncio.timeout(client.DEADLINE_S):
            return await _send(context, thread_id, proposal, key, progress)
    except (ProposalError, client.ViceVoxError) as exc:
        return {"error": str(exc)}
    except TimeoutError:
        logger.error("ViceVox send timed out")
        if progress["posting"]:
            return {"error": "ViceVox took too long to answer the post. Send it again: the same request key keeps it from posting twice."}
        return {"error": "ViceVox took too long. Nothing was posted. Send it again."}


ACTIONS = (
    BackendAction("proposals", list_proposals),
    BackendAction("send", send_proposal),
)
