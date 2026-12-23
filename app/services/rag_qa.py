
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


def answer_workspace_question(
    db: Session,
    company_id: int,
    question: str,
    limit: int = 5,
    max_distance: float = 0.85,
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

    # Case 1: No tasks found for this user's company -> answer generally (no company data leaked)
    if not chunks:
        general_prompt = (
            "You are TaskFlow's helpful assistant. "
            "No matching tasks were found in the user's workspace. "
            "Answer the user's question directly and helpfully using general knowledge "
            "(for example, break down how to solve a task step by step). "
            "Do NOT invent any company tasks, statuses, assignees, deadlines, or internal data. "
            "Do NOT reference other companies or hidden workspace information. "
            "If the user is asking specifically for their own task status/list, clearly state "
            "that no matching tasks were found in their workspace.\n\n"
            f"QUESTION:\n{question.strip()}"
        )
        try:
            response = client.models.generate_content(
                model=QA_MODEL,
                contents=general_prompt,
                config=types.GenerateContentConfig(temperature=0.3),
            )
            answer_text = (response.text or "").strip()
        except genai_errors.APIError:
            answer_text = _generate_with_groq(general_prompt)

        return RAGAnswerResponse(
            found=False,
            answer=answer_text or NO_RESULTS_MESSAGE,
            citations=[],
        )

    # Case 2: Retrieved chunks exist for this user's company ONLY
    allowed_task_ids = {item["task_id"] for item in chunks}
    context_blocks = [
        f"[task_id={item['task_id']}, chunk={item['chunk_index']}, distance={item['distance']}]\n{item['chunk_text']}"
        for item in chunks
    ]
    context_text = "\n\n---\n\n".join(context_blocks)

    prompt = (
        "You are TaskFlow's grounded workspace assistant. "
        "You have access ONLY to the retrieved task context for the current user's company below. "
        "Never reveal, guess, or invent data from other companies or unretrieved tasks.\n\n"
        "Rules:\n"
        "- If the question is about specific workspace tasks and the context answers it, "
        "answer using the retrieved context, set found=true, and include exact citations with task_id and quote.\n"
        "- If the question asks how to solve a task or is a general question, give a clear, "
        "step-by-step response using general knowledge, tying in the user's retrieved tasks only when relevant.\n"
        "- If the user asks about a specific task that is NOT in the context, do not invent it; "
        "set found=false and clearly state that no matching task was found in their workspace.\n\n"
        f"RETRIEVED CONTEXT:\n{context_text}\n\n"
        f"QUESTION:\n{question.strip()}"
    )

    try:
        response = client.models.generate_content(
            model=QA_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.2,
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

    answer_text = parsed.answer.strip()
    if not answer_text:
        return RAGAnswerResponse(found=False, answer=NO_RESULTS_MESSAGE, citations=[])

    # Keep citations strictly verified to this company's retrieved tasks
    return RAGAnswerResponse(
        found=bool(parsed.found and verified_citations),
        answer=answer_text,
        citations=verified_citations if verified_citations else [],
    )