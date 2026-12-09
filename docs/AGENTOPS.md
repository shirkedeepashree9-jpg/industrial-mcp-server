# Optional Snap AgentOps integration

The adapter imports Snap AgentOps' actual typed evidence models at runtime, using a local source checkout. DataBridge's server and ordinary client can run independently. The integration was verified against AgentOps revision `db60d6a8e99b3122ebfecf10ae6797d75906df04`. [AgentOps evidence tools](https://github.com/shirkedeepashree9-jpg/Snap-agentops/blob/main/docs/EVIDENCE_TOOLS.md)

## Integration boundary

Snap AgentOps already runs a LangGraph supervisor, research stage, and diagnostic stage with deterministic logic. Its installed workflow calls `DocumentTool.search(query)` before approval and `TelemetryTool.read(scenario)` after approval. Those workflow models contain a document ID and text or one synthetic vibration reading. The richer standalone tools use separate `DocumentSearchInput`, `OperationalDataInput`, `TrustedAccess`, and `ToolResult` types. Ollama inference is planned. The adapter targets the standalone types so an investigation can retain citations and source IDs without lossy conversion into the existing workflow's document and telemetry types. [Workflow architecture](https://github.com/shirkedeepashree9-jpg/Snap-agentops/blob/main/docs/ARCHITECTURE.md) · [Upstream roadmap](https://github.com/shirkedeepashree9-jpg/Snap-agentops/blob/main/docs/ROADMAP.md)

| AgentOps stage | Approved MCP mapping | Evidence retained |
| --- | --- | --- |
| Research before approval | `DocumentSearchInput` to `search_documents` | Document, artifact, and chunk IDs, version, physical page, excerpt, and untrusted-content marker |
| Diagnostics after approval | `OperationalDataInput` to `query_operational_data` for `maintenance_history` and `incident_history` | Database source ID, UTC timestamp, machine ID, and original event fields including any document artifact link |

The adapter intersects dynamic MCP tool discovery with the active stage and trusted AgentOps grants. It passes exact approved document IDs and versions for the bundled corpus, including the maintenance excerpt for `NVM-101` and the quality excerpt for `NVM-105`. Equipment and corpus roles come from the trusted application context. An optional role filter can narrow that context. Each returned hit must match the approved artifact, revision, page, and chunk. The live DocIntel corpus needs its own trusted document-role mapping before adoption.

Operational input requires an exact granted plant and machine pair. History requests use DataBridge's `newest_first` option so its limit is applied using AgentOps ordering. Records are checked against the requested machine, plant, and time window before conversion. The shared history cap is 20. Machine details would need an extra plant name lookup, AgentOps sensor summaries require first and last sample times over the full window, and the anomaly algorithm has no equivalent MCP capability. These requests return an explicit unsupported-input failure. The bridge exposes only the mapped document and history tools.

The operator configures a trusted MCP connection separately from tool arguments. Nova's server role and machine scopes remain in force. The bridge validates the AgentOps input and the mapped Nova input locally, requires native structured output, and validates returned evidence. It has no direct-tool fallback. It returns an AgentOps error for denied, malformed, timed-out, or unavailable calls. Existing AgentOps `adapter` enum values describe the synthetic data source. The transport is known from the configured bridge.

## Adopt later

Construct `AgentOpsMCP(connect, settings)` with a trusted factory such as `partial(connect_http, local_url, token=server_owned_token)` or `partial(connect_stdio, stdio_parameters)`. In a future evidence stage, use the actual persisted investigation and construct `TrustedAccess` from the caller's application grants.

```python
async def research_evidence(run, trusted_access, document_request):
    return await bridge.search_documents(document_request, run=run, access=trusted_access)


async def diagnostic_evidence(run, trusted_access, history_request):
    return await bridge.query_operational(history_request, run=run, access=trusted_access)
```

Call only the method appropriate for the active stage. Keep the existing supervisor, approval transition, and run deadline. The bridge updates `run.usage` and records an attempt event immediately before each SDK tool call. Use those counters as the source for this path to avoid double accounting through the workflow's `invoke_tool` wrapper. Discoveries, connection failures before tool dispatch, and local denials cost zero tool attempts. A lost response after dispatch still counts as an attempt. Input and retained record bytes count toward the AgentOps token proxy. The bridge permits up to two attempts for transient connection or timeout errors, bounded by the two-second default client budget and the remaining run deadline. Local SDK transport teardown can take additional time. A host that needs to persist this evidence should retain the typed records in its investigation model. The adapter does not provide AgentOps user authentication.

## Reproduce the demonstration

Run from the DataBridge repository root. Point `AGENTOPS_CHECKOUT` at a read-only source checkout. Use the existing industrial fixture or generate a new one outside that checkout. The command below uses AgentOps' standard-library generator and its fixed seed, `241106`.

```sh
uv sync --locked --python 3.11
export AGENTOPS_CHECKOUT=/path/to/Snap-agentops
export NOVA_TEST_AGENTOPS_DB="$(mktemp -d)/industrial.sqlite3"
.venv/bin/python "$AGENTOPS_CHECKOUT/scripts/seed_industrial.py" --output "$NOVA_TEST_AGENTOPS_DB"
export PYTHONPATH="$AGENTOPS_CHECKOUT/src"
export PYTHONDONTWRITEBYTECODE=1

uv run --locked python -m nova_databridge.agentops_demo \
  --database "$NOVA_TEST_AGENTOPS_DB" --samples 15 --warmup 2 > /tmp/agentops-stdio.json

uv run --locked pytest -q tests/test_agentops.py
```

For Streamable HTTP, start DataBridge on loopback with `NOVA_DATABASE_PATH` set to the same fixture and with the bundled standalone document backend. Configure a local bearer scoped to `AUR-NVM-101-01` and role `engineer` through `NOVA_SECURITY_CONFIG`. Run the following in a client terminal that has the same `NOVA_MCP_ACCESS_TOKEN` value and the setup exports above. The sample runs used `limits.requests_per_minute=600` and `limits.http_requests_per_minute=1200` for HTTP because the measured workload makes 102 tool calls plus discovery and handshake requests. [HTTP startup](TRANSPORTS.md#streamable-http) · [Security configuration example](SECURITY.md)

```sh
uv run --locked python -m nova_databridge.agentops_demo \
  --database "$NOVA_TEST_AGENTOPS_DB" --url http://127.0.0.1:8000/mcp \
  --samples 15 --warmup 2 > /tmp/agentops-http.json
```

## Actual results

These measurements were recorded on DataBridge 0.8.0, before persistent audit logging was added.

The direct path ran AgentOps' native in-process `DocumentSearchTool` over the same DataBridge standalone excerpt backend, and its native read-only `OperationalDataTool` over the exact same SQLite file as DataBridge. Both paths used the same query, document grant, machine, history window, and limits. Every projected evidence record was compared field for field. Each run returned the same one document excerpt and newest three records from each history. Each measured MCP operation used one actual tool attempt. The fixture contains 18 machines, 50,024 sensor readings, 300 maintenance logs, and 150 incident records.

Measurements used Python 3.11.18, MCP SDK 1.30.0, and negotiated MCP `2025-11-25` on macOS 26.6.2 arm64 with a 10-core Apple M1 Pro and 16 GB of RAM. The shared fixture SHA-256 was `ad8c92f279debad867b778b7a20498c4121a4eded2fc4aa6c2db195533e8fe6a`. The client ran sequentially, rotated the path order, and discarded two warm-ups per path and operation. The benchmark reports wall-clock time in milliseconds. Fresh sessions include initialization, discovery, authorization, serialization, and teardown. Reused sessions still discover tools and authorize each operation. In the HTTP case, reuse refers to the SDK connection and HTTP client, while the server remains stateless. The standalone initialization observations were 245.096 ms for stdio and 5.794 ms for the already-running HTTP listener. The reported p95 uses nearest rank over 15 observations and is descriptive for this run.

| Transport | Operation | Direct p50 / p95 | MCP fresh p50 / p95 | MCP reused p50 / p95 |
| --- | --- | ---: | ---: | ---: |
| stdio | Document search | 0.059 / 0.102 | 295.394 / 312.050 | 6.772 / 7.312 |
| stdio | Maintenance history | 0.619 / 0.756 | 303.604 / 315.349 | 13.133 / 13.894 |
| stdio | Incident history | 0.591 / 0.675 | 304.651 / 330.603 | 13.200 / 14.278 |
| Streamable HTTP | Document search | 0.046 / 0.057 | 16.565 / 19.574 | 8.736 / 9.215 |
| Streamable HTTP | Maintenance history | 0.499 / 0.703 | 22.752 / 29.192 | 14.917 / 15.455 |
| Streamable HTTP | Incident history | 0.431 / 0.506 | 22.471 / 25.467 | 14.795 / 25.421 |

Direct calls had the lowest latency and fewer operational dependencies. Their callers import the Python implementations and depend on access to the corpus and database. MCP allows independent clients to discover and call the same service over a standard interface and centralizes database and credential management. It adds protocol negotiation, schema conversion, transport latency, and a service failure boundary. Reusing the client session reduced the observed overhead, particularly when stdio would otherwise spawn Python for every operation. This run measured local evidence retrieval only.

The locked suite passed all 137 tests with the optional AgentOps checkout and fixture available. The integration module contributed 12 mocked contract cases and three real transport cases. The mocked sessions cover policy intersections, validation, retries, counters, and out-of-scope responses. The live checks exercise a real DataBridge subprocess, the loopback HTTP server, and a missing stdio server executable through the official SDK. The benchmark also exercises both transports with actual AgentOps result classes. An AgentOps dashboard investigation using this adapter remains a future adoption step.
