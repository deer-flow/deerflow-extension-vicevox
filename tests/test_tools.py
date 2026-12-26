import asyncio
import json
import logging

import httpx
import pytest
from conftest import ACCOUNTS, KEY, LINKEDIN, WS, X, tool_context
from deerflow_extension_api import PluginToolResult

from deerflow_extension_vicevox import client
from deerflow_extension_vicevox.proposals import ARTIFACT_KEY, HOST_RESULT_BYTES, encoded_size
from deerflow_extension_vicevox.tools import list_accounts, post_status, propose_post

CONTENT = "0199d6a4-6f1e-7c1a-9b1e-0000000000c1"


def run(handler, payload, context=None):
    return asyncio.run(handler(payload, context or tool_context()))


def proposal_of(result: PluginToolResult):
    return json.loads(result.content), (result.artifact or {}).get(ARTIFACT_KEY)


def test_accounts_lists_the_workspace(offline):
    result = run(list_accounts, {})
    assert result["workspace_id"] == WS
    assert [account["id"] for account in result["accounts"]] == [X, LINKEDIN]
    assert set(result["accounts"][0]) == {"id", "platform", "handle", "display_name", "status"}
    request = offline.calls()[-1]
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    assert request.url.params["limit"] == "100"


def test_accounts_follow_the_cursor(offline):
    offline.route("GET", f"/v1/workspaces/{WS}/accounts", lambda request: {"accounts": [{"id": request.url.params.get("cursor", "first")}], "next_cursor": None if "cursor" in request.url.params else "c2"})
    assert [account["id"] for account in run(list_accounts, {})["accounts"]] == ["first", "c2"]


@pytest.mark.parametrize(
    ("me", "expected"),
    [
        ({"workspace_id": WS, "workspace_grants": []}, WS),
        ({"workspace_id": None, "workspace_grants": [{"workspace_id": WS}]}, WS),
        ({"workspace_id": None, "workspace_grants": [{"workspace_id": WS}, {"workspace_id": "other"}]}, "The ViceVox API key reaches 2 workspaces; set workspace_id in the plugin config"),
        ({"workspace_id": None, "workspace_grants": []}, "The ViceVox API key reaches no workspace"),
    ],
)
def test_workspace_comes_from_the_key_when_not_configured(offline, me, expected):
    offline.route("GET", "/v1/me", me)
    result = run(list_accounts, {}, tool_context(workspace_id=""))
    assert result.get("workspace_id", result.get("error")) == expected


def test_missing_key(offline, monkeypatch):
    monkeypatch.delenv(client.API_KEY_ENV)
    assert run(list_accounts, {}) == {"error": "VICEVOX_API_KEY is not configured"}
    assert offline.requests == []


@pytest.mark.parametrize(
    ("status", "headers", "body", "expected"),
    [
        (401, {}, {"detail": "bad key btk1_test_key_do_not_leak"}, "ViceVox error: HTTP 401 (invalid or missing VICEVOX_API_KEY)"),
        (402, {}, {"detail": "The plan has no credits left"}, "ViceVox error: HTTP 402 (check the ViceVox plan of this workspace): The plan has no credits left"),
        (403, {}, {"detail": "Needs content_read"}, "ViceVox error: HTTP 403 (the API key lacks a permission for this): Needs content_read"),
        (404, {}, None, "ViceVox error: HTTP 404 (not found in this ViceVox workspace)"),
        (429, {"Retry-After": "12"}, {"detail": "slow down"}, "ViceVox error: HTTP 429 (rate limited, retry after 12 seconds)"),
        (503, {}, {"detail": "maintenance"}, "ViceVox error: HTTP 503"),
    ],
)
def test_http_errors_become_tool_errors(offline, caplog, status, headers, body, expected):
    offline.route("GET", f"/v1/workspaces/{WS}/accounts", body, status=status, headers=headers)
    with caplog.at_level(logging.DEBUG):
        assert run(list_accounts, {}) == {"error": expected}
    assert KEY not in caplog.text


def test_detail_never_carries_the_key(offline):
    offline.route("GET", f"/v1/workspaces/{WS}/accounts", {"detail": f"key {KEY} has no grant"}, status=403)
    assert KEY not in run(list_accounts, {})["error"]


def test_network_failure(offline, caplog):
    offline.route("GET", f"/v1/workspaces/{WS}/accounts", httpx.ConnectError("boom"))
    with caplog.at_level(logging.ERROR):
        assert run(list_accounts, {}) == {"error": "Could not reach ViceVox"}


