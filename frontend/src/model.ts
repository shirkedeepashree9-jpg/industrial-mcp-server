import type { AuditEvent, Capability, Json, JsonObject, PerformanceGroup } from "./api.ts"

export type Page = "registry" | "playground" | "audit" | "evaluation"
export const pages: { id: Page; label: string; icon: string }[] = [
  { id: "registry", label: "Capability Registry", icon: "grid" },
  { id: "playground", label: "Tool Playground", icon: "terminal" },
  { id: "audit", label: "Audit & Security", icon: "shield" },
  { id: "evaluation", label: "Evaluation Dashboard", icon: "chart" },
]

export const pagesById = Object.fromEntries(pages.map(page => [page.id, page.label])) as Record<Page, string>

export function route(hash: string): { page: Page; tool: string | null } {
  const [name, query] = hash.replace(/^#/, "").split("?", 2)
  const page = pages.find(item => item.id === name)?.id ?? "registry"
  return { page, tool: page === "playground" ? new URLSearchParams(query).get("tool") : null }
}

export function asObject(value: unknown): JsonObject | null {
  return typeof value === "object" && value !== null && !Array.isArray(value) ? value as JsonObject : null
}

export function parseArguments(text: string): JsonObject {
  let parsed: unknown
  try { parsed = JSON.parse(text) } catch { throw new Error("Enter valid JSON before running the tool.") }
  const object = asObject(parsed)
  if (object === null) throw new Error("Arguments must be a JSON object.")
  if (new TextEncoder().encode(text).length > 15_000) throw new Error("Arguments are too large for this request.")
  return object
}

export const pretty = (value: Json | null) => JSON.stringify(value, null, 2)
const windowExample = {
  machine_id: "AUR-NVM-101-01", start: "2025-08-01T00:00:00Z", end: "2025-08-02T00:00:00Z",
}
const examples: Record<string, JsonObject> = {
  query_operational_data: { query_type: "machine_details", machine_id: windowExample.machine_id },
  search_documents: { query: "simulator inspection", top_k: 3 },
  get_sensor_data: { ...windowExample, sensor_type: "vibration", limit: 3 },
  generate_quality_report: windowExample,
}
export const exampleFor = (name: string) => pretty(Object.hasOwn(examples, name) ? examples[name] : {})

export const label = (name: string) => name.replace(/_/g, " ").replace(/\b[a-z]/g, character => character.toUpperCase())
export const capabilityTitle = (capability: Capability) => capability.title || label(capability.name)
export const number = (value: number | null, digits = 2) =>
  value === null || !Number.isFinite(value) ? "—" : new Intl.NumberFormat("en", { maximumFractionDigits: digits }).format(value)

export interface Evidence {
  id: string
  label: string
  details: string
}

export function evidenceFrom(response: JsonObject): Evidence[] {
  const data = asObject(response.data)
  if (response.status !== "ok" || !data) return []
  const hits = Array.isArray(data.hits) ? data.hits : []
  const records = ["records", "readings", "evidence"].flatMap(key => Array.isArray(data[key]) ? data[key] as Json[] : [])
  const references = new Map<string, Evidence>()
  for (const raw of hits) {
    const row = asObject(raw)
    if (!row || typeof row.chunk_id !== "string" || typeof row.document_id !== "string") continue
    const details = [row.artifact_id, typeof row.version === "string" ? `v${row.version}` : null,
      typeof row.page_number === "number" ? `page ${row.page_number}` : null].filter(Boolean).join(" · ")
    references.set(row.chunk_id, { id: row.chunk_id, label: row.document_id, details })
  }
  for (const raw of records) {
    const row = asObject(raw)
    if (!row || typeof row.source_id !== "string") continue
    const details = [row.machine_id, row.observed_at, row.source_artifact_id].filter(value => typeof value === "string").join(" · ")
    references.set(row.source_id, { id: row.source_id, label: typeof row.table === "string" ? label(row.table) : "Source record", details })
  }
  return [...references.values()]
}

export function filterAudit(
  events: AuditEvent[], status: AuditEvent["status"] | "", authorization: AuditEvent["authorization"] | "", event: string,
): AuditEvent[] {
  return events.filter(row => (!status || row.status === status) && (!authorization || row.authorization === authorization)
    && (!event || (event === "timeout" ? ["timeout", "request_body_timeout"].includes(row.error_class ?? "")
      : ["rate_limited", "upstream_rate_limited"].includes(row.error_class ?? ""))))
}

export function sumMeasured(groups: PerformanceGroup[], path: PerformanceGroup["path"]): number | null {
  const observed = groups.filter(group => group.path === path)
  return observed.length ? observed.reduce((sum, group) => sum + group.successful + group.failed, 0) : null
}
