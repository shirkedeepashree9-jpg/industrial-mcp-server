import test from "node:test"
import assert from "node:assert/strict"
import { route, asObject, parseArguments, evidenceFrom, filterAudit, sumMeasured, exampleFor } from "../src/model.ts"

test("route keeps an approved page ID and carries the selected playground tool", () => {
  assert.deepEqual(route("#playground?tool=get_sensor_data"), { page: "playground", tool: "get_sensor_data" })
  assert.deepEqual(route("#private"), { page: "registry", tool: null })
})

test("playground accepts only bounded JSON objects", () => {
  assert.deepEqual(parseArguments('{"machine_id":"AUR-NVM-101-01"}'), { machine_id: "AUR-NVM-101-01" })
  for (const invalid of ["{", "[]", "null", "true", JSON.stringify({ value: "x".repeat(15000) })]) {
    assert.throws(() => parseArguments(invalid))
  }
  assert.equal(asObject(12), null)
  assert.deepEqual(JSON.parse(exampleFor("unknown")), {})
})

test("evidence retains versioned document citations and deduplicates source IDs", () => {
  const sources = evidenceFrom({ status: "ok", data: {
    hits: [{ document_id: "DOC-101", artifact_id: "DOC-101-v2.0", chunk_id: "DOC-101-v2.0-p2", version: "2.0", page_number: 2 }],
    records: [{ source_id: "INC-1", observed_at: "2025-08-01T08:00:00Z" }],
    evidence: [{ source_id: "INC-1", table: "incident_records" }],
  } })
  assert.deepEqual(sources.map(source => source.id), ["DOC-101-v2.0-p2", "INC-1"])
  assert.match(sources[0].details, /v2.0 · page 2/)
  assert.deepEqual(evidenceFrom({ status: "error", data: { records: [{ source_id: "forbidden" }] } }), [])
})

test("audit filters combine enforcement decision, outcome, and limit type", () => {
  const events = [
    { status: "rejected", authorization: "denied", error_class: "rate_limited" },
    { status: "failed", authorization: "allowed", error_class: "timeout" },
    { status: "failed", authorization: "allowed", error_class: "upstream_unavailable" },
    { status: "succeeded", authorization: "allowed", error_class: null },
  ]
  assert.deepEqual(filterAudit(events, "rejected", "denied", "rate"), [events[0]])
  assert.deepEqual(filterAudit(events, "", "allowed", "timeout"), [events[1]])
  assert.equal(filterAudit(events, "succeeded", "denied", "").length, 0)
})

test("recorded benchmark counts preserve missing status", () => {
  const groups = [{ path: "direct", successful: 4, failed: 1 }, { path: "mcp", successful: 5, failed: 0 }]
  assert.equal(sumMeasured(groups, "direct"), 5)
  assert.equal(sumMeasured(groups, "mcp"), 5)
  assert.equal(sumMeasured([], "mcp"), null)
})
