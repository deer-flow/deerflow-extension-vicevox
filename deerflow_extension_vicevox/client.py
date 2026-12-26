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
from collections.abc import Iterable, Mapping
from typing import Any

import httpx
from deerflow.community.provider_credentials import redact_secret, resolve_api_key

logger = logging.getLogger(__name__)

API_BASE = "https://api.vicevox.com"
API_KEY_ENV = "VICEVOX_API_KEY"
REQUEST_TIMEOUT_S = 8.0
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
            return configured.strip()
        me = await self.request("GET", "/v1/me")
        if not isinstance(me, dict):
            raise ViceVoxError("ViceVox returned an unexpected response format")
        if isinstance(me.get("workspace_id"), str):
            return me["workspace_id"]
        grants = [grant.get("workspace_id") for grant in me.get("workspace_grants") or [] if isinstance(grant, dict)]
        grants = [grant for grant in grants if isinstance(grant, str)]
        if len(grants) == 1:
            return grants[0]
        if not grants:
            raise ViceVoxError("The ViceVox API key reaches no workspace")
        raise ViceVoxError(f"The ViceVox API key reaches {len(grants)} workspaces; set workspace_id in the plugin config")

    async def accounts(self, workspace: str, *, pages: int = 3) -> list[dict]:
        accounts: list[dict] = []
        cursor = None
        for _ in range(pages):
            params = {"limit": 100, **({"cursor": cursor} if cursor else {})}
            page = await self.request("GET", f"/v1/workspaces/{workspace}/accounts", params=params)
            if not isinstance(page, dict) or not isinstance(page.get("accounts"), list):
                raise ViceVoxError("ViceVox returned an unexpected response format")
            accounts.extend(item for item in page["accounts"] if isinstance(item, dict) and isinstance(item.get("id"), str))
            cursor = page.get("next_cursor")
            if not isinstance(cursor, str):
                break
        return accounts

    async def workspace_accounts(self, workspace: str, ids: Iterable[str]) -> dict[str, dict]:
        """The accounts among ``ids`` that are in the workspace, by id.

        One ``GET /v1/accounts/{id}`` each, so the answer does not depend on
        how many accounts the workspace has.
        """
        found: dict[str, dict] = {}
        for account_id in ids:
            try:
                path_id = str(uuid.UUID(account_id))
            except ValueError:
                continue
            try:
                account = await self.request("GET", f"/v1/accounts/{path_id}")
            except ViceVoxError as exc:
                if exc.status == 404:
                    continue
                raise
            if not isinstance(account, dict) or not isinstance(account.get("id"), str):
                raise ViceVoxError("ViceVox returned an unexpected response format")
            if account.get("workspace_id") == workspace:
                found[account_id] = account
        return found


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
