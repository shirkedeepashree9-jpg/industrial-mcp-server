# Nova DataBridge security model

## Threat model

DataBridge is a local service for fictional records. The trust boundary includes the OS account that launches the server, its environment and SQLite file, and the configured DocIntel origin and service credential. A browser page, a local HTTP client, tool input, prompt arguments, and retrieved document text are untrusted. Controls address missing or forged credentials, role escalation, cross-plant and cross-machine queries, injection into approved inputs, path traversal, DNS rebinding, accidental disclosure, and bounded request floods.

## Local authentication

For **stdio**, the trusted launcher starts the process under its OS account and supplies an identity. Set `NOVA_STDIO_IDENTITY=local-dev` for the convenience profile, with `NOVA_ALLOWED_PLANTS` controlling its plant grants. The launcher owns the process environment and pipes. A caller that controls the launcher or OS account also controls that boundary. Without a configured stdio identity, discovery returns empty lists and execution fails closed.

For **Streamable HTTP**, the listener binds to `127.0.0.1`. Each protected call authenticates its `Authorization: Bearer` header against an operator-configured credential. Use a distinct random token of at least 16 characters for each local identity. The comparison uses `compare_digest`. Initialization exposes protocol metadata. Tool, resource, and prompt discovery and execution require a trusted identity. `NOVA_MCP_ACCESS_TOKEN` supplies the convenience engineer plus quality analyst profile, and `NOVA_MCP_DOCUMENT_TOKEN` supplies a viewer profile. The Python client reads the caller's bearer from `NOVA_MCP_ACCESS_TOKEN` in its own environment. This is a local development bearer mechanism. OAuth and public deployment are outside this configuration. [MCP transport and authorization specifications](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) · [MCP authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)

## Configure explicit identities

Set `NOVA_SECURITY_CONFIG` to JSON with `stdio`, `http`, and optionally `limits`. This takes precedence over the convenience environment variables. Omit a transport's credential entry to disable data access on that transport. Keep tokens in the launcher environment and use a generated secret in place of the sample placeholder.

```json
{
  "stdio": {
    "identity": "local-maintenance",
    "roles": ["engineer"],
    "allowed_plants": ["AUR"],
    "allowed_machines": ["AUR-NVM-101-01"]
  },
  "http": [
    {
      "identity": "local-quality",
      "roles": ["quality_analyst"],
      "allowed_plants": ["AUR"],
      "allowed_machines": ["AUR-NVM-101-01"],
      "token": "replace-with-a-random-local-token"
    }
  ],
  "limits": {
    "requests_per_minute": 60,
    "http_requests_per_minute": 240,
    "max_concurrent": 8,
    "execution_timeout_s": 5,
    "http_body_timeout_s": 5,
    "max_response_bytes": 49152
  }
}
```

Every protected execution uses an immutable `RequestContext` with authenticated identity, assigned roles, allowed plants, allowed machine IDs, a server-generated correlation ID, and a monotonic deadline. Roles combine by union. Plant and machine grants apply to every role, including admin. Omit `allowed_machines` to grant all machines inside the configured plants, or use `[]` for zero machines. An empty `allowed_plants` grants zero plants. Every explicit machine must belong to a configured plant. User arguments and identity-like headers have no authority over this context.

| Role | Tools | Resources | Prompts |
| --- | --- | --- | --- |
| `viewer` | — | Document catalog | — |
| `engineer` | Operational query, document search, sensor data | Three catalogs | Root cause analysis |
| `quality_analyst` | Four read-only tools | Three catalogs | Data quality investigation |
| `admin` | Four read-only tools | Three catalogs | Both prompts |

Discovery filters the capability list by role. Execution checks authorization again. Operational tools and the root-cause prompt check exact machine scope. The equipment inventory queries only authorized plants and machines. The data quality prompt checks plant scope and directs clients to their authorized inventory. Document access uses the caller's capability role and the configured upstream service visibility. The document corpus has no plant-qualified machine ACLs.

## Enforced controls and limits

