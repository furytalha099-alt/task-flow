import json
import logging
import os

from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from groq import Groq
from pydantic import BaseModel, Field
from sqlalchemy import inspect
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models import Group, GroupMembership, Project, Task, User

logger = logging.getLogger(__name__)
from app.services.rag_retrieval import search_task_chunks

load_dotenv()

QA_MODEL = os.getenv("GEMINI_QA_MODEL", "gemini-3.5-flash-lite")
GROQ_QA_MODEL = os.getenv("GROQ_QA_MODEL", "openai/gpt-oss-120b")
NO_RESULTS_MESSAGE = "No relevant tasks found"

class CitationItem(BaseModel):
    task_id: int
    quote: str = Field(description="Short exact phrase from the retrieved task chunk")


class RAGAnswerResponse(BaseModel):
    found: bool
    answer: str
    citations: list[CitationItem] = Field(default_factory=list)


def _get_gemini_client() -> genai.Client:
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("Set GEMINI_API_KEY in .env to run RAG Q&A.")
    return genai.Client(api_key=api_key)


def _generate_with_groq(prompt: str) -> str:
    groq_api_key = os.getenv("GROQ_API_KEY") or os.getenv("LLM_API_KEY")
    if not groq_api_key:
        raise RuntimeError("Set GROQ_API_KEY or LLM_API_KEY in .env for Groq fallback.")

    groq_client = Groq(api_key=groq_api_key)
    schema_json = json.dumps(RAGAnswerResponse.model_json_schema())
    completion = groq_client.chat.completions.create(
        model=GROQ_QA_MODEL,
        temperature=0.1,
        response_format={"type": "json_object"},
        messages=[
            {
                "role": "system",
                "content": (
                    "Respond ONLY with valid JSON matching this schema:\n"
                    f"{schema_json}"
                ),
            },
            {"role": "user", "content": prompt},
        ],
    )
    content = (completion.choices[0].message.content or "").strip()
    if content.startswith("```"):
        lines = content.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        content = "\n".join(lines).strip()
    return content


