from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from application.api.routes_auth import require_user_id
from application import mcp_config, skill, task_store, utils

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


class TaskCreate(BaseModel):
    model_name: str | None = None
    skills: list[str] | None = None
    mcp_servers: list[str] | None = None
    # None → per-user settings (applies to all tasks when toggled in UI).
    guardrail_enabled: bool | None = None
    llm_gateway_enabled: bool = False
    memory_enabled: bool | None = None
    title: str = "New task"


class TaskPatch(BaseModel):
    title: str | None = None
    model_name: str | None = None
    skills: list[str] | None = None
    mcp_servers: list[str] | None = None
    guardrail_enabled: bool | None = None
    llm_gateway_enabled: bool | None = None
    memory_enabled: bool | None = None
    pinned: bool | None = None



def _resolve_tool_defaults(
    user_id: str,
    skills: list[str] | None,
    mcp_servers: list[str] | None,
) -> tuple[list[str], list[str]]:
    """Fill missing skill/MCP from settings.json (else favorite_tools).

    Drop stale names that are no longer discoverable (e.g. renamed skills
    like ``use-vault`` → ``my-vaults``) so InvokeHarness never gets empty
    S3 skill URIs.
    """
    default_skills, default_mcp = utils.get_user_tool_defaults(user_id)
    resolved_skills = list(skills) if skills is not None else list(default_skills)
    resolved_mcp = (
        list(mcp_servers) if mcp_servers is not None else list(default_mcp)
    )
    available = {s["name"] for s in skill.available_skill_info("base", user_id=user_id)}
    resolved_skills = [s for s in resolved_skills if s in available]
    mcp_options = set(mcp_config.MCP_OPTIONS)
    resolved_mcp = [m for m in resolved_mcp if m in mcp_options]
    return resolved_skills, resolved_mcp

@router.get("")
def list_tasks(request: Request, limit: int = 100):
    user_id = require_user_id(request)
    return {"tasks": task_store.list_tasks(user_id, limit=limit)}


@router.get("/search")
def search_tasks(request: Request, q: str = "", limit: int = 50):
    user_id = require_user_id(request)
    query = (q or "").strip()
    if not query:
        return {"tasks": []}
    return {"tasks": task_store.search_tasks(user_id, query, limit=limit)}


@router.post("")
def create_task(body: TaskCreate, request: Request):
    user_id = require_user_id(request)
    flags = utils.get_user_task_feature_flags(user_id)
    guardrail_enabled = (
        flags["guardrail_enabled"]
        if body.guardrail_enabled is None
        else body.guardrail_enabled
    )
    memory_enabled = (
        flags["memory_enabled"]
        if body.memory_enabled is None
        else body.memory_enabled
    )
    skills, mcp_servers = _resolve_tool_defaults(
        user_id, body.skills, body.mcp_servers
    )
    preferred_model = utils.get_user_preferred_model(user_id)
    model_name = body.model_name or preferred_model
    # Remember the user's last selection for subsequent new tasks.
    utils.save_user_tool_defaults(
        user_id, skills=skills, mcp_servers=mcp_servers
    )
    task = task_store.create_task(
        user_id,
        model_name=model_name,
        skills=skills,
        mcp_servers=mcp_servers,
        guardrail_enabled=guardrail_enabled,
        llm_gateway_enabled=body.llm_gateway_enabled,
        memory_enabled=memory_enabled,
        title=body.title,
    )
    return task


@router.get("/{task_id}")
def get_task(task_id: str, request: Request):
    user_id = require_user_id(request)
    task = task_store.get_task(task_id, user_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@router.patch("/{task_id}")
def patch_task(task_id: str, body: TaskPatch, request: Request):
    user_id = require_user_id(request)
    task = task_store.get_task(task_id, user_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    patch = body.model_dump(exclude_unset=True)
    if "skills" in patch or "mcp_servers" in patch:
        skills, mcp_servers = _resolve_tool_defaults(
            user_id,
            patch.get("skills", task.get("skills")),
            patch.get("mcp_servers", task.get("mcp_servers")),
        )
        if "skills" in patch:
            patch["skills"] = skills
        if "mcp_servers" in patch:
            patch["mcp_servers"] = mcp_servers

    # Model / Guardrail / Memory apply to every task for this user.
    global_fields = {
        key: patch.pop(key)
        for key in (
            "model_name",
            "guardrail_enabled",
            "memory_enabled",
        )
        if key in patch
    }
    if global_fields:
        task_store.update_all_tasks(user_id, **global_fields)
        utils.save_user_task_feature_flags(user_id, **global_fields)

    updated = (
        task_store.update_task(task_id, user_id, **patch)
        if patch
        else task_store.get_task(task_id, user_id)
    )
    if updated and ("skills" in patch or "mcp_servers" in patch):
        utils.save_user_tool_defaults(
            user_id,
            skills=patch.get("skills"),
            mcp_servers=patch.get("mcp_servers"),
        )
    return updated


@router.delete("/{task_id}")
def remove_task(task_id: str, request: Request):
    user_id = require_user_id(request)
    if not task_store.delete_task(task_id, user_id):
        raise HTTPException(status_code=404, detail="Task not found")
    return {"ok": True}


@router.get("/{task_id}/messages")
def get_messages(task_id: str, request: Request):
    user_id = require_user_id(request)
    task = task_store.get_task_refreshing(task_id, user_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"messages": task_store.list_messages(task_id, user_id)}
