import asyncio
from datetime import datetime, timezone
from typing import Literal, TypedDict
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.models import Task, User
from app.services.rag_retrieval import search_task_chunks


class ProposedMutation(BaseModel):
    action: Literal["set_priority", "flag_overdue", "add_subtasks"]
    target_task_id: int
    proposed_value: str
    requires_approval: bool = True
    approved: bool = False


class TriageResult(BaseModel):
    company_id: int
    actor_type: str
    step_count: int
    overdue_task_ids: list[int] = Field(default_factory=list)
    dependency_notes: list[str] = Field(default_factory=list)
    drafted_subtasks: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    proposed_mutations: list[ProposedMutation] = Field(default_factory=list)
    validation_errors: list[str] = Field(default_factory=list)
    is_valid: bool = False


class TriageState(TypedDict):
    company_id: int
    actor_type: str
    actor_user_id: int | None
    goal: str
    max_steps: int
    step_count: int
    node_timeout_sec: float
    retrieved_chunks: list[dict]
    workspace_tasks: list[dict]
    overdue_task_ids: list[int]
    dependency_notes: list[str]
    drafted_subtasks: list[str]
    risks: list[str]
    proposed_mutations: list[dict]
    validation_errors: list[str]
    is_valid: bool


def _verify_tenant_and_rbac(state: TriageState, node_name: str) -> int:
    company_id = state.get("company_id")
    if not isinstance(company_id, int) or company_id <= 0:
        raise PermissionError(f"[{node_name}] Missing or invalid company_id.")

    actor_type = state.get("actor_type")
    if actor_type not in {"company_admin", "user"}:
        raise PermissionError(f"[{node_name}] Unauthorized actor_type: {actor_type!r}.")

    if actor_type == "user" and not isinstance(state.get("actor_user_id"), int):
        raise PermissionError(f"[{node_name}] Regular user requires actor_user_id.")

    step_count = state.get("step_count", 0) + 1
    max_steps = state.get("max_steps", 8)
    if step_count > max_steps:
        raise RuntimeError(f"[{node_name}] Exceeded max_steps ({max_steps}).")

    return step_count


def make_retrieve_context_node(db: Session):
    def retrieve_context(state: TriageState) -> dict:
        step_count = _verify_tenant_and_rbac(state, "retrieve_context")
        company_id = state["company_id"]
        actor_type = state["actor_type"]
        actor_user_id = state.get("actor_user_id")

        stmt = select(Task).where(Task.company_id == company_id)

        if actor_type == "user":
            stmt = stmt.where(Task.assigned_to_id == actor_user_id)

        tasks = db.scalars(
            stmt.order_by(Task.id).limit(30)
        ).all()

        permitted_task_ids = None

        if actor_type == "user":
            permitted_task_ids = [task.id for task in tasks]

        chunks = search_task_chunks(
            db=db,
            company_id=company_id,
            query=state["goal"],
            limit=6,
            max_distance=0.70,
            permitted_task_ids=permitted_task_ids,
        )

        task_rows = [
            {
                "id": t.id,
                "title": t.title,
                "status": t.status,
                "priority": t.priority,
                "due_at": t.due_at.isoformat() if t.due_at else None,
                "project_id": t.project_id,
                "assigned_to_id": t.assigned_to_id,
            }
            for t in tasks
        ]

        return {
            "step_count": step_count,
            "retrieved_chunks": chunks,
            "workspace_tasks": task_rows,
        }

    return retrieve_context


def analyze_dependencies_and_overdue(state: TriageState) -> dict:
    step_count = _verify_tenant_and_rbac(state, "analyze_dependencies_and_overdue")
    now = datetime.now(timezone.utc)
    overdue_ids: list[int] = []
    notes: list[str] = []
    mutations: list[dict] = list(state.get("proposed_mutations", []))

    for t in state.get("workspace_tasks", []):
        due_raw = t.get("due_at")
        status_val = str(t.get("status", "")).lower()
        if due_raw and status_val not in {"done", "completed", "closed"}:
            due_dt = datetime.fromisoformat(due_raw)
            if due_dt.tzinfo is None:
                due_dt = due_dt.replace(tzinfo=timezone.utc)
            if due_dt < now:
                overdue_ids.append(t["id"])
                mutations.append(
                    ProposedMutation(
                        action="flag_overdue",
                        target_task_id=t["id"],
                        proposed_value="overdue",
                        requires_approval=True,
                        approved=False,
                    ).model_dump()
                )

    project_groups: dict[int, list[int]] = {}
    for t in state.get("workspace_tasks", []):
        pid = t.get("project_id")
        if pid is not None:
            project_groups.setdefault(pid, []).append(t["id"])

    for pid, task_ids in project_groups.items():
        if len(task_ids) > 1:
            notes.append(f"Project #{pid} has {len(task_ids)} tasks ({task_ids}); review sequential ordering.")

    if not notes and not overdue_ids:
        notes.append("No overdue tasks or multi-task project bottlenecks detected in scoped tasks.")

    return {
        "step_count": step_count,
        "overdue_task_ids": overdue_ids,
        "dependency_notes": notes,
        "proposed_mutations": mutations,
    }