def _make_admin_task_tools(db: Session, company_id: int, user_role: str):
    """Creates tenant-scoped read/write tools for Gemini function calling."""
    normalized_role = (user_role or "").strip().lower().replace("-", "_").replace(" ", "_")
    is_admin = normalized_role in {
        "admin",
        "company_admin",
        "org_admin",
        "super_admin",
        "owner",
        "administrator",
        "tenant_admin",
        "workspace_admin",
    }
    logger.info(
        "rag_qa admin check: company_id=%s raw_role=%r normalized_role=%r is_admin=%s",
        company_id,
        user_role,
        normalized_role,
        is_admin,
    )

    def _user_summary(u: User | None) -> dict | None:
        if not u:
            return None
        return {
            "id": u.id,
            "name": getattr(u, "full_name", None) or getattr(u, "name", None) or getattr(u, "email", None),
            "email": getattr(u, "email", None),
            "role": getattr(u, "role", None),
        }

    def list_company_tasks() -> dict:
        """Returns all tasks belonging to the caller's company, including assignee info."""
        tasks = (
            db.query(Task)
            .filter(Task.company_id == company_id)
            .order_by(Task.id.asc())
            .all()
        )

        # Resolve assignee names safely without assuming exact column names
        task_cols = {c.key for c in inspect(Task).mapper.column_attrs}
        assignee_ids = {
            getattr(t, col)
            for t in tasks
            for col in ("assignee_id", "assigned_to_id", "user_id")
            if col in task_cols and getattr(t, col) is not None
        }
        users_by_id = {}
        if assignee_ids:
            users = (
                db.query(User)
                .filter(User.company_id == company_id, User.id.in_(assignee_ids))
                .all()
            )
            users_by_id = {u.id: u for u in users}

        projects_by_id = {p.id: p for p in db.query(Project).filter(Project.company_id == company_id).all()}
        groups_by_id = {g.id: g for g in db.query(Group).filter(Group.company_id == company_id).all()}

        serialized_tasks = []
        for t in tasks:
            assignee_id = getattr(t, "assigned_to_id", None)
            assignee = users_by_id.get(assignee_id) if assignee_id is not None else None
            rel_assignee = getattr(t, "assignee", None)
            assignee_info = _user_summary(assignee or (rel_assignee if isinstance(rel_assignee, User) else None))
            project = projects_by_id.get(t.project_id) if t.project_id is not None else None
            group = groups_by_id.get(project.group_id) if project and project.group_id is not None else None

            serialized_tasks.append(
                {
                    "id": t.id,
                    "title": t.title,
                    "status": t.status,
                    "priority": t.priority,
                    "description": t.description,
                    "project_id": t.project_id,
                    "project_name": project.name if project else None,
                    "group_id": group.id if group else None,
                    "group_name": group.name if group else None,
                    "assignee_id": assignee_id,
                    "assignee": assignee_info,
                }
            )
        return {
            "ok": True,
            "count": len(serialized_tasks),
            "tasks": serialized_tasks,
        }

    def list_company_employees() -> dict:
        """Returns all employees/users in the caller's company. Admin role required."""
        if not is_admin:
            return {
                "ok": False,
                "error": "Permission denied: admin role required to view the full employee roster.",
            }

        user_cols = {c.key for c in inspect(User).mapper.column_attrs}
        q = db.query(User)
        if "company_id" in user_cols:
            q = q.filter(User.company_id == company_id)

        users = q.order_by(User.id.asc()).all()
        employees = []
        for u in users:
            employees.append(
                {
                    "id": u.id,
                    "name": getattr(u, "full_name", None) or getattr(u, "name", None),
                    "email": getattr(u, "email", None),
                    "role": getattr(u, "role", None),
                    "is_active": getattr(u, "is_active", None),
                }
            )

        return {
            "ok": True,
            "count": len(employees),
            "employees": employees,
        }
    def list_company_groups() -> dict:
        if not is_admin:
            return {"ok": False, "error": "Permission denied: admin role required."}
        groups = db.query(Group).filter(Group.company_id == company_id).order_by(Group.id.asc()).all()
        memberships = db.query(GroupMembership).filter(GroupMembership.company_id == company_id).all()
        users_by_id = {u.id: u for u in db.query(User).filter(User.company_id == company_id).all()}
        projects = db.query(Project).filter(Project.company_id == company_id).all()
        tasks = db.query(Task).filter(Task.company_id == company_id).all()

        members_by_group = {}
        for m in memberships:
            if m.user_id in users_by_id:
                members_by_group.setdefault(m.group_id, []).append(_user_summary(users_by_id[m.user_id]))

        tasks_by_project = {}
        for t in tasks:
            if t.project_id is not None:
                tasks_by_project.setdefault(t.project_id, []).append(
                    {"id": t.id, "title": t.title, "status": t.status, "priority": t.priority, "assignee_id": t.assigned_to_id}
                )

        return {
            "ok": True,
            "groups": [
                {
                    "id": g.id,
                    "name": g.name,
                    "members": members_by_group.get(g.id, []),
                    "tasks": [t for p in projects if p.group_id == g.id for t in tasks_by_project.get(p.id, [])],
                }
                for g in groups
            ],
        }

    def list_company_projects() -> dict:
        if not is_admin:
            return {"ok": False, "error": "Permission denied: admin role required."}
        projects = db.query(Project).filter(Project.company_id == company_id).order_by(Project.id.asc()).all()
        return {
            "ok": True,
            "projects": [{"id": p.id, "name": p.name, "group_id": p.group_id} for p in projects],
        }

    def update_company_task(
        task_id: int,
        title: str | None = None,
        description: str | None = None,
        status: str | None = None,
        priority: str | None = None,
        assignee_id: int | None = None,
        project_id: int | None = None,
        ) -> dict:
        """Updates a task inside the caller's company. Admin role required."""
        if not is_admin:
            return {
                "ok": False,
                "error": "Permission denied: admin role required to edit tasks via AI.",
            }

        task = (
            db.query(Task)
            .filter(Task.id == task_id, Task.company_id == company_id)
            .first()
        )
        if not task:
            return {
                "ok": False,
                "error": f"Task {task_id} not found in your company.",
            }

        updated_fields = []
        if title is not None and hasattr(task, "title"):
            task.title = title.strip()
            updated_fields.append("title")
        if description is not None and hasattr(task, "description"):
            task.description = description.strip()
            updated_fields.append("description")
        if status is not None and hasattr(task, "status"):
            task.status = status.strip()
            updated_fields.append("status")
        if priority is not None and hasattr(task, "priority"):
            task.priority = priority.strip()
            updated_fields.append("priority")

        if assignee_id is not None:
            user = (
                db.query(User)
                .filter(
                    User.id == assignee_id,
                    User.company_id == company_id,
                    User.is_active.is_(True),
                )
                .first()
            )
            if not user:
                return {"ok": False, "error": f"Active user {assignee_id} not found in your company."}
            task.assigned_to_id = user.id
            updated_fields.append("assignee_id")

        if project_id is not None:
            project = (
                db.query(Project)
                .filter(Project.id == project_id, Project.company_id == company_id)
                .first()
            )
            if not project:
                return {"ok": False, "error": f"Project {project_id} not found in your company."}
            task.project_id = project.id
            updated_fields.append("project_id")

        if not updated_fields:
            return {"ok": False, "error": "No valid fields provided to update."}

        try:
            db.commit()
            db.refresh(task)
        except SQLAlchemyError as exc:
            db.rollback()
            return {"ok": False, "error": f"Failed to update task: {exc}"}

        return {
            "ok": True,
            "task_id": task.id,
            "updated_fields": updated_fields,
            "title": task.title,
            "status": task.status,
            "priority": task.priority,
            "description": task.description,
            "project_id": task.project_id,
            "assigned_to_id": task.assigned_to_id,
        }

    def create_company_task(
        title: str,
        project_id: int,
        description: str | None = None,
        status: str = "todo",
        priority: str = "medium",
        assignee_id: int | None = None,
    ) -> dict:
        """Creates a task in the caller's company. Admin role required."""
        if not is_admin:
            return {"ok": False, "error": "Permission denied: admin role required to create tasks."}
        if not title or not title.strip():
            return {"ok": False, "error": "Task title is required."}
        project = db.query(Project).filter(Project.id == project_id, Project.company_id == company_id).first()
        if not project:
            return {"ok": False, "error": f"Project {project_id} not found in your company."}
        if assignee_id is not None:
            user = db.query(User).filter(User.id == assignee_id, User.company_id == company_id, User.is_active.is_(True)).first()
            if not user:
                return {"ok": False, "error": f"Active user {assignee_id} not found in your company."}
        task = Task(
            company_id=company_id,
            project_id=project.id,
            title=title.strip(),
            description=(description or "").strip() or None,
            status=status.strip(),
            priority=priority.strip(),
            assigned_to_id=assignee_id,
        )
        try:
            db.add(task)
            db.commit()
            db.refresh(task)
        except SQLAlchemyError as exc:
            db.rollback()
            return {"ok": False, "error": f"Failed to create task: {exc}"}
        return {"ok": True, "task_id": task.id, "title": task.title, "project_id": task.project_id}

    def delete_company_task(task_id: int) -> dict:
        """Deletes a task in the caller's company. Admin role required."""
        if not is_admin:
            return {"ok": False, "error": "Permission denied: admin role required to delete tasks."}
        task = db.query(Task).filter(Task.id == task_id, Task.company_id == company_id).first()
        if not task:
            return {"ok": False, "error": f"Task {task_id} not found in your company."}
        try:
            db.delete(task)
            db.commit()
        except SQLAlchemyError as exc:
            db.rollback()
            return {"ok": False, "error": f"Failed to delete task: {exc}"}
        return {"ok": True, "deleted_task_id": task_id}

    def create_company_group(name: str, description: str | None = None) -> dict:
        """Creates a department group in the caller's company. Admin role required."""
        if not is_admin:
            return {"ok": False, "error": "Permission denied: admin role required to create groups."}
        if not name or not name.strip():
            return {"ok": False, "error": "Group name is required."}
        kwargs = {"company_id": company_id, "name": name.strip()}
        if description is not None and hasattr(Group, "description"):
            kwargs["description"] = description.strip()
        group = Group(**kwargs)
        try:
            db.add(group)
            db.commit()
            db.refresh(group)
        except SQLAlchemyError as exc:
            db.rollback()
            return {"ok": False, "error": f"Failed to create group: {exc}"}
        return {"ok": True, "group_id": group.id, "name": group.name}

    def update_company_group(group_id: int, name: str | None = None, description: str | None = None) -> dict:
        """Renames or updates a group in the caller's company. Admin role required."""
        if not is_admin:
            return {"ok": False, "error": "Permission denied: admin role required to update groups."}
        group = db.query(Group).filter(Group.id == group_id, Group.company_id == company_id).first()
        if not group:
            return {"ok": False, "error": f"Group {group_id} not found in your company."}
        updated = []
        if name is not None and name.strip():
            group.name = name.strip()
            updated.append("name")
        if description is not None and hasattr(group, "description"):
            group.description = description.strip()
            updated.append("description")
        if not updated:
            return {"ok": False, "error": "No valid group fields provided."}
        try:
            db.commit()
            db.refresh(group)
        except SQLAlchemyError as exc:
            db.rollback()
            return {"ok": False, "error": f"Failed to update group: {exc}"}
        return {"ok": True, "group_id": group.id, "name": group.name, "updated_fields": updated}

    def delete_company_group(group_id: int) -> dict:
        """Deletes a group in the caller's company. Admin role required."""
        if not is_admin:
            return {"ok": False, "error": "Permission denied: admin role required to delete groups."}
        group = db.query(Group).filter(Group.id == group_id, Group.company_id == company_id).first()
        if not group:
            return {"ok": False, "error": f"Group {group_id} not found in your company."}
        try:
            db.delete(group)
            db.commit()
        except SQLAlchemyError as exc:
            db.rollback()
            return {"ok": False, "error": f"Failed to delete group: {exc}"}
        return {"ok": True, "deleted_group_id": group_id}

    def add_group_member(group_id: int, user_id: int) -> dict:
        """Adds an active company user to a company group. Admin role required."""
        if not is_admin:
            return {"ok": False, "error": "Permission denied: admin role required to manage group members."}
        group = db.query(Group).filter(Group.id == group_id, Group.company_id == company_id).first()
        if not group:
            return {"ok": False, "error": f"Group {group_id} not found in your company."}
        user = db.query(User).filter(User.id == user_id, User.company_id == company_id, User.is_active.is_(True)).first()
        if not user:
            return {"ok": False, "error": f"Active user {user_id} not found in your company."}
        existing = db.query(GroupMembership).filter(
            GroupMembership.company_id == company_id,
            GroupMembership.group_id == group_id,
            GroupMembership.user_id == user_id,
        ).first()
        if existing:
            return {"ok": True, "group_id": group_id, "user_id": user_id, "already_member": True}
        membership = GroupMembership(company_id=company_id, group_id=group_id, user_id=user_id)
        try:
            db.add(membership)
            db.commit()
        except SQLAlchemyError as exc:
            db.rollback()
            return {"ok": False, "error": f"Failed to add member: {exc}"}
        return {"ok": True, "group_id": group_id, "user_id": user_id}

    def remove_group_member(group_id: int, user_id: int) -> dict:
        """Removes a user from a company group. Admin role required."""
        if not is_admin:
            return {"ok": False, "error": "Permission denied: admin role required to manage group members."}
        membership = db.query(GroupMembership).filter(
            GroupMembership.company_id == company_id,
            GroupMembership.group_id == group_id,
            GroupMembership.user_id == user_id,
        ).first()
        if not membership:
            return {"ok": False, "error": "Membership not found in your company."}
        try:
            db.delete(membership)
            db.commit()
        except SQLAlchemyError as exc:
            db.rollback()
            return {"ok": False, "error": f"Failed to remove member: {exc}"}
        return {"ok": True, "group_id": group_id, "removed_user_id": user_id}

    def create_company_project(
        name: str,
        group_id: int | None = None,
        description: str | None = None,
    ) -> dict:
        """Creates a project in the caller's company. Admin role required."""
        if not is_admin:
            return {"ok": False, "error": "Permission denied: admin role required to create projects."}
        if not name or not name.strip():
            return {"ok": False, "error": "Project name is required."}
        if group_id is not None:
            group = db.query(Group).filter(Group.id == group_id, Group.company_id == company_id).first()
            if not group:
                return {"ok": False, "error": f"Group {group_id} not found in your company."}
        kwargs = {"company_id": company_id, "name": name.strip(), "group_id": group_id}
        if description is not None and hasattr(Project, "description"):
            kwargs["description"] = description.strip()
        project = Project(**kwargs)
        try:
            db.add(project)
            db.commit()
            db.refresh(project)
        except SQLAlchemyError as exc:
            db.rollback()
            return {"ok": False, "error": f"Failed to create project: {exc}"}
        return {"ok": True, "project_id": project.id, "name": project.name, "group_id": project.group_id}

    def update_company_project(
        project_id: int,
        name: str | None = None,
        description: str | None = None,
        group_id: int | None = None,
    ) -> dict:
        """Updates a project in the caller's company. Admin role required."""
        if not is_admin:
            return {"ok": False, "error": "Permission denied: admin role required to update projects."}
        project = db.query(Project).filter(Project.id == project_id, Project.company_id == company_id).first()
        if not project:
            return {"ok": False, "error": f"Project {project_id} not found in your company."}
        updated = []
        if name is not None and name.strip():
            project.name = name.strip()
            updated.append("name")
        if description is not None and hasattr(project, "description"):
            project.description = description.strip()
            updated.append("description")
        if group_id is not None:
            group = db.query(Group).filter(Group.id == group_id, Group.company_id == company_id).first()
            if not group:
                return {"ok": False, "error": f"Group {group_id} not found in your company."}
            project.group_id = group.id
            updated.append("group_id")
        if not updated:
            return {"ok": False, "error": "No valid project fields provided."}
        try:
            db.commit()
            db.refresh(project)
        except SQLAlchemyError as exc:
            db.rollback()
            return {"ok": False, "error": f"Failed to update project: {exc}"}
        return {"ok": True, "project_id": project.id, "name": project.name, "group_id": project.group_id, "updated_fields": updated}

    def delete_company_project(project_id: int) -> dict:
        """Deletes a project in the caller's company. Admin role required."""
        if not is_admin:
            return {"ok": False, "error": "Permission denied: admin role required to delete projects."}
        project = db.query(Project).filter(Project.id == project_id, Project.company_id == company_id).first()
        if not project:
            return {"ok": False, "error": f"Project {project_id} not found in your company."}
        try:
            db.delete(project)
            db.commit()
        except SQLAlchemyError as exc:
            db.rollback()
            return {"ok": False, "error": f"Failed to delete project: {exc}"}
        return {"ok": True, "deleted_project_id": project_id}

    tools = [list_company_tasks]
    if is_admin:
        tools.extend([
            list_company_groups,
            list_company_projects,
            list_company_employees,
            create_company_task,
            update_company_task,
            delete_company_task,
            create_company_group,
            update_company_group,
            delete_company_group,
            add_group_member,
            remove_group_member,
            create_company_project,
            update_company_project,
            delete_company_project,
        ])
    return tools


