# MCP transports and clients

Run the examples from the repository root with Python 3.11. Install the locked environment and create the standalone fixture if this is a fresh checkout.

```sh
uv sync --locked --python 3.11
uv run --locked python -m nova_databridge.database.seed --output data/local/industrial.sqlite3
```

The client opens a session with the official Python SDK, initializes it, and uses the returned protocol version and capability flags. `--discover` lists the tools, resources, and prompts visible to the authenticated caller. A tool call accepts the fields inside Nova DataBridge's `request` object through `--arguments`. MCP Inspector takes the complete argument object, including `request`.

## stdio

Set the local process identity. The Python client starts and closes the server subprocess for each CLI command. With a custom `--stdio` command, configure that process's identity and environment explicitly.

```sh
export NOVA_STDIO_IDENTITY=local-dev
uv run --locked nova-databridge-client --discover
uv run --locked nova-databridge-client --tool search_documents --arguments '{"query":"simulator inspection"}'
uv run --locked nova-databridge-client --read-resource nova://documents/catalog
uv run --locked nova-databridge-client --get-prompt root_cause_analysis \
  --arguments '{"machine_id":"AUR-NVM-101-01","incident_description":"Fictional vibration anomaly"}'
```

For a client that manages its own subprocess, the server command is `.venv/bin/nova-databridge --transport stdio`. Configure `NOVA_STDIO_IDENTITY` in the subprocess environment. On Windows the console script is under `.venv\Scripts`. The server reserves stdout for newline-delimited MCP messages and writes redacted audit messages to stderr.

## Streamable HTTP

Start the local server with a random development bearer. Keep the token in the environment and share it with the client through a trusted local channel.

```sh
export NOVA_MCP_ACCESS_TOKEN="$(uv run --locked python -c 'from secrets import token_urlsafe; print(token_urlsafe(32))')"
uv run --locked nova-databridge --transport streamable-http --port 8000
```

In a second terminal with the same `NOVA_MCP_ACCESS_TOKEN` value, use the same operations with the HTTP endpoint.

```sh
uv run --locked nova-databridge-client --url http://127.0.0.1:8000/mcp --discover
uv run --locked nova-databridge-client --url http://127.0.0.1:8000/mcp \
  --tool search_documents --arguments '{"query":"simulator inspection"}'
uv run --locked nova-databridge-client --url http://127.0.0.1:8000/mcp \
  --read-resource nova://documents/catalog
uv run --locked nova-databridge-client --url http://127.0.0.1:8000/mcp \
  --get-prompt root_cause_analysis \
  --arguments '{"machine_id":"AUR-NVM-101-01","incident_description":"Fictional vibration anomaly"}'
```

The listener binds to `127.0.0.1`. Initialization exposes server metadata. Every protected request authenticates independently. The server uses stateless JSON responses with no session ID, so no session ownership or resumption state is stored. Requests that supply a session ID receive HTTP 400. Host and Origin checks apply before dispatch. The body cap is 16 KiB, and the admission-to-body deadline and authorized execution budget default to five seconds each. Incomplete uploads receive HTTP 408 and close the connection. Disconnects during body upload release the HTTP slot. Backend work already underway can continue within its own deadline. [Authentication and limits](SECURITY.md)

For admin-only metrics and audit inspection, use the separate management paths on the HTTP listener. A stdio server can provide those same paths on a dedicated loopback listener with `--management-port`. [Management setup](OBSERVABILITY.md)

## Client errors and cleanup

The CLI emits a JSON failure and exits with status 1 for rejected operations, protocol errors, connection errors, and timeouts. Tool failures preserve the application's error code, request ID, and execution duration. Resource and prompt errors preserve the MCP error and its accompanying data. `--timeout SECONDS` sets the client request deadline, which defaults to ten seconds.

Python callers can use `nova_databridge.client.connect_stdio` or `connect_http` as async context managers. They yield the initialized SDK `ClientSession` and `InitializeResult` so multiple operations can share one client connection. Leaving the context closes the SDK streams and the subprocess or HTTP connections.

## MCP Inspector CLI

The commands below use MCP Inspector 2.17.0. Run them from the repository root. The stdio command launches its own server. [Inspector CLI reference](https://github.com/modelcontextprotocol/inspector/blob/main/clients/cli/README.md)

```sh
nova_inspector_stdio() {
  npx --yes @modelcontextprotocol/inspector@2.17.0 --cli .venv/bin/nova-databridge \
    -e NOVA_STDIO_IDENTITY=inspector-local --format json "$@"
}
nova_inspector_stdio --method initialize
nova_inspector_stdio --method tools/list
nova_inspector_stdio --method resources/list
nova_inspector_stdio --method prompts/list
nova_inspector_stdio --method tools/call --tool-name search_documents \
  --tool-args-json '{"request":{"query":"simulator inspection"}}'
nova_inspector_stdio --method resources/read --uri nova://documents/catalog
nova_inspector_stdio --method prompts/get --prompt-name root_cause_analysis \
  --prompt-args machine_id=AUR-NVM-101-01 'incident_description=Fictional vibration anomaly'
```

For HTTP, keep the server running and use the token from the server configuration.

```sh
nova_inspector_http() {
  npx --yes @modelcontextprotocol/inspector@2.17.0 --cli --transport http \
    --server-url http://127.0.0.1:8000/mcp \
    --header "Authorization: Bearer ${NOVA_MCP_ACCESS_TOKEN}" --format json "$@"
}
nova_inspector_http --method initialize
nova_inspector_http --method tools/list
nova_inspector_http --method resources/list
nova_inspector_http --method prompts/list
nova_inspector_http --method tools/call --tool-name search_documents \
  --tool-args-json '{"request":{"query":"simulator inspection"}}'
nova_inspector_http --method resources/read --uri nova://documents/catalog
nova_inspector_http --method prompts/get --prompt-name root_cause_analysis \
  --prompt-args machine_id=AUR-NVM-101-01 'incident_description=Fictional vibration anomaly'
```

## Verified interoperability

| Client | Negotiated MCP versions on both transports | Verified operations |
| --- | --- | --- |
| Official Python MCP SDK 1.30.0 | `2024-11-05`, `2025-03-26`, `2025-06-18`, `2025-11-25` | Initialization, discovery of four tools, three resources and two prompts, authorized synthetic document search, resource read, prompt retrieval, and structured validation errors. The two older versions used JSON text results. The two newer versions returned native structured results and advertised output schemas. |
| MCP Inspector CLI 2.17.0 on Node.js 24.22.1 | `2025-11-25` | Initialization, all three discovery methods, synthetic document search, document catalog read, and root cause prompt retrieval. An unauthenticated HTTP resource read exited with status 1 and returned an authorization error. |

The Streamable HTTP wire checks also cover refused connections, missing credentials, malformed JSON, unsupported protocol and session headers, oversized uploads, interrupted uploads, and body and execution deadlines. Browser-based Inspector and external AI client integrations are outside this verification. [MCP Streamable HTTP specification](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) · [SDK client guide](https://py.sdk.modelcontextprotocol.io/v1/client/)
