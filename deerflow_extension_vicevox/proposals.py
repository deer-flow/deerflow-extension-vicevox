# Copyright (c) 2026 zhom
# SPDX-License-Identifier: MIT

"""The post proposal: what the model asks for, checked once when it is made
and again when the user sends it, because the thread state it is read back
from is mutable."""

from __future__ import annotations

import hashlib
import json
import posixpath
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ARTIFACT_KEY = "vicevox_proposal"
OUTPUTS = "/mnt/user-data/outputs/"
MAX_VARIANTS = 10
MAX_BODY_CHARS = 10_000
MAX_COMMENT_CHARS = 2_000
MAX_TITLE_CHARS = 200
MAX_PATH_CHARS = 512
MAX_FILES = 4
# Platform, handle, name and status of an account, as ViceVox gives them, are
# cut to this length, so their size has a limit.
MAX_LABEL_CHARS = 48
# The host refuses a tool result above 64 KiB (content and artifact as UTF-8
# JSON). The proposal gets 56 KiB. The reply, the ids and the cut labels of at
# most 10 accounts take less than the 8 KiB that is left, also when every
# character of a label needs a JSON escape (a test checks the worst case).
HOST_RESULT_BYTES = 64 * 1024
MAX_PROPOSAL_BYTES = 56 * 1024
MAX_FILE_BYTES = 2 * 1024 * 1024  # the host's read_artifact cap
FILE_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
}
# Stable namespace for request keys; changing it would re-send old proposals.
_KEY_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://vicevox.com/integrations/deerflow")


class ProposalError(ValueError):
    """A proposal the user or the model has to fix; the message is safe to show."""


def output_path(value: object) -> str:
    """A canonical path strictly inside the thread's outputs directory."""
    if isinstance(value, str) and len(value) > MAX_PATH_CHARS:
        raise ProposalError(f"A file path is longer than {MAX_PATH_CHARS} characters")
    if not isinstance(value, str) or not value.strip() or "\\" in value or "\x00" in value:
        raise ProposalError("Each file must be a path under /mnt/user-data/outputs/")
    path = posixpath.normpath("/" + value.strip().lstrip("/"))
    if not path.startswith(OUTPUTS) or path == OUTPUTS.rstrip("/"):
        raise ProposalError("Each file must be a path under /mnt/user-data/outputs/")
    if posixpath.splitext(path)[1].lower() not in FILE_TYPES:
        raise ProposalError("Files must be JPEG, PNG, WebP or GIF images, or PDFs")
    return path


def label(value: object) -> str | None:
    """A text from an account, cut to ``MAX_LABEL_CHARS``."""
    if not isinstance(value, str):
        return None
    return value if len(value) <= MAX_LABEL_CHARS else value[: MAX_LABEL_CHARS - 1] + "…"


def encoded_size(value: object) -> int:
    """Bytes of ``value`` as UTF-8 JSON, measured the way the host measures a tool result."""
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode())


def mime_type(path: str) -> str:
    return FILE_TYPES[posixpath.splitext(path)[1].lower()]


def sniffed_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    return None


def _schedule(value: object, allow_schedule: bool, now: datetime) -> str | None:
    if value is None or value == "":
        return None
    if not allow_schedule:
        raise ProposalError("Scheduling is off in this deployment; leave scheduled_at empty and the post becomes a draft")
    if not isinstance(value, str):
        raise ProposalError("scheduled_at must be an ISO 8601 time with a UTC offset")
    try:
        when = datetime.fromisoformat(value.strip())
    except ValueError:
        raise ProposalError("scheduled_at must be an ISO 8601 time with a UTC offset") from None
    if when.tzinfo is None:
        raise ProposalError("scheduled_at needs a UTC offset, for example 2026-01-05T09:00:00+01:00")
    if when <= now + timedelta(minutes=1):
        raise ProposalError("scheduled_at must be in the future")
    try:
        return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OverflowError:
        raise ProposalError("scheduled_at is too far in the future") from None


def _timezone(value: object) -> str:
    if value is None or value == "":
        return "UTC"
    if not isinstance(value, str) or len(value) > 64:
        raise ProposalError("timezone must be an IANA name such as Europe/Berlin")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ProposalError("timezone must be an IANA name such as Europe/Berlin") from None
    return value


def _text(value: object, limit: int, name: str, *, required: bool) -> str | None:
    if value is None or (value == "" and not required):
        if required:
            raise ProposalError(f"{name} is required")
        return None
    if not isinstance(value, str) or (required and not value.strip()):
        raise ProposalError(f"{name} must be text")
    if len(value) > limit:
        raise ProposalError(f"{name} is longer than {limit:,} characters")
    return value


