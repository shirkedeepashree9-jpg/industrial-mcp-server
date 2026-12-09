export type Role = "admin" | "engineer" | "quality_analyst" | "viewer"
export type CapabilityKind = "tool" | "resource" | "prompt"
export type Json = null | boolean | number | string | Json[] | { [key: string]: Json }
export type JsonObject = { [key: string]: Json }

export interface Session {
  identity: string
  roles: Role[]
  can_read_audit: boolean
}

export interface Capability {
  kind: CapabilityKind
  name: string
  title: string | null
  description: string
  roles: Role[]
  input_schema: JsonObject | null
  output_schema: JsonObject | null
  uri: string | null
  mime_type: string | null
  arguments: { name: string; description: string | null; required: boolean }[] | null
}

export interface Registry {
  server: string
  protocol: string
  capabilities: Capability[]
}

export interface ToolOutput {
  is_error: boolean
  elapsed_ms: number
  structured: JsonObject
}

export interface AuditEvent {
  request_id: string
  identity: string | null
  transport: string
  kind: string
  operation: string
  authorization: "allowed" | "denied" | "not_evaluated"
  status: "succeeded" | "failed" | "rejected"
  started_at: string
  completed_at: string
  latency_ms: number
  returned_records: number
  error_class: string | null
}

export interface Metric {
  numerator: number
  denominator: number
  missing: number
}

export type Backend = "database" | "standalone" | "live_rag"
export interface PerformanceGroup {
  backend: Backend
  transport: "stdio" | "streamable-http"
  temperature: "warm" | "cold"
  concurrency: number
  path: "direct" | "mcp"
  successful: number
  failed: number
  p50_ms: number | null
  p95_ms: number | null
  requests_per_second: number
  paired_overhead_ms: number | null
}

export interface EvaluationReport {
  metrics: Record<string, Metric> | null
  groups: PerformanceGroup[]
  notes: string[]
}

export class ApiError extends Error {
  constructor(public readonly status: number, public readonly code: string, message: string) {
    super(message)
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const hasBody = init?.body !== undefined
  let response: Response
  try {
    response = await fetch(path, {
      ...init,
      credentials: "same-origin",
      headers: { Accept: "application/json", ...(hasBody ? { "Content-Type": "application/json" } : {}) },
    })
  } catch (error) {
    if (init?.signal?.aborted) throw error
    throw new ApiError(0, "offline", "The dashboard service is unavailable. Try again.")
  }
  if (response.status === 204) return undefined as T
  const body = await response.json().catch(() => null)
  if (!response.ok) {
    if (response.status === 401 && body?.error?.code === "sign_in_required" && path !== "/api/session") {
      window.dispatchEvent(new Event("nova:expired"))
    }
    throw new ApiError(response.status, body?.error?.code ?? "request_failed",
      body?.error?.message ?? "The dashboard could not complete this request.")
  }
  if (body === null) throw new ApiError(502, "invalid_response", "The dashboard returned an invalid response.")
  return body as T
}

export const dashboard = {
  session: (signal?: AbortSignal) => request<Session>("/api/session", { signal }),
  signIn: (token: string) => request<Session>("/api/session", { method: "POST", body: JSON.stringify({ token }) }),
  signOut: () => request<void>("/api/session", { method: "DELETE" }),
  registry: (signal?: AbortSignal) => request<Registry>("/api/registry", { signal }),
  execute: (tool: string, args: JsonObject) => request<ToolOutput>("/api/tools/call", {
    method: "POST", body: JSON.stringify({ tool, arguments: args }),
  }),
  audit: (signal?: AbortSignal) => request<{ events: AuditEvent[] }>("/api/audit", { signal }),
  evaluation: (signal?: AbortSignal) => request<EvaluationReport>("/api/evaluation", { signal }),
}
