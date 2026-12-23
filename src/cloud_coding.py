"""Cloud Coding: GitHub task -> cloned workspace -> agent -> branch + PR.

This module holds the backend pieces for the admin-only Cloud Coding tool:

* input validation (repository, branch, token, prompt/title)
* GitHub REST helpers (fixed ``https://api.github.com`` base, no redirects)
* HTTPS git helpers that authenticate through per-subprocess environment
  config instead of embedding the token in a URL or writing it to
  ``.git/config``
* the coding-agent runner (narrow code-tool allowlist, MCP disabled)
* :class:`CloudCodingWorker`, the background queue that clones, runs the
  agent, commits, pushes, and opens the pull request.

The token is never logged, returned by an API, or placed in a git command
line; error text is passed through :func:`redact_text` before it is stored or
shown.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, Mapping, Optional, Tuple
from urllib.parse import quote

import httpx

from core.database import (
    CloudCodingConnection,
    CloudCodingTask,
    CloudCodingTaskEvent,
    SessionLocal,
    utcnow_naive,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

GITHUB_API_BASE = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
GITHUB_USER_AGENT = "Odysseus-CloudCoding"

DEFAULT_BASE_BRANCH = "main"
DEFAULT_MAX_STEPS = 20
MAX_STEPS_LIMIT = 60
MAX_PROMPT_CHARS = 20000
MAX_TITLE_CHARS = 120
MAX_RESULT_CHARS = 20000
MAX_ERROR_CHARS = 2000
MAX_EVENT_OUTPUT_CHARS = 4000
MAX_EVENT_COMMAND_CHARS = 600

GIT_AUTHOR_NAME = "Odysseus Cloud Coding"
GIT_AUTHOR_EMAIL = "cloud-coding@odysseus.local"
KEEP_WORKSPACES_ENV = "ODYSSEUS_CLOUD_CODING_KEEP_WORKSPACES"
WORKSPACES_DIRNAME = "coding-workspaces"

# The ONLY tools the coding agent may call. MCP is disabled separately through
# ToolPolicy(disable_mcp=True); everything else known to the system is put in
# the policy/disabled_tools denylist so neither schema selection nor execution
# can reach it.
CLOUD_CODING_ALLOWED_TOOLS = frozenset({
    "get_workspace",
    "read_file",
    "write_file",
    "edit_file",
    "bash",
    "grep",
    "glob",
    "ls",
})

CLOUD_CODING_SYSTEM_PROMPT = """\
You are Odysseus Cloud Coding, an autonomous software engineer working inside a cloned Git repository.

The repository is already checked out in your workspace. Use relative paths; `get_workspace` shows the absolute path. Your job is to implement the user's task directly in the repository working tree.

Rules:
- Only use the code tools provided: get_workspace, read_file, write_file, edit_file, bash, grep, glob, ls.
- Inspect the codebase before editing. Keep changes minimal, focused, and consistent with existing style and tests.
- Do NOT run git push, create or switch branches, configure git credentials, modify anything under .git, or open pull requests. The platform commits your changes, pushes the task branch, and opens the pull request after you finish.
- Do not print or exfiltrate secrets or environment variables. Never touch files outside the workspace.
- Run relevant tests or checks when practical.
- When you are done, finish with a concise summary of what you changed and what you verified.
"""

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_STREAM_ERROR_RE = re.compile(r"^\*\[Stream error:\s*(.*?)\]\*$", re.DOTALL)
_TRUTHY = {"1", "true", "yes", "on"}


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class CloudCodingError(Exception):
    """Base error for Cloud Coding operations (message is safe to show)."""


class GitHubAPIError(CloudCodingError):
    """A GitHub REST call failed. ``status_code`` is None for transport errors."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class GitCommandError(CloudCodingError):
    """A git subprocess exited non-zero or timed out (message is redacted)."""

    def __init__(self, message: str, *, returncode: Optional[int] = None,
                 token: Optional[str] = None):
        self.returncode = returncode
        self.message = redact_text(message, token)
        super().__init__(self.message)


# ---------------------------------------------------------------------------
# Validation / formatting helpers
# ---------------------------------------------------------------------------

