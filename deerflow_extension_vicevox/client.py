# Copyright (c) 2026 zhom
# SPDX-License-Identifier: MIT

"""A small async client for the ViceVox REST API (https://vicevox.com/docs).

The key comes from ``VICEVOX_API_KEY`` in the Gateway environment. Keys, post
text, file names and paths never reach a log line: diagnostics name only the
HTTP status or the type of a failure. Client construction reads the TLS trust
store, so it runs on an executor thread.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from deerflow.community.provider_credentials import redact_secret, resolve_api_key

logger = logging.getLogger(__name__)

API_BASE = "https://api.vicevox.com"
API_KEY_ENV = "VICEVOX_API_KEY"
REQUEST_TIMEOUT_S = 8.0
# The host gives a tool handler and a backend action 30 seconds; stop first with a message.
DEADLINE_S = 26.0
# The API's largest page: one request answers for the accounts of most workspaces.
MAX_PAGE = 200
# A pagination cursor is opaque: any non-empty text up to this length. The API's cursor is a UUID (36 characters).
MAX_CURSOR_CHARS = 512
_DETAIL_CHARS = 300

# Failures an operator or the agent can act on; any other status reports its code.
_STATUS_HINTS = {
    401: f"invalid or missing {API_KEY_ENV}",
    402: "check the ViceVox plan of this workspace",
    403: "the API key lacks a permission for this",
    404: "not found in this ViceVox workspace",
    409: "conflict with an earlier request",
}


class ViceVoxError(Exception):
    """A failure whose message is safe to show the agent and the user."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def uuid_text(value: object) -> str | None:
    """``value`` in canonical UUID form, or None. ViceVox ids are UUIDs."""
    try:
        return str(uuid.UUID(value)) if isinstance(value, str) else None
    except ValueError:
        return None


@dataclass(frozen=True)
class Membership:
    """Which of the requested accounts are in the workspace."""

    found: dict[str, dict]  # requested id -> account
    missing: tuple[str, ...]  # not accounts of the workspace
    not_found: tuple[str, ...]  # GET /v1/accounts/{id} answered 404

    def problem(self, label: Callable[[str], str] = str) -> str | None:
        """The same sentence for an absent account whatever the workspace size; a 404 adds a second one.

        Each account is named once: when only some absent accounts answered 404, the first sentence names the
        others and the second names the 404s.
        """
        named = self.missing or self.not_found
        if not named:
            return None
        text = f"Not an account of this ViceVox workspace: {', '.join(map(label, named))}."
        if self.not_found:
            which = ", ".join(map(label, self.not_found)) if self.missing else "it" if len(self.not_found) == 1 else "all of them"
            text += f" ViceVox answered HTTP 404 to GET /v1/accounts/{{id}} for {which}."
        return text


@dataclass(frozen=True)
class Page:
    """One page of a workspace's accounts."""

    accounts: list[dict]
    more: bool  # the API gave a next_cursor: there is a next page
    cursor: str | None  # that next_cursor, when it can be passed back


def next_page(value: object) -> tuple[bool, str | None]:
    """Whether the API's ``next_cursor`` means a next page, and the cursor as given when it can be passed back.

    A cursor that is not text or is longer than ``MAX_CURSOR_CHARS`` costs the caller the cursor, not the page.
    """
    if value is None or value == "":
        return False, None
    return True, value if isinstance(value, str) and len(value) <= MAX_CURSOR_CHARS else None


def api_key() -> str | None:
    return resolve_api_key(os.getenv(API_KEY_ENV))


def _new_client() -> httpx.AsyncClient:
    """Build the HTTPX client; tests replace this with an offline transport."""
    return httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S)


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except Exception:
        return ""
    detail = body.get("detail") if isinstance(body, dict) else None
    return detail.strip()[:_DETAIL_CHARS] if isinstance(detail, str) else ""


def _status_error(response: httpx.Response, key: str) -> ViceVoxError:
    status = response.status_code
    logger.error("ViceVox returned HTTP %s", status)
    message = f"ViceVox error: HTTP {status}"
    if status == 429:
        retry = response.headers.get("Retry-After", "").strip()
        message += f" (rate limited, retry after {retry} seconds)" if retry.isdigit() else " (rate limited, retry later)"
    elif status in _STATUS_HINTS:
        message += f" ({_STATUS_HINTS[status]})"
    # RFC 9457 detail text names the refused field, so the agent can fix the call.
    detail = _detail(response) if 400 <= status < 500 and status not in (401, 429) else ""
    if detail:
        message += f": {redact_secret(detail, key)}"
    return ViceVoxError(message, status)


