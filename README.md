# Nova DataBridge

Nova DataBridge is a Python 3.11 Model Context Protocol (MCP) server for the fictional Nova Manufacturing. An investigation can require a maintenance record from SQLite, a technical document from a retrieval service, and a sensor window from a separate table. DataBridge gives MCP clients one read-only interface for those sources, with explicit access scopes, structured results, and traceable evidence.

**Fictional-company disclaimer.** Nova Manufacturing, its facilities, equipment instances, telemetry, and investigations are synthetic portfolio material. This project targets local development and evaluation with fictional evidence.

## Architecture

```mermaid
flowchart LR
    Client["MCP clients<br/>Python SDK / Inspector"] -->|stdio or Streamable HTTP| MCP["FastMCP server"]
    Browser["Optional React dashboard"] --> API["FastAPI gateway"]
    API -->|Caller's bearer over Streamable HTTP| MCP
    API --> Reports["Recorded evaluation artifacts"]
    MCP --> Policy["Authentication, roles, plant and machine grants"]
    Policy --> Handlers["Typed tools, resources, and prompts"]
    Handlers -->|Read-only SQLite| DB[("Synthetic evidence / AgentOps snapshot")]
    Handlers --> Documents{"Document backend"}
    Documents --> Fixture["Bundled excerpts"]
    Documents -->|BM25 API| DocIntel["Optional Nova DocIntel"]
    Policy --> Audit[("Separate audit SQLite")]
    MCP --> Metrics["Admin audit and Prometheus endpoints"]
    Metrics --> Audit
```

[Architecture and trust boundaries](docs/ARCHITECTURE.md) · [Threat model](docs/SECURITY.md) · [Decision records](docs/DECISIONS.md)

## Capability registry

Tools execute typed operations and return synthetic results with source IDs and timestamps where applicable. Resources expose bounded JSON catalogs. Prompts render investigation guidance and treat case text and retrieved evidence as untrusted input.

| Capability | MCP name or URI | Purpose |
| --- | --- | --- |
| Tool | `query_operational_data` | Read machine details, maintenance history, incidents, or work orders through predefined queries |
| Tool | `search_documents` | Retrieve ranked excerpts with document, version, page, and chunk references |
| Tool | `get_sensor_data` | Return bounded sensor observations, statistics, and missing-sample coverage |
| Tool | `generate_quality_report` | Summarize quality observations, incident counts, maintenance completeness, and unavailable metrics |
| Resource | `nova://database/schema` | Approved SQLite tables, column types, and query types |
| Resource | `nova://equipment/catalog` | Authorized plants, fictional machines, equipment types, and sensor units |
| Resource | `nova://documents/catalog` | Authorized synthetic document revisions and source availability |
| Prompt | `root_cause_analysis` | Evidence-anchored investigation for a machine and incident description |
| Prompt | `data_quality_investigation` | Plant-scoped inspection for a time interval and data-quality concern |

[Tool schemas and examples](docs/TOOLS.md) · [Resource contracts](docs/RESOURCES.md) · [Prompt contracts](docs/PROMPTS.md)

## Run locally

Install Python 3.11 and uv 0.13.13. From the repository root, synchronize the locked dependencies and generate the database if it is absent. The generator produces the same synthetic evidence for the same seed and refuses to overwrite an existing file.

```sh
uv sync --locked --python 3.11
uv run --locked python -m nova_databridge.database.seed --output data/local/industrial.sqlite3
```

### stdio

The trusted local launcher sets the client's identity. The Python CLI launches its own MCP subprocess.

```sh
export NOVA_STDIO_IDENTITY=local-dev
uv run --locked nova-databridge-client --discover
uv run --locked nova-databridge-client --tool query_operational_data \
  --arguments '{"query_type":"machine_details","machine_id":"AUR-NVM-101-01"}'
uv run --locked nova-databridge-client --read-resource nova://documents/catalog
uv run --locked nova-databridge-client --get-prompt root_cause_analysis \
  --arguments '{"machine_id":"AUR-NVM-101-01","incident_description":"Fictional vibration anomaly"}'
```