def normalize(payload: Mapping[str, Any], *, allow_schedule: bool, now: datetime | None = None) -> dict[str, Any]:
    """Check a proposal and return it in canonical form, without account details."""
    now = now or datetime.now(UTC)
    variants = payload.get("variants")
    if not isinstance(variants, (list, tuple)) or not 1 <= len(variants) <= MAX_VARIANTS:
        raise ProposalError(f"Give 1 to {MAX_VARIANTS} variants, one per account")
    seen: set[str] = set()
    clean = []
    for variant in variants:
        if not isinstance(variant, Mapping):
            raise ProposalError("Each variant must be an object")
        account_id = variant.get("account_id")
        if not isinstance(account_id, str) or not account_id.strip():
            raise ProposalError("Each variant needs an account_id")
        account_id = account_id.strip()
        if account_id in seen:
            raise ProposalError("Give each account one variant")
        seen.add(account_id)
        clean.append(
            {
                "account_id": account_id,
                "body": _text(variant.get("body"), MAX_BODY_CHARS, "body", required=True),
                "first_comment": _text(variant.get("first_comment"), MAX_COMMENT_CHARS, "first_comment", required=False),
            }
        )
    files = payload.get("files") or []
    if not isinstance(files, (list, tuple)) or len(files) > MAX_FILES:
        raise ProposalError(f"Attach at most {MAX_FILES} files")
    paths = [output_path(item) for item in files]
    if len(set(paths)) != len(paths):
        raise ProposalError("Attach each file once")
    title = _text(payload.get("title"), MAX_TITLE_CHARS, "title", required=False)
    if not title or not title.strip():
        title = " ".join(clean[0]["body"].split())[:80]
    proposal = {
        "title": title.strip(),
        "timezone": _timezone(payload.get("timezone")),
        "scheduled_at": _schedule(payload.get("scheduled_at"), allow_schedule, now),
        "files": paths,
        "variants": clean,
    }
    size = encoded_size(proposal)
    if size > MAX_PROPOSAL_BYTES:
        raise ProposalError(f"The post texts are too long together: {size:,} bytes as UTF-8 JSON, at most {MAX_PROPOSAL_BYTES:,}. Shorten them or propose fewer variants.")
    return proposal


def from_state(state: object, *, allow_schedule: bool) -> list[dict[str, Any]]:
    """Every proposal in the thread, newest first, each checked again."""
    values = state.get("values") if isinstance(state, Mapping) else None
    messages = values.get("messages") if isinstance(values, Mapping) else None
    found = []
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, Mapping) or message.get("type") != "tool":
            continue
        artifact = message.get("artifact")
        proposal = artifact.get(ARTIFACT_KEY) if isinstance(artifact, Mapping) else None
        if not isinstance(proposal, Mapping) or not isinstance(proposal.get("id"), str):
            continue
        try:
            # A schedule that passed since the proposal was made is refused at send time.
            checked = normalize(proposal, allow_schedule=True, now=datetime.min.replace(tzinfo=UTC))
        except ProposalError:
            continue
        accounts = {item.get("account_id"): item for item in proposal["variants"] if isinstance(item, Mapping)}
        for variant in checked["variants"]:
            account = accounts.get(variant["account_id"], {})
            variant["platform"] = label(account.get("platform"))
            variant["handle"] = label(account.get("handle"))
        checked["id"] = proposal["id"]
        checked["workspace_id"] = proposal.get("workspace_id") if isinstance(proposal.get("workspace_id"), str) else None
        checked["schedule_allowed"] = allow_schedule or checked["scheduled_at"] is None
        found.append(checked)
    return list(reversed(found))


def request_key(user_id: str, thread_id: str, workspace: str, proposal: Mapping[str, Any], digests: list[str]) -> str:
    """UUIDv5 of the user, the thread, the proposal and a SHA-256 of the normalized request.

    A retry of the same proposal sends the same key, and ViceVox answers it with
    the first response. Another proposal, also one with the same content, or a
    changed file gets a new key.
    """
    request = {
        "proposal": proposal["id"],
        "workspace": workspace,
        "title": proposal["title"],
        "timezone": proposal["timezone"],
        "scheduled_at": proposal["scheduled_at"],
        "variants": [{key: variant[key] for key in ("account_id", "body", "first_comment")} for variant in proposal["variants"]],
        "files": digests,
    }
    digest = hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    return str(uuid.uuid5(_KEY_NAMESPACE, f"{user_id}\n{thread_id}\n{digest}"))