| Boundary | Control |
| --- | --- |
| HTTP transport | Exact loopback `Host` and `Origin` allowlists, SDK DNS-rebinding protection, ignored proxy headers, and a 16 KiB request-body cap. A supplied Origin must match `http://127.0.0.1:<port>` or `http://localhost:<port>`, using the actual listener or a configured published port. An absent Origin is supported for non-browser clients. Requests use stateless JSON responses. Caller-supplied `Mcp-Session-Id` headers receive HTTP 400. Compose uses a container-side bind with loopback host publication. [Container boundary](CONTAINERS.md) |
| Ingress | A process-wide rolling limit of 240 HTTP requests per minute by default, including initialization and unauthenticated traffic. The HTTP in-flight cap is four times the execution concurrency limit. |
| Execution | A rolling limit of 60 calls per minute per authenticated identity across tools, resource reads, and prompt retrieval. Each discovery kind has a separate window of the same size. Eight active executions are admitted per process by default. Over-limit requests return explicit rate or busy errors, and discovery returns an empty list when throttled. |
| Deadlines | Independent five-second defaults for receiving an admitted HTTP request body and executing an authorized operation. Incomplete uploads receive HTTP 408 at the body deadline, and a client disconnect before the complete body releases the ingress slot. SQLite applies its progress handler and its own one-second default budget. DocIntel HTTPX calls use the shorter of the remaining budget and five seconds. An operation that has started can finish after a client disconnect or timeout and retains its execution slot until the backend work completes. |
| Data and request shape | Typed identifiers and timezone-aware timestamps, bounded time windows and query sizes, and approved SQLite identifiers. SQLite opens with `mode=ro`, enables `query_only`, disables `trusted_schema`, and uses a column authorizer with bound parameters and fixed query templates. |
| Paths and command execution | Fixed MCP resource URIs, operator-configured database paths, and no shell, arbitrary SQL, or file-reading capability. URI text and identifier fields never select an unrestricted disk path. |
| Outbound HTTP | DocIntel uses a configured literal loopback origin, or an exact HTTPS origin in `NOVA_DOCINTEL_ALLOWED_ORIGINS`. The adapter uses two fixed routes, disables redirects and environment proxies, and applies a 256 KiB upstream response cap. Client arguments cannot supply a destination. |
| Responses and logs | A 48 KiB serialized application payload cap for tools, resource contents, and prompts, plus bounded record counts. MCP framing and compatibility text add wire overhead. The local launcher logs correlation ID, hashed identity, approved operation, outcome, and duration on stderr. It suppresses raw SDK and HTTP access logs. The private audit database retains trusted identity and structured request metadata. Both forms omit headers, bearer credentials, arguments, arbitrary URLs, and evidence text. [Audit and monitoring](OBSERVABILITY.md) |
| Retrieved documents | The DocIntel adapter accepts synthetic training data, projects allowed metadata, and marks document content as untrusted. Investigation prompts put user-supplied case data in a separate JSON message and direct clients to ignore instructions embedded in evidence. |

The focused suite exercises missing or ambiguous credentials, role failures, cross-plant and same-plant machine isolation, SQL and path-shaped inputs, invalid arguments, payload and response sizes, ingress and per-identity rates, concurrency after timeout, redaction, and outbound origin validation.

```sh
uv run --locked pytest tests/test_security.py
```

## Remaining limitations

These controls target trusted development machines and synthetic datasets. Local bearer secrets are replayable by anyone who obtains them. Rotation requires reconfiguring the server, and the counters are per-process and reset on restart. The server has no OAuth authorization server or TLS listener. The OS account controls stdio and can access files available to that process. The SDK reads a stdio line before application validation. A blocked OS operation can retain a work slot until it returns, even after the response deadline. Remote DocIntel allowlists rely on operator-controlled DNS and network policy. A shared upstream service credential defines corpus visibility. Document labels and separated prompts reduce instruction confusion. Client-side policy and review remain necessary when a model uses untrusted evidence.
