import { useState, type FormEvent } from "react";
import { aiApi, type RAGAnswerResponse } from "../api/ai";
import { ApiError } from "../api/client";

interface AITabProps {
  companyId?: number;
  projectId?: number | null;
  actorUserId?: number | null;
  userRole?: string;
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

export function AITab({
  companyId,
  projectId = null,
  actorUserId = null,
  userRole = "member",
}: AITabProps) {
  const [query, setQuery] = useState("");
  const [syncTaskId, setSyncTaskId] = useState("");

  const [ragResult, setRagResult] = useState<RAGAnswerResponse | null>(null);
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

    const parsedTaskId = Number(syncTaskId.trim());
    const shouldSync =
      Boolean(companyId) && Number.isInteger(parsedTaskId) && parsedTaskId > 0;

    const askPromise = aiApi.askRag({
      question: text,
      company_id: companyId,
      project_id: projectId,
      actor_user_id: actorUserId,
      user_role: userRole,
    });
    const syncPromise = shouldSync
      ? aiApi.syncTaskChunks({ company_id: companyId!, task_id: parsedTaskId })
      : Promise.resolve(null);

    const [askSettled, syncSettled] = await Promise.allSettled([askPromise, syncPromise]);

    const errors: string[] = [];

    if (askSettled.status === "fulfilled") {
      setRagResult(askSettled.value);
    } else {
      setRagResult(null);
      errors.push(`Assistant: ${formatError(askSettled.reason)}`);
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
        <h2 style={{ margin: 0, fontSize: 22, fontWeight: 700 }}>TaskFlow AI Assistant</h2>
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
          placeholder="Ask TaskFlow AI Assistant, list/edit tasks, or get step-by-step help..."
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

      {ragResult && (
        <div
          style={{
            marginTop: 20,
            background: "#0f172a",
            border: "1px solid #1e293b",
            borderRadius: 12,
            padding: 18,
          }}
        >
          <p style={{ margin: 0, fontSize: 14, lineHeight: 1.65, color: "#e2e8f0", whiteSpace: "pre-wrap" }}>
            {ragResult.answer}
          </p>
        </div>
      )}
    </section>
  );
}