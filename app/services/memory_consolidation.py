import hashlib
import re
from typing import Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AIChatMessage, AIUserMemory

PIN_PREFIXES = ("identity_", "pref_")
CONSOLIDATION_THRESHOLD = 16
KEEP_RECENT_MESSAGES = 12


def load_pinned_memories(
    memories: Sequence[AIUserMemory],
    limit: int = 30,
) -> list[AIUserMemory]:
    """Pin identity_* and pref_* memories first, then fill with newest entries."""
    pinned: list[AIUserMemory] = []
    other: list[AIUserMemory] = []

    for row in memories:
        key = (getattr(row, "memory_key", "") or "").lower()
        if key.startswith(PIN_PREFIXES):
            pinned.append(row)
        else:
            other.append(row)

    remaining = max(0, limit - len(pinned))
    return pinned[:limit] + other[:remaining]


def upsert_user_memory(
    db: Session,
    company_id: int,
    user_id: int,
    memory_key: str,
    memory_value: str,
) -> None:
    existing = db.scalar(
        select(AIUserMemory).where(
            AIUserMemory.company_id == company_id,
            AIUserMemory.user_id == user_id,
            AIUserMemory.memory_key == memory_key,
        )
    )
    if existing is None:
        db.add(
            AIUserMemory(
                company_id=company_id,
                user_id=user_id,
                memory_key=memory_key,
                memory_value=memory_value,
            )
        )
    else:
        existing.memory_value = memory_value


def extract_and_save_memories(
    db: Session,
    company_id: int,
    user_id: int,
    text: str,
) -> None:
    """Extract identity, preference, and explicit remember facts."""
    q_clean = text.strip()
    if not q_clean:
        return

    # 1. Identity ("I'm Talha", "My name is Talha")
    id_match = re.search(
        r"(?:^|\b)(?:i am|i'm|my name is)\s+([a-zA-Z0-9_-]{2,40})",
        q_clean,
        re.IGNORECASE,
    )
    if id_match:
        name_val = id_match.group(1).strip()
        upsert_user_memory(
            db, company_id, user_id, "identity_name", f"User name is {name_val}"
        )

    # 2. Preferences ("I prefer ...", "my timezone is ...", "codename is ...")
    pref_patterns = [
        ("pref_timezone", r"(?:^|\b)(?:my\s+)?timezone\s+is\s+([a-zA-Z0-9_/\-+: ]{2,40})"),
        ("pref_codename", r"(?:^|\b)(?:project\s+)?codename\s+is\s+([a-zA-Z0-9_\- ]{2,40})"),
        ("pref_style", r"(?:^|\b)i\s+prefer\s+([^.\n]{3,120})"),
    ]
    for pref_key, pattern in pref_patterns:
        m = re.search(pattern, q_clean, re.IGNORECASE)
        if m:
            val = m.group(1).strip()
            if val:
                upsert_user_memory(db, company_id, user_id, pref_key, val)

    # 3. Explicit "remember ..." notes
    note_match = re.search(
        r"(?:^|\b)(?:remember(?:\s+(?:this|that))?[:\s]+)(.+)",
        q_clean,
        re.IGNORECASE,
    )
    if note_match:
        fact = note_match.group(1).strip()
        if fact:
            key = "note_" + hashlib.sha256(fact.lower().encode("utf-8")).hexdigest()[:16]
            upsert_user_memory(db, company_id, user_id, key, fact)


def build_summary_memory_key(
    company_id: int,
    user_id: int,
    batch_start_id: int,
    batch_end_id: int,
) -> str:
    raw = f"{company_id}:{user_id}:{batch_start_id}:{batch_end_id}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"summary_{digest}"


def _compact_messages_summary(messages: Iterable[AIChatMessage], max_chars: int = 500) -> str:
    parts: list[str] = []
    total = 0
    for msg in messages:
        role = (getattr(msg, "role", "user") or "user").strip()
        content = re.sub(r"\s+", " ", (getattr(msg, "content", "") or "").strip())
        if not content:
            continue
        snippet = content[:110] + ("..." if len(content) > 110 else "")
        line = f"{role}: {snippet}"
        if total + len(line) > max_chars:
            break
        parts.append(line)
        total += len(line) + 3
    return " | ".join(parts)


def consolidate_old_messages(
    db: Session,
    company_id: int,
    user_id: int,
    threshold: int = CONSOLIDATION_THRESHOLD,
    keep_recent: int = KEEP_RECENT_MESSAGES,
) -> str | None:
    """Summarize older messages past keep_recent into ai_user_memories (summary_<hash>)."""
    all_rows = (
        db.execute(
            select(AIChatMessage)
            .where(
                AIChatMessage.company_id == company_id,
                AIChatMessage.user_id == user_id,
            )
            .order_by(AIChatMessage.created_at.asc(), AIChatMessage.id.asc())
        )
        .scalars()
        .all()
    )
    if len(all_rows) <= threshold:
        return None

    older_batch = all_rows[:-keep_recent]
    if not older_batch:
        return None

    batch_start_id = older_batch[0].id
    batch_end_id = older_batch[-1].id
    summary_key = build_summary_memory_key(company_id, user_id, batch_start_id, batch_end_id)

    # Skip if this exact batch is already summarized
    existing = db.scalar(
        select(AIUserMemory).where(
            AIUserMemory.company_id == company_id,
            AIUserMemory.user_id == user_id,
            AIUserMemory.memory_key == summary_key,
        )
    )
    if existing is not None:
        return None

    summary_text = _compact_messages_summary(older_batch)
    if not summary_text:
        return None

    upsert_user_memory(db, company_id, user_id, summary_key, summary_text)
    return summary_key