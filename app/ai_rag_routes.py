from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.database import get_db
import hashlib
import re
from app.models import AIChatMessage, AIUserMemory, Task, User
from app.services.langgraph_triage import TriageResult, run_triage_workflow
from app.services.rag_qa import RAGAnswerResponse, answer_workspace_question
from app.services.rag_retrieval import search_task_chunks, sync_task_chunks

router = APIRouter(prefix="/ai", tags=["ai-rag"])


class SemanticSearchRequest(BaseModel):
    company_id: int = Field(gt=0)
    query: str = Field(min_length=1, max_length=1000)
    limit: int = Field(default=5, ge=1, le=20)
    max_distance: float = Field(default=0.65, ge=0.0, le=2.0)


class RAGQuestionRequest(BaseModel):
    company_id: int = Field(gt=0)
    question: str = Field(min_length=1, max_length=1500)
    limit: int = Field(default=5, ge=1, le=20)
    max_distance: float = Field(default=0.65, ge=0.0, le=2.0)
    user_role: str = Field(default="member")
    actor_user_id: int | None = Field(default=None, gt=0)


class SyncTaskChunksRequest(BaseModel):
    company_id: int = Field(gt=0)
    task_id: int = Field(gt=0)


@router.post("/rag/search")
def rag_search(payload: SemanticSearchRequest, db: Session = Depends(get_db)) -> dict:
    matches = search_task_chunks(
        db=db,
        company_id=payload.company_id,
        query=payload.query,
        limit=payload.limit,
        max_distance=payload.max_distance,
    )
    return {
        "company_id": payload.company_id,
        "count": len(matches),
        "results": matches,
    }


ADMIN_ROLES = {
    "admin",
    "company_admin",
    "org_admin",
    "super_admin",
    "owner",
    "administrator",
    "tenant_admin",
    "workspace_admin",
}


def _normalize_role(value: object) -> str:
    if hasattr(value, "value"):
        value = value.value
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def _resolve_company_role(
    db: Session,
    user: User,
    company_id: int,
    fallback_role: str = "member",
) -> tuple[str, bool]:
    if getattr(user, "is_admin", False) or getattr(user, "is_superuser", False):
        return "admin", True

    try:
        from app.models import CompanyMembership  # type: ignore

        if hasattr(CompanyMembership, "role"):
            membership_role = db.scalar(
                select(CompanyMembership.role).where(
                    CompanyMembership.user_id == user.id,
                    CompanyMembership.company_id == company_id,
                )
            )
            norm_mem = _normalize_role(membership_role)
            if norm_mem in ADMIN_ROLES:
                return norm_mem, True
            if norm_mem:
                return norm_mem, False
    except ImportError:
        pass

    direct_role = _normalize_role(
        getattr(user, "role", None) or getattr(user, "system_role", None)
    )
    if direct_role in ADMIN_ROLES:
        return direct_role, True
    if direct_role:
        return direct_role, False

    norm_fallback = _normalize_role(fallback_role) or "member"
    return norm_fallback, norm_fallback in ADMIN_ROLES


