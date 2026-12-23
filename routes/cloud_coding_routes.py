"""Admin-only API for Cloud Coding (GitHub task -> branch + pull request)."""

from __future__ import annotations

import logging
import uuid
from datetime import timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from core.database import (
    CloudCodingConnection,
    CloudCodingTask,
    CloudCodingTaskEvent,
    SessionLocal,
    utcnow_naive,
)
from src.auth_helpers import get_current_user
from src.cloud_coding import (
    DEFAULT_BASE_BRANCH,
    DEFAULT_MAX_STEPS,
    GitHubAPIError,
    connection_status,
    find_connection_for_owner,
    get_env_github_token,
    get_stored_token,
    normalize_branch_name,
    normalize_github_token,
    normalize_max_steps,
    normalize_prompt,
    normalize_repository,
    normalize_title,
    redact_text,
    verify_github_connection,
)
from src.tool_security import owner_is_admin_or_single_user

logger = logging.getLogger(__name__)


class ConnectionPayload(BaseModel):
    repository: str
    base_branch: Optional[str] = None
    token: Optional[str] = None
    clear_token: bool = False


class TaskCreatePayload(BaseModel):
    prompt: str
    title: Optional[str] = None
    max_steps: Optional[int] = None


def _require_admin(request: Request) -> Optional[str]:
    owner = get_current_user(request)
    if not owner_is_admin_or_single_user(owner):
        raise HTTPException(status_code=403, detail="Cloud Coding is admin-only")
    return owner


def _owner_filtered(query, model, owner: Optional[str]):
    if owner is None:
        return query.filter(model.owner.is_(None))
    return query.filter(model.owner == owner)


def _get_owned_task(db, owner: Optional[str], task_id: str) -> Optional[CloudCodingTask]:
    return (
        _owner_filtered(db.query(CloudCodingTask), CloudCodingTask, owner)
        .filter(CloudCodingTask.id == task_id)
        .first()
    )


def _iso(value) -> Optional[str]:
    if value is None:
        return None
    try:
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.isoformat() + "Z"
    except Exception:
        return str(value)


def _serialize_task(task: CloudCodingTask) -> dict:
    changed = task.changed_files if isinstance(task.changed_files, list) else []
    return {
        "id": task.id,
        "title": task.title,
        "prompt": task.prompt,
        "repository": task.repository,
        "base_branch": task.base_branch or DEFAULT_BASE_BRANCH,
        "branch_name": task.branch_name,
        "status": task.status,
        "max_steps": task.max_steps or DEFAULT_MAX_STEPS,
        "model": task.model,
        "rounds": task.rounds or 0,
        "tool_calls": task.tool_calls or 0,
        "result": task.result,
        "error": task.error,
        "pr_url": task.pr_url,
        "pr_number": task.pr_number,
        "commit_sha": task.commit_sha,
        "changed_files": list(changed),
        "created_at": _iso(task.created_at),
        "updated_at": _iso(task.updated_at),
        "started_at": _iso(task.started_at),
        "finished_at": _iso(task.finished_at),
    }


def _serialize_event(event: CloudCodingTaskEvent) -> dict:
    return {
        "id": event.id,
        "type": event.type,
        "data": event.data if isinstance(event.data, dict) else {},
        "created_at": _iso(event.created_at),
    }


def _github_error_status(exc: GitHubAPIError) -> int:
    code = getattr(exc, "status_code", None)
    if code in (400, 401, 403, 404, 422):
        return 400
    return 502


def _unique_branch_name(db, task_id: str) -> str:
    base = f"odysseus/cloud-{task_id[:8]}"
    candidate = base
    suffix = 1
    while db.query(CloudCodingTask.id).filter(CloudCodingTask.branch_name == candidate).first() is not None:
        suffix += 1
        candidate = f"{base}-{suffix}"
    return normalize_branch_name(candidate)