def draft_subtasks_and_risks(state: TriageState) -> dict:
    step_count = _verify_tenant_and_rbac(state, "draft_subtasks_and_risks")
    subtasks: list[str] = []
    risks: list[str] = []
    mutations: list[dict] = list(state.get("proposed_mutations", []))

    tasks = state.get("workspace_tasks", [])
    chunks = state.get("retrieved_chunks", [])

    if not tasks and not chunks:
        risks.append("No accessible tasks or vector chunks found for this tenant/RBAC scope.")
        return {
            "step_count": step_count,
            "drafted_subtasks": subtasks,
            "risks": risks,
            "proposed_mutations": mutations,
        }

    for t in tasks[:5]:
        subtasks.append(f"[Task #{t['id']}] Break '{t['title']}' into verification steps and confirm owner.")
        if str(t.get("priority", "")).lower() in {"high", "urgent", "critical"} and str(t.get("status", "")).lower() in {"todo", "open", "pending"}:
            risks.append(f"High-priority Task #{t['id']} ('{t['title']}') is still not in active progress.")

    for c in chunks[:3]:
        if c.get("distance", 1.0) > 0.55:
            risks.append(f"Chunk #{c.get('chunk_id')} for Task #{c.get('task_id')} has moderate semantic distance ({c.get('distance')}).")

    return {
        "step_count": step_count,
        "drafted_subtasks": subtasks,
        "risks": risks,
        "proposed_mutations": mutations,
    }


def validate_response(state: TriageState) -> dict:
    step_count = _verify_tenant_and_rbac(state, "validate_response")
    errors: list[str] = []

    allowed_ids = {t["id"] for t in state.get("workspace_tasks", [])}
    for oid in state.get("overdue_task_ids", []):
        if oid not in allowed_ids:
            errors.append(f"Overdue task_id {oid} outside RBAC task scope.")

    for m in state.get("proposed_mutations", []):
        if m.get("target_task_id") not in allowed_ids:
            errors.append(f"Mutation target_task_id {m.get('target_task_id')} outside RBAC scope.")
        if m.get("requires_approval") is not True:
            errors.append("Mutation missing requires_approval=True gate.")
        if m.get("approved") is True:
            errors.append("Unapproved mutation cannot enter state as approved=True.")

    return {
        "step_count": step_count,
        "validation_errors": errors,
        "is_valid": len(errors) == 0,
    }


def build_triage_graph(db: Session):
    graph = StateGraph(TriageState)
    graph.add_node("retrieve_context", make_retrieve_context_node(db))
    graph.add_node("analyze_dependencies_and_overdue", analyze_dependencies_and_overdue)
    graph.add_node("draft_subtasks_and_risks", draft_subtasks_and_risks)
    graph.add_node("validate_response", validate_response)

    graph.add_edge(START, "retrieve_context")
    graph.add_edge("retrieve_context", "analyze_dependencies_and_overdue")
    graph.add_edge("analyze_dependencies_and_overdue", "draft_subtasks_and_risks")
    graph.add_edge("draft_subtasks_and_risks", "validate_response")
    graph.add_edge("validate_response", END)
    return graph.compile()


async def run_triage_workflow(
    db: Session,
    *,
    company_id: int,
    actor: object,
    goal: str,
    max_steps: int = 8,
    node_timeout_sec: float = 10.0,
) -> TriageResult:
    actor_type = "company_admin" if not isinstance(actor, User) else "user"
    actor_user_id = actor.id if isinstance(actor, User) else None

    initial_state: TriageState = {
        "company_id": company_id,
        "actor_type": actor_type,
        "actor_user_id": actor_user_id,
        "goal": goal.strip(),
        "max_steps": max_steps,
        "step_count": 0,
        "node_timeout_sec": node_timeout_sec,
        "retrieved_chunks": [],
        "workspace_tasks": [],
        "overdue_task_ids": [],
        "dependency_notes": [],
        "drafted_subtasks": [],
        "risks": [],
        "proposed_mutations": [],
        "validation_errors": [],
        "is_valid": False,
    }

    compiled = build_triage_graph(db)
    final_state = await asyncio.wait_for(
        asyncio.to_thread(compiled.invoke, initial_state, {"recursion_limit": max_steps + 2}),
        timeout=node_timeout_sec * 4,
    )

    return TriageResult(
        company_id=final_state["company_id"],
        actor_type=final_state["actor_type"],
        step_count=final_state["step_count"],
        overdue_task_ids=final_state["overdue_task_ids"],
        dependency_notes=final_state["dependency_notes"],
        drafted_subtasks=final_state["drafted_subtasks"],
        risks=final_state["risks"],
        proposed_mutations=[ProposedMutation(**m) for m in final_state["proposed_mutations"]],
        validation_errors=final_state["validation_errors"],
        is_valid=final_state["is_valid"],
    )