"""Route-level tests for Cloud Coding: admin gate, token handling, owner scope."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import routes.cloud_coding_routes as ccr
import src.cloud_coding as cc
import src.secret_storage as secret_storage
from core.database import (
    Base,
    CloudCodingConnection,
    CloudCodingTask,
    CloudCodingTaskEvent,
)

GOOD_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
ENV_TOKEN = "ghp_" + "E9f8G7h6I5j4K3l2M1n0O9p8Q7r6S5t4U3v2"


def _request(user):
    return SimpleNamespace(state=SimpleNamespace(current_user=user))


def _route(router, path: str, method: str):
    for route in router.routes:
        if getattr(route, "path", "") != path:
            continue
        if method in getattr(route, "methods", set()):
            return route.endpoint
    raise AssertionError(f"{method} {path} route not registered")


@pytest.fixture
def route_env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'cloud_routes.db'}",
        connect_args={"check_same_thread": False},
    )
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(ccr, "SessionLocal", Session)
    monkeypatch.setattr(cc, "SessionLocal", Session)
    monkeypatch.setattr(
        secret_storage, "encrypt",
        lambda s: s if not s else "enc:" + s[::-1],
    )
    monkeypatch.setattr(
        secret_storage, "decrypt",
        lambda s: s[4:][::-1] if isinstance(s, str) and s.startswith("enc:") else s,
    )
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(ccr, "owner_is_admin_or_single_user", lambda owner: True)

    worker = SimpleNamespace(notify=MagicMock(), cancel=MagicMock(return_value=True))
    router = ccr.setup_cloud_coding_routes(worker)
    return SimpleNamespace(
        Session=Session, engine=engine, worker=worker, router=router, tmp_path=tmp_path,
    )


def _seed_connection(env, *, owner, repository="nur12islam/odysseus",
                     base_branch="dev", token=GOOD_TOKEN):
    db = env.Session()
    try:
        conn = CloudCodingConnection(
            id=f"conn-{owner or 'null'}",
            owner=owner,
            repository=repository,
            base_branch=base_branch,
            github_login="octo",
            token=token,
        )
        db.add(conn)
        db.commit()
    finally:
        db.close()


def _seed_task(env, task_id, *, owner, status="queued", branch_name=None,
               prompt="Fix the login bug.", title="Fix login bug",
               repository="nur12islam/odysseus", base_branch="dev"):
    db = env.Session()
    try:
        db.add(CloudCodingTask(
            id=task_id,
            owner=owner,
            title=title,
            prompt=prompt,
            repository=repository,
            base_branch=base_branch,
            branch_name=branch_name or f"odysseus/cloud-{task_id[:8]}",
            status=status,
        ))
        db.commit()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Admin gate
# ---------------------------------------------------------------------------

def test_all_routes_are_admin_only(route_env, monkeypatch):
    monkeypatch.setattr(ccr, "owner_is_admin_or_single_user", lambda owner: False)
    router = route_env.router
    req = _request("regular-user")
    payload = ccr.ConnectionPayload(repository="nur12islam/odysseus")
    task_payload = ccr.TaskCreatePayload(prompt="Do a thing")

    calls = [
        ("get_connection", lambda: _route(router, "/api/cloud-coding/connection", "GET")(request=req)),
        ("put_connection", lambda: asyncio.run(
            _route(router, "/api/cloud-coding/connection", "PUT")(payload=payload, request=req)
        )),
        ("delete_connection", lambda: _route(router, "/api/cloud-coding/connection", "DELETE")(request=req)),
        ("list_tasks", lambda: _route(router, "/api/cloud-coding/tasks", "GET")(request=req, limit=100)),
        ("create_task", lambda: _route(router, "/api/cloud-coding/tasks", "POST")(
            payload=task_payload, request=req
        )),
        ("get_task", lambda: _route(router, "/api/cloud-coding/tasks/{task_id}", "GET")(
            task_id="t1", request=req
        )),
        ("get_events", lambda: _route(router, "/api/cloud-coding/tasks/{task_id}/events", "GET")(
            task_id="t1", request=req, after=0, limit=500
        )),
        ("cancel_task", lambda: _route(router, "/api/cloud-coding/tasks/{task_id}/cancel", "POST")(
            task_id="t1", request=req
        )),
        ("delete_task", lambda: _route(router, "/api/cloud-coding/tasks/{task_id}", "DELETE")(
            task_id="t1", request=req
        )),
    ]
    for name, call in calls:
        with pytest.raises(HTTPException) as excinfo:
            call()
        assert excinfo.value.status_code == 403, name
        assert "admin-only" in str(excinfo.value.detail).lower(), name


def test_non_admin_cannot_modify_connection_or_tasks(route_env, monkeypatch):
    _seed_connection(route_env, owner="regular-user")
    _seed_task(route_env, "t" * 32, owner="regular-user")
    monkeypatch.setattr(ccr, "owner_is_admin_or_single_user", lambda owner: False)

    req = _request("regular-user")
    with pytest.raises(HTTPException) as excinfo:
        _route(route_env.router, "/api/cloud-coding/tasks", "GET")(request=req, limit=100)
    assert excinfo.value.status_code == 403

    # Database untouched by rejected calls.
    db = route_env.Session()
    try:
        assert db.query(CloudCodingTask).count() == 1
        assert db.query(CloudCodingConnection).count() == 1
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Connection endpoint
# ---------------------------------------------------------------------------

def _patch_verify(monkeypatch, *, login="octo", repository=None, calls=None):
    async def fake_verify(token, repo, branch):
        if calls is not None:
            calls.append((token, repo, branch))
        return {
            "login": login,
            "repository": repository or repo,
            "default_branch": "main",
            "private": False,
            "base_branch": branch,
            "branch_sha": "a" * 40,
        }

    monkeypatch.setattr(ccr, "verify_github_connection", fake_verify)


def test_connection_defaults_when_unconfigured(route_env):
    out = _route(route_env.router, "/api/cloud-coding/connection", "GET")(
        request=_request("alice")
    )
    assert out["configured"] is False
    assert out["repository"] is None
    assert out["has_token"] is False
    assert out["token_source"] == "none"
    assert out["env_token_available"] is False
    assert out["keep_workspaces"] is False
    assert "token" not in out


def test_get_connection_reports_env_fallback_without_connection(route_env, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", ENV_TOKEN)
    out = _route(route_env.router, "/api/cloud-coding/connection", "GET")(
        request=_request("alice")
    )
    assert out["configured"] is False
    assert out["has_token"] is True
    assert out["token_source"] == "env"
    assert out["env_token_available"] is True
    assert ENV_TOKEN not in json.dumps(out)


def test_put_connection_verifies_saves_and_never_returns_token(route_env, monkeypatch):
    calls = []
    _patch_verify(monkeypatch, repository="Nur12Islam/Odysseus", calls=calls)
    put = _route(route_env.router, "/api/cloud-coding/connection", "PUT")

    out = asyncio.run(put(
        payload=ccr.ConnectionPayload(
            repository=" nur12islam/odysseus ", base_branch="dev", token=GOOD_TOKEN,
        ),
        request=_request("alice"),
    ))

    assert calls == [(GOOD_TOKEN, "nur12islam/odysseus", "dev")]
    assert out["configured"] is True
    assert out["repository"] == "Nur12Islam/Odysseus"
    assert out["base_branch"] == "dev"
    assert out["github_login"] == "octo"
    assert out["has_token"] is True
    assert out["token_source"] == "stored"
    assert out["verified"] is True
    assert "token" not in out
    assert GOOD_TOKEN not in json.dumps(out)

    db = route_env.Session()
    try:
        rows = db.query(CloudCodingConnection).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.owner == "alice"
        assert row.repository == "Nur12Islam/Odysseus"
        assert row.base_branch == "dev"
        assert row.github_login == "octo"
        assert row.token == GOOD_TOKEN  # decrypted on load
        raw = db.execute(text("SELECT token FROM cloud_coding_connections")).scalar_one()
        assert raw != GOOD_TOKEN and GOOD_TOKEN not in raw
        assert raw.startswith("enc:")
    finally:
        db.close()


def test_put_connection_keeps_stored_token_when_omitted_and_keeps_branch(route_env, monkeypatch):
    _seed_connection(route_env, owner="alice")
    calls = []
    _patch_verify(monkeypatch, calls=calls)
    put = _route(route_env.router, "/api/cloud-coding/connection", "PUT")

    out = asyncio.run(put(
        payload=ccr.ConnectionPayload(
            repository="nur12islam/odysseus", token="", clear_token=False,
        ),
        request=_request("alice"),
    ))

    # Existing stored token is reused; base branch stays dev because omitted.
    assert calls == [(GOOD_TOKEN, "nur12islam/odysseus", "dev")]
    assert out["token_source"] == "stored"
    assert out["base_branch"] == "dev"
    assert GOOD_TOKEN not in json.dumps(out)

    # Updating only the base branch keeps the repository + stored token.
    calls.clear()
    out2 = asyncio.run(put(
        payload=ccr.ConnectionPayload(
            repository="nur12islam/odysseus", base_branch="main",
        ),
        request=_request("alice"),
    ))
    assert calls == [(GOOD_TOKEN, "nur12islam/odysseus", "main")]
    assert out2["base_branch"] == "main"
    assert out2["token_source"] == "stored"


def test_put_connection_can_clear_token_and_use_env(route_env, monkeypatch):
    _seed_connection(route_env, owner="alice")
    monkeypatch.setenv("GITHUB_TOKEN", ENV_TOKEN)
    calls = []
    _patch_verify(monkeypatch, calls=calls)
    put = _route(route_env.router, "/api/cloud-coding/connection", "PUT")

    out = asyncio.run(put(
        payload=ccr.ConnectionPayload(
            repository="nur12islam/odysseus", clear_token=True,
        ),
        request=_request("alice"),
    ))

    assert calls == [(ENV_TOKEN, "nur12islam/odysseus", "dev")]
    assert out["has_token"] is True
    assert out["token_source"] == "env"
    assert out["env_token_available"] is True
    assert ENV_TOKEN not in json.dumps(out)
    assert GOOD_TOKEN not in json.dumps(out)
    db = route_env.Session()
    try:
        row = db.query(CloudCodingConnection).filter(CloudCodingConnection.owner == "alice").one()
        assert row.token is None
    finally:
        db.close()


def test_put_connection_uses_env_when_no_stored_token(route_env, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", ENV_TOKEN)
    calls = []
    _patch_verify(monkeypatch, calls=calls)
    put = _route(route_env.router, "/api/cloud-coding/connection", "PUT")

    out = asyncio.run(put(
        payload=ccr.ConnectionPayload(repository="nur12islam/odysseus"),
        request=_request("alice"),
    ))
    assert calls == [(ENV_TOKEN, "nur12islam/odysseus", "main")]
    assert out["token_source"] == "env"
    assert out["has_token"] is True


def test_put_connection_requires_token_and_rejects_conflicting_flags(route_env, monkeypatch):
    put = _route(route_env.router, "/api/cloud-coding/connection", "PUT")

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(put(
            payload=ccr.ConnectionPayload(repository="nur12islam/odysseus"),
            request=_request("alice"),
        ))
    assert excinfo.value.status_code == 400
    assert "GitHub token is required" in excinfo.value.detail

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(put(
            payload=ccr.ConnectionPayload(
                repository="nur12islam/odysseus", token=GOOD_TOKEN, clear_token=True,
            ),
            request=_request("alice"),
        ))
    assert excinfo.value.status_code == 400
    assert "not both" in excinfo.value.detail

    # Validation failures for token/repository/branch.
    for payload in (
        ccr.ConnectionPayload(repository="not-a-repo", token=GOOD_TOKEN),
        ccr.ConnectionPayload(repository="nur12islam/odysseus", token="short"),
        ccr.ConnectionPayload(repository="nur12islam/odysseus", token=GOOD_TOKEN,
                              base_branch="bad branch"),
    ):
        with pytest.raises(HTTPException) as excinfo:
            asyncio.run(put(payload=payload, request=_request("alice")))
        assert excinfo.value.status_code == 400

    db = route_env.Session()
    try:
        assert db.query(CloudCodingConnection).count() == 0
    finally:
        db.close()


def test_put_connection_github_error_is_sanitized_and_not_saved(route_env, monkeypatch):
    async def fake_verify(token, repo, branch):
        raise cc.GitHubAPIError(
            f"GitHub API error (401): Bad credentials for {token}", status_code=401,
        )

    monkeypatch.setattr(ccr, "verify_github_connection", fake_verify)
    put = _route(route_env.router, "/api/cloud-coding/connection", "PUT")

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(put(
            payload=ccr.ConnectionPayload(repository="nur12islam/odysseus", token=GOOD_TOKEN),
            request=_request("alice"),
        ))
    assert excinfo.value.status_code == 400
    assert GOOD_TOKEN not in excinfo.value.detail
    assert "401" in excinfo.value.detail

    async def timeout_verify(token, repo, branch):
        raise cc.GitHubAPIError("Could not reach GitHub: timed out", status_code=None)

    monkeypatch.setattr(ccr, "verify_github_connection", timeout_verify)
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(put(
            payload=ccr.ConnectionPayload(repository="nur12islam/odysseus", token=GOOD_TOKEN),
            request=_request("alice"),
        ))
    assert excinfo.value.status_code == 502

    db = route_env.Session()
    try:
        assert db.query(CloudCodingConnection).count() == 0
    finally:
        db.close()


def test_delete_connection_only_deletes_callers(route_env):
    _seed_connection(route_env, owner="alice")
    _seed_connection(route_env, owner="bob")
    delete = _route(route_env.router, "/api/cloud-coding/connection", "DELETE")

    assert delete(request=_request("alice")) == {"ok": True}
    assert delete(request=_request("alice")) == {"ok": True}  # idempotent

    db = route_env.Session()
    try:
        owners = [c.owner for c in db.query(CloudCodingConnection).all()]
        assert owners == ["bob"]
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Tasks / events
# ---------------------------------------------------------------------------

def test_list_tasks_is_owner_scoped(route_env):
    _seed_task(route_env, "a" * 32, owner="alice")
    _seed_task(route_env, "b" * 32, owner="bob")
    _seed_task(route_env, "n" * 32, owner=None)

    list_tasks = _route(route_env.router, "/api/cloud-coding/tasks", "GET")
    out = list_tasks(request=_request("alice"), limit=100)
    assert [t["id"] for t in out["tasks"]] == ["a" * 32]

    bob = list_tasks(request=_request("bob"), limit=100)
    assert [t["id"] for t in bob["tasks"]] == ["b" * 32]

    # Single-user mode: owner None only sees null-owner tasks.
    single = list_tasks(request=_request(None), limit=100)
    assert [t["id"] for t in single["tasks"]] == ["n" * 32]


def test_task_serialization_exposes_progress_not_tokens(route_env):
    _seed_task(route_env, "a" * 32, owner="alice")
    get_task = _route(route_env.router, "/api/cloud-coding/tasks/{task_id}", "GET")
    out = get_task(task_id="a" * 32, request=_request("alice"))["task"]
    assert out["id"] == "a" * 32
    assert out["status"] == "queued"
    assert out["repository"] == "nur12islam/odysseus"
    assert out["base_branch"] == "dev"
    assert out["branch_name"] == "odysseus/cloud-aaaaaaaa"
    assert out["max_steps"] == cc.DEFAULT_MAX_STEPS
    assert out["changed_files"] == []
    assert out["created_at"].endswith("Z")
    assert GOOD_TOKEN not in json.dumps(out)


def test_task_routes_reject_cross_owner_and_null_owner_access(route_env):
    _seed_connection(route_env, owner="bob")
    _seed_connection(route_env, owner=None)
    _seed_task(route_env, "b" * 32, owner="bob", status="queued")
    _seed_task(route_env, "n" * 32, owner=None, status="queued")
    req = _request("alice")
    router = route_env.router

    get_task = _route(router, "/api/cloud-coding/tasks/{task_id}", "GET")
    get_events = _route(router, "/api/cloud-coding/tasks/{task_id}/events", "GET")
    cancel = _route(router, "/api/cloud-coding/tasks/{task_id}/cancel", "POST")
    delete = _route(router, "/api/cloud-coding/tasks/{task_id}", "DELETE")

    for task_id in ("b" * 32, "n" * 32):
        for call in (
            lambda tid=task_id: get_task(task_id=tid, request=req),
            lambda tid=task_id: get_events(task_id=tid, request=req, after=0, limit=500),
            lambda tid=task_id: cancel(task_id=tid, request=req),
            lambda tid=task_id: delete(task_id=tid, request=req),
        ):
            with pytest.raises(HTTPException) as excinfo:
                call()
            assert excinfo.value.status_code == 404

    # Bob's task untouched.
    db = route_env.Session()
    try:
        bob_task = db.query(CloudCodingTask).filter(CloudCodingTask.id == "b" * 32).one()
        assert bob_task.status == "queued"
    finally:
        db.close()
    route_env.worker.cancel.assert_not_called()


def test_create_task_queues_notifies_and_uses_connection(route_env):
    _seed_connection(route_env, owner="alice")
    create = _route(route_env.router, "/api/cloud-coding/tasks", "POST")
    out = create(
        payload=ccr.TaskCreatePayload(
            prompt="# Fix the login bug\n\nAdd a regression test.", max_steps=7,
        ),
        request=_request("alice"),
    )
    task = out["task"]
    assert task["status"] == "queued"
    assert task["title"] == "Fix the login bug"
    assert task["prompt"] == "# Fix the login bug\n\nAdd a regression test."
    assert task["repository"] == "nur12islam/odysseus"
    assert task["base_branch"] == "dev"
    assert task["branch_name"].startswith("odysseus/cloud-")
    assert len(task["branch_name"]) == len("odysseus/cloud-") + 8
    assert task["max_steps"] == 7
    assert "owner" not in task
    assert GOOD_TOKEN not in json.dumps(out)
    route_env.worker.notify.assert_called_once_with()

    db = route_env.Session()
    try:
        row = db.query(CloudCodingTask).filter(CloudCodingTask.id == task["id"]).one()
        assert row.owner == "alice"
        assert row.status == "queued"
        events = db.query(CloudCodingTaskEvent).filter_by(task_id=task["id"]).all()
        assert len(events) == 1
        assert events[0].type == "status"
        assert events[0].data == {"status": "queued", "message": "Task queued"}
    finally:
        db.close()


def test_create_task_defaults_and_explicit_title(route_env):
    _seed_connection(route_env, owner="alice")
    create = _route(route_env.router, "/api/cloud-coding/tasks", "POST")
    out = create(
        payload=ccr.TaskCreatePayload(prompt="Fix the bug", title="  Custom   title  "),
        request=_request("alice"),
    )
    task = out["task"]
    assert task["title"] == "Custom title"
    assert task["max_steps"] == cc.DEFAULT_MAX_STEPS
    assert task["rounds"] == 0 and task["tool_calls"] == 0
    assert task["result"] is None and task["error"] is None
    assert task["pr_url"] is None and task["pr_number"] is None
    assert task["commit_sha"] is None
    route_env.worker.notify.assert_called_once()


def test_create_task_validates_input(route_env, monkeypatch):
    create = _route(route_env.router, "/api/cloud-coding/tasks", "POST")
    req = _request("alice")

    # No connection yet.
    with pytest.raises(HTTPException) as excinfo:
        create(payload=ccr.TaskCreatePayload(prompt="Do it"), request=req)
    assert excinfo.value.status_code == 400
    assert "Connect a GitHub repository" in excinfo.value.detail

    # Connection without token and no env fallback.
    _seed_connection(route_env, owner="alice", token=None)
    with pytest.raises(HTTPException) as excinfo:
        create(payload=ccr.TaskCreatePayload(prompt="Do it"), request=req)
    assert excinfo.value.status_code == 400
    assert "No GitHub token is configured" in excinfo.value.detail

    # Invalid prompt/title/steps.
    for payload in (
        ccr.TaskCreatePayload(prompt="   "),
        ccr.TaskCreatePayload(prompt="x" * (cc.MAX_PROMPT_CHARS + 1)),
        ccr.TaskCreatePayload(prompt="Do it", max_steps=0),
        ccr.TaskCreatePayload(prompt="Do it", max_steps=61),
    ):
        with pytest.raises(HTTPException) as excinfo:
            create(payload=payload, request=req)
        assert excinfo.value.status_code == 400

    route_env.worker.notify.assert_not_called()


def test_create_task_allows_env_token_without_stored_token(route_env, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", ENV_TOKEN)
    _seed_connection(route_env, owner="alice", token=None)
    create = _route(route_env.router, "/api/cloud-coding/tasks", "POST")
    out = create(payload=ccr.TaskCreatePayload(prompt="Do it"), request=_request("alice"))
    assert out["task"]["status"] == "queued"
    route_env.worker.notify.assert_called_once()


def test_get_task_events_after_cursor(route_env):
    _seed_task(route_env, "a" * 32, owner="alice")
    db = route_env.Session()
    try:
        for i in range(4):
            db.add(CloudCodingTaskEvent(
                task_id="a" * 32, type="agent_step", data={"round": i + 1},
            ))
        db.commit()
    finally:
        db.close()

    get_events = _route(route_env.router, "/api/cloud-coding/tasks/{task_id}/events", "GET")
    first = get_events(task_id="a" * 32, request=_request("alice"), after=0, limit=2)
    assert [e["data"]["round"] for e in first["events"]] == [1, 2]
    assert first["last_id"] == first["events"][-1]["id"]
    assert first["task"]["id"] == "a" * 32
    assert [e for e in first["events"] if "token" in json.dumps(e)] == []

    rest = get_events(task_id="a" * 32, request=_request("alice"),
                      after=first["last_id"], limit=500)
    assert [e["data"]["round"] for e in rest["events"]] == [3, 4]
    assert rest["last_id"] == rest["events"][-1]["id"]

    empty = get_events(task_id="a" * 32, request=_request("alice"),
                       after=rest["last_id"], limit=500)
    assert empty["events"] == []
    assert empty["last_id"] == rest["last_id"]


def test_cancel_task_calls_worker_and_marks_cancelled(route_env):
    _seed_task(route_env, "a" * 32, owner="alice", status="running")
    cancel = _route(route_env.router, "/api/cloud-coding/tasks/{task_id}/cancel", "POST")

    out = cancel(task_id="a" * 32, request=_request("alice"))
    assert out["task"]["status"] == "cancelled"
    assert out["task"]["error"] == "Cancelled by user"
    assert out["task"]["finished_at"].endswith("Z")
    route_env.worker.cancel.assert_called_once_with("a" * 32)

    db = route_env.Session()
    try:
        events = db.query(CloudCodingTaskEvent).filter_by(task_id="a" * 32).all()
        assert any(e.type == "status" and e.data["status"] == "cancelled" for e in events)
    finally:
        db.close()


def test_cancel_task_rejects_terminal_status(route_env):
    _seed_task(route_env, "a" * 32, owner="alice", status="succeeded")
    cancel = _route(route_env.router, "/api/cloud-coding/tasks/{task_id}/cancel", "POST")
    with pytest.raises(HTTPException) as excinfo:
        cancel(task_id="a" * 32, request=_request("alice"))
    assert excinfo.value.status_code == 409
    assert "not running" in excinfo.value.detail
    route_env.worker.cancel.assert_not_called()


def test_delete_task_refuses_running_and_removes_events(route_env):
    _seed_task(route_env, "r" * 32, owner="alice", status="running")
    _seed_task(route_env, "d" * 32, owner="alice", status="failed")
    db = route_env.Session()
    try:
        db.add(CloudCodingTaskEvent(task_id="d" * 32, type="error", data={"message": "x"}))
        db.add(CloudCodingTaskEvent(task_id="d" * 32, type="status", data={"status": "failed"}))
        db.commit()
    finally:
        db.close()

    delete = _route(route_env.router, "/api/cloud-coding/tasks/{task_id}", "DELETE")
    with pytest.raises(HTTPException) as excinfo:
        delete(task_id="r" * 32, request=_request("alice"))
    assert excinfo.value.status_code == 409
    assert "Cancel the running task" in excinfo.value.detail

    assert delete(task_id="d" * 32, request=_request("alice")) == {"ok": True}
    db = route_env.Session()
    try:
        assert db.query(CloudCodingTask).filter_by(id="d" * 32).first() is None
        assert db.query(CloudCodingTaskEvent).filter_by(task_id="d" * 32).count() == 0
        # The running task is still there.
        assert db.query(CloudCodingTask).filter_by(id="r" * 32).first() is not None
    finally:
        db.close()


# ---------------------------------------------------------------------------
# /api/auth/status exposes the Cloud Coding admin flag for frontend gating
# ---------------------------------------------------------------------------

def test_auth_status_exposes_cloud_coding_allowed(monkeypatch):
    import routes.auth_routes as auth_routes
    import src.tool_security as tool_security

    class FakeAuth:
        signup_enabled = False

        def status(self, token):
            return {"configured": True, "authenticated": True, "username": "bob", "is_admin": False}

        def get_privileges(self, username):
            return {"chat": True}

    router = auth_routes.setup_auth_routes(FakeAuth())
    endpoint = _route(router, "/api/auth/status", "GET")
    request = SimpleNamespace(
        cookies={auth_routes.SESSION_COOKIE: "tok"},
        # /api/auth/status is auth-exempt, so the middleware never sets
        # request.state.current_user on this request. The admin flag must be
        # derived from the validated session token's username (status result).
        state=SimpleNamespace(),
    )

    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda owner: owner == "bob")
    data = asyncio.run(endpoint(request=request))
    assert data["cloud_coding_allowed"] is True

    # An unauthenticated request (no resolved username) is never allowed.
    class AnonymousAuth(FakeAuth):
        def status(self, token):
            return {"configured": True, "authenticated": False, "username": None, "is_admin": False}

        def get_privileges(self, username):
            return {}

    anon_router = auth_routes.setup_auth_routes(AnonymousAuth())
    anon_endpoint = _route(anon_router, "/api/auth/status", "GET")
    anon_data = asyncio.run(anon_endpoint(request=request))
    assert anon_data["cloud_coding_allowed"] is False

    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda owner: False)
    data = asyncio.run(endpoint(request=request))
    assert data["cloud_coding_allowed"] is False

    # A failure while resolving privileges fails closed for the UI hint.
    def boom(owner):
        raise RuntimeError("policy error")

    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", boom)
    data = asyncio.run(endpoint(request=request))
    assert data["cloud_coding_allowed"] is False
