/* Typed client for the governed analyst agent (/api/analyst/*). */

const API_BASE = import.meta.env.VITE_API_BASE || '';

export interface AnalystStep {
  index: number;
  tool: string;
  arguments: Record<string, unknown>;
  outcome: string;
  detail: string | null;
  duration_ms: number;
  step_hash?: string | null;
}

export interface RunVerification {
  run_id: string;
  valid: boolean;
  run_hash_valid: boolean;
  steps_checked: number;
  first_invalid_step: number | null;
}

export interface AnalystAnswer {
  run_id: string;
  scope: string;
  question: string;
  status: 'COMPLETED' | 'ABSTAINED' | 'FAILED';
  answer: string;
  sql: string | null;
  columns: string[];
  rows: unknown[][];
  row_count: number;
  truncated: boolean;
  chart_png_base64: string | null;
  steps: AnalystStep[];
  latency_ms: number;
  run_hash: string;
  memory_used: string[];
  tokens: { prompt: number; completion: number };
}

export interface AnalystJob {
  job_id: string;
  status: 'PENDING' | 'RUNNING' | 'COMPLETED' | 'FAILED';
  question: string;
  scope: string;
  run_id: string | null;
  error: string | null;
  created_at: string | null;
  completed_at: string | null;
  run?: { run_id: string; answer: string; sql: string | null; status: string; latency_ms: number; steps?: AnalystStep[] };
}

export interface AnalystMemoryItem {
  memory_id: string;
  kind: 'definition' | 'correction' | 'verified_query';
  question: string | null;
  text: string;
  sql: string | null;
  use_count: number;
  created_at: string | null;
}

export interface AnalystCatalog {
  scopes: string[];
  views: { view: string; description: string; columns: { name: string; type: string; description: string }[] }[];
}

async function request<T>(path: string, init?: RequestInit & { scope?: string }): Promise<T> {
  const { scope, ...rest } = init ?? {};
  const response = await fetch(`${API_BASE}/api/analyst${path}`, {
    ...rest,
    headers: {
      'Content-Type': 'application/json',
      ...(scope ? { 'X-Northstar-Scope': scope } : {}),
      ...rest.headers,
    },
  });
  if (!response.ok) {
    let detail = await response.text();
    try {
      const parsed = JSON.parse(detail);
      detail = typeof parsed.detail === 'string' ? parsed.detail : JSON.stringify(parsed.detail);
    } catch {
      /* keep raw text */
    }
    throw new Error(detail || `HTTP ${response.status}`);
  }
  return response.json();
}

export const getCatalog = () => request<AnalystCatalog>('/catalog');

export const askAnalyst = (question: string, scope: string) =>
  request<AnalystAnswer>('/ask', { method: 'POST', body: JSON.stringify({ question }), scope });

export const startJob = (question: string, scope: string) =>
  request<AnalystJob>('/jobs', { method: 'POST', body: JSON.stringify({ question }), scope });

export const getJobs = () => request<AnalystJob[]>('/jobs');
export const getJob = (id: string) => request<AnalystJob>(`/jobs/${id}`);

export const sendFeedback = (runId: string, verdict: 'correct' | 'incorrect', correction?: string) =>
  request<{ memory: AnalystMemoryItem }>(`/runs/${runId}/feedback`, {
    method: 'POST',
    body: JSON.stringify({ verdict, correction }),
  });

export const verifyRun = (runId: string) => request<RunVerification>(`/runs/${runId}/verify`);

export interface AnalystReport {
  report_id: string;
  sheet: string;
  question: string;
  scope: string;
  keep_updated: boolean;
  last_row_count: number | null;
  last_exported_at: string | null;
}

export interface AnalystMonitor {
  monitor_id: string;
  name: string;
  comparison: string;
  threshold: number;
  last_value: number | null;
  last_status: string | null;
  last_checked_at: string | null;
}

export interface AnalystAlert {
  alert_id: string;
  monitor: string | null;
  value: number;
  message: string;
  created_at: string | null;
}

export const sendToSpreadsheet = (runId: string, sheet: string, keepUpdated: boolean, scope: string) =>
  request<{ report: AnalystReport; receipt: { sheet: string; file?: string; rows: number } }>(`/runs/${runId}/spreadsheet`, {
    method: 'POST',
    body: JSON.stringify({ sheet, keep_updated: keepUpdated }),
    scope,
  });

export const csvUrl = (runId: string) => `${API_BASE}/api/analyst/runs/${runId}/export.csv`;
export const getReports = () => request<AnalystReport[]>('/reports');
export const getMonitors = () => request<AnalystMonitor[]>('/monitors');
export const getAlerts = () => request<AnalystAlert[]>('/alerts');

export const getMemory = () => request<AnalystMemoryItem[]>('/memory');
export const addDefinition = (text: string) =>
  request<AnalystMemoryItem>('/memory', { method: 'POST', body: JSON.stringify({ text }) });
