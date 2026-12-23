"""Focused tests for Cloud Coding: validation, GitHub/git helpers, agent, worker."""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import src.cloud_coding as cc
import src.secret_storage as secret_storage
from core.database import (
    Base,
    CloudCodingConnection,
    CloudCodingTask,
    CloudCodingTaskEvent,
    utcnow_naive,
)

GOOD_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def _spec(**overrides):
    data = dict(
        id="a" * 32,
        owner="admin",
        title="Fix the login bug",
        prompt="Fix the login bug and add a regression test.",
        repository="nur12islam/odysseus",
        base_branch="dev",
        branch_name="odysseus/cloud-aaaaaaaa",
        max_steps=12,
    )
    data.update(overrides)
    return cc.CodingTaskSpec(**data)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def test_normalize_repository_accepts_owner_repo():
    assert cc.normalize_repository(" nur12islam/odysseus ") == "nur12islam/odysseus"
    assert cc.normalize_repository("nur12islam/odysseus.git") == "nur12islam/odysseus"
    assert cc.normalize_repository("my-org/.github") == "my-org/.github"
    assert cc.normalize_repository("a_b/c.d-e") == "a_b/c.d-e"


@pytest.mark.parametrize("bad", [
    "", "   ", "nur12islam", "a/b/c", "https://github.com/a/b", "git@github.com:a/b",
    "a/../b", "a/b c", "a/b/", "-bad/repo", "owner/repo..x", "owner/..", "owner/.",
    "owner/no\tpe",
])
def test_normalize_repository_rejects_invalid(bad):
    with pytest.raises(ValueError):
        cc.normalize_repository(bad)


def test_normalize_branch_name_accepts_and_strips_prefix():
    assert cc.normalize_branch_name("dev") == "dev"
    assert cc.normalize_branch_name("feature/foo-bar") == "feature/foo-bar"
    assert cc.normalize_branch_name("refs/heads/release/v1.2") == "release/v1.2"
    assert cc.normalize_branch_name("  odysseus/cloud-abc123_1  ") == "odysseus/cloud-abc123_1"


@pytest.mark.parametrize("bad", [
    "", "   ", "-x", "a//b", "a/../b", "/a", "a/", "a b", "a.lock", "x/.hidden",
    "a@{b", "a~b", "a^b", "a?b", "a*b", "a[b", "a\\b", "a:b", "a..b", "@", "HEAD",
    "x" * 201, "a/b.", "x/a.lock",
])
def test_normalize_branch_name_rejects_invalid(bad):
    with pytest.raises(ValueError):
        cc.normalize_branch_name(bad)


def test_normalize_github_token():
    assert cc.normalize_github_token(f"  {GOOD_TOKEN}  ") == GOOD_TOKEN
    assert cc.normalize_github_token("github_pat_" + "a" * 30) .startswith("github_pat_")
    for bad in ("", "short", "ghp_1234", GOOD_TOKEN + "\nnext", GOOD_TOKEN + " extra", "ghp_" + "x" * 600):
        with pytest.raises(ValueError):
            cc.normalize_github_token(bad)


def test_prompt_title_and_steps_validation():
    assert cc.normalize_prompt("  do the thing  ") == "do the thing"
    with pytest.raises(ValueError):
        cc.normalize_prompt("   ")
    with pytest.raises(ValueError):
        cc.normalize_prompt("x" * (cc.MAX_PROMPT_CHARS + 1))

    assert cc.normalize_title(None, prompt="# Fix the bug\n\nMore details") == "Fix the bug"
    assert cc.normalize_title("", prompt="- Add tests") == "Add tests"
    assert cc.normalize_title("  My   task  ") == "My task"
    assert len(cc.normalize_title("x" * 500)) == cc.MAX_TITLE_CHARS
    with pytest.raises(ValueError):
        cc.normalize_title(None, prompt=None)
    with pytest.raises(ValueError):
        cc.normalize_title("   ", prompt="   ")

    assert cc.normalize_max_steps(None) == cc.DEFAULT_MAX_STEPS
    assert cc.normalize_max_steps("5") == 5
    assert cc.normalize_max_steps(60) == 60
    for bad in (0, -1, 61, True, "abc", 2.5):
        with pytest.raises(ValueError):
            cc.normalize_max_steps(bad)


def test_redact_text_scrubs_tokens_headers_and_credentials():
    basic = base64.b64encode(f"x-access-token:{GOOD_TOKEN}".encode()).decode()
    raw = (
        f"fatal: Authorization: basic {basic} token={GOOD_TOKEN} "
        "https://user:secretpass@github.com/o/r.git ghp_abcdefgh12345678"
    )
    redacted = cc.redact_text(raw, GOOD_TOKEN)
    assert GOOD_TOKEN not in redacted
    assert basic not in redacted
    assert "user:secretpass" not in redacted
    assert "[REDACTED]" in redacted
    assert "ghp_abcdefgh12345678" not in redacted
    # Without the explicit token, PAT-shaped strings are still scrubbed.
    assert cc.redact_text(f"x {GOOD_TOKEN}") == "x gh*_REDACTED"


def test_connection_status_never_exposes_token(monkeypatch):
    conn = SimpleNamespace(repository="o/r", base_branch="dev", github_login="octo", token=GOOD_TOKEN)
    status = cc.connection_status(conn)
    assert status["configured"] is True
    assert status["has_token"] is True
    assert status["token_source"] == "stored"
    assert GOOD_TOKEN not in json.dumps(status)
    assert "token" not in status

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    status_none = cc.connection_status(None)
    assert status_none["has_token"] is False
    assert status_none["token_source"] == "none"
    assert status_none["configured"] is False

    monkeypatch.setenv("GITHUB_TOKEN", GOOD_TOKEN)
    status_env = cc.connection_status(SimpleNamespace(repository="o/r", base_branch="dev",
                                                      github_login=None, token=None))
    assert status_env["token_source"] == "env"
    assert status_env["has_token"] is True
    assert status_env["env_token_available"] is True
    assert GOOD_TOKEN not in json.dumps(status_env)


