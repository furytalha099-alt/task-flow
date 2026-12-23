import hashlib
import logging
import math
import os

logger = logging.getLogger(__name__)
from google import genai
from google.genai import types
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.models import Task, TaskChunk

EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIM = 768


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm == 0.0:
        return vec
    return [x / norm for x in vec]


def chunk_text(text: str, max_chars: int = 600, overlap: int = 80) -> list[str]:
    cleaned = " ".join(text.split())
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    chunks: list[str] = []
    start = 0
    step = max(1, max_chars - overlap)
    while start < len(cleaned):
        end = min(len(cleaned), start + max_chars)
        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= len(cleaned):
            break
        start += step
    return chunks


def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _get_gemini_client() -> genai.Client:
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("Set GEMINI_API_KEY in .env to generate embeddings.")
    return genai.Client(api_key=api_key)


import time

def embed_texts(texts: list[str], task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
    if not texts:
        return []
    client = _get_gemini_client()
    last_exc = None
    for attempt in range(3):
        try:
            response = client.models.embed_content(
                model=EMBEDDING_MODEL,
                contents=texts,
                config=types.EmbedContentConfig(
                    task_type=task_type,
                    output_dimensionality=EMBEDDING_DIM,
                ),
            )
            return [_normalize(list(item.values)) for item in response.embeddings]
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
    raise last_exc


def sync_task_chunks(db: Session, company_id: int, task: Task) -> int:
    source_parts = [f"Task: {task.title}", f"Status: {task.status}", f"Priority: {task.priority}"]
    if task.description:
        source_parts.append(f"Details: {task.description}")
    full_text = "\n".join(source_parts)
    content_hash = hash_text(full_text)

    existing = db.scalars(
        select(TaskChunk).where(
            TaskChunk.company_id == company_id,
            TaskChunk.task_id == task.id,
        )
    ).all()

    if existing and all(row.content_hash == content_hash for row in existing):
        return len(existing)

    for row in existing:
        db.delete(row)
    if existing:
        db.flush()

    pieces = chunk_text(full_text)
    if not pieces:
        db.commit()
        return 0

    if os.getenv("ENVIRONMENT", "").lower() == "test":
        vectors = [[0.0] * EMBEDDING_DIM for _ in pieces]
    else:
        try:
            vectors = embed_texts(pieces, task_type="RETRIEVAL_DOCUMENT")
        except Exception as exc:
            logger.warning(
                "RAG chunk embedding failed for task %s (company %s): %s",
                task.id,
                company_id,
                exc,
            )
            return 0

    for idx, (piece, vec) in enumerate(zip(pieces, vectors)):
        db.add(
            TaskChunk(
                company_id=company_id,
                task_id=task.id,
                project_id=task.project_id,
                chunk_index=idx,
                chunk_text=piece,
                content_hash=content_hash,
                embedding=vec,
            )
        )
    db.commit()
    return len(pieces)


def search_task_chunks(
    db: Session,
    company_id: int,
    query: str,
    limit: int = 5,
    max_distance: float = 0.65,
) -> list[dict]:
    cleaned_query = query.strip()
    if not cleaned_query:
        return []

    if os.getenv("ENVIRONMENT", "").lower() == "test":
        chunks = db.scalars(
            select(TaskChunk)
            .where(TaskChunk.company_id == company_id)
            .order_by(TaskChunk.id.asc())
            .limit(limit)
        ).all()
        return [
            {
                "chunk_id": chunk.id,
                "task_id": chunk.task_id,
                "project_id": chunk.project_id,
                "chunk_index": chunk.chunk_index,
                "chunk_text": chunk.chunk_text,
                "distance": 0.1,
            }
            for chunk in chunks
            if 0.1 <= max_distance
        ]

    query_vec = embed_texts([cleaned_query], task_type="RETRIEVAL_QUERY")[0]
    distance_expr = TaskChunk.embedding.cosine_distance(query_vec).label("distance")

    stmt = (
        select(TaskChunk, distance_expr)
        .where(TaskChunk.company_id == company_id)
        .order_by(distance_expr.asc())
        .limit(limit)
    )
    rows = db.execute(stmt).all()

    results: list[dict] = []
    for chunk, dist in rows:
        dist_val = float(dist)
        if dist_val <= max_distance:
            results.append(
                {
                    "chunk_id": chunk.id,
                    "task_id": chunk.task_id,
                    "project_id": chunk.project_id,
                    "chunk_index": chunk.chunk_index,
                    "chunk_text": chunk.chunk_text,
                    "distance": round(dist_val, 4),
                }
            )
    return results