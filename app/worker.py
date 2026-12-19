import os
from arq import create_pool
from arq.connections import RedisSettings
from sqlalchemy import select
from dotenv import load_dotenv
from app.database import SessionLocal
from app.models import Task
from app.services.rag_retrieval import sync_task_chunks

load_dotenv()

def _get_redis_settings() -> RedisSettings:
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        raise RuntimeError("Set REDIS_URL in .env to run the ARQ background worker.")
    return RedisSettings.from_dsn(redis_url)


async def sync_task_embedding_job(ctx: dict, company_id: int, task_id: int) -> dict:
    db = SessionLocal()
    try:
        task = db.scalar(
            select(Task).where(
                Task.id == task_id,
                Task.company_id == company_id,
            )
        )
        if task is None:
            return {"status": "skipped", "reason": "task_not_found", "task_id": task_id}

        chunks_indexed = sync_task_chunks(db=db, company_id=company_id, task=task)
        return {
            "status": "synced",
            "company_id": company_id,
            "task_id": task_id,
            "chunks_indexed": chunks_indexed,
        }
    finally:
        db.close()


async def enqueue_task_chunk_sync(company_id: int, task_id: int) -> None:
    pool = await create_pool(_get_redis_settings())
    try:
        await pool.enqueue_job("sync_task_embedding_job", company_id, task_id)
    finally:
        await pool.aclose()


class WorkerSettings:
    functions = [sync_task_embedding_job]
    redis_settings = (
        RedisSettings.from_dsn(os.getenv("REDIS_URL", "").strip())
        if os.getenv("REDIS_URL", "").strip()
        else RedisSettings()
    )
    max_jobs = 10
    job_timeout = 60