def test_resolve_github_token_prefers_stored_over_env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "E" * 36)
    stored_conn = SimpleNamespace(token=GOOD_TOKEN)
    assert cc.resolve_github_token(stored_conn) == (GOOD_TOKEN, "stored")
    assert cc.resolve_github_token(None) == ("ghp_" + "E" * 36, "env")
    # Invalid stored token is ignored (falls back to env).
    assert cc.resolve_github_token(SimpleNamespace(token="short")) == ("ghp_" + "E" * 36, "env")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert cc.resolve_github_token(None) == ("", "none")


# ---------------------------------------------------------------------------
# Git env / commands
# ---------------------------------------------------------------------------

def test_build_git_env_uses_per_subprocess_headers():
    basic = base64.b64encode(f"x-access-token:{GOOD_TOKEN}".encode()).decode()
    env = cc.build_git_env(
        GOOD_TOKEN,
        base_env={"PATH": "/usr/bin", "GIT_ASKPASS": "askpass", "SSH_ASKPASS": "ssh-askpass"},
    )
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert env["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: basic {basic}"
    assert env["GIT_CONFIG_KEY_1"] == "credential.helper"
    assert env["GIT_CONFIG_VALUE_1"] == ""
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert "GIT_ASKPASS" not in env
    assert "SSH_ASKPASS" not in env
    # The raw token never appears in the environment; only the basic header does.
    assert GOOD_TOKEN not in " ".join(env.values())


def test_build_clone_url_is_clean_https():
    url = cc.build_clone_url("nur12islam/odysseus")
    assert url == "https://github.com/nur12islam/odysseus.git"
    assert "@" not in url and "token" not in url.lower()
    with pytest.raises(ValueError):
        cc.build_clone_url("bad")


class _FakeProc:
    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self.killed = False
        self._hang = False

    async def communicate(self):
        if self._hang:
            await asyncio.sleep(60)
        return self.stdout, self.stderr

    def kill(self):
        self.killed = True

    async def wait(self):
        return self.returncode


async def test_clone_repository_passes_clean_url_and_env_auth(monkeypatch, tmp_path):
    captured = {}
    proc = _FakeProc(stdout=b"cloned\n")

    async def fake_exec(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return proc

    monkeypatch.setattr(cc.asyncio, "create_subprocess_exec", fake_exec)
    dest = tmp_path / "coding-workspaces" / "task123"
    await cc.clone_repository("nur12islam/odysseus", "dev", dest, GOOD_TOKEN)

    args = list(captured["args"])
    assert args[0] == "git" and args[1] == "clone"
    assert "--depth" in args and "1" in args
    assert "--branch" in args and "dev" in args
    assert "https://github.com/nur12islam/odysseus.git" in args
    assert GOOD_TOKEN not in " ".join(args)
    assert captured["kwargs"]["cwd"] == str(dest.parent)
    env = captured["kwargs"]["env"]
    basic = base64.b64encode(f"x-access-token:{GOOD_TOKEN}".encode()).decode()
    assert env["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: basic {basic}"
    assert env["GIT_CONFIG_COUNT"] == "2"


async def test_run_git_failure_redacts_token(monkeypatch, tmp_path):
    basic = base64.b64encode(f"x-access-token:{GOOD_TOKEN}".encode()).decode()
    proc = _FakeProc(
        stderr=f"remote: Authorization: basic {basic} token {GOOD_TOKEN}\nfatal: nope".encode(),
        returncode=128,
    )

    async def fake_exec(*args, **kwargs):
        return proc

    monkeypatch.setattr(cc.asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(cc.GitCommandError) as excinfo:
        await cc.run_git(["push", "origin", "HEAD:refs/heads/odysseus/cloud-x"],
                         cwd=tmp_path, token=GOOD_TOKEN)
    message = str(excinfo.value)
    assert GOOD_TOKEN not in message
    assert basic not in message
    assert "git push failed (exit 128)" in message
    assert "[REDACTED]" in message


async def test_run_git_timeout_kills_process(monkeypatch, tmp_path):
    proc = _FakeProc()
    proc._hang = True

    async def fake_exec(*args, **kwargs):
        return proc

    monkeypatch.setattr(cc.asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(cc.GitCommandError) as excinfo:
        await cc.run_git(["fetch"], cwd=tmp_path, timeout=0.01)
    assert "timed out" in str(excinfo.value)
    assert proc.killed is True


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
async def test_stage_and_commit_real_git(tmp_path):
    ws = tmp_path / "repo"
    ws.mkdir()

    def git(*args):
        return subprocess.run(["git", *args], cwd=ws, check=True, capture_output=True, text=True)

    git("init", "-q")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "init", "-q")

    assert await cc.stage_and_commit(ws, "nothing") is None

    (ws / "hello.txt").write_text("hello\n", encoding="utf-8")
    (ws / "sub").mkdir()
    (ws / "sub" / "new.py").write_text("print('hi')\n", encoding="utf-8")
    first = await cc.stage_and_commit(ws, "Add greeting\n\nBody line")
    assert first is not None
    assert len(first["sha"]) == 40
    assert sorted(first["files"]) == ["hello.txt", "sub/new.py"]

    again = await cc.stage_and_commit(ws, "no-op")
    assert again is None
    # Identity must not have been written to local git config by our helper.
    cfg = subprocess.run(["git", "config", "--local", "--list"], cwd=ws, capture_output=True, text=True)
    assert "odysseus" not in cfg.stdout.lower()


def test_workspace_path_confinement(tmp_path, monkeypatch):
    root = (tmp_path / "coding-workspaces").resolve()
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cc, "workspaces_root", lambda: root)

    ws = cc.task_workspace_path("task_ABC-123")
    assert ws == root / "task_ABC-123"
    for bad in ("", "../escape", "a/b", "a\\b", ".", "..", "x" * 65):
        with pytest.raises(ValueError):
            cc.task_workspace_path(bad)

    ws.mkdir()
    (ws / "file.txt").write_text("x", encoding="utf-8")
    cc.remove_workspace("task_ABC-123")
    assert not ws.exists()


def test_pr_and_commit_text_builders():
    spec = _spec()
    assert cc.build_pr_title("  Fix   login  ") == "Fix login"
    commit_msg = cc.build_commit_message(spec)
    assert commit_msg.startswith("Fix the login bug\n")
    assert spec.id in commit_msg

    body = cc.build_pr_body(
        spec=spec,
        result_text="Changed the login flow and ran `pytest`.",
        changed_files=["src/login.py", "tests/test_login.py"],
        commit_sha="abcdef1234567890abcdef1234567890abcdef12",
        model="glm-5.3-flash",
        rounds=3,
        tool_calls=7,
        notes="Agent stopped at the round limit.",
    )
    assert "## Summary" in body
    assert "Changed the login flow" in body
    assert "> Fix the login bug and add a regression test." in body
    assert "- `src/login.py`" in body and "- `tests/test_login.py`" in body
    assert spec.id in body
    assert "glm-5.3-flash" in body
    assert "Agent rounds: 3" in body and "Tool calls: 7" in body
    assert "Base branch: `dev`" in body and "Head branch: `odysseus/cloud-aaaaaaaa`" in body
    assert "Agent stopped at the round limit." in body
    assert "Generated by Odysseus Cloud Coding" in body

    body_many = cc.build_pr_body(
        spec=spec, result_text="", changed_files=[f"f{i}.py" for i in range(105)],
        commit_sha="", model=None, rounds=0, tool_calls=0,
    )
    assert "and 5 more file(s)" in body_many
    assert "did not provide a written summary" in body_many


# ---------------------------------------------------------------------------
# Coding agent runner
# ---------------------------------------------------------------------------

def test_iter_sse_events_handles_event_and_data_lines():
    chunk = (
        'event: error\ndata: {"error": "boom"}\n\n'
        'data: {"type": "agent_step", "round": 2}\n\n'
        'data: [DONE]\n\n'
    )
    events = list(cc.iter_sse_events(chunk))
    assert events == [
        ("error", '{"error": "boom"}'),
        (None, '{"type": "agent_step", "round": 2}'),
        (None, "[DONE]"),
    ]


async def test_run_coding_agent_streams_and_restricts_tools(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cc, "resolve_agent_candidates",
        lambda owner=None: [
            ("https://llm.test/v1", "primary-model", {"Authorization": "Bearer x"}),
            ("https://backup.test/v1", "backup-model", {}),
        ],
    )
    captured = {}

    async def fake_stream(**kwargs):
        captured.update(kwargs)
        yield 'data: {"type": "agent_step", "round": 1}\n\n'
        yield 'data: {"type": "tool_start", "tool": "bash", "command": "pytest -q", "round": 1}\n\n'
        yield 'data: {"type": "tool_output", "tool": "bash", "output": "3 passed", "exit_code": 0, "round": 1}\n\n'
        yield 'data: {"delta": "hidden thoughts", "thinking": true}\n\n'
        yield 'data: {"delta": "All done. "}\n\n'
        yield 'data: {"delta": "3 tests pass."}\n\n'
        yield 'data: {"type": "rounds_exhausted", "rounds": 12}\n\n'
        yield 'data: {"type": "metrics", "data": {"ignored": true}}\n\n'
        yield 'data: [DONE]\n\n'

    monkeypatch.setattr(cc, "_stream_agent_events", fake_stream)
    recorded = []
    result = await cc.run_coding_agent(
        _spec(), tmp_path,
        lambda event_type, data: recorded.append((event_type, data)),
    )

    assert result.text == "All done. 3 tests pass."
    assert result.model == "primary-model"
    assert result.tool_calls == 1
    assert result.rounds == 12
    assert result.rounds_exhausted is True
    assert result.stream_errors == []

    # Endpoint / fallback / workspace arguments.
    assert captured["endpoint_url"] == "https://llm.test/v1"
    assert captured["model"] == "primary-model"
    assert captured["headers"] == {"Authorization": "Bearer x"}
    assert captured["fallbacks"] == [("https://backup.test/v1", "backup-model", {})]
    assert captured["max_rounds"] == 12
    assert captured["session_id"] == f"cloud-coding-{_spec().id}"
    assert captured["owner"] == "admin"
    assert captured["workspace"] == str(tmp_path)

    # Strict code-tool allowlist + MCP disabled.
    assert set(captured["relevant_tools"]) == set(cc.CLOUD_CODING_ALLOWED_TOOLS)
    disabled = set(captured["disabled_tools"])
    assert disabled == set(captured["tool_policy"].disabled_tools)
    assert not (disabled & set(cc.CLOUD_CODING_ALLOWED_TOOLS))
    for blocked in ("python", "web_search", "web_fetch", "manage_tasks", "manage_memory",
                    "manage_settings", "create_document", "ask_user", "update_plan"):
        assert blocked in disabled, blocked
    assert captured["tool_policy"].disable_mcp is True
    assert captured["tool_policy"].blocks("web_search") is True
    assert captured["tool_policy"].blocks("bash") is False

    # Messages carry the coding system prompt and task prompt.
    messages = captured["messages"]
    assert messages[0]["role"] == "system"
    assert "Odysseus Cloud Coding" in messages[0]["content"]
    assert messages[1] == {"role": "user", "content": _spec().prompt}

    # Round/tool events are forwarded (thinking and metrics are not text).
    types = [etype for etype, _ in recorded]
    assert types == ["agent_step", "tool_start", "tool_output", "notice"]
    assert recorded[1][1]["tool"] == "bash"
    assert recorded[1][1]["command"] == "pytest -q"
    assert recorded[2][1]["output"] == "3 passed"
    assert recorded[2][1]["exit_code"] == 0
    assert recorded[3][1]["kind"] == "rounds_exhausted"


async def test_run_coding_agent_requires_endpoint(monkeypatch, tmp_path):
    monkeypatch.setattr(cc, "resolve_agent_candidates", lambda owner=None: [])
    with pytest.raises(cc.CloudCodingError) as excinfo:
        await cc.run_coding_agent(_spec(), tmp_path, lambda *a: None)
    assert "No LLM endpoint is configured" in str(excinfo.value)


async def test_run_coding_agent_collects_stream_errors(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cc, "resolve_agent_candidates",
        lambda owner=None: [("https://llm.test/v1", "m", {})],
    )

    async def fake_stream(**kwargs):
        yield 'event: error\ndata: {"error": "upstream exploded", "status": 502}\n\n'
        yield 'data: {"delta": "\\n\\n*[Stream error: fallback died]*"}\n\n'

    monkeypatch.setattr(cc, "_stream_agent_events", fake_stream)
    recorded = []
    result = await cc.run_coding_agent(_spec(), tmp_path, lambda t, d: recorded.append((t, d)))
    assert result.text == ""
    assert result.stream_errors == ["upstream exploded", "fallback died"]
    assert [t for t, _ in recorded] == ["error", "error"]


# ---------------------------------------------------------------------------
# Background worker
# ---------------------------------------------------------------------------

@pytest.fixture
def db_env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'cloud.db'}",
        connect_args={"check_same_thread": False},
    )
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    root = (tmp_path / "coding-workspaces").resolve()
    root.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(cc, "SessionLocal", Session)
    monkeypatch.setattr(cc, "workspaces_root", lambda: root)
    monkeypatch.setattr(cc, "keep_workspaces_enabled", lambda: False)
    # Keep token encryption local/offline in tests while still exercising
    # EncryptedText round-tripping.
    monkeypatch.setattr(secret_storage, "encrypt",
                        lambda s: s if not s else "enc:" + s[::-1])
    monkeypatch.setattr(secret_storage, "decrypt",
                        lambda s: s[4:][::-1] if isinstance(s, str) and s.startswith("enc:") else s)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return SimpleNamespace(Session=Session, engine=engine, tmp_path=tmp_path, root=root)


def _seed_task(env, *, task_id="task_" + "a" * 27, owner="admin", token=GOOD_TOKEN,
               repository="nur12islam/odysseus", base_branch="dev",
               branch_name="odysseus/cloud-aaaaaaaa", status="queued",
               prompt="Fix the login bug.", title="Fix login bug", max_steps=10,
               created_at=None):
    db = env.Session()
    try:
        conn = db.query(CloudCodingConnection).filter(CloudCodingConnection.owner == owner).first()
        if conn is None:
            conn = CloudCodingConnection(
                id="conn_" + (owner or "single"),
                owner=owner,
                repository=repository,
                base_branch=base_branch,
                github_login="octo",
                token=token,
            )
            db.add(conn)
        task = CloudCodingTask(
            id=task_id,
            owner=owner,
            title=title,
            prompt=prompt,
            repository=repository,
            base_branch=base_branch,
            branch_name=branch_name,
            status=status,
            max_steps=max_steps,
            created_at=created_at,
            started_at=utcnow_naive() if status == "running" else None,
        )
        db.add(task)
        db.commit()
        return task_id
    finally:
        db.close()


def _install_fake_agent(env, monkeypatch, *, text="Implemented the request.", chunks=None,
                        candidates=None):
    monkeypatch.setattr(
        cc, "resolve_agent_candidates",
        lambda owner=None: candidates or [("https://llm.test/v1", "glm-5.3-flash", {"Authorization": "Bearer x"})],
    )

    async def fake_stream(**kwargs):
        if chunks is not None:
            for chunk in chunks:
                yield chunk
            return
        yield 'data: {"type": "agent_step", "round": 1}\n\n'
        yield f'data: {json.dumps({"delta": text})}\n\n'
        yield 'data: [DONE]\n\n'

    monkeypatch.setattr(cc, "_stream_agent_events", fake_stream)


async def test_worker_full_flow_success_and_cleanup(db_env, monkeypatch):
    created = utcnow_naive()
    tid = _seed_task(db_env, status="running", created_at=created)
    calls = {}

    async def fake_clone(repo, branch, dest, token):
        calls["clone"] = (repo, branch, Path(dest), token)
        Path(dest).mkdir(parents=True, exist_ok=True)
        (Path(dest) / "hello.txt").write_text("hi\n", encoding="utf-8")

    async def fake_stage(workspace, message):
        calls["commit"] = (Path(workspace), message)
        return {"sha": "deadbeef" * 5, "files": ["hello.txt", "src/app.py"]}

    async def fake_push(workspace, branch, token):
        calls["push"] = (Path(workspace), branch, token)

    async def fake_pr(token, repository, *, title, head, base, body):
        calls["pr"] = dict(token=token, repository=repository, title=title,
                           head=head, base=base, body=body)
        return {"html_url": "https://github.com/nur12islam/odysseus/pull/12", "number": 12}

    monkeypatch.setattr(cc, "clone_repository", fake_clone)
    monkeypatch.setattr(cc, "stage_and_commit", fake_stage)
    monkeypatch.setattr(cc, "push_branch", fake_push)
    monkeypatch.setattr(cc, "create_pull_request", fake_pr)
    _install_fake_agent(db_env, monkeypatch, chunks=[
        'data: {"type": "agent_step", "round": 1}\n\n',
        'data: {"type": "tool_start", "tool": "read_file", "command": "read_file hello.txt", "round": 1}\n\n',
        'data: {"delta": "thinking", "thinking": true}\n\n',
        'data: {"delta": "Implemented and tested."}\n\n',
        'data: {"type": "tool_output", "tool": "read_file", "output": "hi", "exit_code": 0}\n\n',
        'data: [DONE]\n\n',
    ])

    worker = cc.CloudCodingWorker()
    await worker._run_task(tid)

    workspace = calls["clone"][2]
    assert calls["clone"][0:2] == ("nur12islam/odysseus", "dev")
    assert calls["clone"][3] == GOOD_TOKEN
    assert calls["commit"][0] == workspace
    assert calls["commit"][1].startswith("Fix login bug\n")
    assert calls["push"] == (workspace, "odysseus/cloud-aaaaaaaa", GOOD_TOKEN)
    assert calls["pr"]["token"] == GOOD_TOKEN
    assert calls["pr"]["repository"] == "nur12islam/odysseus"
    assert calls["pr"]["title"] == "Fix login bug"
    assert calls["pr"]["head"] == "odysseus/cloud-aaaaaaaa"
    assert calls["pr"]["base"] == "dev"
    body = calls["pr"]["body"]
    assert "Implemented and tested." in body
    assert tid in body
    assert "- `hello.txt`" in body and "- `src/app.py`" in body
    assert not workspace.exists()  # cleaned up by default

    db = db_env.Session()
    try:
        task = db.query(CloudCodingTask).filter(CloudCodingTask.id == tid).one()
        assert task.status == "succeeded"
        assert task.result == "Implemented and tested."
        assert task.model == "glm-5.3-flash"
        assert task.rounds == 1
        assert task.tool_calls == 1
        assert task.pr_url == "https://github.com/nur12islam/odysseus/pull/12"
        assert task.pr_number == 12
        assert task.commit_sha == "deadbeef" * 5
        assert task.changed_files == ["hello.txt", "src/app.py"]
        assert task.error is None
        assert task.started_at is not None and task.finished_at is not None

        events = (
            db.query(CloudCodingTaskEvent)
            .filter(CloudCodingTaskEvent.task_id == tid)
            .order_by(CloudCodingTaskEvent.id.asc())
            .all()
        )
        types = [e.type for e in events]
        assert types.count("tool_start") == 1
        assert types.count("tool_output") == 1
        assert types.count("agent_step") == 1
        assert "error" not in types
        phases = [e.data.get("phase") for e in events if e.type == "phase"]
        assert phases == ["cloning", "agent", "committing", "pushing", "opening_pr"]
        status_events = [e.data for e in events if e.type == "status"]
        assert status_events[-1]["status"] == "succeeded"
        assert status_events[-1]["pr_url"] == "https://github.com/nur12islam/odysseus/pull/12"
        assert status_events[-1]["pr_number"] == 12
        assert status_events[-1]["commit_sha"] == "deadbeef" * 5
        tool_out = next(e for e in events if e.type == "tool_output")
        assert tool_out.data == {"tool": "read_file", "exit_code": 0, "output": "hi", "round": 0}
        raw_token = db.execute(text("SELECT token FROM cloud_coding_connections")).scalar_one()
        assert raw_token != GOOD_TOKEN and raw_token.startswith("enc:")
        assert GOOD_TOKEN not in raw_token
    finally:
        db.close()


async def test_worker_no_file_changes_fails_without_pr(db_env, monkeypatch):
    tid = _seed_task(db_env, status="running")
    calls = {"push": 0, "pr": 0}

    async def fake_clone(repo, branch, dest, token):
        Path(dest).mkdir(parents=True, exist_ok=True)

    async def fake_stage(workspace, message):
        return None

    async def fail_push(*args, **kwargs):
        calls["push"] += 1

    async def fail_pr(*args, **kwargs):
        calls["pr"] += 1

    monkeypatch.setattr(cc, "clone_repository", fake_clone)
    monkeypatch.setattr(cc, "stage_and_commit", fake_stage)
    monkeypatch.setattr(cc, "push_branch", fail_push)
    monkeypatch.setattr(cc, "create_pull_request", fail_pr)
    _install_fake_agent(db_env, monkeypatch, text="I could not complete the task.")

    worker = cc.CloudCodingWorker()
    await worker._run_task(tid)

    assert calls == {"push": 0, "pr": 0}
    assert not cc.task_workspace_path(tid).exists()
    db = db_env.Session()
    try:
        task = db.query(CloudCodingTask).filter(CloudCodingTask.id == tid).one()
        assert task.status == "failed"
        assert task.error == "Agent made no file changes; no pull request created."
        assert task.result == "I could not complete the task."
        assert task.pr_url is None and task.commit_sha is None
        events = (
            db.query(CloudCodingTaskEvent)
            .filter(CloudCodingTaskEvent.task_id == tid)
            .order_by(CloudCodingTaskEvent.id.asc())
            .all()
        )
        error_events = [e for e in events if e.type == "error"]
        assert error_events and error_events[-1].data["message"] == (
            "Agent made no file changes; no pull request created."
        )
        assert events[-1].type == "status" and events[-1].data["status"] == "failed"
    finally:
        db.close()


async def test_worker_push_failure_redacts_token(db_env, monkeypatch):
    tid = _seed_task(db_env, status="running")
    basic = base64.b64encode(f"x-access-token:{GOOD_TOKEN}".encode()).decode()
    calls = {"pr": 0}

    async def fake_clone(repo, branch, dest, token):
        Path(dest).mkdir(parents=True, exist_ok=True)

    async def fake_stage(workspace, message):
        return {"sha": "a" * 40, "files": ["x.txt"]}

    async def fake_push(workspace, branch, token):
        raise cc.GitCommandError(
            f"git push failed (exit 128): Authorization: basic {basic} token {GOOD_TOKEN}",
            token=token,
        )

    async def fail_pr(*args, **kwargs):
        calls["pr"] += 1

    monkeypatch.setattr(cc, "clone_repository", fake_clone)
    monkeypatch.setattr(cc, "stage_and_commit", fake_stage)
    monkeypatch.setattr(cc, "push_branch", fake_push)
    monkeypatch.setattr(cc, "create_pull_request", fail_pr)
    _install_fake_agent(db_env, monkeypatch, text="Did work")

    worker = cc.CloudCodingWorker()
    await worker._run_task(tid)

    assert calls["pr"] == 0
    assert not cc.task_workspace_path(tid).exists()
    db = db_env.Session()
    try:
        task = db.query(CloudCodingTask).filter(CloudCodingTask.id == tid).one()
        assert task.status == "failed"
        assert task.pr_url is None
        assert GOOD_TOKEN not in task.error
        assert basic not in task.error
        assert "[REDACTED]" in task.error
        assert "git push failed" in task.error
        # The partial result/summary is still preserved for the UI.
        assert task.result == "Did work"
        events = db.query(CloudCodingTaskEvent).filter_by(task_id=tid).all()
        error_event = next(e for e in events if e.type == "error")
        assert GOOD_TOKEN not in error_event.data["message"]
    finally:
        db.close()


async def test_worker_missing_token_fails_before_clone(db_env, monkeypatch):
    tid = _seed_task(db_env, status="running", token=None)
    called = {"clone": 0}

    async def fail_clone(*args, **kwargs):
        called["clone"] += 1

    monkeypatch.setattr(cc, "clone_repository", fail_clone)
    worker = cc.CloudCodingWorker()
    await worker._run_task(tid)

    assert called["clone"] == 0
    db = db_env.Session()
    try:
        task = db.query(CloudCodingTask).filter(CloudCodingTask.id == tid).one()
        assert task.status == "failed"
        assert "No GitHub token is configured" in task.error
    finally:
        db.close()


async def test_worker_keep_workspaces_env_retains_directory(db_env, monkeypatch):
    tid = _seed_task(db_env, status="running")
    monkeypatch.setattr(cc, "keep_workspaces_enabled", lambda: True)

    async def fake_clone(repo, branch, dest, token):
        Path(dest).mkdir(parents=True, exist_ok=True)
        (Path(dest) / "keep.txt").write_text("keep", encoding="utf-8")

    async def fake_stage(workspace, message):
        return {"sha": "b" * 40, "files": ["keep.txt"]}

    async def fake_push(*args, **kwargs):
        return None

    async def fake_pr(*args, **kwargs):
        return {"html_url": "https://github.com/nur12islam/odysseus/pull/5", "number": 5}

    monkeypatch.setattr(cc, "clone_repository", fake_clone)
    monkeypatch.setattr(cc, "stage_and_commit", fake_stage)
    monkeypatch.setattr(cc, "push_branch", fake_push)
    monkeypatch.setattr(cc, "create_pull_request", fake_pr)
    _install_fake_agent(db_env, monkeypatch, text="Kept workspace")

    worker = cc.CloudCodingWorker()
    await worker._run_task(tid)

    ws = cc.task_workspace_path(tid)
    assert ws.exists() and (ws / "keep.txt").read_text(encoding="utf-8") == "keep"
    db = db_env.Session()
    try:
        task = db.query(CloudCodingTask).filter(CloudCodingTask.id == tid).one()
        assert task.status == "succeeded"
        events = db.query(CloudCodingTaskEvent).filter_by(task_id=tid).all()
        assert any(e.type == "notice" and e.data.get("kind") == "workspace_kept" for e in events)
    finally:
        db.close()


def test_abort_stale_cloud_coding_tasks(db_env):
    _seed_task(db_env, task_id="q" * 32, status="queued", created_at=utcnow_naive())
    _seed_task(db_env, task_id="r" * 32, status="running", created_at=utcnow_naive())
    _seed_task(db_env, task_id="s" * 32, status="succeeded", created_at=utcnow_naive())

    aborted = cc.abort_stale_cloud_coding_tasks()
    assert aborted == 2

    db = db_env.Session()
    try:
        q = db.query(CloudCodingTask).filter_by(id="q" * 32).one()
        r = db.query(CloudCodingTask).filter_by(id="r" * 32).one()
        s = db.query(CloudCodingTask).filter_by(id="s" * 32).one()
        assert q.status == "aborted" and "queued" in q.error and q.finished_at is not None
        assert r.status == "aborted" and "running" in r.error and r.finished_at is not None
        assert s.status == "succeeded" and s.error is None
        for tid in ("q" * 32, "r" * 32):
            events = db.query(CloudCodingTaskEvent).filter_by(task_id=tid).all()
            assert len(events) == 1 and events[0].data["status"] == "aborted"
        assert db.query(CloudCodingTaskEvent).filter_by(task_id="s" * 32).count() == 0
    finally:
        db.close()


async def test_worker_start_processes_queue_in_order_and_stops(db_env, monkeypatch):
    order = []

    async def fake_clone(repo, branch, dest, token):
        order.append(str(dest).replace("\\", "/").rsplit("/", 1)[-1])
        Path(dest).mkdir(parents=True, exist_ok=True)

    async def fake_stage(workspace, message):
        return {"sha": "c" * 40, "files": ["a.txt"]}

    async def fake_push(*args, **kwargs):
        return None

    async def fake_pr(token, repository, *, title, head, base, body):
        num = 20 + len(order)
        return {"html_url": f"https://github.com/nur12islam/odysseus/pull/{num}", "number": num}

    monkeypatch.setattr(cc, "clone_repository", fake_clone)
    monkeypatch.setattr(cc, "stage_and_commit", fake_stage)
    monkeypatch.setattr(cc, "push_branch", fake_push)
    monkeypatch.setattr(cc, "create_pull_request", fake_pr)
    _install_fake_agent(db_env, monkeypatch, text="done")

    worker = cc.CloudCodingWorker()
    await worker.start()
    try:
        now = utcnow_naive()
        _seed_task(db_env, task_id="1" * 32, status="queued",
                   created_at=now - timedelta(seconds=10),
                   branch_name="odysseus/cloud-11111111")
        _seed_task(db_env, task_id="2" * 32, status="queued",
                   created_at=now - timedelta(seconds=5),
                   branch_name="odysseus/cloud-22222222")
        worker.notify()
        deadline = asyncio.get_running_loop().time() + 5.0
        while True:
            db = db_env.Session()
            try:
                statuses = [
                    t.status for t in db.query(CloudCodingTask)
                    .filter(CloudCodingTask.id.in_(("1" * 32, "2" * 32)))
                    .order_by(CloudCodingTask.id.asc()).all()
                ]
            finally:
                db.close()
            if statuses == ["succeeded", "succeeded"]:
                break
            assert asyncio.get_running_loop().time() < deadline, statuses
            await asyncio.sleep(0.02)
        assert order == ["1" * 32, "2" * 32]
    finally:
        await worker.stop()
    assert worker.running is False


async def test_worker_cancel_active_task_keeps_cancelled_and_cleans_workspace(db_env, monkeypatch):
    tid = "task_" + "a" * 27
    started = asyncio.Event()
    never = asyncio.Event()

    async def fake_clone(repo, branch, dest, token):
        Path(dest).mkdir(parents=True, exist_ok=True)
        (Path(dest) / "partial.txt").write_text("x", encoding="utf-8")

    async def slow_agent(spec, workspace, on_event, *, token=None):
        started.set()
        await never.wait()
        return cc.AgentRunResult(text="never")

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("commit/push/PR must not run after cancellation")

    monkeypatch.setattr(cc, "clone_repository", fake_clone)
    monkeypatch.setattr(cc, "run_coding_agent", slow_agent)
    monkeypatch.setattr(cc, "stage_and_commit", fail_if_called)
    monkeypatch.setattr(cc, "push_branch", fail_if_called)
    monkeypatch.setattr(cc, "create_pull_request", fail_if_called)

    worker = cc.CloudCodingWorker()
    await worker.start()
    try:
        _seed_task(db_env, task_id=tid, status="queued")
        worker.notify()
        await asyncio.wait_for(started.wait(), timeout=5.0)
        ws = cc.task_workspace_path(tid)
        assert ws.exists()
        db = db_env.Session()
        try:
            task = db.query(CloudCodingTask).filter(CloudCodingTask.id == tid).one()
            assert task.status == "running"
            task.status = "cancelled"
            task.error = "Cancelled by user"
            task.finished_at = utcnow_naive()
            db.commit()
        finally:
            db.close()
        assert worker.cancel(tid) is True
        deadline = asyncio.get_running_loop().time() + 5.0
        while worker._active is not None:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.02)
        assert not ws.exists()
    finally:
        await worker.stop()

    db = db_env.Session()
    try:
        task = db.query(CloudCodingTask).filter(CloudCodingTask.id == tid).one()
        assert task.status == "cancelled"
        assert task.error == "Cancelled by user"
        assert task.pr_url is None
    finally:
        db.close()