def propose(payload, context=None):
    return proposal_of(run(propose_post, payload, context))


VARIANTS = [{"account_id": X, "body": "New chart is out."}, {"account_id": LINKEDIN, "body": "Longer post.", "first_comment": "Source: report.pdf"}]


def test_propose_post_sends_nothing(offline):
    body, proposal = propose({"variants": VARIANTS, "files": ["/mnt/user-data/outputs/chart.png"], "timezone": "Europe/Berlin"})
    assert body["sent"] is False and body["proposal_id"] == proposal["id"]
    assert [(request.method, request.url.path) for request in offline.requests] == [("GET", f"/v1/accounts/{X}"), ("GET", f"/v1/accounts/{LINKEDIN}")]
    assert proposal["workspace_id"] == WS
    assert proposal["files"] == ["/mnt/user-data/outputs/chart.png"]
    assert proposal["timezone"] == "Europe/Berlin"
    assert proposal["scheduled_at"] is None
    assert proposal["title"] == "New chart is out."
    assert [(variant["platform"], variant["handle"]) for variant in proposal["variants"]] == [("x", "brand"), ("linkedin", "brand-co")]
    assert proposal["variants"][0]["first_comment"] is None


def test_propose_post_warns_about_inactive_accounts(offline):
    offline.accounts([{"id": X, "platform": "x", "handle": "brand", "status": "signed_out"}])
    body, _ = propose({"variants": VARIANTS[:1]})
    assert "x brand" in body["warning"]


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        ({"variants": [{"account_id": "nope", "body": "x"}]}, "Not an account of this ViceVox workspace: nope. List the accounts first."),
        ({"variants": VARIANTS * 2}, "Give each account one variant"),
        ({"variants": VARIANTS, "files": ["/mnt/user-data/uploads/a.png"]}, "Each file must be a path under /mnt/user-data/outputs/"),
        ({"variants": VARIANTS, "files": ["/mnt/user-data/outputs/../uploads/a.png"]}, "Each file must be a path under /mnt/user-data/outputs/"),
        ({"variants": VARIANTS, "files": ["/mnt/user-data/outputs/clip.mp4"]}, "Files must be JPEG, PNG, WebP or GIF images, or PDFs"),
        ({"variants": VARIANTS, "files": [f"/mnt/user-data/outputs/{i}.png" for i in range(5)]}, "Attach at most 4 files"),
        ({"variants": VARIANTS, "scheduled_at": "2099-01-01T09:00:00Z"}, "Scheduling is off in this deployment; leave scheduled_at empty and the post becomes a draft"),
        ({"variants": VARIANTS, "timezone": "Mars/Base"}, "timezone must be an IANA name such as Europe/Berlin"),
        ({"variants": [{"account_id": X, "body": "x" * 10_001}]}, "body is longer than 10,000 characters"),
        ({"variants": VARIANTS, "files": ["/mnt/user-data/outputs/" + "a" * 600 + ".png"]}, "A file path is longer than 512 characters"),
    ],
)
def test_propose_post_refusals(offline, payload, error):
    body, proposal = propose(payload)
    assert body == {"error": error} and proposal is None


@pytest.mark.parametrize(
    ("scheduled_at", "expected"),
    [
        ("2099-01-05T09:00:00+01:00", "2099-01-05T08:00:00Z"),
        ("2000-01-05T09:00:00Z", "scheduled_at must be in the future"),
        ("2099-01-05T09:00:00", "scheduled_at needs a UTC offset, for example 2026-01-05T09:00:00+01:00"),
        ("tomorrow", "scheduled_at must be an ISO 8601 time with a UTC offset"),
        ("9999-12-31T23:59:59-05:00", "scheduled_at is too far in the future"),
    ],
)
def test_schedule_when_allowed(offline, scheduled_at, expected):
    body, proposal = propose({"variants": VARIANTS, "scheduled_at": scheduled_at}, tool_context(allow_schedule=True))
    assert (proposal["scheduled_at"] if proposal else body["error"]) == expected


MANY = [{"id": f"0199d6a4-6f1e-7c1a-9b1e-0000000001{i:02d}", "platform": "x", "handle": f"brand{i}", "status": "active"} for i in range(10)]


def host_envelope(result: PluginToolResult) -> dict:
    return {"content": result.content, "artifact": result.artifact}