@router.post("/rag/ask", response_model=RAGAnswerResponse)
def rag_ask(payload: RAGQuestionRequest, db: Session = Depends(get_db)) -> RAGAnswerResponse:
    resolved_user_id = payload.actor_user_id
    if resolved_user_id is None and _normalize_role(payload.user_role) in ADMIN_ROLES:
        from sqlalchemy import func
        from app.models import Company, UserRole

        company = db.scalar(select(Company).where(Company.id == payload.company_id))
        if company is not None and company.admin_email:
            admin_user = db.scalar(
                select(User).where(
                    User.company_id == payload.company_id,
                    func.lower(User.email) == company.admin_email.strip().lower(),
                )
            )
            if admin_user is None:
                # Reuse if email already exists globally, otherwise create an admin profile row
                admin_user = db.scalar(
                    select(User).where(
                        func.lower(User.email) == company.admin_email.strip().lower()
                    )
                )
                if admin_user is None:
                    admin_user = User(
                        email=company.admin_email.strip().lower(),
                        hashed_password=company.admin_hashed_password,
                        role=UserRole.admin.value,
                        is_active=True,
                        company_id=payload.company_id,
                    )
                    db.add(admin_user)
                    db.flush()
            resolved_user_id = admin_user.id

    if resolved_user_id is not None:
        actor = db.scalar(
            select(User).where(
                User.id == resolved_user_id,
                User.company_id == payload.company_id,
            )
        )
        if actor is None:
            raise HTTPException(status_code=404, detail="User not found in this company.")
        effective_role, is_company_admin = _resolve_company_role(
            db=db,
            user=actor,
            company_id=payload.company_id,
            fallback_role=payload.user_role,
        )
    else:
        norm_payload_role = _normalize_role(payload.user_role) or "member"
        effective_role = norm_payload_role
        is_company_admin = norm_payload_role in ADMIN_ROLES

    print(
        "RAG_ASK DEBUG:",
        "company_id=", payload.company_id,
        "actor_user_id=", payload.actor_user_id,
        "resolved_user_id=", resolved_user_id,
        "payload_role=", payload.user_role,
        "effective_role=", effective_role,
        "is_company_admin=", is_company_admin,
    )

    recent_rows = []
    if resolved_user_id is not None:
        recent_rows = (
            db.execute(
                select(AIChatMessage)
                .where(
                    AIChatMessage.company_id == payload.company_id,
                    AIChatMessage.user_id == resolved_user_id,
                )
                .order_by(AIChatMessage.created_at.desc(), AIChatMessage.id.desc())
                .limit(12)
            )
            .scalars()
            .all()
        )
        recent_rows.reverse()

    history_turns = [{"role": r.role, "content": r.content} for r in recent_rows]

    memory_rows = []
    if resolved_user_id is not None:
        memory_rows = (
            db.execute(
                select(AIUserMemory)
                .where(
                    AIUserMemory.company_id == payload.company_id,
                    AIUserMemory.user_id == resolved_user_id,
                )
                .order_by(AIUserMemory.updated_at.desc(), AIUserMemory.id.desc())
                .limit(30)
            )
            .scalars()
            .all()
        )
    saved_memories = [f"{m.memory_key}: {m.memory_value}" for m in memory_rows]
    response = answer_workspace_question(
        db=db,
        company_id=payload.company_id,
        question=payload.question,
        limit=payload.limit,
        max_distance=payload.max_distance,
        user_role=effective_role,
        history=history_turns,
        memories=saved_memories,
    )

    if resolved_user_id is not None:
        q_clean = payload.question.strip()
        db.add(
            AIChatMessage(
                company_id=payload.company_id,
                user_id=resolved_user_id,
                role="user",
                content=q_clean,
            )
        )
        db.add(
            AIChatMessage(
                company_id=payload.company_id,
                user_id=resolved_user_id,
                role="assistant",
                content=response.answer,
            )
        )

        # Save identity ("I'm Talha" / "My name is Talha") across logouts
        id_match = re.search(
            r"(?:^|\b)(?:i am|i'm|my name is)\s+([a-zA-Z0-9_-]{2,40})",
            q_clean,
            re.IGNORECASE,
        )
        if id_match:
            name_val = id_match.group(1).strip()
            existing_name = db.scalar(
                select(AIUserMemory).where(
                    AIUserMemory.company_id == payload.company_id,
                    AIUserMemory.user_id == resolved_user_id,
                    AIUserMemory.memory_key == "identity_name",
                )
            )
            if existing_name is None:
                db.add(
                    AIUserMemory(
                        company_id=payload.company_id,
                        user_id=resolved_user_id,
                        memory_key="identity_name",
                        memory_value=f"User name is {name_val}",
                    )
                )
            else:
                existing_name.memory_value = f"User name is {name_val}"

        # Save explicit "remember ..." notes across logouts
        match = re.search(
            r"(?:^|\b)(?:remember(?:\s+(?:this|that))?[:\s]+)(.+)",
            q_clean,
            re.IGNORECASE,
        )
        if match:
            fact = match.group(1).strip()
            if fact:
                key = "note_" + hashlib.sha256(fact.lower().encode("utf-8")).hexdigest()[:16]
                existing = db.scalar(
                    select(AIUserMemory).where(
                        AIUserMemory.company_id == payload.company_id,
                        AIUserMemory.user_id == resolved_user_id,
                        AIUserMemory.memory_key == key,
                    )
                )
                if existing is None:
                    db.add(
                        AIUserMemory(
                            company_id=payload.company_id,
                            user_id=resolved_user_id,
                            memory_key=key,
                            memory_value=fact,
                        )
                    )
                else:
                    existing.memory_value = fact

        try:
            db.commit()
        except Exception as exc:
            db.rollback()
            print("RAG_PERSIST_ERR:", repr(exc))
            raise

    return response