### Streamable HTTP

Generate a local bearer credential and start the loopback server. Use the same token in the client terminal. The convenience token gets the engineer and quality analyst roles. Use `NOVA_SECURITY_CONFIG` for explicit roles and grants, including admin access to audit records.

```sh
export NOVA_MCP_ACCESS_TOKEN="$(uv run --locked python -c 'from secrets import token_urlsafe; print(token_urlsafe(32))')"
uv run --locked nova-databridge --transport streamable-http --port 8000
```

```sh
uv run --locked nova-databridge-client --url http://127.0.0.1:8000/mcp --discover
curl --fail http://127.0.0.1:8000/healthz
```

The same client can be imported from Python.

```python
import asyncio
import os

from nova_databridge.client import connect_http


async def main():
    async with connect_http(
        "http://127.0.0.1:8000/mcp", token=os.environ["NOVA_MCP_ACCESS_TOKEN"],
    ) as (client, initial):
        print(initial.protocolVersion)
        result = await client.call_tool(
            "search_documents", {"request": {"query": "simulator inspection"}},
        )
        print(result.structuredContent)


asyncio.run(main())
```

The official Python client exercised both transports with MCP `2024-11-05`, `2025-03-26`, `2025-06-18`, and `2025-11-25`. Clients on the two older revisions receive JSON text. The newer revisions can receive native structured results and advertised output schemas. [Transport verification](docs/TRANSPORTS.md)

### MCP Inspector

Inspector CLI 2.17.0 exercised both transports. These commands discover the registered tools using your local Python installation or the running HTTP server.

```sh
npx --yes @modelcontextprotocol/inspector@2.17.0 --cli .venv/bin/nova-databridge \
  -e NOVA_STDIO_IDENTITY=inspector-local --method tools/list
npx --yes @modelcontextprotocol/inspector@2.17.0 --cli --transport http \
  --server-url http://127.0.0.1:8000/mcp \
  --header "Authorization: Bearer ${NOVA_MCP_ACCESS_TOKEN}" --method tools/list
```

