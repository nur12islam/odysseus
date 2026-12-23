# Cloud Coding (GitHub task → pull request)

Cloud Coding turns a plain-language task into a reviewed pull request on GitHub.
An admin describes the change; Odysseus clones the connected repository into a
fresh per-task workspace, runs the coding agent with a narrow code-tool
allowlist, commits the result to a new branch, pushes that branch, and opens a
pull request against the configured base branch. Nothing is pushed directly to
the base branch and no pull request is merged automatically.

> **Admin-only.** Connection settings, tasks, events, and cancellation all
> require an admin account (or a single-user install with auth disabled).
> Non-admins receive `403` from the API and the UI entry points are hidden.

## How the flow works

1. You save a GitHub connection: one repository (`owner/name`), one base branch
   (default `main`), and a token (stored encrypted, or the server fallback
   `GITHUB_TOKEN`). Saving verifies the token with GitHub (`GET /user`) and checks
   that it can push to the repository (`GET /repos/{owner}/{repo}`).
2. You submit a task (prompt, optional title, max agent steps).
3. The background worker claims the task and clones `https://github.com/<repo>.git`
   into an isolated directory under `ODYSSEUS_DATA_DIR/coding-workspaces/<task_id>`.
4. The coding agent runs in `agent_loop` with `workspace=<task workspace>`, MCP
   disabled, and a hard tool policy that only allows:
   `get_workspace`, `read_file`, `write_file`, `edit_file`, `bash`, `grep`,
   `glob`, `ls`. Every other tool (web search/fetch, python, memory, tasks,
   settings, MCP, …) is blocked even if the prompt asks for it.
5. The backend (not the agent) stages and commits all changes to a new branch
   named `odysseus/cloud-<8 hex chars>`, pushes that branch, and opens a pull
   request against the configured base branch with GitHub's REST API.
6. If the agent made no file changes, the task fails clearly with
   `Agent made no file changes; no pull request created.` and no branch or PR is
   created.
7. The per-task workspace is removed when the task finishes.

Task states are `queued`, `running`, `succeeded`, `failed`, `cancelled`, and
`aborted`. Queued and running tasks that were interrupted by a server restart
are marked `aborted` when the worker starts. A running task can be cancelled
from the UI/API; deleting a task is only allowed while it is not running.

### Agent tool notes

- File tools are confined to the task workspace.
- `bash` is **not sandboxed**: commands run as the Odysseus process user with the
  workspace as the working directory and inherit the server's filesystem and
  network reach. Only expose Cloud Coding to admins you trust with server-level
  shell access.
- `disable_mcp=True` and the tool policy are enforced by the backend; the web
  prompt-intent tool re-enable path in `agent_loop` respects tools blocked by the
  policy, so Cloud Coding's prompt cannot turn web tools back on.
- The agent summary and progress timeline are shown in the UI; raw tool output
  is capped.

## Requirements

- **GitHub repository** you can push to. Archived repositories are rejected.
- **GitHub token** with write access to that repository:
  - *Fine-grained personal access token* scoped to the repository with
    **Contents: Read and write** and **Pull requests: Read and write**
    (Metadata: Read is implied). The account must be able to push to the
    repository.
  - *Classic personal access token* with the `repo` scope.
- **Base branch** that already exists (for example `main`, or `dev` when you
  want PRs reviewed before production).
