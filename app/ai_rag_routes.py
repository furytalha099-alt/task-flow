from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.database import get_db
from app.main import require_company_member
from app.models import Company, Task, User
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


class SyncTaskChunksRequest(BaseModel):
    company_id: int = Field(gt=0)
    task_id: int = Field(gt=0)


@router.post("/rag/search")
def rag_search(
    payload: SemanticSearchRequest,
    principal=Depends(require_company_member),
    db: Session = Depends(get_db),
) -> dict:
    _, actor = principal

    company_id = actor.id if isinstance(actor, Company) else actor.company_id

    permitted_task_ids = None

    if isinstance(actor, User):
        permitted_task_ids = db.scalars(
            select(Task.id).where(
                Task.company_id == company_id,
                Task.assigned_to_id == actor.id,
            )
        ).all()

    matches = search_task_chunks(
        db=db,
        company_id=company_id,
        query=payload.query,
        limit=payload.limit,
        max_distance=payload.max_distance,
        permitted_task_ids=permitted_task_ids,
    )

    return {
        "company_id": company_id,
        "count": len(matches),
        "results": matches,
    }


@router.post("/rag/ask", response_model=RAGAnswerResponse)
def rag_ask(
    payload: RAGQuestionRequest,
    principal=Depends(require_company_member),
    db: Session = Depends(get_db),
) -> RAGAnswerResponse:
    _, actor = principal

    company_id = actor.id if isinstance(actor, Company) else actor.company_id

    permitted_task_ids = None

    if isinstance(actor, User):
        permitted_task_ids = db.scalars(
            select(Task.id).where(
                Task.company_id == company_id,
                Task.assigned_to_id == actor.id,
            )
        ).all()

    return answer_workspace_question(
        db=db,
        company_id=company_id,
        question=payload.question,
        limit=payload.limit,
        max_distance=payload.max_distance,
        permitted_task_ids=permitted_task_ids,
    )


@router.post("/rag/sync-task")
def rag_sync_task(
    payload: SyncTaskChunksRequest,
    principal=Depends(require_company_member),
    db: Session = Depends(get_db),
) -> dict:
    _, actor = principal

    if not isinstance(actor, Company):
        raise HTTPException(
            status_code=403,
            detail="Only company admins can sync task chunks.",
        )

    company_id = actor.id

    task = db.scalar(
        select(Task).where(
            Task.id == payload.task_id,
            Task.company_id == company_id,
        )
    )

    if task is None:
        raise HTTPException(
            status_code=404,
            detail="Task not found for this company.",
        )

    chunk_count = sync_task_chunks(
        db=db,
        company_id=company_id,
        task=task,
    )

    return {
        "company_id": company_id,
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
    principal=Depends(require_company_member),
    db: Session = Depends(get_db),
) -> TriageResult:
    _, actor = principal

    if isinstance(actor, Company):
        company_id = actor.id
        actor_obj = actor
    elif isinstance(actor, User):
        company_id = actor.company_id
        actor_obj = actor
    else:
        raise HTTPException(status_code=403, detail="Invalid authenticated user.")

    try:
        return await run_triage_workflow(
            db=db,
            company_id=company_id,
            actor=actor_obj,
            goal=payload.goal,
            max_steps=payload.max_steps,
            node_timeout_sec=payload.node_timeout_sec,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except TimeoutError:
        raise HTTPException(status_code=504, detail="Triage workflow timed out.")
    except Exception:
        raise HTTPException(status_code=500, detail="Triage workflow failed.")