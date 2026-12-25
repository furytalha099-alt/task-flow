
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from groq import Groq
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from app.services.rag_retrieval import search_task_chunks
import json
import os
from dotenv import load_dotenv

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


from sqlalchemy import inspect
from app.models import Task, User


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
    }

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

        serialized_tasks = []
        for t in tasks:
            assignee_id = next(
                (
                    getattr(t, col)
                    for col in ("assignee_id", "assigned_to_id", "user_id")
                    if col in task_cols and getattr(t, col) is not None
                ),
                None,
            )
            assignee = users_by_id.get(assignee_id) if assignee_id is not None else None
            rel_assignee = getattr(t, "assignee", None)
            assignee_info = _user_summary(assignee or (rel_assignee if isinstance(rel_assignee, User) else None))

            serialized_tasks.append(
                {
                    "id": t.id,
                    "title": getattr(t, "title", None),
                    "status": getattr(t, "status", None),
                    "priority": getattr(t, "priority", None),
                    "description": getattr(t, "description", None),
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

    def update_company_task(
        task_id: int,
        title: str | None = None,
        description: str | None = None,
        status: str | None = None,
        priority: str | None = None,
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

        if not updated_fields:
            return {"ok": False, "error": "No valid fields provided to update."}

        db.commit()
        db.refresh(task)

        return {
            "ok": True,
            "task_id": task.id,
            "updated_fields": updated_fields,
            "title": getattr(task, "title", None),
            "status": getattr(task, "status", None),
            "priority": getattr(task, "priority", None),
            "description": getattr(task, "description", None),
        }

    return (
        [list_company_tasks, list_company_employees, update_company_task]
        if is_admin
        else [list_company_tasks]
    )


def answer_workspace_question(
    db: Session,
    company_id: int,
    question: str,
    limit: int = 5,
    max_distance: float = 0.85,
    user_role: str = "member",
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

    system_instruction = (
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
        "5. COMPANY EMPLOYEES (ADMIN ONLY): When an admin asks for all employees, team members, names, "
        "emails, or roles in their company, call `list_company_employees` and present the full roster clearly. "
        "If a non-admin asks for the full employee roster, politely state that only admins can view it.\n"
        "6. EDITING TASKS (ADMIN ONLY): Only when an admin explicitly asks to edit/update an existing task, "
        "call `update_company_task` with the exact `task_id` and requested fields. Never invent task IDs, "
        "and never claim a task was updated unless the tool returned ok=True.\n"
        "7. STRICT SECURITY & ISOLATION: Never expose password hashes, tokens, or secrets, and never leak, "
        "guess, or fabricate data from other companies. If asked for another company's data, refuse briefly "
        "and clearly."
    )

    tool_config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        tools=admin_tools,
        temperature=0.3,
    )

    # Case 1: No chunks found -> still allow tools for full company task list / admin edits
    if not chunks:
        general_prompt = (
            "No matching vector chunks were found in the user's workspace.\n"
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
        except genai_errors.APIError:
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
        f"RETRIEVED CONTEXT (company_id={company_id} only):\n{context_text}\n\n"
        f"QUESTION:\n{question.strip()}"
    )

    try:
        response = client.models.generate_content(
            model=QA_MODEL,
            contents=prompt,
            config=tool_config,
        )
        answer_text = (response.text or "").strip()
    except genai_errors.APIError:
        answer_text = _generate_with_groq(prompt)

    if not answer_text:
        return RAGAnswerResponse(found=False, answer=NO_RESULTS_MESSAGE, citations=[])

    return RAGAnswerResponse(
        found=True,
        answer=answer_text,
        citations=[],
    )