def setup_cloud_coding_routes(worker=None) -> APIRouter:
    """Create the /api/cloud-coding router. ``worker`` receives notify/cancel."""
    router = APIRouter(prefix="/api/cloud-coding", tags=["cloud-coding"])

    def _notify_worker() -> None:
        if worker is None:
            return
        try:
            worker.notify()
        except Exception:
            logger.warning("Cloud Coding worker notify failed", exc_info=True)

    def _cancel_worker(task_id: str) -> None:
        if worker is None:
            return
        try:
            worker.cancel(task_id)
        except Exception:
            logger.warning("Cloud Coding worker cancel failed for %s", task_id, exc_info=True)

    # ---- Connection ------------------------------------------------------

    @router.get("/connection")
    def get_connection(request: Request):
        owner = _require_admin(request)
        db = SessionLocal()
        try:
            conn = find_connection_for_owner(db, owner)
            return connection_status(conn)
        finally:
            db.close()

    @router.put("/connection")
    async def put_connection(payload: ConnectionPayload, request: Request):
        owner = _require_admin(request)
        try:
            repository = normalize_repository(payload.repository)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        token_in: Optional[str] = None
        if payload.token is not None and str(payload.token).strip():
            try:
                token_in = normalize_github_token(payload.token)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if payload.clear_token and token_in:
            raise HTTPException(
                status_code=400,
                detail="Provide either a new token or clear_token=true, not both.",
            )

        db = SessionLocal()
        try:
            conn = find_connection_for_owner(db, owner)
            try:
                if payload.base_branch is not None and str(payload.base_branch).strip():
                    base_branch = normalize_branch_name(payload.base_branch)
                elif conn is not None and conn.base_branch:
                    base_branch = normalize_branch_name(conn.base_branch)
                else:
                    base_branch = DEFAULT_BASE_BRANCH
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            stored = get_stored_token(conn)
            env_token = get_env_github_token()
            if token_in:
                effective_token = token_in
            elif payload.clear_token:
                effective_token = env_token
            elif stored:
                effective_token = stored
            else:
                effective_token = env_token

            if not effective_token:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "A GitHub token is required. Paste a personal access token "
                        "or set GITHUB_TOKEN on the server."
                    ),
                )

            try:
                info = await verify_github_connection(effective_token, repository, base_branch)
            except GitHubAPIError as exc:
                raise HTTPException(
                    status_code=_github_error_status(exc),
                    detail=redact_text(str(exc), effective_token),
                ) from exc

            now = utcnow_naive()
            if conn is None:
                conn = CloudCodingConnection(id=uuid.uuid4().hex, owner=owner)
                db.add(conn)
            conn.repository = info.get("repository") or repository
            conn.base_branch = base_branch
            conn.github_login = info.get("login") or None
            if token_in:
                conn.token = token_in
            elif payload.clear_token:
                conn.token = None
            conn.updated_at = now
            db.commit()
            db.refresh(conn)
            status = connection_status(conn)
            status["verified"] = True
            return status
        finally:
            db.close()

    @router.delete("/connection")
    def delete_connection(request: Request):
        owner = _require_admin(request)
        db = SessionLocal()
        try:
            conn = find_connection_for_owner(db, owner)
            if conn is not None:
                db.delete(conn)
                db.commit()
            return {"ok": True}
        finally:
            db.close()

    # ---- Tasks -----------------------------------------------------------

    @router.get("/tasks")
    def list_tasks(request: Request, limit: int = Query(100, ge=1, le=200)):
        owner = _require_admin(request)
        db = SessionLocal()
        try:
            query = (
                _owner_filtered(db.query(CloudCodingTask), CloudCodingTask, owner)
                .order_by(CloudCodingTask.created_at.desc())
                .limit(limit)
            )
            return {"tasks": [_serialize_task(task) for task in query.all()]}
        finally:
            db.close()

    @router.post("/tasks")
    def create_task(payload: TaskCreatePayload, request: Request):
        owner = _require_admin(request)
        try:
            prompt = normalize_prompt(payload.prompt)
            title = normalize_title(payload.title, prompt=prompt)
            max_steps = normalize_max_steps(payload.max_steps)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        db = SessionLocal()
        try:
            conn = find_connection_for_owner(db, owner)
            if conn is None or not conn.repository:
                raise HTTPException(
                    status_code=400,
                    detail="Connect a GitHub repository before creating a Cloud Coding task.",
                )
            stored = get_stored_token(conn)
            env_token = get_env_github_token()
            if not stored and not env_token:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "No GitHub token is configured. Save a GitHub token in Cloud Coding "
                        "settings or set GITHUB_TOKEN on the server."
                    ),
                )
            task_id = uuid.uuid4().hex
            task = CloudCodingTask(
                id=task_id,
                owner=owner,
                title=title,
                prompt=prompt,
                repository=conn.repository,
                base_branch=conn.base_branch or DEFAULT_BASE_BRANCH,
                branch_name=_unique_branch_name(db, task_id),
                status="queued",
                max_steps=max_steps,
            )
            db.add(task)
            db.flush()
            db.add(CloudCodingTaskEvent(
                task_id=task_id,
                type="status",
                data={"status": "queued", "message": "Task queued"},
            ))
            db.commit()
            db.refresh(task)
            out = _serialize_task(task)
        finally:
            db.close()

        _notify_worker()
        return {"task": out}

    @router.get("/tasks/{task_id}")
    def get_task(task_id: str, request: Request):
        owner = _require_admin(request)
        db = SessionLocal()
        try:
            task = _get_owned_task(db, owner, task_id)
            if task is None:
                raise HTTPException(status_code=404, detail="Task not found")
            return {"task": _serialize_task(task)}
        finally:
            db.close()

    @router.get("/tasks/{task_id}/events")
    def get_task_events(
        task_id: str,
        request: Request,
        after: int = Query(0, ge=0),
        limit: int = Query(500, ge=1, le=1000),
    ):
        owner = _require_admin(request)
        db = SessionLocal()
        try:
            task = _get_owned_task(db, owner, task_id)
            if task is None:
                raise HTTPException(status_code=404, detail="Task not found")
            rows = (
                db.query(CloudCodingTaskEvent)
                .filter(
                    CloudCodingTaskEvent.task_id == task.id,
                    CloudCodingTaskEvent.id > after,
                )
                .order_by(CloudCodingTaskEvent.id.asc())
                .limit(limit)
                .all()
            )
            events = [_serialize_event(ev) for ev in rows]
            return {
                "events": events,
                "task": _serialize_task(task),
                "last_id": events[-1]["id"] if events else after,
            }
        finally:
            db.close()

    @router.post("/tasks/{task_id}/cancel")
    def cancel_task(task_id: str, request: Request):
        owner = _require_admin(request)
        db = SessionLocal()
        try:
            task = _get_owned_task(db, owner, task_id)
            if task is None:
                raise HTTPException(status_code=404, detail="Task not found")
            if task.status not in ("queued", "running"):
                raise HTTPException(
                    status_code=409,
                    detail=f"Task is not running (status: {task.status})",
                )
            # Ask the worker to cancel the active coroutine before committing
            # the cancelled state so the worker sees ``cancelled`` and leaves it.
            _cancel_worker(task.id)
            now = utcnow_naive()
            task.status = "cancelled"
            task.error = "Cancelled by user"
            task.finished_at = now
            task.updated_at = now
            db.add(CloudCodingTaskEvent(
                task_id=task.id,
                type="status",
                data={"status": "cancelled", "message": "Cancelled by user"},
            ))
            db.commit()
            db.refresh(task)
            return {"task": _serialize_task(task)}
        finally:
            db.close()

    @router.delete("/tasks/{task_id}")
    def delete_task(task_id: str, request: Request):
        owner = _require_admin(request)
        db = SessionLocal()
        try:
            task = _get_owned_task(db, owner, task_id)
            if task is None:
                raise HTTPException(status_code=404, detail="Task not found")
            if task.status == "running":
                raise HTTPException(
                    status_code=409,
                    detail="Cancel the running task before deleting it.",
                )
            db.query(CloudCodingTaskEvent).filter(
                CloudCodingTaskEvent.task_id == task.id
            ).delete(synchronize_session=False)
            db.delete(task)
            db.commit()
            return {"ok": True}
        finally:
            db.close()

    return router
