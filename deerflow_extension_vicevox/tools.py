# Copyright (c) 2026 zhom
# SPDX-License-Identifier: MIT

"""Model tools. None of them sends a post: they list accounts, propose a post
for the user to send after the run, and read the result of a sent post."""

from __future__ import annotations

import json
import uuid
from typing import Any

from deerflow_extension_api import ModelTool, PluginToolResult

from . import client
from .proposals import ARTIFACT_KEY, HOST_RESULT_BYTES, MAX_BODY_CHARS, MAX_COMMENT_CHARS, MAX_FILES, MAX_PROPOSAL_BYTES, MAX_TITLE_CHARS, MAX_VARIANTS, ProposalError, encoded_size, normalize

ACCOUNTS_DESCRIPTION = "List the social accounts connected to the user's ViceVox workspace: id, platform, handle, name and status. Use the ids in a ViceVox post proposal. Only accounts with status 'active' can post."
PROPOSE_DESCRIPTION = (
    "Propose a social media post for the user's own accounts through ViceVox. It sends nothing: the user reviews the "
    "proposal after the run and sends it from the ViceVox entry in the conversation menu, and it lands in the ViceVox "
    "calendar as a draft. Write one variant per account, in that platform's style and length. Files are output files "
    "of this conversation under /mnt/user-data/outputs/: JPEG, PNG, WebP or GIF images or PDFs, at most 2 MiB each; "
    "they are attached to every variant. Tell the user how to send it."
)
STATUS_DESCRIPTION = "Read the result of a post the user sent to ViceVox: its status and, per account, the post URL or the error."

ACCOUNTS_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}
PROPOSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "variants": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_VARIANTS,
            "description": f"One variant per account. All texts of the proposal together: at most {MAX_PROPOSAL_BYTES // 1024} KiB as UTF-8 JSON.",
            "items": {
                "type": "object",
                "properties": {
                    "account_id": {"type": "string", "description": "An account id from the ViceVox accounts tool."},
                    "body": {"type": "string", "minLength": 1, "maxLength": MAX_BODY_CHARS, "description": "The post text for this account."},
                    "first_comment": {"type": "string", "maxLength": MAX_COMMENT_CHARS, "description": "Optional first comment, on platforms that have one."},
                },
                "required": ["account_id", "body"],
                "additionalProperties": False,
            },
        },
        "files": {"type": "array", "maxItems": MAX_FILES, "items": {"type": "string"}, "description": "Output file paths, such as /mnt/user-data/outputs/chart.png."},
        "title": {"type": "string", "maxLength": MAX_TITLE_CHARS, "description": "A short internal title for the ViceVox calendar."},
        "scheduled_at": {"type": "string", "description": "Only when the user asked for a time and the deployment allows scheduling: ISO 8601 with a UTC offset."},
        "timezone": {"type": "string", "description": "IANA time zone of the user, such as Europe/Berlin. Default UTC."},
    },
    "required": ["variants"],
    "additionalProperties": False,
}
STATUS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"content_id": {"type": "string", "description": "The content id that sending the proposal returned."}},
    "required": ["content_id"],
    "additionalProperties": False,
}


def _error(message: str) -> dict[str, str]:
    return {"error": message}


def _missing_key() -> dict[str, str]:
    return _error(f"{client.API_KEY_ENV} is not configured")


def _account_view(account: dict) -> dict[str, Any]:
    return {key: account.get(key) for key in ("id", "platform", "handle", "display_name", "status")}


async def list_accounts(payload, context) -> dict[str, Any]:
    key = client.api_key()
    if not key:
        return _missing_key()
    try:
        async with client.session(key) as vicevox:
            workspace = await vicevox.workspace(context.settings.get("workspace_id"))
            accounts = await vicevox.accounts(workspace)
    except client.ViceVoxError as exc:
        return _error(str(exc))
    return {"workspace_id": workspace, "accounts": [_account_view(account) for account in accounts]}


def _result(body: dict[str, Any], proposal: dict[str, Any] | None = None) -> PluginToolResult:
    return PluginToolResult(content=json.dumps(body, ensure_ascii=False), artifact={ARTIFACT_KEY: proposal} if proposal else None)


