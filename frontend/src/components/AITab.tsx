import { useState, type FormEvent } from "react";
import { aiApi, type RAGAnswerResponse, type SemanticSearchHit, type TriageResult } from "../api/ai";
import { ApiError } from "../api/client";

interface AITabProps {
  companyId?: number;
  projectId?: number | null;
}

function formatError(err: unknown): { message: string; isRateLimit: boolean } {
  if (err instanceof ApiError) {
    if (err.status === 401) return { message: "Session expired. Sign in again.", isRateLimit: false };
    if (err.status === 403) return { message: "You do not have permission for this AI action.", isRateLimit: false };
    if (err.status === 429) return { message: `Rate limited: ${err.detail}. Draft kept.`, isRateLimit: true };
    return { message: err.detail, isRateLimit: false };
  }
  return { message: err instanceof Error ? err.message : "Unexpected AI error.", isRateLimit: false };
}

export function AITab({ companyId, projectId = null }: AITabProps) {
  const [question, setQuestion] = useState("");
  const [ragResult, setRagResult] = useState<RAGAnswerResponse | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const [searchHits, setSearchHits] = useState<SemanticSearchHit[]>([]);
  const [triageTitle, setTriageTitle] = useState("");
  const [triageResult, setTriageResult] = useState<TriageResult | null>(null);
  const [syncTaskId, setSyncTaskId] = useState("");
  const [syncStatus, setSyncStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function handleAsk(e: FormEvent) {
    e.preventDefault();
    if (!question.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const res = await aiApi.askRag({
        question: question.trim(),
        company_id: companyId,
        project_id: projectId,
      });
      setRagResult(res);
    } catch (err) {
      setError(formatError(err).message);
    } finally {
      setBusy(false);
    }
  }

  async function handleSearch(e: FormEvent) {
    e.preventDefault();
    if (!searchQuery.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const res = await aiApi.searchRag({
        query: searchQuery.trim(),
        company_id: companyId,
        project_id: projectId,
        limit: 5,
      });
      setSearchHits(Array.isArray(res) ? res : res.results ?? []);
    } catch (err) {
      setError(formatError(err).message);
    } finally {
      setBusy(false);
    }
  }

  async function handleTriage(e: FormEvent) {
    e.preventDefault();
    if (!triageTitle.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const res = await aiApi.triage({
        title: triageTitle.trim(),
        project_id: projectId,
      });
      setTriageResult(res);
    } catch (err) {
      setError(formatError(err).message);
    } finally {
      setBusy(false);
    }
  }

  async function handleSyncTask(e: FormEvent) {
    e.preventDefault();
    const taskId = Number(syncTaskId);
    if (!companyId || !Number.isInteger(taskId) || taskId <= 0) {
      setError("Enter a valid task ID (and ensure company context is loaded).");
      return;
    }
    setBusy(true);
    setError(null);
    setSyncStatus(null);
    try {
      const res = await aiApi.syncTaskChunks({ company_id: companyId, task_id: taskId });
      const count = res.chunk_count ?? res.synced_chunks ?? 0;
      setSyncStatus(`Synced ${count} chunk(s) for task #${taskId}.`);
    } catch (err) {
      setError(formatError(err).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="ai-tab">
      {error && <div role="alert">{error}</div>}
      {syncStatus && <div role="status">{syncStatus}</div>}

      <form onSubmit={handleAsk}>
        <h3>Workspace RAG Q&amp;A</h3>
        <input
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          placeholder="Ask about tasks, specs, or blockers..."
          disabled={busy}
        />
        <button type="submit" disabled={busy}>Ask</button>
      </form>
      {ragResult && (
        <div>
          <p>{ragResult.answer}</p>
          {ragResult.citations && ragResult.citations.length > 0 && (
            <ul>
              {ragResult.citations.map((c, i) => (
                <li key={c.chunk_id ?? i}>
                  Task #{c.task_id ?? "?"}: {c.chunk_text ?? ""}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      <form onSubmit={handleSearch}>
        <h3>Semantic Search</h3>
        <input
          value={searchQuery}
          onChange={(e) => setSearchQuery(e.target.value)}
          placeholder="Search indexed task chunks..."
          disabled={busy}
        />
        <button type="submit" disabled={busy}>Search</button>
      </form>
      {searchHits.length > 0 && (
        <ul>
          {searchHits.map((hit) => (
            <li key={hit.chunk_id}>
              Task #{hit.task_id} (dist {hit.distance}): {hit.chunk_text}
            </li>
          ))}
        </ul>
      )}

      <form onSubmit={handleTriage}>
        <h3>Task Triage</h3>
        <input
          value={triageTitle}
          onChange={(e) => setTriageTitle(e.target.value)}
          placeholder="Task title to classify..."
          disabled={busy}
        />
        <button type="submit" disabled={busy}>Triage</button>
      </form>
      {triageResult && <pre>{JSON.stringify(triageResult, null, 2)}</pre>}

      <form onSubmit={handleSyncTask}>
        <h3>Manual Chunk Sync</h3>
        <input
          value={syncTaskId}
          onChange={(e) => setSyncTaskId(e.target.value)}
          placeholder="Task ID"
          disabled={busy}
        />
        <button type="submit" disabled={busy}>Sync Task</button>
      </form>
    </section>
  );
}