@pytest.mark.parametrize(
    "variants",
    [
        [{"account_id": account["id"], "body": "x" * 10_000} for account in MANY[:7]],
        [{"account_id": account["id"], "body": "x" * 10_000, "first_comment": "y" * 2_000} for account in MANY[:6]],
        [{"account_id": account["id"], "body": "文" * 10_000} for account in MANY[:3]],
    ],
)
def test_proposals_over_the_host_result_cap_are_refused(offline, variants):
    offline.accounts(MANY)
    body, proposal = propose({"variants": variants})
    assert body["error"].startswith("The post texts are too long together: ") and proposal is None


def test_the_largest_proposal_fits_the_host_result_cap(offline):
    offline.accounts([{**account, "handle": "h" * 100, "status": "signed_out"} for account in MANY])
    variants = [{"account_id": account["id"], "body": "x" * 5_440} for account in MANY]
    result = run(propose_post, {"variants": variants, "title": "t" * 200, "files": [f"/mnt/user-data/outputs/{'f' * 400}{i}.png" for i in range(4)]})
    assert result.artifact is not None
    assert encoded_size(host_envelope(result)) <= HOST_RESULT_BYTES


def test_a_result_the_host_would_refuse_becomes_an_error(offline):
    offline.accounts([{**account, "handle": "h" * 2_000, "status": "signed_out"} for account in MANY])
    result = run(propose_post, {"variants": [{"account_id": account["id"], "body": "x" * 4_000} for account in MANY]})
    error = json.loads(result.content)["error"]
    assert error.startswith("The proposal with its account details is too large for a DeerFlow tool result: ") and error.endswith(" bytes, at most 65,536. Propose fewer variants.")
    assert result.artifact is None


def test_accounts_are_checked_one_by_one(offline):
    # A workspace larger than the listing's pages: only the named accounts are read.
    offline.route("GET", f"/v1/workspaces/{WS}/accounts", {"accounts": MANY, "next_cursor": "more"})
    body, proposal = propose({"variants": VARIANTS})
    assert body["sent"] is False and proposal["workspace_id"] == WS
    assert all(request.url.path.startswith("/v1/accounts/") for request in offline.requests)


def test_an_account_of_another_workspace_is_refused(offline):
    offline.route("GET", f"/v1/accounts/{LINKEDIN}", {**ACCOUNTS[1], "workspace_id": "0199d6a4-6f1e-7c1a-9b1e-000000000003"})
    body, proposal = propose({"variants": VARIANTS})
    assert body == {"error": f"Not an account of this ViceVox workspace: {LINKEDIN}. List the accounts first."} and proposal is None


def test_an_account_lookup_error_is_reported(offline):
    offline.route("GET", f"/v1/accounts/{X}", {"detail": "no grant"}, status=403)
    body, proposal = propose({"variants": VARIANTS})
    assert body == {"error": "ViceVox error: HTTP 403 (the API key lacks a permission for this): no grant"} and proposal is None


def test_propose_needs_a_thread(offline):
    body, _ = propose({"variants": VARIANTS}, tool_context(thread_id=None))
    assert body == {"error": "A proposal needs a conversation"}


def test_post_status_per_account(offline):
    offline.route(
        "GET",
        f"/v1/workspaces/{WS}/content/{CONTENT}",
        {
            "id": CONTENT,
            "status": "published",
            "scheduled_at": "2099-01-05T08:00:00Z",
            "published_at": "2099-01-05T08:00:03Z",
            "variants": [
                {"socialAccountId": X, "provider": "x", "accountName": "Brand", "status": "published", "publishedUrl": "https://x.com/brand/status/1", "lastErrorCode": None, "lastErrorMessage": None},
                {"socialAccountId": LINKEDIN, "provider": "linkedin", "accountName": "Brand Co", "status": "failed", "publishedUrl": None, "lastErrorCode": "media_rejected", "lastErrorMessage": "PDF too large for LinkedIn"},
            ],
        },
    )
    result = run(post_status, {"content_id": CONTENT})
    assert result["status"] == "published"
    assert result["accounts"][0]["post_url"] == "https://x.com/brand/status/1"
    assert result["accounts"][1]["error"] == "PDF too large for LinkedIn"


def test_post_status_needs_a_content_id(offline):
    assert run(post_status, {"content_id": "../me"}) == {"error": "content_id must be the id that sending the proposal returned"}
    assert offline.requests == []
