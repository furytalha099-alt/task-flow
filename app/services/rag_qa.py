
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

QA_MODEL = os.getenv("GEMINI_QA_MODEL", "gemini-3.8-flash")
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


def answer_workspace_question(
    db: Session,
    company_id: int,
    question: str,
    limit: int = 5,
    max_distance: float = 0.65,
    permitted_task_ids: list[int] | None = None,
) -> RAGAnswerResponse:
    chunks = search_task_chunks(
        db=db,
        company_id=company_id,
        query=question,
        limit=limit,
        max_distance=max_distance,
        permitted_task_ids=permitted_task_ids,
    )
    if not chunks:
        return RAGAnswerResponse(found=False, answer=NO_RESULTS_MESSAGE, citations=[])

    allowed_task_ids = {item["task_id"] for item in chunks}
    context_blocks = [
        f"[task_id={item['task_id']}, chunk={item['chunk_index']}, distance={item['distance']}]\n{item['chunk_text']}"
        for item in chunks
    ]
    context_text = "\n\n---\n\n".join(context_blocks)

    prompt = (
        "You are TaskFlow's grounded workspace assistant. "
        "Answer the user's question using ONLY the retrieved task context below. "
        "Do not invent tasks, statuses, assignees, or deadlines. "
        f"If the context does not answer the question, set found=false and answer='{NO_RESULTS_MESSAGE}'.\n\n"
        f"RETRIEVED CONTEXT:\n{context_text}\n\n"
        f"QUESTION:\n{question.strip()}"
    )

    client = _get_gemini_client()
    try:
        response = client.models.generate_content(
            model=QA_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.1,
                response_mime_type="application/json",
                response_json_schema=RAGAnswerResponse.model_json_schema(),
            ),
        )
        raw_json = response.text
    except genai_errors.APIError:
        raw_json = _generate_with_groq(prompt)

    parsed = RAGAnswerResponse.model_validate_json(raw_json)

    verified_citations = [
        c for c in parsed.citations if c.task_id in allowed_task_ids
    ]

    if not parsed.found or not verified_citations:
        return RAGAnswerResponse(found=False, answer=NO_RESULTS_MESSAGE, citations=[])

    return RAGAnswerResponse(
        found=True,
        answer=parsed.answer.strip(),
        citations=verified_citations,
    )