class ViceVox:
    """One HTTPX client for the requests of one tool call or action."""

    def __init__(self, key: str, client: httpx.AsyncClient) -> None:
        self._key = key
        self._client = client

    async def request(self, method: str, path: str, *, json: object = None, params: Mapping[str, Any] | None = None, headers: Mapping[str, str] | None = None) -> Any:
        request_headers = {"Authorization": f"Bearer {self._key}", "Accept": "application/json", **(headers or {})}
        try:
            response = await self._client.request(method, API_BASE + path, json=json, params=params, headers=request_headers)
        except httpx.TimeoutException:
            logger.error("ViceVox request timed out")
            raise ViceVoxError("ViceVox timed out") from None
        except httpx.HTTPError as exc:
            logger.error("ViceVox request failed: %s", type(exc).__name__)
            raise ViceVoxError("Could not reach ViceVox") from None
        if response.status_code >= 400:
            raise _status_error(response, self._key)
        try:
            return response.json()
        except ValueError:
            logger.error("ViceVox returned a body that is not JSON")
            raise ViceVoxError("ViceVox returned an unexpected response format") from None

    async def put_upload(self, url: str, data: bytes, headers: Mapping[str, str]) -> None:
        """PUT file bytes to a signed storage URL, without the API key."""
        try:
            response = await self._client.put(url, content=data, headers=dict(headers))
        except httpx.TimeoutException:
            logger.error("ViceVox upload timed out")
            raise ViceVoxError("ViceVox upload timed out") from None
        except httpx.HTTPError as exc:
            logger.error("ViceVox upload failed: %s", type(exc).__name__)
            raise ViceVoxError("Could not upload the file to ViceVox") from None
        if response.status_code >= 400:
            logger.error("ViceVox upload returned HTTP %s", response.status_code)
            raise ViceVoxError(f"ViceVox upload error: HTTP {response.status_code}")

    async def workspace(self, configured: object) -> str:
        """The configured workspace, else the one workspace the key reaches."""
        if isinstance(configured, str) and configured.strip():
            # Canonical, so ids compare equal whatever their case.
            return uuid_text(configured.strip()) or configured.strip()
        me = await self.request("GET", "/v1/me")
        if not isinstance(me, dict):
            raise ViceVoxError("ViceVox returned an unexpected response format")
        if uuid_text(me.get("workspace_id")):
            return uuid_text(me["workspace_id"])
        grants = [uuid_text(grant.get("workspace_id")) for grant in me.get("workspace_grants") or [] if isinstance(grant, dict)]
        grants = [grant for grant in grants if grant]
        if len(grants) == 1:
            return grants[0]
        if not grants:
            raise ViceVoxError("The ViceVox API key reaches no workspace")
        raise ViceVoxError(f"The ViceVox API key reaches {len(grants)} workspaces; set workspace_id in the plugin config")

    async def accounts(self, workspace: str, *, limit: int, cursor: str | None = None) -> Page:
        """One page of the workspace's accounts, with canonical ids."""
        params = {"limit": limit, **({"cursor": cursor} if cursor else {})}
        page = await self.request("GET", f"/v1/workspaces/{workspace}/accounts", params=params)
        if not isinstance(page, dict) or not isinstance(page.get("accounts"), list):
            raise ViceVoxError("ViceVox returned an unexpected response format")
        accounts = [{**item, "id": uuid_text(item.get("id"))} for item in page["accounts"] if isinstance(item, dict) and uuid_text(item.get("id"))]
        return Page(accounts, *next_page(page.get("next_cursor")))

    async def _account(self, account_id: str) -> dict | None:
        """One account by id; None when ViceVox answers 404."""
        try:
            account = await self.request("GET", f"/v1/accounts/{account_id}")
        except ViceVoxError as exc:
            if exc.status == 404:
                return None
            raise
        if not isinstance(account, dict) or not isinstance(account.get("id"), str):
            raise ViceVoxError("ViceVox returned an unexpected response format")
        return account

    async def workspace_accounts(self, workspace: str, ids: Iterable[str]) -> Membership:
        """Which of ``ids`` are accounts of the workspace.

        One listing request answers for a workspace of up to ``MAX_PAGE``
        accounts. Only when the workspace has more, the ids that are not on
        the first page are read with ``GET /v1/accounts/{id}``, all at once.
        """
        ids = list(ids)
        listed = await self.accounts(workspace, limit=MAX_PAGE)
        by_id = {account["id"]: account for account in listed.accounts}
        found = {account_id: by_id[uuid_text(account_id)] for account_id in ids if uuid_text(account_id) in by_id}
        # ViceVox account ids are UUIDs, and the lookup puts the id in the URL path: no other text goes there.
        rest = [account_id for account_id in ids if account_id not in found and uuid_text(account_id) and listed.more]
        answers = await asyncio.gather(*(self._account(uuid_text(account_id)) for account_id in rest), return_exceptions=True)
        for answer in answers:
            if isinstance(answer, BaseException):
                raise answer
        not_found = tuple(account_id for account_id, account in zip(rest, answers, strict=True) if account is None)
        for account_id, account in zip(rest, answers, strict=True):
            if account is not None and uuid_text(account.get("workspace_id")) == workspace:
                found[account_id] = account
        missing = tuple(account_id for account_id in ids if account_id not in found and account_id not in not_found)
        return Membership(found, missing, not_found)


class session:
    """``async with session(key) as vicevox:`` builds the client off the event loop."""

    def __init__(self, key: str) -> None:
        self._key = key
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> ViceVox:
        self._client = await asyncio.to_thread(_new_client)
        return ViceVox(self._key, self._client)

    async def __aexit__(self, *exc_info: object) -> None:
        if self._client is not None:
            await self._client.aclose()