# ---------------------------------------------------------------------------
# GitHub REST API helpers (mocked httpx client)
# ---------------------------------------------------------------------------

class _FakeResponse:
    def __init__(self, status_code=200, payload=None, *, json_error=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error
        self.text = text

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._payload


class _FakeGitHubClient:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def request(self, method, url, headers=None, json=None):
        self.calls.append({
            "method": method, "url": url, "headers": headers or {}, "json": json,
        })
        handler = self.routes.get((method.upper(), url))
        if handler is None:
            return _FakeResponse(404, {"message": "Not Found"})
        if isinstance(handler, Exception):
            raise handler
        if callable(handler):
            return handler()
        return handler


def _install_github(monkeypatch, routes):
    client = _FakeGitHubClient(routes)
    monkeypatch.setattr(cc.httpx, "AsyncClient", client)
    return client


def _repo_url(repo="nur12islam/odysseus"):
    return f"https://api.github.com/repos/{repo}"


async def test_verify_github_connection_happy_path_and_headers(monkeypatch):
    routes = {
        ("GET", "https://api.github.com/user"): _FakeResponse(200, {"login": "octo"}),
        ("GET", _repo_url()): _FakeResponse(200, {
            "full_name": "Nur12Islam/Odysseus",
            "permissions": {"push": True, "pull": True},
            "archived": False,
            "private": True,
            "default_branch": "master",
        }),
        ("GET", _repo_url() + "/branches/dev"): _FakeResponse(
            200, {"commit": {"sha": "abc123"}}
        ),
    }
    client = _install_github(monkeypatch, routes)
    info = await cc.verify_github_connection(GOOD_TOKEN, " nur12islam/odysseus ", "dev")

    assert info == {
        "login": "octo",
        "repository": "Nur12Islam/Odysseus",
        "default_branch": "master",
        "private": True,
        "base_branch": "dev",
        "branch_sha": "abc123",
    }
    assert [c["url"] for c in client.calls] == [
        "https://api.github.com/user",
        _repo_url(),
        _repo_url() + "/branches/dev",
    ]
    for call in client.calls:
        assert call["method"] == "GET"
        headers = call["headers"]
        assert headers["Authorization"] == f"Bearer {GOOD_TOKEN}"
        assert headers["Accept"] == "application/vnd.github+json"
        assert headers["X-GitHub-Api-Version"] == "2022-11-28"
        assert headers["User-Agent"] == "Odysseus-CloudCoding"
        # Token travels only in the Authorization header, never in the URL.
        assert GOOD_TOKEN not in call["url"]


async def test_verify_github_connection_quotes_branch_in_url(monkeypatch):
    branch = "release/v1.2"
    routes = {
        ("GET", "https://api.github.com/user"): _FakeResponse(200, {"login": "octo"}),
        ("GET", _repo_url()): _FakeResponse(200, {"permissions": {"push": True}}),
        ("GET", _repo_url() + "/branches/release%2Fv1.2"): _FakeResponse(
            200, {"commit": {"sha": "def"}}
        ),
    }
    client = _install_github(monkeypatch, routes)
    info = await cc.verify_github_connection(GOOD_TOKEN, "nur12islam/odysseus", branch)
    assert info["base_branch"] == branch
    assert client.calls[-1]["url"].endswith("/branches/release%2Fv1.2")
    assert " " not in client.calls[-1]["url"]
    assert info["repository"] == "nur12islam/odysseus"


async def test_verify_github_connection_requires_push_and_non_archived(monkeypatch):
    base_routes = {
        ("GET", "https://api.github.com/user"): _FakeResponse(200, {"login": "octo"}),
    }
    for repo_payload, expected in (
        ({"permissions": {"push": False}}, "does not have push access"),
        ({"permissions": {}}, "does not have push access"),
        ({}, "does not have push access"),
        ({"archived": True, "permissions": {"push": True}}, "is archived"),
    ):
        routes = dict(base_routes)
        routes[("GET", _repo_url())] = _FakeResponse(200, repo_payload)
        client = _install_github(monkeypatch, routes)
        with pytest.raises(cc.GitHubAPIError) as excinfo:
            await cc.verify_github_connection(GOOD_TOKEN, "nur12islam/odysseus", "dev")
        assert expected in str(excinfo.value)
        # Never probes the branch when repo access is unusable.
        assert not any("/branches/" in c["url"] for c in client.calls)


async def test_github_errors_are_mapped_and_redacted(monkeypatch):
    _install_github(monkeypatch, {
        ("GET", "https://api.github.com/user"): _FakeResponse(
            401, {"message": f"Bad credentials for token {GOOD_TOKEN}"}
        ),
    })
    with pytest.raises(cc.GitHubAPIError) as excinfo:
        await cc.get_authenticated_user(GOOD_TOKEN)
    assert excinfo.value.status_code == 401
    assert GOOD_TOKEN not in str(excinfo.value)
    assert "401 Unauthorized" in str(excinfo.value)

    _install_github(monkeypatch, {
        ("GET", _repo_url()): _FakeResponse(
            404, {"message": f"Not Found: {GOOD_TOKEN}"}
        ),
    })
    with pytest.raises(cc.GitHubAPIError) as excinfo:
        await cc.get_repository(GOOD_TOKEN, "nur12islam/odysseus")
    assert excinfo.value.status_code == 404
    assert "was not found" in str(excinfo.value)
    assert GOOD_TOKEN not in str(excinfo.value)

    _install_github(monkeypatch, {
        ("GET", _repo_url() + "/branches/nope"): _FakeResponse(404, {"message": "nope"}),
    })
    with pytest.raises(cc.GitHubAPIError) as excinfo:
        await cc.get_branch(GOOD_TOKEN, "nur12islam/odysseus", "nope")
    assert excinfo.value.status_code == 404
    assert "Base branch 'nope' was not found" in str(excinfo.value)

    _install_github(monkeypatch, {
        ("GET", _repo_url()): _FakeResponse(500, None, json_error=ValueError("bad json"),
                                             text="oops server exploded"),
    })
    with pytest.raises(cc.GitHubAPIError) as excinfo:
        await cc.get_repository(GOOD_TOKEN, "nur12islam/odysseus")
    assert excinfo.value.status_code == 500
    assert "GitHub API error (500): oops server exploded" in str(excinfo.value)

    leaky_transport = httpx.ConnectError(f"proxy rejected {GOOD_TOKEN}")
    _install_github(monkeypatch, {
        ("GET", _repo_url()): leaky_transport,
    })
    with pytest.raises(cc.GitHubAPIError) as excinfo:
        await cc.get_repository(GOOD_TOKEN, "nur12islam/odysseus")
    assert excinfo.value.status_code is None
    assert "Could not reach GitHub" in str(excinfo.value)
    assert GOOD_TOKEN not in str(excinfo.value)


async def test_github_request_requires_relative_path():
    with pytest.raises(ValueError):
        await cc.github_request("GET", "https://evil.example/user", GOOD_TOKEN)
    with pytest.raises(ValueError):
        await cc.github_request("GET", "repos/x/y", GOOD_TOKEN)


async def test_create_pull_request_posts_expected_payload(monkeypatch):
    url = _repo_url() + "/pulls"
    client = _install_github(monkeypatch, {
        ("POST", url): _FakeResponse(201, {
            "html_url": "https://github.com/nur12islam/odysseus/pull/9",
            "number": 9,
        }),
    })
    pr = await cc.create_pull_request(
        GOOD_TOKEN, "nur12islam/odysseus",
        title="Fix login", head="odysseus/cloud-aaaaaaaa", base="dev",
        body="## Summary\n\nDone",
    )
    assert pr["number"] == 9
    call = client.calls[0]
    assert call["method"] == "POST"
    assert call["json"] == {
        "title": "Fix login",
        "head": "odysseus/cloud-aaaaaaaa",
        "base": "dev",
        "body": "## Summary\n\nDone",
    }
    assert call["headers"]["Authorization"] == f"Bearer {GOOD_TOKEN}"
    assert GOOD_TOKEN not in call["url"]
    assert GOOD_TOKEN not in json.dumps(call["json"])


async def test_create_pull_request_maps_422_and_missing_fields(monkeypatch):
    url = _repo_url() + "/pulls"
    _install_github(monkeypatch, {
        ("POST", url): _FakeResponse(422, {"message": "Validation Failed"}),
    })
    with pytest.raises(cc.GitHubAPIError) as excinfo:
        await cc.create_pull_request(
            GOOD_TOKEN, "nur12islam/odysseus",
            title="t", head="h", base="dev", body="b",
        )
    assert excinfo.value.status_code == 422
    assert "could not open the pull request (422)" in str(excinfo.value)

    _install_github(monkeypatch, {
        ("POST", url): _FakeResponse(201, {"message": "weird"}),
    })
    with pytest.raises(cc.GitHubAPIError) as excinfo:
        await cc.create_pull_request(
            GOOD_TOKEN, "nur12islam/odysseus",
            title="t", head="h", base="dev", body="b",
        )
    assert "no pull request details" in str(excinfo.value)


async def test_agent_loop_hard_denies_non_code_tools_even_on_web_prompt(monkeypatch, tmp_path):
    """The coding agent receives only the code-tool schemas.

    The prompt below deliberately triggers the agent loop's web-intent path,
    which used to re-enable web_search/web_fetch even when disabled. A
    ToolPolicy deny must win so Cloud Coding stays confined to its workspace.
    """
    import src.agent_loop as al

    monkeypatch.setattr(al, "get_setting", lambda key, default=None: default, raising=False)
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    monkeypatch.setattr(al, "estimate_tokens", lambda *a, **k: 10, raising=False)
    monkeypatch.setattr(al, "blocked_tools_for_owner", lambda owner: set(), raising=False)

    sent = []

    async def fake_stream(_candidates, messages, **kwargs):
        sent.append({"messages": messages, "tools": kwargs.get("tools")})
        yield 'data: {"delta": "done"}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(al, "stream_llm_with_fallback", fake_stream, raising=False)

    allowed, blocked, policy = cc.coding_tool_restrictions()
    prompt = "Fix the login bug. Also search the web for current GitHub docs if needed."
    chunks = []

    async def run():
        async for chunk in al.stream_agent_loop(
            "https://api.openai.com/v1",
            "gpt-test",
            [{"role": "system", "content": cc.CLOUD_CODING_SYSTEM_PROMPT},
             {"role": "user", "content": prompt}],
            max_rounds=1,
            relevant_tools=set(allowed),
            disabled_tools=set(blocked),
            tool_policy=policy,
            workspace=str(tmp_path),
        ):
            chunks.append(chunk)

    await run()
    assert sent, "fake LLM stream was not called"
    tools = sent[0]["tools"]
    assert tools, "expected tool schemas for the API model"
    names = {
        (t.get("function") or {}).get("name") or t.get("name")
        for t in tools
    }
    assert names <= set(cc.CLOUD_CODING_ALLOWED_TOOLS)
    assert "bash" in names and "read_file" in names
    for denied in ("web_search", "web_fetch", "python", "ask_user", "update_plan",
                   "manage_memory", "manage_tasks", "manage_settings"):
        assert denied not in names, denied
    system_text = "\n".join(
        str(m.get("content") or "") for m in sent[0]["messages"] if m.get("role") == "system"
    )
    assert "`bash`" in system_text and "`read_file`" in system_text
    assert "`web_search`" not in system_text
