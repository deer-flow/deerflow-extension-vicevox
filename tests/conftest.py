from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

import httpx
import pytest
from deerflow_extension_api import ActionContext, AgentRunError, ExtensionPrincipal, ToolContext

from deerflow_extension_vicevox import client

KEY = "btk1_test_key_do_not_leak"
WS = "0199d6a4-6f1e-7c1a-9b1e-000000000002"
X = "0199d6a4-6f1e-7c1a-9b1e-0000000000a1"
LINKEDIN = "0199d6a4-6f1e-7c1a-9b1e-0000000000a2"
ACCOUNTS = [
    {"id": X, "platform": "x", "handle": "brand", "display_name": "Brand", "status": "active", "workspace_id": WS},
    {"id": LINKEDIN, "platform": "linkedin", "handle": "brand-co", "display_name": "Brand Co", "status": "active", "workspace_id": WS},
]
NEXT = "0199d6a4-6f1e-7c1a-9b1e-0000000000ff"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@dataclass
class Offline:
    """Answers requests from a route table and records them."""

    routes: dict[tuple[str, str], Any] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)

    def route(self, method: str, path: str, body: Any = None, status: int = 200, headers: dict[str, str] | None = None, delay: float = 0) -> None:
        self.routes[(method, path)] = (status, body, headers or {}, delay)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, request.url.path if request.url.host == "api.vicevox.com" else str(request.url))
        if key not in self.routes:
            return httpx.Response(404, json={"type": "https://vicevox.com/problems/not-found", "title": "Not found", "status": 404, "detail": "no route"})
        status, body, headers, delay = self.routes[key]
        if delay:
            await asyncio.sleep(delay)
        if isinstance(body, Exception):
            raise body
        if callable(body):
            body = body(request)
        return httpx.Response(status, json=body, headers=headers) if body is not None else httpx.Response(status, headers=headers)

    def accounts(self, accounts: list[dict[str, Any]], *, listed: int | None = None) -> None:
        """The workspace's accounts: the listing and one GET per account.

        With ``listed``, the listing shows only that many and has a next page.
        """
        for key in [key for key in self.routes if key[0] == "GET" and key[1].startswith("/v1/accounts/")]:
            del self.routes[key]
        page = accounts if listed is None else accounts[:listed]
        self.route("GET", f"/v1/workspaces/{WS}/accounts", {"accounts": page, "next_cursor": None if listed is None else page[-1]["id"] if page else NEXT})
        for account in accounts:
            self.route("GET", f"/v1/accounts/{account['id']}", {"workspace_id": WS, **account})

    def calls(self, method: str | None = None) -> list[httpx.Request]:
        return [request for request in self.requests if method is None or request.method == method]

    def json_of(self, method: str, path: str) -> list[Any]:
        return [json.loads(request.content) for request in self.requests if request.method == method and request.url.path == path]


@pytest.fixture
def offline(monkeypatch):
    transport = Offline()
    monkeypatch.setenv(client.API_KEY_ENV, KEY)
    # Only the factory changes; the real AsyncClient still runs.
    monkeypatch.setattr(client, "_new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport.handle)))
    transport.accounts(ACCOUNTS)
    return transport


def settings(**values: Any) -> MappingProxyType:
    return MappingProxyType({"enabled": True, "allow_schedule": False, "workspace_id": WS, **values})


def tool_context(thread_id: str | None = "thread-1", **values: Any) -> ToolContext:
    return ToolContext(ExtensionPrincipal("alice"), settings(**values), thread_id)


@dataclass
class FakeRuns:
    """The two AgentRuns operations the plugin uses."""

    messages: list[dict[str, Any]] = field(default_factory=list)
    files: dict[str, bytes] = field(default_factory=dict)
    reads: list[tuple[str, str]] = field(default_factory=list)

    async def get_state(self, *, thread_id: str) -> dict[str, Any]:
        if thread_id != "thread-1":
            raise AgentRunError(404, "Thread not found")
        return {"values": {"messages": json.loads(json.dumps(self.messages))}, "next": []}

    async def read_artifact(self, *, thread_id: str, path: str) -> bytes:
        self.reads.append((thread_id, path))
        if path not in self.files:
            raise AgentRunError(422, "Artifact unavailable or unsafe")
        return self.files[path]


def action_context(runs: FakeRuns, *, interaction: str = "session", **values: Any) -> ActionContext:
    return ActionContext(ExtensionPrincipal("alice"), settings(**values), agent_runs=runs, interaction=interaction)
