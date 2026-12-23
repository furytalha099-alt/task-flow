import { useState, type FormEvent } from "react";
import { aiApi, type RAGAnswerResponse, type SemanticSearchHit, type TriageResult } from "../api/ai";
import { ApiError } from "../api/client";

interface AITabProps {
  companyId?: number;
  projectId?: number | null;
}

function formatError(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 401) return "Session expired. Sign in again.";
    if (err.status === 403) return "You do not have permission for this AI action.";
    if (err.status === 429) return `Rate limited: ${err.detail}. Draft kept.`;
    return err.detail;
  }
  return err instanceof Error ? err.message : "Unexpected AI error.";
}

export function AITab({ companyId, projectId = null }: AITabProps) {
  const [query, setQuery] = useState("");
  const [syncTaskId, setSyncTaskId] = useState("");

  const [ragResult, setRagResult] = useState<RAGAnswerResponse | null>(null);
  const [searchHits, setSearchHits] = useState<SemanticSearchHit[]>([]);
  const [triageResult, setTriageResult] = useState<TriageResult | null>(null);
  const [syncStatus, setSyncStatus] = useState<string | null>(null);

  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function handleRun(e: FormEvent) {
    e.preventDefault();
    const text = query.trim();
    if (!text) return;

    setBusy(true);
    setError(null);
    setSyncStatus(null);
    setTriageResult(null);

    const parsedTaskId = Number(syncTaskId.trim());
    const shouldSync =
      Boolean(companyId) && Number.isInteger(parsedTaskId) && parsedTaskId > 0;

    const askPromise = aiApi.askRag({
      question: text,
      company_id: companyId,
      project_id: projectId,
    });
    const searchPromise = aiApi.searchRag({
      query: text,
      company_id: companyId,
      project_id: projectId,
      limit: 5,
    });
    const triagePromise = companyId
      ? aiApi.triage({
          title: text,
          goal: text,
          company_id: companyId,
          project_id: projectId,
        })
      : Promise.resolve(null);
    const syncPromise = shouldSync
      ? aiApi.syncTaskChunks({ company_id: companyId!, task_id: parsedTaskId })
      : Promise.resolve(null);

    const [askSettled, searchSettled, triageSettled, syncSettled] = await Promise.allSettled([
      askPromise,
      searchPromise,
      triagePromise,
      syncPromise,
    ]);

    const errors: string[] = [];

    if (askSettled.status === "fulfilled") {
      setRagResult(askSettled.value);
    } else {
      setRagResult(null);
      errors.push(`Answer: ${formatError(askSettled.reason)}`);
    }

    if (searchSettled.status === "fulfilled") {
      const raw = searchSettled.value;
      setSearchHits(Array.isArray(raw) ? raw : raw.results ?? []);
    } else {
      setSearchHits([]);
      errors.push(`Search: ${formatError(searchSettled.reason)}`);
    }

    if (triageSettled.status === "fulfilled") {
      setTriageResult(triageSettled.value);
    } else {
      errors.push(`Triage: ${formatError(triageSettled.reason)}`);
    }

    if (shouldSync && syncSettled.status === "fulfilled" && syncSettled.value) {
      const count = syncSettled.value.chunk_count ?? syncSettled.value.synced_chunks ?? 0;
      setSyncStatus(`Synced ${count} chunk(s) for task #${parsedTaskId}.`);
    } else if (shouldSync && syncSettled.status === "rejected") {
      errors.push(`Sync: ${formatError(syncSettled.reason)}`);
    } else if (!shouldSync && syncTaskId.trim()) {
      setSyncStatus("Skipped sync: enter a valid positive Task ID with company context.");
    }

    if (errors.length > 0) {
      setError(errors.join(" | "));
    }

    setBusy(false);
  }

  return (
    <section style={{ maxWidth: 860, margin: "0 auto", padding: "28px 24px", color: "#f1f5f9" }}>
      {/* Header */}
      <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 16 }}>
        <h2 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>Gemini</h2>
        <span
          style={{
            fontSize: 11,
            fontWeight: 600,
            padding: "3px 9px",
            borderRadius: 999,
            background: "rgba(56, 189, 248, 0.14)",
            color: "#38bdf8",
            border: "1px solid rgba(56, 189, 248, 0.3)",
          }}
        >
          Unified Engine
        </span>
      </div>

      {/* Single Bar (Answer + Search + Triage + optional Task ID Sync) */}
      <form
        onSubmit={handleRun}
        style={{
          display: "flex",
          gap: 10,
          alignItems: "center",
          background: "#0f172a",
          border: "1px solid #1e293b",
          borderRadius: 14,
          padding: 12,
          boxShadow: "0 10px 30px rgba(0,0,0,0.35)",
        }}
      >
        <input
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Ask Gemini, search tasks, and triage in one shot..."
          disabled={busy}
          style={{
            flex: 1,
            padding: "12px 14px",
            borderRadius: 10,
            border: "1px solid #334155",
            background: "#020617",
            color: "#f8fafc",
            fontSize: 14,
            outline: "none",
          }}
        />
        <input
          value={syncTaskId}
          onChange={(e) => setSyncTaskId(e.target.value)}
          placeholder="Sync ID (opt)"
          disabled={busy}
          title="Optional Task ID to re-sync chunks during this run"
          style={{
            width: 112,
            padding: "12px 10px",
            borderRadius: 10,
            border: "1px solid #334155",
            background: "#020617",
            color: "#cbd5e1",
            fontSize: 13,
            outline: "none",
          }}
        />
        <button
          type="submit"
          disabled={busy || !query.trim()}
          style={{
            padding: "0 22px",
            height: 44,
            borderRadius: 10,
            border: "none",
            background: busy || !query.trim() ? "#334155" : "#2563eb",
            color: "#fff",
            fontSize: 14,
            fontWeight: 600,
            cursor: busy || !query.trim() ? "not-allowed" : "pointer",
            whiteSpace: "nowrap",
          }}
        >
          {busy ? "Running..." : "Run"}
        </button>
      </form>

      {error && (
        <div
          role="alert"
          style={{
            marginTop: 14,
            padding: "10px 14px",
            borderRadius: 8,
            background: "rgba(239, 68, 68, 0.12)",
            border: "1px solid rgba(239, 68, 68, 0.35)",
            color: "#fca5a5",
            fontSize: 13,
          }}
        >
          {error}
        </div>
      )}

      {syncStatus && (
        <div
          role="status"
          style={{
            marginTop: 14,
            padding: "10px 14px",
            borderRadius: 8,
            background: "rgba(34, 197, 94, 0.12)",
            border: "1px solid rgba(34, 197, 94, 0.35)",
            color: "#86efac",
            fontSize: 13,
          }}
        >
          {syncStatus}
        </div>
      )}

      {/* Unified Output Stack */}
      {(ragResult || triageResult || searchHits.length > 0) && (
        <div style={{ marginTop: 20, display: "flex", flexDirection: "column", gap: 16 }}>
          {ragResult && (
            <div
              style={{
                background: "#0f172a",
                border: "1px solid #1e293b",
                borderRadius: 12,
                padding: 18,
              }}
            >
              <div style={{ fontSize: 11, fontWeight: 700, color: "#38bdf8", textTransform: "uppercase", marginBottom: 8 }}>
                1. Answer &amp; Citations
              </div>
              <p style={{ margin: 0, fontSize: 14, lineHeight: 1.65, color: "#e2e8f0", whiteSpace: "pre-wrap" }}>
                {ragResult.answer}
              </p>
              {ragResult.citations && ragResult.citations.length > 0 && (
                <div style={{ marginTop: 14, paddingTop: 12, borderTop: "1px solid #1e293b", display: "flex", flexDirection: "column", gap: 6 }}>
                  {ragResult.citations.map((c, i) => (
                    <div
                      key={c.chunk_id ?? i}
                      style={{
                        padding: "8px 12px",
                        borderRadius: 8,
                        background: "#020617",
                        border: "1px solid #1e293b",
                        fontSize: 12,
                        color: "#cbd5e1",
                      }}
                    >
                      <strong style={{ color: "#38bdf8" }}>Task #{c.task_id ?? "?"}:</strong> {c.chunk_text ?? ""}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          {triageResult && (
            <div
              style={{
                background: "#0f172a",
                border: "1px solid #1e293b",
                borderRadius: 12,
                padding: 16,
              }}
            >
              <div style={{ fontSize: 11, fontWeight: 700, color: "#38bdf8", textTransform: "uppercase", marginBottom: 8 }}>
                2. Triage Classification
              </div>
              <pre style={{ margin: 0, fontSize: 12, color: "#e2e8f0", overflowX: "auto" }}>
                {JSON.stringify(triageResult, null, 2)}
              </pre>
            </div>
          )}

          {searchHits.length > 0 && (
            <div
              style={{
                background: "#0f172a",
                border: "1px solid #1e293b",
                borderRadius: 12,
                padding: 16,
              }}
            >
              <div style={{ fontSize: 11, fontWeight: 700, color: "#94a3b8", textTransform: "uppercase", marginBottom: 10 }}>
                3. Semantic Matches ({searchHits.length})
              </div>
              <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                {searchHits.map((hit) => (
                  <div
                    key={hit.chunk_id}
                    style={{
                      padding: "10px 12px",
                      borderRadius: 8,
                      background: "#020617",
                      border: "1px solid #1e293b",
                    }}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 4 }}>
                      <span style={{ fontSize: 12, fontWeight: 700, color: "#38bdf8" }}>Task #{hit.task_id}</span>
                      <span style={{ fontSize: 11, color: "#64748b" }}>
                        {typeof hit.distance === "number" ? hit.distance.toFixed(3) : hit.distance}
                      </span>
                    </div>
                    <p style={{ margin: 0, fontSize: 13, color: "#cbd5e1" }}>{hit.chunk_text}</p>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </section>
  );
}