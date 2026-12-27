# deerflow-extension-vicevox

Post the images and PDFs a DeerFlow run makes to your own social accounts
through [ViceVox](https://vicevox.com), as drafts in the ViceVox calendar.

The agent never posts. It lists your connected accounts and proposes a post
(one variant per account, optional files from the run's outputs). After the
run you open **ViceVox → Review ViceVox posts** in the conversation menu, read
the proposal and send it. The post lands in the ViceVox calendar as a draft,
where you edit it, schedule it or have it approved.

## Install and configure

From `backend/` in a DeerFlow v2.2.0 or newer deployment:

```sh
uv run deerflow extensions install 'deerflow-extension-vicevox==0.1.0' --yes
```

Set `VICEVOX_API_KEY` in the Gateway process environment (or its container).
Make the key in ViceVox under Developers. It needs `content_read` and
`content_write`, and `content_publish` only if you allow scheduling. Then set
the plugin entry and restart Gateway:

```yaml
plugins:
  - use: deerflow_extension_vicevox:install
    enabled: true
    config:
      enabled: true
      # allow_schedule: false   # true lets a proposal carry a time; it then needs content_publish
      # workspace_id: ...       # only when the key reaches more than one workspace
```

The outer `enabled` loads the package; `config.enabled` turns on the tools and
the menu entry. Both are off by default. The settings hold no secret, and the
key is never read from `config.yaml`, the plugin settings or a message.

The tools are plugin tools in the `social` group. An agent without
`tool_groups`, such as the default lead agent, gets them. An agent with a
`tool_groups` list gets them only when `social` is in it. This also applies
when the `update_agent` tool sets that list: without `social`, the three tools
are gone. They are not `tools:` entries with `use:`, because only plugin tools
receive the conversation and user context that the proposal flow needs.

## What the agent can do

- **accounts** lists the workspace's connected accounts, 40 per call, with a
  `next_cursor` for the next 40: id, platform, handle, name and status. Each
  of these texts is cut to 48 characters, so a page always fits the host's
  64 KiB.
- **propose_post** takes `variants` (`account_id`, `body`, optional
  `first_comment`), optional `files`, `title`, `timezone` and, only when
  `allow_schedule` is on, `scheduled_at`. It checks the accounts against the
  workspace and returns a proposal id. It sends nothing. The proposal is the
  tool result's artifact in the thread state.
- **post_status** reads a sent post back: its status and, per account, the
  post URL or the error.

Files are output files of the same conversation (`/mnt/user-data/outputs/`):
JPEG, PNG, WebP or GIF images and PDFs, at most 4 per post and 2 MiB each (the
host's `read_artifact` limit). Video needs larger reads from the host and is
left for later.

The account check costs one request for a workspace of up to 200 accounts:
the first page of the listing. Only in a larger workspace, the ids that are
not on that page are read with `GET /v1/accounts/{id}`, all at the same time.
A next page is any `next_cursor` the API gives, whatever its form. A cursor
that is not text or is longer than 512 characters cannot be passed back: the
`accounts` tool then returns its page with `next_cursor` null and a note that
says so, and its description tells the model what the note means.
ViceVox account ids are UUIDs, and the lookup puts the id in the URL path, so
an id that is not a UUID is refused without a request. An absent account gets
the same message in a workspace of any size, and a 404 from the lookup adds
that the lookup answered 404. Workspace ids are compared as UUIDs, so their case
does not matter.

The host refuses a tool result above 64 KiB. All texts of one proposal
together take at most 56 KiB as UTF-8 JSON. The reply, the ids, and the
platform and handle of each account (cut to 48 characters) always fit in the
8 KiB that is left; a test checks the worst case. Past 56 KiB the model gets an
error that says how large the texts are.

Each tool and the send stop after 26 seconds with a message, before the
host's 30.

## Sending

The **Review ViceVox posts** entry calls the `proposals` action, which reads
the conversation's proposals back with `agent_runs.get_state` and checks the
fields of each one again. **Create draft** calls `send`, the only code that
writes to ViceVox:

- It runs only when the host stamps `interaction == "session"`, so a model
  tool, a PAT or an internal caller cannot send.
- It reads each file with `agent_runs.read_artifact(thread_id, path)`: the
  host checks the owner, allows output files of that thread only and refuses
  symlinks. The bytes must match the file type.
- It checks that the configured workspace is still the proposal's workspace
  and that each account is still in it, the same way as `propose_post`.
- Each file goes to the ViceVox media library (`POST /media`, a `PUT` to the
  signed upload URL without the API key, then `finalize`). A file the library
  already has is not uploaded again. A file that ViceVox still processes after
  3 seconds stops the send with an error.
- The post is created with `POST /content`. Without `scheduled_at` it is a
  draft. The `Idempotency-Key` is a UUIDv5 of the user id, the thread id, the
  proposal id and a SHA-256 of the normalized request with the file contents.
  Sending the same proposal again returns the first answer and does not post
  twice. Two proposals with the same text make two drafts. A send that
  stops at the deadline says whether `POST /content` had started.

Errors name the HTTP status and what to do: 401 (key), 402 (plan), 403
(permission), 404, 409 (conflict) and 429 (with `Retry-After`). Keys, post
text, file names and paths stay out of logs.

## Development

Run the offline tests in a DeerFlow environment with this package installed:

```sh
git clone --depth 1 --branch v2.2.0 https://github.com/bytedance/deer-flow.git ../deer-flow
(cd ../deer-flow/backend && uv sync --locked --group dev)
(cd ../deer-flow && uv build ../deerflow-extension-vicevox --wheel --out-dir dist && uv pip install --python backend/.venv/bin/python dist/*.whl)
uv run --project ../deer-flow/backend --no-sync python -m pytest -q tests
```

The tests drive the real handlers and a real `httpx.AsyncClient` through an
offline `httpx.MockTransport`, with a fake `AgentRuns` for the thread state and
the output files. No network or key is needed.

ViceVox API reference: https://vicevox.com/docs. I work on ViceVox.