async def propose_post(payload, context) -> PluginToolResult:
    if not context.thread_id:
        return _result(_error("A proposal needs a conversation"))
    try:
        proposal = normalize(payload, allow_schedule=context.settings.get("allow_schedule") is True)
    except ProposalError as exc:
        return _result(_error(str(exc)))
    key = client.api_key()
    if not key:
        return _result(_missing_key())
    try:
        async with client.session(key) as vicevox:
            workspace = await vicevox.workspace(context.settings.get("workspace_id"))
            accounts = await vicevox.workspace_accounts(workspace, [variant["account_id"] for variant in proposal["variants"]])
    except client.ViceVoxError as exc:
        return _result(_error(str(exc)))
    unknown = [variant["account_id"] for variant in proposal["variants"] if variant["account_id"] not in accounts]
    if unknown:
        return _result(_error(f"Not an account of this ViceVox workspace: {', '.join(unknown)}. List the accounts first."))
    for variant in proposal["variants"]:
        account = accounts[variant["account_id"]]
        variant["platform"] = account.get("platform")
        variant["handle"] = account.get("handle")
    proposal["id"] = str(uuid.uuid4())
    proposal["workspace_id"] = workspace
    inactive = [f"{variant['platform']} {variant['handle']}" for variant in proposal["variants"] if accounts[variant["account_id"]].get("status") != "active"]
    body = {
        "proposal_id": proposal["id"],
        "sent": False,
        "next": "Nothing was sent. The user reviews this proposal and sends it from the ViceVox entry in the conversation menu; it becomes a draft in the ViceVox calendar"
        + (" scheduled for the given time." if proposal["scheduled_at"] else "."),
    }
    if inactive:
        body["warning"] = f"These accounts are not active and cannot post until they are reconnected in ViceVox: {', '.join(inactive)}"
    result = _result(body, proposal)
    # The same measure as the host, so the model gets a message it can act on.
    size = encoded_size({"content": result.content, "artifact": result.artifact})
    if size > HOST_RESULT_BYTES:
        return _result(_error(f"The proposal with its account details is too large for a DeerFlow tool result: {size:,} bytes, at most {HOST_RESULT_BYTES:,}. Propose fewer variants."))
    return result


async def post_status(payload, context) -> dict[str, Any]:
    try:
        content_id = str(uuid.UUID(str(payload.get("content_id", ""))))
    except ValueError:
        return _error("content_id must be the id that sending the proposal returned")
    key = client.api_key()
    if not key:
        return _missing_key()
    try:
        async with client.session(key) as vicevox:
            workspace = await vicevox.workspace(context.settings.get("workspace_id"))
            content = await vicevox.request("GET", f"/v1/workspaces/{workspace}/content/{content_id}")
    except client.ViceVoxError as exc:
        return _error(str(exc))
    if not isinstance(content, dict):
        return _error("ViceVox returned an unexpected response format")
    variants = content.get("variants") if isinstance(content.get("variants"), list) else []
    return {
        "content_id": content_id,
        "status": content.get("status"),
        "scheduled_at": content.get("scheduled_at"),
        "published_at": content.get("published_at"),
        "accounts": [
            {
                "account_id": variant.get("socialAccountId"),
                "platform": variant.get("provider"),
                "name": variant.get("accountName"),
                "status": variant.get("status"),
                "post_url": variant.get("publishedUrl"),
                "error": variant.get("lastErrorMessage") or variant.get("lastErrorCode"),
            }
            for variant in variants
            if isinstance(variant, dict)
        ],
    }


TOOLS = (
    ModelTool("accounts", ACCOUNTS_DESCRIPTION, ACCOUNTS_SCHEMA, list_accounts, group="social"),
    ModelTool("propose_post", PROPOSE_DESCRIPTION, PROPOSE_SCHEMA, propose_post, group="social", response_format="content_and_artifact"),
    ModelTool("post_status", STATUS_DESCRIPTION, STATUS_SCHEMA, post_status, group="social"),
)
