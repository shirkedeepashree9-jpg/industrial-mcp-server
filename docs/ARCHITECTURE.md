# Architecture

## MCP runtime

```mermaid
flowchart LR
    client[Python smoke client or MCP Inspector]
    stdio[stdio subprocess]
    http[Streamable HTTP on 127.0.0.1]
    server[Official SDK FastMCP server]
    tools[Four typed read-only tools]
    resources[Three versioned JSON resources]
    prompts[Two investigation templates]
    sqlite[(Synthetic SQLite)]
    documents[Standalone documents or DocIntel HTTP]
    client --> stdio --> server
    client --> http --> server
    server --> tools
    server --> resources
    server --> prompts
    tools --> sqlite
    tools --> documents
    resources --> sqlite
    resources --> documents
```

- `server.py` applies the trusted credential policy to tools, resources, and prompts registered with FastMCP. Both transports share argument validation, response limits, and operator-defined plant grants. Streamable HTTP maps local bearer credentials to roles at `/mcp`.
- `contracts.py` defines the typed request and response for each tool. FastMCP publishes the generated schemas. The response includes synthetic classification and execution duration.
- `operations.py` calls the SQLite adapter and calculates statistics from full bounded windows. `documents.py` separates bundled lexical fixtures from authenticated DocIntel HTTP retrieval.
- `resources.py` registers three static JSON resources and uses typed projections over the database schema, plant inventory, and document backend.
- `prompts.py` renders two text-only workflows with validated case data in a separate JSON message. Prompt retrieval performs no evidence calls.
- `client.py` discovers and uses tools, resources, and prompts through `ClientSession`. It reads native structured tool results and supports JSON text for legacy MCP clients.

## Operational data adapter

`database/repository.py` provides typed Python reads for plants, machines, sensor readings, maintenance logs, incidents, and work orders. The caller supplies authorized plant grants separately from the query. A read opens a SQLite transaction in read-only mode, verifies the application ID, schema version, and required strict tables, and executes a fixed parameterized query under a column authorizer. A profile identifies the source database in every response. [Data dictionary](DATA_DICTIONARY.md)

## Data sources and planned capabilities

Tool, resource, and prompt handlers use server-owned grants on both transports.

| Data source | Integration boundary |
| --- | --- |
| Standalone SQLite and synthetic sensor data | The versioned generator builds a local database outside the server process. The adapter serves it read-only. |
| Snap AgentOps SQLite | The adapter accepts an operator-selected industrial fixture after validating its schema profile. It preserves plant-qualified machine IDs, metric and unit pairs, and half-open UTC windows. |
| Nova DocIntel corpus | Authenticated BM25 retrieval against the configured DocIntel origin preserves document IDs, artifact and chunk IDs, versions, and physical pages. Standalone mode ranks a separate bundled fixture with the same response contract. |

The operator configures plant scope for operational requests and the DocIntel credential for document retrieval. Documents and database fields enter model context as evidence. [Tool contracts](TOOLS.md) · [Resource contracts](RESOURCES.md) · [Prompt contracts](PROMPTS.md)