def _cap_text(value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    if limit <= 0:
        return ""
    return text if len(text) <= limit else text[:limit]


def cap_text(value: Any, limit: int) -> str:
    """Public alias used by routes/worker for consistent field capping."""
    return _cap_text(value, limit)


def redact_text(text: Any, token: Optional[str] = None) -> str:
    """Scrub tokens, basic-auth headers, and URL credentials from text."""
    out = "" if text is None else str(text)
    if not out:
        return out
    secrets = []
    if token:
        raw = str(token).strip()
        if raw:
            secrets.append(raw)
            try:
                encoded = base64.b64encode(f"x-access-token:{raw}".encode("utf-8")).decode("ascii")
                secrets.append(encoded)
                secrets.append(encoded.rstrip("="))
            except Exception:
                pass
    for secret in sorted({s for s in secrets if len(s) >= 4}, key=len, reverse=True):
        out = out.replace(secret, "[REDACTED]")
    out = re.sub(
        r"(?i)(authorization:\s*(?:basic|bearer|token)\s+)[A-Za-z0-9+/=._~-]+",
        r"\1[REDACTED]",
        out,
    )
    out = re.sub(r"(?i)(https?://)[^/@\s]+@", r"\1[REDACTED]@", out)
    out = re.sub(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{8,}\b", "gh*_REDACTED", out)
    out = re.sub(r"\bgithub_pat_[A-Za-z0-9_]{8,}\b", "github_pat_REDACTED", out)
    return out


def normalize_repository(value: Any) -> str:
    """Validate and canonicalize an ``owner/repo`` string."""
    if not isinstance(value, str):
        raise ValueError("Repository must be a string in 'owner/name' form.")
    raw = value.strip()
    if not raw:
        raise ValueError("Repository is required (for example, nur12islam/odysseus).")
    if "://" in raw or "@" in raw or any(ch.isspace() for ch in raw):
        raise ValueError("Repository must be in 'owner/name' form, not a URL.")
    if raw.lower().endswith(".git"):
        raw = raw[:-4]
    if raw.endswith("/"):
        raise ValueError("Repository must be in 'owner/name' form (remove the trailing slash).")
    parts = raw.split("/")
    if len(parts) != 2:
        raise ValueError("Repository must be in 'owner/name' form (for example, nur12islam/odysseus).")
    owner, name = parts
    if not owner or not _OWNER_RE.match(owner) or owner.endswith(".") or ".." in owner:
        raise ValueError("Repository owner contains invalid characters.")
    if (not name or not _REPO_NAME_RE.match(name) or name in (".", "..")
            or ".." in name or name.endswith(".") or not any(ch.isalnum() for ch in name)):
        raise ValueError("Repository name contains invalid characters.")
    return f"{owner}/{name}"


def normalize_branch_name(value: Any, *, field: str = "Base branch") -> str:
    """Validate a git branch name without invoking git."""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string.")
    branch = value.strip()
    if branch.startswith("refs/heads/"):
        branch = branch[len("refs/heads/"):]
    if not branch:
        raise ValueError(f"{field} is required.")
    if len(branch) > 200:
        raise ValueError(f"{field} is too long (max 200 characters).")
    if branch in ("@", "HEAD"):
        raise ValueError(f"{field} uses a reserved name.")
    if branch.startswith("-") or branch.startswith("/") or branch.endswith("/") or branch.endswith("."):
        raise ValueError(f"{field} '{branch}' is not a valid git branch name.")
    if "//" in branch or ".." in branch or "@{" in branch or "\\" in branch:
        raise ValueError(f"{field} '{branch}' is not a valid git branch name.")
    if any(ch in branch for ch in " ~^:?*[\\") or any(ord(ch) < 32 or ord(ch) == 127 for ch in branch):
        raise ValueError(f"{field} '{branch}' contains characters that are not allowed in a git branch name.")
    for part in branch.split("/"):
        if not part or part.startswith(".") or part.endswith(".lock"):
            raise ValueError(f"{field} '{branch}' is not a valid git branch name.")
    return branch


def normalize_github_token(value: Any) -> str:
    """Validate a GitHub personal access token without echoing it."""
    if not isinstance(value, str):
        raise ValueError("GitHub token must be a string.")
    token = value.strip()
    if not token:
        raise ValueError("GitHub token is required.")
    if len(token) < 20:
        raise ValueError("GitHub token is too short; paste a complete personal access token.")
    if len(token) > 512:
        raise ValueError("GitHub token is too long.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise ValueError("GitHub token must not contain whitespace or control characters.")
    return token


def normalize_prompt(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("Task prompt is required.")
    prompt = value.strip()
    if not prompt:
        raise ValueError("Task prompt is required.")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"Task prompt is too long (max {MAX_PROMPT_CHARS} characters).")
    return prompt


def _title_from_prompt(prompt: str) -> str:
    for line in (prompt or "").splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        candidate = re.sub(r"^#{1,6}\s*", "", candidate)
        candidate = re.sub(r"^[-*+]\s+", "", candidate)
        candidate = " ".join(candidate.split())
        if candidate:
            return candidate[:MAX_TITLE_CHARS].strip()
    return ""


def normalize_title(value: Any, *, prompt: Optional[str] = None) -> str:
    if isinstance(value, str) and value.strip():
        title = " ".join(value.split())
    elif prompt:
        title = _title_from_prompt(prompt)
    else:
        title = ""
    title = title[:MAX_TITLE_CHARS].strip()
    if not title:
        raise ValueError("Task title is required (or provide a prompt to derive one from).")
    return title


def normalize_max_steps(value: Any) -> int:
    if value is None or value == "":
        return DEFAULT_MAX_STEPS
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError("max_steps must be an integer.")
    try:
        steps = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("max_steps must be an integer.") from exc
    if steps < 1 or steps > MAX_STEPS_LIMIT:
        raise ValueError(f"max_steps must be between 1 and {MAX_STEPS_LIMIT}.")
    return steps


def keep_workspaces_enabled() -> bool:
    return (os.getenv(KEEP_WORKSPACES_ENV, "") or "").strip().lower() in _TRUTHY


# ---------------------------------------------------------------------------
# Token resolution (stored encrypted token preferred, GITHUB_TOKEN fallback)
# ---------------------------------------------------------------------------

def get_stored_token(connection: Any) -> str:
    """Return the stored, decrypted token from a connection or ''."""
    if connection is None:
        return ""
    try:
        raw = getattr(connection, "token", None) or ""
    except Exception:
        logger.warning("Cloud Coding: could not decrypt stored GitHub token; ignoring it")
        return ""
    if not isinstance(raw, str):
        return ""
    raw = raw.strip()
    if not raw:
        return ""
    try:
        return normalize_github_token(raw)
    except ValueError:
        logger.warning("Cloud Coding: stored GitHub token is invalid; ignoring it")
        return ""


def get_env_github_token() -> str:
    raw = os.getenv("GITHUB_TOKEN", "") or ""
    if not raw.strip():
        return ""
    try:
        return normalize_github_token(raw)
    except ValueError:
        logger.warning("Cloud Coding: GITHUB_TOKEN is set but invalid; ignoring it")
        return ""


def resolve_github_token(connection: Any = None) -> Tuple[str, str]:
    """Return ``(token, source)`` where source is stored|env|none."""
    stored = get_stored_token(connection)
    if stored:
        return stored, "stored"
    env_token = get_env_github_token()
    if env_token:
        return env_token, "env"
    return "", "none"


def connection_status(connection: Any) -> Dict[str, Any]:
    """Safe API payload for a connection. Never includes token material."""
    token, source = resolve_github_token(connection)
    repository = getattr(connection, "repository", None) if connection is not None else None
    base_branch = (getattr(connection, "base_branch", None) if connection is not None else None) or DEFAULT_BASE_BRANCH
    github_login = getattr(connection, "github_login", None) if connection is not None else None
    return {
        "configured": bool(repository),
        "repository": repository or None,
        "base_branch": base_branch,
        "github_login": github_login or None,
        "has_token": bool(token),
        "token_source": source,
        "env_token_available": bool(get_env_github_token()),
        "keep_workspaces": keep_workspaces_enabled(),
    }


def find_connection_for_owner(db: Any, owner: Optional[str]) -> Optional[CloudCodingConnection]:
    query = db.query(CloudCodingConnection)
    if owner is None:
        query = query.filter(CloudCodingConnection.owner.is_(None))
    else:
        query = query.filter(CloudCodingConnection.owner == owner)
    return query.order_by(CloudCodingConnection.updated_at.desc()).first()


# ---------------------------------------------------------------------------
# GitHub REST API
# ---------------------------------------------------------------------------

def _github_headers(token: str) -> Dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
        "User-Agent": GITHUB_USER_AGENT,
    }


async def github_request(method: str, path: str, token: str, *,
                         json_body: Optional[Dict[str, Any]] = None,
                         timeout: float = 30.0) -> Any:
    """Call GitHub's fixed REST base. Redirects are not followed."""
    if not path.startswith("/"):
        raise ValueError("GitHub API path must start with '/'.")
    url = f"{GITHUB_API_BASE}{path}"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.request(
                method,
                url,
                headers=_github_headers(token),
                json=json_body,
            )
    except httpx.HTTPError as exc:
        raise GitHubAPIError(
            f"Could not reach GitHub: {redact_text(str(exc), token)}",
            status_code=None,
        ) from exc
    except Exception as exc:
        raise GitHubAPIError(
            f"GitHub request failed: {redact_text(str(exc), token)}",
            status_code=None,
        ) from exc

    payload: Any = None
    try:
        payload = response.json()
    except Exception:
        payload = None

    if response.status_code >= 400:
        message = ""
        if isinstance(payload, dict):
            message = str(payload.get("message") or "").strip()
        if not message:
            text = getattr(response, "text", "") or ""
            message = str(text).strip()[:300]
        message = redact_text(message, token) or f"HTTP {response.status_code}"
        raise GitHubAPIError(
            f"GitHub API error ({response.status_code}): {message}",
            status_code=response.status_code,
        )
    return payload if payload is not None else {}


async def get_authenticated_user(token: str) -> Dict[str, Any]:
    try:
        user = await github_request("GET", "/user", token)
    except GitHubAPIError as exc:
        if exc.status_code == 401:
            raise GitHubAPIError(
                "GitHub rejected the token (401 Unauthorized). Check that the token is valid and not expired.",
                status_code=401,
            ) from exc
        raise
    if not isinstance(user, dict) or not user.get("login"):
        raise GitHubAPIError("GitHub did not return a user for this token.", status_code=None)
    return user


async def get_repository(token: str, repository: str) -> Dict[str, Any]:
    repo_path = quote(repository, safe="/")
    try:
        data = await github_request("GET", f"/repos/{repo_path}", token)
    except GitHubAPIError as exc:
        if exc.status_code == 404:
            raise GitHubAPIError(
                f"Repository {repository} was not found, or the token cannot access it (404).",
                status_code=404,
            ) from exc
        if exc.status_code == 401:
            raise GitHubAPIError(
                "GitHub rejected the token (401 Unauthorized). Check that the token is valid and not expired.",
                status_code=401,
            ) from exc
        raise
    if not isinstance(data, dict):
        raise GitHubAPIError("GitHub returned an unexpected repository response.", status_code=None)
    return data


async def get_branch(token: str, repository: str, branch: str) -> Dict[str, Any]:
    repo_path = quote(repository, safe="/")
    branch_path = quote(branch, safe="")
    try:
        data = await github_request("GET", f"/repos/{repo_path}/branches/{branch_path}", token)
    except GitHubAPIError as exc:
        if exc.status_code == 404:
            raise GitHubAPIError(
                f"Base branch '{branch}' was not found in {repository} (404).",
                status_code=404,
            ) from exc
        raise
    if not isinstance(data, dict):
        raise GitHubAPIError("GitHub returned an unexpected branch response.", status_code=None)
    return data


async def create_pull_request(token: str, repository: str, *, title: str,
                              head: str, base: str, body: str) -> Dict[str, Any]:
    repo_path = quote(repository, safe="/")
    payload = {"title": title, "head": head, "base": base, "body": body}
    try:
        data = await github_request(
            "POST", f"/repos/{repo_path}/pulls", token, json_body=payload, timeout=45.0,
        )
    except GitHubAPIError as exc:
        if exc.status_code == 422:
            raise GitHubAPIError(
                f"GitHub could not open the pull request (422): {exc.message}",
                status_code=422,
            ) from exc
        raise
    if (not isinstance(data, dict) or not data.get("html_url")
            or data.get("number") is None):
        raise GitHubAPIError(
            "GitHub created no pull request details in its response.",
            status_code=None,
        )
    return data


async def verify_github_connection(token: str, repository: str,
                                   base_branch: str) -> Dict[str, Any]:
    """Validate token + repository push access + base branch in one call."""
    repository = normalize_repository(repository)
    base_branch = normalize_branch_name(base_branch)
    user = await get_authenticated_user(token)
    repo = await get_repository(token, repository)
    if repo.get("archived"):
        raise GitHubAPIError(
            f"Repository {repository} is archived; it cannot accept new pull requests.",
            status_code=None,
        )
    permissions = repo.get("permissions")
    if not isinstance(permissions, dict) or permissions.get("push") is not True:
        raise GitHubAPIError(
            f"The GitHub token does not have push access to {repository}. "
            "Grant repository contents read/write access (or the repo scope for a classic PAT).",
            status_code=None,
        )
    branch = await get_branch(token, repository, base_branch)
    commit = branch.get("commit") if isinstance(branch, dict) else None
    sha = commit.get("sha") if isinstance(commit, dict) else None
    full_name = repo.get("full_name")
    try:
        canonical_repo = normalize_repository(full_name) if full_name else repository
    except ValueError:
        canonical_repo = repository
    return {
        "login": str(user.get("login") or ""),
        "repository": canonical_repo,
        "default_branch": str(repo.get("default_branch") or ""),
        "private": bool(repo.get("private")),
        "base_branch": base_branch,
        "branch_sha": str(sha or ""),
    }


# ---------------------------------------------------------------------------
# Git helpers (auth via per-subprocess env, never in URL or .git/config)
# ---------------------------------------------------------------------------

@dataclass
class GitResult:
    returncode: int
    stdout: str
    stderr: str


def build_clone_url(repository: str) -> str:
    repo = normalize_repository(repository)
    return f"https://github.com/{repo}.git"


def build_git_env(token: Optional[str] = None,
                  base_env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Build a subprocess env. The token only ever lives in env config vars."""
    env = dict(os.environ if base_env is None else base_env)
    # Never let an ambient askpass helper or prompt hang / leak credentials.
    env.pop("GIT_ASKPASS", None)
    env.pop("SSH_ASKPASS", None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        env["GIT_CONFIG_COUNT"] = "2"
        env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {basic}"
        env["GIT_CONFIG_KEY_1"] = "credential.helper"
        env["GIT_CONFIG_VALUE_1"] = ""
    return env


async def run_git(args: list[str], *, cwd: Path | str,
                  token: Optional[str] = None,
                  timeout: float = 120.0) -> GitResult:
    """Run git without a shell. Network calls receive auth via env config."""
    argv = [str(a) for a in args]
    subcmd = argv[0] if argv else "git"
    env = build_git_env(token)
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", *argv,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise GitCommandError("git is not installed or is not on PATH on the server.") from exc
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception:
            pass
        raise GitCommandError(
            f"git {subcmd} timed out after {int(timeout)}s", token=token,
        ) from exc
    except asyncio.CancelledError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception:
            pass
        raise
    stdout = (stdout_b or b"").decode("utf-8", errors="replace")
    stderr = (stderr_b or b"").decode("utf-8", errors="replace")
    code = proc.returncode if proc.returncode is not None else 1
    if code != 0:
        detail = (stderr.strip() or stdout.strip() or "no output")[:1500]
        raise GitCommandError(
            f"git {subcmd} failed (exit {code}): {detail}",
            returncode=code,
            token=token,
        )
    return GitResult(returncode=code, stdout=stdout, stderr=stderr)


async def clone_repository(repository: str, base_branch: str,
                           destination: Path | str, token: str, *,
                           timeout: float = 300.0) -> GitResult:
    branch = normalize_branch_name(base_branch)
    url = build_clone_url(repository)
    dest = Path(destination)
    dest.parent.mkdir(parents=True, exist_ok=True)
    args = [
        "clone", "--depth", "1", "--no-tags", "--single-branch",
        "--branch", branch, "--", url, str(dest),
    ]
    return await run_git(args, cwd=dest.parent, token=token, timeout=timeout)


async def stage_and_commit(workspace: Path | str, message: str, *,
                           timeout: float = 120.0) -> Optional[Dict[str, Any]]:
    """Stage everything, commit if anything changed, return sha + files."""
    cwd = Path(workspace)
    await run_git(["add", "-A"], cwd=cwd, timeout=60.0)
    diff = await run_git(
        ["diff", "--cached", "--name-only", "-z"], cwd=cwd, timeout=60.0,
    )
    files = [name for name in diff.stdout.split("\0") if name]
    if not files:
        return None
    commit_message = (message or "").strip() or "Cloud Coding changes"
    await run_git(
        [
            "-c", f"user.name={GIT_AUTHOR_NAME}",
            "-c", f"user.email={GIT_AUTHOR_EMAIL}",
            "commit", "-m", commit_message,
        ],
        cwd=cwd,
        timeout=timeout,
    )
    head = await run_git(["rev-parse", "HEAD"], cwd=cwd, timeout=30.0)
    sha = head.stdout.strip()
    return {"sha": sha, "files": files}


async def push_branch(workspace: Path | str, branch_name: str, token: str, *,
                      timeout: float = 180.0) -> GitResult:
    branch = normalize_branch_name(branch_name)
    return await run_git(
        ["push", "-u", "origin", f"HEAD:refs/heads/{branch}"],
        cwd=Path(workspace),
        token=token,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# Workspaces (under DATA_DIR/coding-workspaces/<task_id>)
# ---------------------------------------------------------------------------

def workspaces_root() -> Path:
    from src.constants import DATA_DIR

    root = (Path(DATA_DIR) / WORKSPACES_DIRNAME).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _workspace_candidate(task_id: str) -> Tuple[Path, Path]:
    if not isinstance(task_id, str) or not _TASK_ID_RE.match(task_id):
        raise ValueError("Invalid Cloud Coding task id.")
    root = workspaces_root()
    candidate = root / task_id
    resolved = candidate.resolve()
    if resolved == root or (resolved != root and root not in resolved.parents):
        raise ValueError("Cloud Coding workspace resolves outside the workspace root.")
    return candidate, resolved


def task_workspace_path(task_id: str) -> Path:
    _, resolved = _workspace_candidate(task_id)
    return resolved


def remove_workspace(task_id: str) -> None:
    candidate, _ = _workspace_candidate(task_id)
    if candidate.is_symlink():
        candidate.unlink()
    elif candidate.is_dir():
        shutil.rmtree(candidate)
    elif candidate.exists():
        candidate.unlink()


# ---------------------------------------------------------------------------
# Prompt / PR text builders
# ---------------------------------------------------------------------------

def build_commit_message(spec: "CodingTaskSpec") -> str:
    title = (spec.title or "").strip() or "Cloud Coding changes"
    return (
        f"{title}\n\n"
        "Automated changes from Odysseus Cloud Coding.\n"
        f"Task: {spec.id}\n"
    )


def build_pr_title(title: str) -> str:
    clean = " ".join((title or "").split())
    return (clean or "Cloud Coding changes")[:MAX_TITLE_CHARS]


def build_pr_body(*, spec: "CodingTaskSpec", result_text: str,
                  changed_files: list[str], commit_sha: str,
                  model: Optional[str] = None, rounds: int = 0,
                  tool_calls: int = 0,
                  notes: Optional[str] = None) -> str:
    summary = (result_text or "").strip()
    if not summary:
        summary = "The coding agent did not provide a written summary."
    summary = _cap_text(summary, 8000)
    prompt = _cap_text((spec.prompt or "").strip(), 3000)
    quoted_prompt = "\n".join(f"> {line}" if line else ">" for line in prompt.splitlines())
    lines = [
        "## Summary", "", summary, "",
        "## Task", "", quoted_prompt, "",
        "## Changes", "",
    ]
    files = list(changed_files or [])
    for name in files[:100]:
        safe_name = str(name).replace("`", "'")
        lines.append(f"- `{safe_name}`")
    if len(files) > 100:
        lines.append(f"- ... and {len(files) - 100} more file(s)")
    if not files:
        lines.append("- (no files reported)")
    lines += ["", "## Run details", ""]
    lines.append(f"- Task ID: `{spec.id}`")
    if model:
        lines.append(f"- Model: `{str(model)[:120]}`")
    lines.append(f"- Agent rounds: {int(rounds or 0)}")
    lines.append(f"- Tool calls: {int(tool_calls or 0)}")
    lines.append(f"- Base branch: `{spec.base_branch}`")
    lines.append(f"- Head branch: `{spec.branch_name}`")
    if commit_sha:
        lines.append(f"- Commit: `{commit_sha}`")
    if notes:
        lines += ["", f"**Note:** {notes}"]
    lines += ["", "---", "", "_Generated by Odysseus Cloud Coding._", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Task spec + agent runner
# ---------------------------------------------------------------------------

@dataclass
class CodingTaskSpec:
    id: str
    owner: Optional[str]
    title: str
    prompt: str
    repository: str
    base_branch: str
    branch_name: str
    max_steps: int = DEFAULT_MAX_STEPS


@dataclass
class AgentRunResult:
    text: str = ""
    model: str = ""
    rounds: int = 0
    tool_calls: int = 0
    stream_errors: list[str] = field(default_factory=list)
    rounds_exhausted: bool = False
    budget_exceeded: bool = False


def build_coding_messages(spec: CodingTaskSpec) -> list[dict]:
    user_content = spec.prompt
    return [
        {"role": "system", "content": CLOUD_CODING_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


def coding_tool_restrictions():
    """Return ``(allowed, blocked, tool_policy)`` for the coding agent."""
    from src.tool_policy import ToolPolicy, known_tool_names

    allowed = set(CLOUD_CODING_ALLOWED_TOOLS)
    blocked = set(known_tool_names()) - allowed
    reasons = {name: "Only code tools are allowed in Cloud Coding." for name in blocked}
    policy = ToolPolicy(
        disabled_tools=frozenset(blocked),
        reasons=reasons,
        disable_mcp=True,
    )
    return allowed, blocked, policy


def resolve_agent_candidates(owner: Optional[str] = None):
    """Background-task endpoint candidates, most-preferred first."""
    from src.task_endpoint import resolve_task_candidates

    return resolve_task_candidates(owner=owner)


async def _stream_agent_events(*, endpoint_url: str, model: str,
                               messages: list[dict], headers: dict,
                               max_rounds: int, session_id: str,
                               owner: Optional[str],
                               disabled_tools: set, relevant_tools: set,
                               fallbacks: list, tool_policy: Any,
                               workspace: str) -> AsyncIterator[str]:
    from src.agent_loop import stream_agent_loop

    async for chunk in stream_agent_loop(
        endpoint_url=endpoint_url,
        model=model,
        messages=messages,
        headers=headers or {},
        max_rounds=max_rounds,
        session_id=session_id,
        owner=owner,
        disabled_tools=disabled_tools,
        relevant_tools=relevant_tools,
        fallbacks=fallbacks or [],
        tool_policy=tool_policy,
        workspace=workspace,
        workload="background",
    ):
        yield chunk


def iter_sse_events(chunk: str):
    """Yield ``(event_name, data_payload)`` pairs from one SSE chunk."""
    if not isinstance(chunk, str):
        return
    event_name: Optional[str] = None
    for raw_line in chunk.splitlines():
        line = raw_line.strip()
        if not line:
            event_name = None
            continue
        if line.startswith("event:"):
            event_name = line[len("event:"):].strip() or None
        elif line.startswith("data:"):
            payload = line[len("data:"):].strip()
            yield event_name, payload
            event_name = None


def _event_error_message(data: dict) -> str:
    err = data.get("error")
    if isinstance(err, dict):
        text = err.get("message") or err.get("text") or err
        return _cap_text(text, 1000)
    if err:
        return _cap_text(err, 1000)
    for key in ("text", "message", "detail"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return _cap_text(value.strip(), 1000)
    return "Model stream error"


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


async def run_coding_agent(spec: CodingTaskSpec, workspace: Path | str,
                           on_event: Callable[[str, dict], Any], *,
                           token: Optional[str] = None) -> AgentRunResult:
    """Run the coding agent in ``workspace`` and collect its SSE stream."""
    candidates = resolve_agent_candidates(spec.owner) or []
    usable = [c for c in candidates if c and len(c) >= 2 and c[0] and c[1]]
    if not usable:
        raise CloudCodingError(
            "No LLM endpoint is configured. Add a model endpoint before running "
            "Cloud Coding tasks."
        )
    endpoint_url, model = usable[0][0], usable[0][1]
    headers = usable[0][2] if len(usable[0]) > 2 else {}
    fallbacks = list(usable[1:])

    allowed, blocked, policy = coding_tool_restrictions()
    messages = build_coding_messages(spec)
    result = AgentRunResult(model=str(model))

    async def _emit(event_type: str, data: dict) -> None:
        if on_event is None:
            return
        maybe = on_event(event_type, data)
        if asyncio.iscoroutine(maybe):
            await maybe

    chunks = _stream_agent_events(
        endpoint_url=endpoint_url,
        model=model,
        messages=messages,
        headers=headers or {},
        max_rounds=spec.max_steps,
        session_id=f"cloud-coding-{spec.id}",
        owner=spec.owner,
        disabled_tools=set(blocked),
        relevant_tools=set(allowed),
        fallbacks=fallbacks,
        tool_policy=policy,
        workspace=str(workspace),
    )
    async for chunk in chunks:
        for event_name, payload in iter_sse_events(chunk):
            if payload == "[DONE]" or not payload:
                continue
            try:
                data = json.loads(payload)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            if event_name == "error":
                msg = _event_error_message(data)
                result.stream_errors.append(msg)
                await _emit("error", {"stage": "agent", "message": msg})
                continue
            delta = data.get("delta")
            if isinstance(delta, str):
                stripped = delta.strip()
                match = _STREAM_ERROR_RE.match(stripped)
                if match:
                    msg = match.group(1).strip() or "Model stream error"
                    result.stream_errors.append(msg)
                    await _emit("error", {"stage": "agent", "message": msg})
                    continue
                if data.get("thinking"):
                    continue
                result.text += delta
                continue
            if data.get("error"):
                msg = _event_error_message(data)
                result.stream_errors.append(msg)
                await _emit("error", {"stage": "agent", "message": msg})
                continue
            event_type = data.get("type")
            if event_type == "tool_start":
                result.tool_calls += 1
                await _emit("tool_start", {
                    "tool": _cap_text(data.get("tool") or "", 80),
                    "command": _cap_text(data.get("command") or "", MAX_EVENT_COMMAND_CHARS),
                    "round": _as_int(data.get("round")),
                })
            elif event_type == "tool_output":
                await _emit("tool_output", {
                    "tool": _cap_text(data.get("tool") or "", 80),
                    "exit_code": data.get("exit_code"),
                    "output": _cap_text(data.get("output") or "", MAX_EVENT_OUTPUT_CHARS),
                    "round": _as_int(data.get("round")),
                })
            elif event_type == "agent_step":
                round_num = _as_int(data.get("round"))
                result.rounds = max(result.rounds, round_num)
                await _emit("agent_step", {"round": round_num})
            elif event_type == "rounds_exhausted":
                result.rounds_exhausted = True
                rounds = _as_int(data.get("rounds"), spec.max_steps) or spec.max_steps
                result.rounds = max(result.rounds, rounds)
                await _emit("notice", {
                    "kind": "rounds_exhausted",
                    "rounds": rounds,
                    "message": f"Agent reached the round limit ({rounds}).",
                })
            elif event_type == "budget_exceeded":
                result.budget_exceeded = True
                await _emit("notice", {
                    "kind": "budget_exceeded",
                    "message": "Agent reached the tool-call budget.",
                })
    result.text = result.text.strip()
    return result


# ---------------------------------------------------------------------------
# DB state helpers used by the worker
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return utcnow_naive()


def _load_task_spec(task_id: str):
    """Return ``(spec, token, token_source)`` for a task, or None."""
    db = SessionLocal()
    try:
        task = db.query(CloudCodingTask).filter(CloudCodingTask.id == task_id).first()
        if task is None:
            return None
        connection = find_connection_for_owner(db, task.owner)
        token, source = resolve_github_token(connection)
        try:
            max_steps = normalize_max_steps(task.max_steps)
        except ValueError:
            max_steps = DEFAULT_MAX_STEPS
        spec = CodingTaskSpec(
            id=task.id,
            owner=task.owner,
            title=task.title,
            prompt=task.prompt,
            repository=task.repository,
            base_branch=task.base_branch or DEFAULT_BASE_BRANCH,
            branch_name=task.branch_name,
            max_steps=max_steps,
        )
        return spec, token, source
    finally:
        db.close()


def _json_safe(data: Any) -> Any:
    try:
        return json.loads(json.dumps(data or {}, default=str))
    except Exception:
        return {"value": _cap_text(data, 1000)}


def record_task_event(task_id: str, event_type: str,
                      data: Optional[dict] = None) -> Optional[int]:
    """Append a task event. Returns the event id, or None if unavailable."""
    db = SessionLocal()
    try:
        exists = db.query(CloudCodingTask.id).filter(CloudCodingTask.id == task_id).first()
        if exists is None:
            return None
        event = CloudCodingTaskEvent(
            task_id=task_id,
            type=_cap_text(event_type, 40) or "event",
            data=_json_safe(data or {}),
        )
        db.add(event)
        db.commit()
        db.refresh(event)
        return event.id
    except Exception:
        db.rollback()
        logger.warning("Cloud Coding event write failed for task %s", task_id, exc_info=True)
        return None
    finally:
        db.close()


def update_task_fields(task_id: str, **fields: Any) -> bool:
    db = SessionLocal()
    try:
        task = db.query(CloudCodingTask).filter(CloudCodingTask.id == task_id).first()
        if task is None:
            return False
        for key, value in fields.items():
            setattr(task, key, value)
        task.updated_at = _now()
        db.commit()
        return True
    except Exception:
        db.rollback()
        logger.warning("Cloud Coding task update failed for %s", task_id, exc_info=True)
        return False
    finally:
        db.close()


def _mark_task_failed(task_id: str, message: str) -> bool:
    db = SessionLocal()
    try:
        task = db.query(CloudCodingTask).filter(CloudCodingTask.id == task_id).first()
        if task is None:
            return False
        if task.status in ("cancelled", "succeeded", "aborted"):
            return False
        now = _now()
        task.status = "failed"
        task.error = _cap_text(message, MAX_ERROR_CHARS)
        task.finished_at = now
        task.updated_at = now
        db.commit()
        return True
    except Exception:
        db.rollback()
        logger.warning("Cloud Coding failure-state update failed for %s", task_id, exc_info=True)
        return False
    finally:
        db.close()


def _mark_task_succeeded(task_id: str, *, result_text: str, pr_url: str,
                         pr_number: Any, commit_sha: str,
                         changed_files: list[str]) -> bool:
    db = SessionLocal()
    try:
        task = db.query(CloudCodingTask).filter(CloudCodingTask.id == task_id).first()
        if task is None:
            return False
        now = _now()
        task.status = "succeeded"
        task.result = _cap_text(result_text, MAX_RESULT_CHARS)
        task.error = None
        task.pr_url = pr_url
        task.pr_number = _as_int(pr_number, 0) or None
        task.commit_sha = commit_sha
        task.changed_files = list(changed_files or [])[:500]
        task.finished_at = now
        task.updated_at = now
        db.commit()
        return True
    except Exception:
        db.rollback()
        logger.warning("Cloud Coding success-state update failed for %s", task_id, exc_info=True)
        return False
    finally:
        db.close()


def _abort_unfinished_task(task_id: str) -> Optional[str]:
    """Mark a non-terminal task aborted (used when a worker task is cancelled)."""
    db = SessionLocal()
    try:
        task = db.query(CloudCodingTask).filter(CloudCodingTask.id == task_id).first()
        if task is None:
            return None
        if task.status in ("succeeded", "failed", "cancelled", "aborted"):
            return task.status
        old = task.status
        now = _now()
        task.status = "aborted"
        task.error = f"Task was aborted while {old} (server stopping or cancelled)."
        task.finished_at = now
        task.updated_at = now
        db.commit()
        return "aborted"
    except Exception:
        db.rollback()
        logger.warning("Cloud Coding abort-state update failed for %s", task_id, exc_info=True)
        return None
    finally:
        db.close()


def claim_next_queued_task() -> Optional[str]:
    """Atomically-ish claim the oldest queued task for this single worker."""
    db = SessionLocal()
    try:
        task = (
            db.query(CloudCodingTask)
            .filter(CloudCodingTask.status == "queued")
            .order_by(CloudCodingTask.created_at.asc(), CloudCodingTask.id.asc())
            .first()
        )
        if task is None:
            return None
        now = _now()
        task.status = "running"
        task.started_at = now
        task.finished_at = None
        task.error = None
        task.updated_at = now
        db.commit()
        return task.id
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def abort_stale_cloud_coding_tasks(reason: str = "Server restarted while task was ") -> int:
    """Abort queued/running tasks left behind by a previous process."""
    db = SessionLocal()
    try:
        stale = (
            db.query(CloudCodingTask)
            .filter(CloudCodingTask.status.in_(("queued", "running")))
            .all()
        )
        if not stale:
            return 0
        now = _now()
        events = []
        for task in stale:
            old = task.status
            task.status = "aborted"
            task.error = f"{reason}{old}."
            task.finished_at = now
            task.updated_at = now
            events.append((task.id, old))
        db.commit()
        for task_id, old in events:
            db.add(CloudCodingTaskEvent(
                task_id=task_id,
                type="status",
                data={"status": "aborted", "message": f"{reason}{old}."},
            ))
        db.commit()
        return len(stale)
    except Exception:
        db.rollback()
        logger.warning("Cloud Coding stale-task cleanup failed", exc_info=True)
        return 0
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Background worker
# ---------------------------------------------------------------------------

class CloudCodingWorker:
    """Serial background worker: clone -> agent -> commit -> push -> PR."""

    def __init__(self):
        self._running = False
        self._event_loop: Optional[asyncio.AbstractEventLoop] = None
        self._wake: Optional[asyncio.Event] = None
        self._loop_task: Optional[asyncio.Task] = None
        self._active: Optional[asyncio.Task] = None
        self._active_task_id: Optional[str] = None

    @property
    def running(self) -> bool:
        return self._running

    def notify(self) -> None:
        event = self._wake
        loop = self._event_loop
        if event is None:
            return
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(event.set)
                return
            except RuntimeError:
                pass
        try:
            event.set()
        except Exception:
            pass

    # Alias used by routes/tests that speak in terms of enqueueing a task.
    def enqueue(self, task_id: str) -> None:
        self.notify()

    def cancel(self, task_id: str) -> bool:
        """Request cancellation of the active task if it matches ``task_id``."""
        active = self._active
        loop = self._event_loop
        if (active is None or self._active_task_id != task_id
                or active.done() or loop is None or loop.is_closed()):
            return False
        try:
            loop.call_soon_threadsafe(active.cancel)
            return True
        except RuntimeError:
            return False

    async def start(self) -> None:
        if self._running:
            return
        self._event_loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._running = True
        try:
            aborted = abort_stale_cloud_coding_tasks()
            if aborted:
                logger.info("Cloud Coding worker aborted %s stale task(s) on startup", aborted)
        except Exception as exc:
            logger.warning("Cloud Coding startup stale-task cleanup failed: %s", exc)
        self._loop_task = asyncio.create_task(self._loop(), name="cloud-coding-worker")
        logger.info("Cloud Coding worker started")

    async def stop(self) -> None:
        self._running = False
        self.notify()
        active = self._active
        if active is not None and not active.done():
            active.cancel()
            try:
                await active
            except (asyncio.CancelledError, Exception):
                pass
        loop_task = self._loop_task
        if loop_task is not None:
            if not loop_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(loop_task), timeout=2.0)
                except asyncio.TimeoutError:
                    loop_task.cancel()
                    try:
                        await loop_task
                    except (asyncio.CancelledError, Exception):
                        pass
                except (asyncio.CancelledError, Exception):
                    pass
            self._loop_task = None
        self._active = None
        self._active_task_id = None
        self._event_loop = None
        logger.info("Cloud Coding worker stopped")

    async def _loop(self) -> None:
        while self._running:
            if self._wake is not None:
                self._wake.clear()
            task_id: Optional[str] = None
            try:
                task_id = claim_next_queued_task()
            except Exception:
                logger.warning("Cloud Coding worker failed to claim a task", exc_info=True)
            if task_id:
                run = asyncio.create_task(
                    self._run_guarded(task_id),
                    name=f"cloud-coding-task-{task_id[:8]}",
                )
                self._active = run
                self._active_task_id = task_id
                try:
                    await run
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        raise
                    # Only the active child was cancelled (user cancel / stop).
                except Exception:
                    logger.warning("Cloud Coding worker task %s crashed", task_id, exc_info=True)
                finally:
                    self._active = None
                    self._active_task_id = None
                continue
            if self._wake is None:
                break
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass

    async def _run_guarded(self, task_id: str) -> None:
        try:
            await self._run_task(task_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Cloud Coding worker crashed on task %s", task_id, exc_info=True)

    async def _run_task(self, task_id: str) -> None:
        workspace: Optional[Path] = None
        token: Optional[str] = None
        try:
            loaded = _load_task_spec(task_id)
            if loaded is None:
                return
            spec, token, _token_source = loaded
            # Re-check status: the task may have been cancelled between claim
            # and this coroutine being scheduled.
            db = SessionLocal()
            try:
                row = db.query(CloudCodingTask).filter(CloudCodingTask.id == task_id).first()
                if row is None or row.status != "running":
                    return
            finally:
                db.close()

            if not token:
                raise CloudCodingError(
                    "No GitHub token is configured. Save a GitHub token in Cloud Coding "
                    "settings or set GITHUB_TOKEN on the server."
                )

            workspace = task_workspace_path(task_id)
            if workspace.exists():
                remove_workspace(task_id)

            await self._emit(task_id, "phase", {
                "phase": "cloning",
                "message": f"Cloning {spec.repository} ({spec.base_branch})",
            })
            await clone_repository(spec.repository, spec.base_branch, workspace, token)

            await self._emit(task_id, "phase", {
                "phase": "agent",
                "message": "Coding agent started",
            })

            async def on_event(event_type: str, data: dict) -> None:
                await self._emit(task_id, event_type, data)

            result = await run_coding_agent(spec, workspace, on_event, token=token)
            update_task_fields(
                task_id,
                result=_cap_text(result.text, MAX_RESULT_CHARS),
                model=result.model,
                rounds=result.rounds,
                tool_calls=result.tool_calls,
            )

            await self._emit(task_id, "phase", {
                "phase": "committing",
                "message": "Committing agent changes",
            })
            committed = await stage_and_commit(workspace, build_commit_message(spec))
            if not committed:
                if result.stream_errors:
                    raise CloudCodingError(
                        f"Model stream failed: {result.stream_errors[-1]}. "
                        "Agent made no file changes; no pull request created."
                    )
                raise CloudCodingError("Agent made no file changes; no pull request created.")
            commit_sha = str(committed.get("sha") or "")
            files = list(committed.get("files") or [])
            update_task_fields(task_id, commit_sha=commit_sha, changed_files=files[:500])

            await self._emit(task_id, "phase", {
                "phase": "pushing",
                "message": f"Pushing branch {spec.branch_name}",
            })
            await push_branch(workspace, spec.branch_name, token)

            await self._emit(task_id, "phase", {
                "phase": "opening_pr",
                "message": "Opening pull request on GitHub",
            })
            notes = None
            if result.rounds_exhausted:
                notes = (
                    f"The agent stopped at the round limit ({spec.max_steps} rounds); "
                    "review the changes carefully."
                )
            body = build_pr_body(
                spec=spec,
                result_text=result.text,
                changed_files=files,
                commit_sha=commit_sha,
                model=result.model,
                rounds=result.rounds,
                tool_calls=result.tool_calls,
                notes=notes,
            )
            pr = await create_pull_request(
                token,
                spec.repository,
                title=build_pr_title(spec.title),
                head=spec.branch_name,
                base=spec.base_branch,
                body=body,
            )
            pr_url = str(pr.get("html_url") or "")
            pr_number = pr.get("number")
            if _mark_task_succeeded(
                task_id,
                result_text=result.text,
                pr_url=pr_url,
                pr_number=pr_number,
                commit_sha=commit_sha,
                changed_files=files,
            ):
                await self._emit(task_id, "status", {
                    "status": "succeeded",
                    "message": f"Pull request #{pr_number} opened",
                    "pr_url": pr_url,
                    "pr_number": pr_number,
                    "commit_sha": commit_sha,
                    "branch_name": spec.branch_name,
                    "files_changed": len(files),
                })
        except asyncio.CancelledError:
            new_status = _abort_unfinished_task(task_id)
            if new_status == "aborted":
                await self._emit(task_id, "status", {
                    "status": "aborted",
                    "message": "Task was aborted before completion.",
                })
            raise
        except Exception as exc:
            message = redact_text(str(exc) or exc.__class__.__name__, token)
            message = _cap_text(message, MAX_ERROR_CHARS)
            logger.warning("Cloud Coding task %s failed: %s", task_id, message)
            if _mark_task_failed(task_id, message):
                await self._emit(task_id, "error", {"message": message})
                await self._emit(task_id, "status", {
                    "status": "failed",
                    "message": message,
                })
        finally:
            if workspace is not None:
                if keep_workspaces_enabled():
                    await self._emit(task_id, "notice", {
                        "kind": "workspace_kept",
                        "message": (
                            "Workspace kept after completion because "
                            f"{KEEP_WORKSPACES_ENV}=1 is set."
                        ),
                    })
                else:
                    try:
                        remove_workspace(task_id)
                    except Exception as exc:
                        logger.warning(
                            "Cloud Coding workspace cleanup failed for %s: %s",
                            task_id, exc,
                        )

    async def _emit(self, task_id: str, event_type: str, data: dict) -> None:
        record_task_event(task_id, event_type, data)
