# Nova DataBridge MCP resources

DataBridge publishes three static resources as `application/json`. Each payload includes `schema_version: 1` and `synthetic: true`. Database-backed resources also carry the verified database profile and schema version.

| URI | Resource content | Required role |
| --- | --- | --- |
| `nova://database/schema` | Approved operational tables and join catalogs, their descriptions, allowed column types, primary keys, and predefined query types. | Engineer, quality analyst, or admin |
| `nova://equipment/catalog` | Machine IDs, equipment type IDs and names, plant IDs, line numbers, and observed sensor metric and unit pairs. The inventory includes at most 100 machines and indicates truncation. | Engineer, quality analyst, or admin, within configured plant and machine scopes |
| `nova://documents/catalog` | Synthetic document and artifact IDs, titles, versions, categories, and source availability. The catalog includes at most 100 entries and indicates upstream truncation. | Any authenticated role |

The schema describes the adapter's allowlist. Equipment inventory and sensor availability come from a read-only database snapshot filtered by `NOVA_ALLOWED_PLANTS`. A sensor type is listed when the machine has a stored reading for a supported metric and unit. The standalone document catalog lists bundled excerpts. The DocIntel catalog uses the authenticated `GET /api/v1/documents` endpoint and projects only synthetic records visible to its configured service credential. `indexed_pages` reflects the upstream page count. `bundled_excerpt` means an excerpt is supplied by the standalone fixture. `unavailable` marks a catalog record with no indexed pages.

## Access and errors

Stdio requires a configured launcher identity. HTTP callers present their assigned bearer. The server checks authorization during discovery and retrieval. An unauthenticated caller sees an empty resource list. A viewer sees only the document catalog. Each role uses the configured upstream DocIntel service identity for that catalog. [Local credential setup](SECURITY.md)

| MCP error | Client-facing cause |
| --- | --- |
| `-32003` | The trusted role lacks access to the requested resource. |
| `-32002` | The authorized caller requested an unregistered URI. |
| `-32000` | The configured data source is unavailable or invalid. |
| `-32004` | The identity reached its execution rate limit. |
| `-32005` | The server reached its execution concurrency limit. |
| `-32006` | Execution exceeded the request deadline. |

DataBridge verifies the configured database when reading a database resource. Discovery lists authorized resource definitions even when a source is temporarily unavailable. Unavailable errors carry a fixed message and omit internal details.

## Try through the Python MCP client

From the repository root, generate a standalone database if needed or point `NOVA_DATABASE_PATH` at a supported AgentOps database. These commands use stdio by default. [Local setup](../README.md#synthetic-operational-database)

```sh
export NOVA_STDIO_IDENTITY=local-dev
uv run --locked nova-databridge-client --list-resources
uv run --locked nova-databridge-client --read-resource nova://database/schema
uv run --locked nova-databridge-client --read-resource nova://equipment/catalog
uv run --locked nova-databridge-client --read-resource nova://documents/catalog
uv run --locked pytest tests/test_resources.py
```

For Streamable HTTP, start the loopback server with both credentials configured. Run this in the client environment with its document-reader credential. The first call lists the document catalog. The second returns `access_denied`.

```sh
NOVA_MCP_ACCESS_TOKEN="$NOVA_MCP_DOCUMENT_TOKEN" uv run --locked nova-databridge-client \
  --url http://127.0.0.1:8000/mcp --list-resources
NOVA_MCP_ACCESS_TOKEN="$NOVA_MCP_DOCUMENT_TOKEN" uv run --locked nova-databridge-client \
  --url http://127.0.0.1:8000/mcp --read-resource nova://database/schema
```
