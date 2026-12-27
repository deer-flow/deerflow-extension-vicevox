# Copyright (c) 2026 zhom
# SPDX-License-Identifier: MIT

"""Model tools. None of them sends a post: they list accounts, propose a post
for the user to send after the run, and read the result of a sent post."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

from deerflow_extension_api import ModelTool, PluginToolResult

from . import client
from .proposals import ARTIFACT_KEY, HOST_RESULT_BYTES, MAX_BODY_CHARS, MAX_COMMENT_CHARS, MAX_FILES, MAX_PROPOSAL_BYTES, MAX_TITLE_CHARS, MAX_VARIANTS, ProposalError, encoded_size, label, normalize

# Each listed account takes at most about 1.3 KB (an id and four labels), so a page stays under the host's 64 KiB.
ACCOUNTS_PAGE = 40
ACCOUNTS_DESCRIPTION = (
    f"List the social accounts connected to the user's ViceVox workspace, {ACCOUNTS_PAGE} per call: id, platform, handle, "
    "name and status. When next_cursor is set, call again with it for the next accounts. When next_cursor is null and a "
    "note is set, ViceVox has more accounts that this tool cannot list. Use the ids in a ViceVox post "
    "proposal. Only accounts with status 'active' can post."
)
PROPOSE_DESCRIPTION = (
    "Propose a social media post for the user's own accounts through ViceVox. It sends nothing: the user reviews the "
    "proposal after the run and sends it from the ViceVox entry in the conversation menu, and it lands in the ViceVox "
    "calendar as a draft. Write one variant per account, in that platform's style and length. Files are output files "
    "of this conversation under /mnt/user-data/outputs/: JPEG, PNG, WebP or GIF images or PDFs, at most 2 MiB each; "
    "they are attached to every variant. Tell the user how to send it."
)
STATUS_DESCRIPTION = "Read the result of a post the user sent to ViceVox: its status and, per account, the post URL or the error."

ACCOUNTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"cursor": {"type": "string", "maxLength": client.MAX_CURSOR_CHARS, "description": "next_cursor of the previous call, for the next accounts."}},
    "additionalProperties": False,
}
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


TOO_SLOW = "ViceVox took too long. Try again."


def _account_view(account: dict) -> dict[str, Any]:
    return {"id": account["id"], **{key: label(account.get(key)) for key in ("platform", "handle", "display_name", "status")}}


async def list_accounts(payload, context) -> dict[str, Any]:
    cursor = payload.get("cursor") or None
    if cursor is not None and not (isinstance(cursor, str) and len(cursor) <= client.MAX_CURSOR_CHARS):
        return _error(f"cursor must be the next_cursor of an earlier call (text, at most {client.MAX_CURSOR_CHARS} characters)")
    key = client.api_key()
    if not key:
        return _missing_key()
    try:
        async with asyncio.timeout(client.DEADLINE_S), client.session(key) as vicevox:
            workspace = await vicevox.workspace(context.settings.get("workspace_id"))
            page = await vicevox.accounts(workspace, limit=ACCOUNTS_PAGE, cursor=cursor)
    except client.ViceVoxError as exc:
        return _error(str(exc))
    except TimeoutError:
        return _error(TOO_SLOW)
    result = {"workspace_id": workspace, "accounts": [_account_view(account) for account in page.accounts], "next_cursor": page.cursor}
    if page.more and page.cursor is None:
        result["note"] = "ViceVox has more accounts, but its next_cursor cannot be passed back, so this tool cannot list them."
    return result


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
        async with asyncio.timeout(client.DEADLINE_S), client.session(key) as vicevox:
            workspace = await vicevox.workspace(context.settings.get("workspace_id"))
            membership = await vicevox.workspace_accounts(workspace, [variant["account_id"] for variant in proposal["variants"]])
    except client.ViceVoxError as exc:
        return _result(_error(str(exc)))
    except TimeoutError:
        return _result(_error(TOO_SLOW))
    problem = membership.problem()
    if problem:
        return _result(_error(f"{problem} List the accounts first."))
    accounts = membership.found
    for variant in proposal["variants"]:
        account = accounts[variant["account_id"]]
        # Labels have a length limit, so the account details always fit next to the texts.
        variant["platform"] = label(account.get("platform"))
        variant["handle"] = label(account.get("handle"))
    proposal["id"] = str(uuid.uuid4())
    proposal["workspace_id"] = workspace
    # Ids, not "platform @handle": ten cut labels in the warning would no longer fit next to 56 KiB of texts.
    inactive = [variant["account_id"] for variant in proposal["variants"] if accounts[variant["account_id"]].get("status") != "active"]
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
        return _result(_error(f"The proposal is too large for a DeerFlow tool result: {size:,} bytes, at most {HOST_RESULT_BYTES:,}. Shorten the post texts."))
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
        async with asyncio.timeout(client.DEADLINE_S), client.session(key) as vicevox:
            workspace = await vicevox.workspace(context.settings.get("workspace_id"))
            content = await vicevox.request("GET", f"/v1/workspaces/{workspace}/content/{content_id}")
    except client.ViceVoxError as exc:
        return _error(str(exc))
    except TimeoutError:
        return _error(TOO_SLOW)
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