[Inspector configuration and full commands](docs/TRANSPORTS.md#mcp-inspector-cli)

### Docker Compose and dashboard

With `NOVA_MCP_ACCESS_TOKEN` set, run `docker compose up --build --wait`. The image contains the deterministic standalone fixture and runs as UID 10001. Compose publishes the host port on `127.0.0.1`, checks `/healthz`, and puts audit data in a separate named volume. The AgentOps override mounts a supplied snapshot read-only. [Container configuration and smoke test](docs/CONTAINERS.md)

The optional developer dashboard provides live MCP discovery and execution, authorized audit review, and comparisons from the recorded benchmark files. [Dashboard setup](docs/DASHBOARD.md)

## Optional sibling integrations

- **Document Intelligence RAG.** Supply the exact `NOVA_DOCINTEL_URL` and a short-lived `NOVA_DOCINTEL_BEARER_TOKEN` from the existing DocIntel server. Native local HTTP requires literal loopback. Container deployments can configure an explicitly allowed HTTPS origin. DataBridge uses DocIntel's BM25 search contract. The bundled excerpt backend is the standalone default. [DocIntel setup and verification](docs/TOOLS.md) · [Upstream project](https://github.com/shirkedeepashree9-jpg/document-intelligence-rag)
- **Snap AgentOps.** Point `NOVA_DATABASE_PATH` at a compatible synthetic AgentOps SQLite snapshot, or set `NOVA_AGENTOPS_DB` for Compose. The optional Python bridge maps authorized MCP document and history results into AgentOps evidence models. The standalone adapter was exercised against the actual AgentOps result classes. Adoption into the AgentOps dashboard workflow remains separate. [Adapter and comparison](docs/AGENTOPS.md) · [Database contract and provenance](docs/DATA_DICTIONARY.md) · [Upstream project](https://github.com/shirkedeepashree9-jpg/Snap-agentops)

## Authorization and threat model

| Role | Tools | Resources | Prompts | Audit |
| --- | --- | --- | --- | --- |
| Viewer | — | Document catalog | — | — |
| Engineer | Operational query, document search, sensor data | Three catalogs | Root cause | — |
| Quality analyst | All four tools | Three catalogs | Data quality | — |
| Admin | All four tools | Three catalogs | Both prompts | Audit and metrics |

Roles and scopes come from trusted launcher settings or authenticated bearer credentials. Every role, including admin, is subject to configured plant and machine grants. Threats include forged identities, sibling-plant access, SQL injection, path traversal, DNS rebinding, leaked credentials, and oversized or stalled requests. Controls include fixed query templates with bound parameters, read-only SQLite access, schema validation, exact Host and Origin checks, execution budgets, and redacted audit events. [Threat model and authorization configuration](docs/SECURITY.md) · [Audit inspection](docs/OBSERVABILITY.md)

## Evaluation and measured performance

The labeled evaluation passed **100/100 cases**, including **44/44** intentional rejections, **52/52** evidence references, and **98/98** auditable responses. It observed **0/15** unauthorized executions and **0/15** unauthorized disclosures. Recovery cases covered missing or incompatible SQLite files, upstream unavailability and throttling, and malformed retrieval responses. [Evaluation method and raw output commands](docs/BENCHMARKING.md)

Two full local runs each completed **1,000 MCP calls and 1,000 matched direct calls**, with 250 measured requests per path at concurrency 1, 5, 10, and 20. Both runs had zero measured failures, and all paired evidence matched. Final-run warm medians below use concurrency 1.

| Backend | Direct, by transport pairing | MCP stdio | MCP Streamable HTTP |
| --- | ---: | ---: | ---: |
| SQLite tools | 0.55–0.58 ms | 11.22 ms | 12.85 ms |
| Standalone excerpts | 0.01–0.02 ms | 5.28 ms | 6.91 ms |
| Live DocIntel BM25 | 11.63–11.71 ms | 17.71 ms | 19.90 ms |

The benchmark ran on an **Apple M1 Pro, 10 cores, 16 GiB RAM**, macOS 26.6.2 arm64, Python 3.11.18, and MCP SDK 1.30.0. Observed peak driver RSS was **102.47 MiB**. The highest end-of-cell RSS samples were **79.44 MiB** for a warm DataBridge worker and **132.03 MiB** for DocIntel. The workload made zero metered API or hosted LLM calls, with **US$0 metered API cost**. Electricity and hardware costs were outside this measurement. [Benchmark commands, percentiles, CPU observations, and limitations](docs/BENCHMARKING.md)

MCP adds discovery, authorization, serialization, and durable audit work around the underlying calls. At concurrency 1, fresh DataBridge processes had **299.44–470.58 ms** median elapsed time. Reusing an initialized process reduced that overhead. Warm-ups and valid-request failures are reported separately from intentional rejection cases.

## Limits and release preparation

This is a local synthetic-data integration project. Public deployment would require further review of credential lifecycle, TLS and OAuth, workload isolation, hardening, and recovery. Static limits and metrics are per process. Document access follows the configured retrieval identity, so plant-level database grants do not imply document-level grants. The AgentOps dashboard adoption and containerized cross-project DocIntel topology remain unverified. [Engineering review and release checklist](docs/RELEASE_CHECKLIST.md)

GitHub Actions runs formatting, linting, tests, labeled evaluation, deterministic benchmark smoke checks, dependency and secret scans, a Compose smoke job, and optional frontend checks. [CI workflow](.github/workflows/ci.yml)

## License and acknowledgments

This revision grants no project-wide open-source license. Earlier releases distributed under MIT retain their license. Standalone equipment IDs and names are attributed to the Nova DocIntel contributors. [Third-party notices](THIRD_PARTY_NOTICES.md) · [Synthetic data provenance](docs/DATA_DICTIONARY.md)