@router.get("/rag/history")
def rag_history(
    company_id: int,
    actor_user_id: int,
    limit: int = 50,
    db: Session = Depends(get_db),
) -> dict:
    user = db.scalar(
        select(User).where(User.id == actor_user_id, User.company_id == company_id)
    )
    if user is None:
        raise HTTPException(status_code=404, detail="User not found in this company.")

    rows = (
        db.execute(
            select(AIChatMessage)
            .where(
                AIChatMessage.company_id == company_id,
                AIChatMessage.user_id == actor_user_id,
            )
            .order_by(AIChatMessage.created_at.desc(), AIChatMessage.id.desc())
            .limit(max(1, min(limit, 200)))
        )
        .scalars()
        .all()
    )
    rows.reverse()
    return {
        "company_id": company_id,
        "user_id": actor_user_id,
        "messages": [
            {
                "id": r.id,
                "role": r.role,
                "content": r.content,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


@router.delete("/rag/history")
def clear_rag_history(
    company_id: int,
    actor_user_id: int,
    db: Session = Depends(get_db),
) -> dict:
    user = db.scalar(
        select(User).where(User.id == actor_user_id, User.company_id == company_id)
    )
    if user is None:
        raise HTTPException(status_code=404, detail="User not found in this company.")

    deleted = (
        db.query(AIChatMessage)
        .filter(
            AIChatMessage.company_id == company_id,
            AIChatMessage.user_id == actor_user_id,
        )
        .delete(synchronize_session=False)
    )
    db.commit()
    return {"ok": True, "deleted": deleted}


@router.post("/rag/sync-task")
def rag_sync_task(payload: SyncTaskChunksRequest, db: Session = Depends(get_db)) -> dict:
    task = db.scalar(
        select(Task).where(
            Task.id == payload.task_id,
            Task.company_id == payload.company_id,
        )
    )
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found for this company")

    chunk_count = sync_task_chunks(db=db, company_id=payload.company_id, task=task)
    return {
        "company_id": payload.company_id,
        "task_id": task.id,
        "chunks_indexed": chunk_count,
    }

class TriageWorkflowRequest(BaseModel):
    company_id: int = Field(gt=0)
    goal: str = Field(min_length=1, max_length=1500)
    actor_type: str = Field(default="company_admin", pattern="^(company_admin|user)$")
    actor_user_id: int | None = Field(default=None, gt=0)
    max_steps: int = Field(default=8, ge=1, le=20)
    node_timeout_sec: float = Field(default=10.0, gt=0.5, le=60.0)


@router.post("/triage", response_model=TriageResult)
async def run_ai_triage(
    payload: TriageWorkflowRequest,
    db: Session = Depends(get_db),
) -> TriageResult:
    if payload.actor_type == "user" and payload.actor_user_id is None:
        raise HTTPException(status_code=422, detail="actor_user_id is required when actor_type='user'.")

    actor_obj: object
    if payload.actor_type == "user":
        actor_obj = db.scalar(
            select(User).where(
                User.id == payload.actor_user_id,
                User.company_id == payload.company_id,
                User.is_active.is_(True),
            )
        )
        if actor_obj is None:
            raise HTTPException(status_code=404, detail="Active user not found in this company.")
    else:
        actor_obj = {"role": "company_admin", "company_id": payload.company_id}

    try:
        return await run_triage_workflow(
            db=db,
            company_id=payload.company_id,
            actor=actor_obj,
            goal=payload.goal,
            max_steps=payload.max_steps,
            node_timeout_sec=payload.node_timeout_sec,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except TimeoutError:
        raise HTTPException(status_code=504, detail="Triage workflow timed out.")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Triage workflow failed: {exc}")