- **A tool-calling-capable model** in the background-task chain (see
  [Model selection](#model-selection)).

## Setup

### 1. Persist data and encryption key (important on Render/Docker)

Stored GitHub tokens are encrypted with the app key at
`<ODYSSEUS_DATA_DIR>/.app_key`, and connections, tasks, events, and workspaces
live in `<ODYSSEUS_DATA_DIR>` (SQLite database plus `coding-workspaces/`).

On ephemeral hosts such as Render, mount a **persistent disk** and make sure
Odysseus uses it, either by setting `ODYSSEUS_DATA_DIR` to the disk mount (for
example `/app/data` for a Docker service, or Render's disk mount path for a
native Python service) or by mounting the disk at the default data directory.
Without a persistent disk, each deploy loses the database, `.app_key` (making
previously stored encrypted tokens unreadable), and any kept workspaces.

### 2. Provide a token

Two options, in priority order:

1. **Stored token (preferred):** save it in the Cloud Coding **Connection** tab.
   It is encrypted at rest with `EncryptedText`, never returned by the API
   (`has_token` and `token_source` only), and never written to URLs, git argv,
   or the cloned repository's `.git/config`. Git clone/push authenticate through
   per-subprocess `GIT_CONFIG_*` environment headers, while repository calls use
   `https://api.github.com` with `Authorization: Bearer`.
2. **Server environment fallback:** set `GITHUB_TOKEN` in the environment. It is
   used when no stored token exists. A saved stored token overrides it; use
   **Use server token instead** in the Connection tab to clear the stored token
   and fall back to `GITHUB_TOKEN`.

### 3. Connect in the UI

Open **Tools → Cloud Coding** (or go to `/cloud-coding`), then the
**Connection** tab:

- **Repository:** `owner/name`, e.g. `nuris12islam/odysseus`.
- **Base branch:** branch that PRs target, e.g. `dev` for a review-before-merge
  workflow. Tasks create `odysseus/cloud-*` branches from this branch and open
  PRs against it.
- **GitHub token:** paste once. Leave blank when editing to keep the saved
  token. If only `GITHUB_TOKEN` is configured, leaving the field blank keeps
  using it.
- **Save & verify** validates the token against GitHub and checks push
  permission before saving. Errors are shown inline with secrets redacted.
- **Disconnect** removes the saved connection and token; existing branches, PRs,
  and task history are not touched.

## Model selection

Cloud Coding runs through the shared background-task model chain
(`resolve_task_candidates`):

1. Background Tasks endpoint/model (`task_endpoint_id` / `task_model`) if set;
2. Utility Model;
3. Default (chat) endpoint/model;
4. Configured Utility and Default fallbacks.

Use a model that supports tool/function calling reliably. Because background
tasks prefer the **Utility Model** when no Background Tasks model is set, a
small non-tool-calling utility model can cause the coding agent to fail — set a
capable Background Tasks model or point Utility/Default at a tool-capable model
in **Settings → Models**. This model choice is separate from the interactive
chat model.

## Creating and reviewing tasks

**New Task** tab:

- **Title** (optional, up to 120 chars). Derived from the prompt when blank.
- **Task prompt** (required, up to 20,000 chars). Be specific about the desired
  change, relevant files/areas, tests, and acceptance criteria.
- **Max agent steps** (1–60, default 20). Each step is one model round.

After **Start Task**, the modal switches to the **Tasks** tab and expands the
new task. Cards show status, repository, branch → base, title, and timestamps.
Expanding a card shows:

- Error (if failed/cancelled/aborted) and the original prompt.
- The agent's markdown summary and stats (model, rounds, tool calls, commit,
  duration) plus the changed-file list.
- **Progress**, a live event timeline (phase changes, tool start/output, agent
  rounds, notices, errors, status updates) polled from the events API while the
  modal is open.
- Actions: **Open PR #N** (only for `https://github.com/...` URLs), **Copy
  branch**, **Cancel task** (queued/running), and **Delete** (not running).

The worker runs one task at a time. A queued task starts as soon as the worker
is free. Cancelling a running task stops the agent; the task ends `cancelled`.
If the push already succeeded before cancellation, the remote branch may still
exist even though no PR was opened.

## Configuration reference

| Variable | Default | Description |
|---|---|---|
| `GITHUB_TOKEN` | -- | Optional server-side GitHub token fallback used when no stored token is saved. Minimum 20 chars. |
| `ODYSSEUS_DATA_DIR` | `./data` (repo root) | Data directory; contains the SQLite DB, `.app_key`, and `coding-workspaces/`. Point at a persistent disk on ephemeral hosts. |
| `ODYSSEUS_CLOUD_CODING_KEEP_WORKSPACES` | unset | Set to `1`/`true` to keep task workspaces after completion for debugging. Kept workspaces are emitted as a notice in the event timeline and are still under `coding-workspaces/`. Turn off in normal use so clones do not fill the disk. |
| `AUTH_ENABLED` | `true` | With auth disabled (single-user mode) the single owner is treated as admin. With auth enabled, only admin accounts can use Cloud Coding. |

Limits and defaults: max steps 1–60 (default 20), max prompt 20,000 chars,
title 120 chars, GitHub API redirects disabled, GitHub errors sanitized and
token-redacted. Workspaces live under `<ODYSSEUS_DATA_DIR>/coding-workspaces/`
and are path-checked so task IDs and relative paths cannot escape that root;
symlinks that would escape the workspace are rejected.

## API reference

All endpoints are under `/api/cloud-coding`, require admin, and return
`403 {"detail": "Cloud Coding is admin-only"}` for non-admins. Responses never
include the token.

| Method | Path | Body / query | Response |
|---|---|---|---|
| `GET` | `/connection` | -- | `{configured, repository, base_branch, github_login, has_token, token_source, env_token_available, keep_workspaces}` |
| `PUT` | `/connection` | `{repository, base_branch?, token?, clear_token?}` | Same connection shape, verified against GitHub. Provide a new `token` or `clear_token: true`, not both. |
| `DELETE` | `/connection` | -- | `{ok}` |
| `GET` | `/tasks` | `?limit=100` (1–200) | `{tasks: [...]}` |
| `POST` | `/tasks` | `{prompt, title?, max_steps?}` | `{task}` (status `queued`) |
| `GET` | `/tasks/{id}` | -- | `{task}` |
| `GET` | `/tasks/{id}/events` | `?after=<event id>&limit=500` (1–1000) | `{events, task, last_id}` |
| `POST` | `/tasks/{id}/cancel` | -- | `{task}` |
| `DELETE` | `/tasks/{id}` | -- | `{ok}`; `409` if the task is running |

`token_source` is `"stored"`, `"env"`, or `"none"`. Task serialization fields:
`id, title, prompt, repository, base_branch, branch_name, status, max_steps,
model, rounds, tool_calls, result, error, pr_url, pr_number, commit_sha,
changed_files, created_at, updated_at, started_at, finished_at`.

Event types emitted by the worker: `phase`, `tool_start`, `tool_output`,
`agent_step`, `error`, `notice`, and `status`.

### curl examples

```bash
# Save a connection (token only sent on save; never returned)
curl -b cookies.txt -X PUT https://your-odysseus.example/api/cloud-coding/connection \
  -H 'Content-Type: application/json' \
  -d '{"repository":"owner/repo","base_branch":"dev","token":"github_pat_..."}'

# Create a task
curl -b cookies.txt -X POST https://your-odysseus.example/api/cloud-coding/tasks \
  -H 'Content-Type: application/json' \
  -d '{"prompt":"Fix the login redirect loop and add a regression test","max_steps":20}'

# Poll events after the last seen id
curl -b cookies.txt 'https://your-odysseus.example/api/cloud-coding/tasks/<task_id>/events?after=0&limit=500'
```

## Security notes

- Never commit tokens, cookies, or `.env` files. Keep `data/` out of Git
  (already gitignored) and restrict filesystem access to the data directory on
  shared hosts, since it holds `.app_key` and the SQLite database.
- The stored token is write-only from the browser's perspective. The Connection
  tab always renders the token field empty; the API reports only `has_token`
  and `token_source`.
- Token values are redacted from API errors and stored error messages.
- Clone URLs are clean `https://github.com/<repo>.git`; authentication comes
  from per-subprocess env config headers, and `GIT_ASKPASS`/`SSH_ASKPASS` are
  removed and terminal prompts disabled for git subprocesses. The token is not
  persisted in `.git/config` or exported to git child hooks.
- GitHub API calls use a fixed base (`https://api.github.com`), disable
  redirects, and validate the token, repository slug, branches, and relative
  workspace paths before use.
- `bash` inside the workspace is unsandboxed. Treat Cloud Coding access like
  shell access to the Odysseus host and keep it admin-only.
- Branches and PRs are created only on the connected repository. Disconnecting
  or deleting a task never deletes remote branches or PRs; clean those up on
  GitHub if needed.
