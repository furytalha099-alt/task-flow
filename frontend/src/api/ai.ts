import { apiRequest } from "./client";

export interface RAGQuestionRequest {
  question: string;
  company_id?: number;
  project_id?: number | null;
  limit?: number;
  max_distance?: number;
  user_role?: string;
  actor_user_id?: number | null;
}

export interface RAGCitation {
  chunk_id?: number;
  task_id?: number;
  project_id?: number | null;
  chunk_text?: string;
  distance?: number;
}

export interface RAGAnswerResponse {
  answer: string;
  citations?: RAGCitation[];
  provider?: string;
  model?: string;
}

export interface SemanticSearchRequest {
  query: string;
  company_id?: number;
  project_id?: number | null;
  limit?: number;
  max_distance?: number;
}

export interface SemanticSearchHit {
  chunk_id: number;
  task_id: number;
  project_id: number | null;
  chunk_index: number;
  chunk_text: string;
  distance: number;
}

export interface SyncTaskChunksRequest {
  company_id: number;
  task_id: number;
}

export interface TriageRequest {
  title: string;
  description?: string;
  goal?: string;
  company_id?: number;
  project_id?: number | null;
}

export interface TriageResult {
  priority?: string;
  status?: string;
  summary?: string;
  tags?: string[];
}

export interface TaskAIRequest {
  action?: string;
  prompt?: string;
}

export interface TaskAIResponse {
  output: string;
  model?: string;
}

export interface ProjectAIRequest {
  question: string;
}

export interface ProjectAIResponse {
  answer: string;
  citations?: RAGCitation[];
}

export const aiApi = {
  askRag: (payload: RAGQuestionRequest) =>
    apiRequest<RAGAnswerResponse>("/ai/rag/ask", {
      method: "POST",
      body: JSON.stringify({
        user_role: "member",
        ...payload,
      }),
    }),

  searchRag: (payload: SemanticSearchRequest) =>
    apiRequest<{ results?: SemanticSearchHit[] } | SemanticSearchHit[]>("/ai/rag/search", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  syncTaskChunks: (payload: SyncTaskChunksRequest) =>
    apiRequest<{ synced_chunks?: number; chunk_count?: number }>("/ai/rag/sync-task", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  triage: (payload: TriageRequest) =>
    apiRequest<TriageResult>("/ai/triage", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  askTaskAi: (taskId: number, payload: TaskAIRequest) =>
    apiRequest<TaskAIResponse>(`/tasks/${taskId}/ai`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  askProjectAi: (projectId: number, payload: ProjectAIRequest) =>
    apiRequest<ProjectAIResponse>(`/projects/${projectId}/ai`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
};