def answer_workspace_question(
    db: Session,
    company_id: int,
    question: str,
    limit: int = 5,
    max_distance: float = 0.85,
    user_role: str = "member",
    history: list[dict[str, str]] | None = None,
    memories: list[str] | None = None,
    ) -> RAGAnswerResponse:
    # Strictly scoped to the authenticated user's company_id
    chunks = search_task_chunks(
    db=db,
    company_id=company_id,
    query=question,
    limit=limit,
    max_distance=max_distance,
    )
    if not chunks:
        chunks = search_task_chunks(
            db=db,
            company_id=company_id,
            query=question,
            limit=limit,
            max_distance=2.0,
        )
    client = _get_gemini_client()
    admin_tools = _make_admin_task_tools(db, company_id, user_role)
    can_edit_tasks = any(getattr(fn, "__name__", "") == "update_company_task" for fn in admin_tools)
    role_status_line = (
        f"Current caller: role={user_role!r}, company_id={company_id}, admin_write_tools_enabled={can_edit_tasks}. "
        + (
            "You HAVE permission to call update_company_task for this company; do NOT refuse for lack of admin rights."
            if can_edit_tasks
            else "You do NOT have admin write tools; refuse task edits/reassignments clearly."
        )
    )

    system_instruction = (
        role_status_line + "\n"
    "You are TaskFlow's helpful AI assistant and coding collaborator. Follow these rules strictly:\n"
    "1. CASUAL & GENERAL CHAT: Respond naturally to greetings ('hi', 'hello', 'what's up') and "
    "general questions without mentioning databases or refusing unnecessarily.\n"
    "2. STEP-BY-STEP HELP & TRIAGE: When a user asks how to do a task, build something, or triage "
    "work step by step, guide them clearly like a developer pair-programming ('first do this, then do that'), "
    "explaining what each step does and why.\n"
    "3. DRAFTING DESCRIPTIONS: If an admin or user pastes a rough task statement and asks you to "
    "polish/rewrite it or write a description they can assign to a task, write a clean, ready-to-paste "
    "title and description.\n"
    "4. WORKSPACE TASKS & ASSIGNMENTS: When asked about real tasks, status, task IDs, or who is assigned "
    "to which task, call `list_company_tasks` to fetch the exact list for their company from the database. "
    "Include each task's ID, title, status, priority, and assignee (or 'Unassigned').\n"
    "5. COMPANY EMPLOYEES, GROUPS & PROJECTS (ADMIN ONLY): When an admin asks for employees, groups, "
    "group members, tasks under a group, or projects, call `list_company_employees`, `list_company_groups`, "
    "or `list_company_projects` as needed. Note that task-to-group comes through `project.group_id`. "
    "If a non-admin asks for these, politely state that only admins can view them.\n"
    "6. FULL WORKSPACE MUTATIONS (ADMIN ONLY): Look up real IDs first using the list tools, then call "
    "`create_company_task`, `update_company_task`, `delete_company_task`, `create_company_group`, "
    "`update_company_group`, `delete_company_group`, `add_group_member`, `remove_group_member`, "
    "`create_company_project`, `update_company_project`, or `delete_company_project` as requested. "
    "Never invent IDs or claim success unless `ok=True`. For non-admins, refuse workspace mutations clearly.\n"
    "7. STRICT SECURITY & ISOLATION: Never expose password hashes, tokens, or secrets, and never leak, "
    "guess, or fabricate data from other companies. If asked for another company's data, refuse briefly "
    "and clearly.\n"
    "8. MEMORY & HISTORY: Treat SAVED USER MEMORIES and RECENT CONVERSATION HISTORY in the prompt "
    "as authoritative backend-persisted data for this authenticated user and company. Answer directly "
    "from them (including user name, codename, and notes) instead of claiming you cannot store or "
    "recall past chat history across sessions. Never invent task IDs or numbers (like #19 or #21) "
    "unless they appear in tool output or retrieved context."
    )

    tool_config = types.GenerateContentConfig(
    system_instruction=system_instruction,
    tools=admin_tools,
    temperature=0.3,
    )

    memory_lines = [f"- {m.strip()}" for m in (memories or []) if m and m.strip()]
    memory_block = "\n".join(memory_lines[:30])

    history_lines = []
    for turn in (history or [])[-12:]:
        role = "User" if turn.get("role") == "user" else "Assistant"
        history_lines.append(f"{role}: {turn.get('content', '')}")
    history_block = "\n".join(history_lines)

    prefix_blocks = ""
    if memory_block:
        prefix_blocks += f"SAVED USER MEMORIES (same user & company only, persist across logouts):\n{memory_block}\n\n"
    if history_block:
        prefix_blocks += f"RECENT CONVERSATION HISTORY (same user & company only):\n{history_block}\n\n"

    # Case 1: No chunks found -> still allow tools for full company task list / admin edits
    if not chunks:
        general_prompt = (
            prefix_blocks
            + "No matching vector chunks were found in the user's workspace.\n"
            "If the user asks who they are, their codename, or prior notes, check SAVED USER MEMORIES "
            "and RECENT CONVERSATION HISTORY above first.\n"
            "If the user asks for all tasks, task IDs, or to edit a task, use your tools.\n"
            "If they ask a greeting, how-to, triage, or description draft, answer directly.\n\n"
            f"QUESTION:\n{question.strip()}"
        )
        try:
            response = client.models.generate_content(
                model=QA_MODEL,
                contents=general_prompt,
                config=tool_config,
            )
            answer_text = (response.text or "").strip()
        except genai_errors.APIError as exc:
            logger.warning("Gemini APIError in rag_qa (no chunks), falling back to Groq: %s", exc)
            answer_text = _generate_with_groq(general_prompt)

        return RAGAnswerResponse(
            found=bool(answer_text),
            answer=answer_text or NO_RESULTS_MESSAGE,
            citations=[],
        )

    # Case 2: Retrieved chunks exist for this user's company ONLY
    context_blocks = [
    f"[task_id={item['task_id']}, chunk={item['chunk_index']}, distance={item['distance']}]\n{item['chunk_text']}"
    for item in chunks
    ]
    context_text = "\n\n---\n\n".join(context_blocks)

    prompt = (
        prefix_blocks
        + f"RETRIEVED CONTEXT (company_id={company_id} only):\n{context_text}\n\n"
        + f"QUESTION:\n{question.strip()}"
    )

    try:
        response = client.models.generate_content(
            model=QA_MODEL,
            contents=prompt,
            config=tool_config,
        )
        answer_text = (response.text or "").strip()
    except genai_errors.APIError as exc:
        logger.warning("Gemini APIError in rag_qa (with chunks), falling back to Groq: %s", exc)
        answer_text = _generate_with_groq(prompt)

    if not answer_text:
        return RAGAnswerResponse(found=False, answer=NO_RESULTS_MESSAGE, citations=[])

    return RAGAnswerResponse(
        found=True,
        answer=answer_text,
        citations=[],
    )
