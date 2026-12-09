# Nova DataBridge MCP tools

Each call takes a `request` object. The server rejects unknown fields inside the object and alongside it. Both success and tool failure responses include `status`, `synthetic: true`, `duration_ms`, and either `data` or `error`. Failure responses set MCP `isError` and provide an error code with a fixed message. Modern MCP clients receive native `structuredContent` and JSON text. Clients negotiating revisions before `2025-06-18` receive the JSON text form. [FastMCP structured output](https://py.sdk.modelcontextprotocol.io/v1/server/#structured-output)

| Tool | Request and result |
| --- | --- |
| `query_operational_data` | `query_type` is `machine_details`, `maintenance_history`, `incident_history`, or `work_order_history`. All take `machine_id`. History queries also take `start`, `end`, optional `limit`, and optional `newest_first`. Histories default to oldest-first chronology and use the source record ID to break timestamp ties. Results include the database profile, source IDs, event timestamps where available, and a truncation flag. |
| `search_documents` | Takes `query` and optional `top_k`, `document_id`, `version`, and `include_history`. Hits include document, artifact, and chunk IDs, version, physical page, excerpt, rank, and score. `backend` and `score_kind` describe the source and scoring method. |
| `get_sensor_data` | Takes `machine_id`, `sensor_type`, `start`, `end`, and optional `limit`. Returns bounded readings and full-window count, minimum, maximum, mean, units, and sample coverage. |
| `generate_quality_report` | Takes `machine_id`, `start`, and `end`. Returns quality-score statistics and coverage, incident counts, maintenance summaries, representative evidence references, and a list of unavailable metrics. |

Machine-scoped tools use plant-qualified identifiers such as `AUR-NVM-101-01`. The server derives the plant from the machine ID and checks its configured grants. Windows are half-open, at most 200 days, with whole-second, timezone-aware bounds. The server normalizes bounds to UTC. The default result limit for history and sensor calls is 10, with a maximum of 20. The sensor and quality tools process up to 10,000 rows per source in a read-only snapshot and reject denser windows. All tools cap the serialized result payload at 48 KiB. [Source tables and units](DATA_DICTIONARY.md)

Sensor summaries use all stored values in the requested window even when the readings page is truncated. Sample coverage compares actual timestamps with the known eight-hour schedule for the identified fixture. The comparison counts only scheduled frames inside the window. Coverage explicitly identifies windows outside the schedule, partial overlap, and schedules that cannot be established from the fixture metadata. Missing timestamps are capped at 20 with an explicit truncation flag. Quality reports apply the same completeness logic to `quality_score`. Pass rate, defect rate, and production yield are unavailable in these schemas. Incident and maintenance counts are full-window counts. Category buckets and evidence samples are bounded separately.

## Search backends and identity

Standalone search ranks bundled fictional excerpts by the fraction of unique query tokens that occur in the excerpt. Its deterministic tie-breaker uses artifact ID and page. The live adapter uses the DocIntel `POST /api/v1/search` contract inspected at local revision `ab10758f7a12fea71802c8f0c99c4fb2ff3d8eaf`. It sends BM25 requests with the configured short-lived bearer credential. BM25 scores are upstream relevance scores. Both backends return at most 10 hits and 800 characters per excerpt. Upstream replies are capped at 256 KiB and five seconds. A configured upstream failure returns a tool error.

Set `NOVA_STDIO_IDENTITY` for the convenience stdio profile or configure explicit identities and machine scopes through `NOVA_SECURITY_CONFIG`. `NOVA_ALLOWED_PLANTS` sets convenience plant grants and defaults to `AUR`. For Streamable HTTP, the client uses `NOVA_MCP_ACCESS_TOKEN` to present its assigned server credential. For live retrieval, configure `NOVA_DOCINTEL_URL` and the separate `NOVA_DOCINTEL_BEARER_TOKEN`. A remote upstream must be an exact HTTPS origin in `NOVA_DOCINTEL_ALLOWED_ORIGINS`. DocIntel applies its own role filters, and DataBridge marks returned excerpts as untrusted. [Security model](SECURITY.md)

## Examples using the Python MCP client

Run from the repository root with a standalone database generated or `NOVA_DATABASE_PATH` pointing to one. The example dates match the standalone fixture.

```sh
export NOVA_STDIO_IDENTITY=local-dev
uv run --locked nova-databridge-client --list
uv run --locked nova-databridge-client --tool query_operational_data \
  --arguments '{"query_type":"machine_details","machine_id":"AUR-NVM-101-01"}'
uv run --locked nova-databridge-client --tool search_documents \
  --arguments '{"query":"simulator inspection"}'
uv run --locked nova-databridge-client --tool get_sensor_data \
  --arguments '{"machine_id":"AUR-NVM-101-01","sensor_type":"temperature","start":"2025-08-01T00:00:00Z","end":"2025-08-02T00:00:00Z","limit":1}'
uv run --locked nova-databridge-client --tool generate_quality_report \
  --arguments '{"machine_id":"AUR-NVM-101-01","start":"2025-08-01T00:00:00Z","end":"2025-08-02T00:00:00Z"}'
```

To repeat the live DocIntel check, start DocIntel with its synthetic catalog and export its origin and an issued maintenance token in the DataBridge client environment. Query `Lumen Axial Sorter maintenance interval` with `document_id` set to `NOV-MNT-NVM-101`. The verified local instance returned two ranked chunks from `NOV-MNT-NVM-101-v2.0`, on pages 2 and 1. [Local launch and data setup](../README.md)
