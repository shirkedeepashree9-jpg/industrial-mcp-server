# Audit and monitoring

DataBridge stores completed request events in `data/local/audit.sqlite3`, a private SQLite file owned by the application user. Select another path with `NOVA_AUDIT_DB_PATH`. Startup checks the audit file and its schema and refuses an operational database path, symbolic link, hard link, unrelated database, or file with group or public permissions on POSIX. The operational connection still opens in SQLite read-only mode.

`NOVA_AUDIT_RETENTION_DAYS` defaults to 30 and accepts integers from 1 through 3650. The server deletes expired rows at startup and on subsequent inserts. Audit reads exclude expired rows even if the server has had no recent traffic. Use the same retention setting across processes that share an audit file. In Docker, mount a writable volume owned by UID 10001 at `/app/data/local` to retain audit events after container removal. The audit file contains authenticated identities and should be handled as private operational metadata.

## Event contents

Each event stores its server-generated request ID, authenticated identity if available, transport, operation kind and name, authorization decision, outcome, UTC start and completion timestamps, monotonic latency in milliseconds, number of returned records, and a fixed error classification. Audit readers can match IDs to tool results and to the metadata on resource and prompt responses.

A denied action stores `denied`. An early ingress rejection or rate rejection can have an authenticated identity while its authorization decision remains `not_evaluated`. Record counts describe what was returned, such as document hits, history records, sample rows, quality evidence references, catalog entries, or rendered prompt messages. Successful lists count visible items.

Events cover tool calls, resource reads, prompt retrievals, their discovery requests, HTTP ingress failures, audit listing, and denied management access. Successful metrics scrapes, initialization, pings, notifications, and malformed stdio messages rejected by the SDK are outside these counters. Unknown capability names are recorded as `unknown`. Events contain no request or response bodies, headers, tokens, arbitrary paths, or exception messages. The CLI writes hashed identities in stderr summaries and filters SDK diagnostic logs. If embedding the ASGI app, apply the same logging filter to the host application.

## Local HTTP inspection

Both `GET /management/audit` and `GET /metrics` require a configured bearer identity with the `admin` role. With Streamable HTTP, both are available on the same loopback listener as `/mcp`, on separate routes with their own ingress budget. For stdio, launch the trusted subprocess with `--management-port 9100` to expose those two routes on `127.0.0.1:9100` for that process. The sidecar closes when the stdio process exits.

From the repository root, configure a local admin identity and start the HTTP server. The token below is generated locally. If also using stdio, keep the same trusted configuration in the subprocess environment.

```sh
export NOVA_MCP_ACCESS_TOKEN="$(uv run --locked python -c 'from secrets import token_urlsafe; print(token_urlsafe(32))')"
export NOVA_SECURITY_CONFIG="$(uv run --locked python - <<'PY'
import json
import os

print(json.dumps({
    "stdio": {"identity": "local-dev", "roles": ["engineer"], "allowed_plants": ["AUR"]},
    "http": [{
        "identity": "local-monitor",
        "roles": ["admin"],
        "allowed_plants": ["AUR"],
        "token": os.environ["NOVA_MCP_ACCESS_TOKEN"],
    }],
}))
PY
)"
uv run --locked nova-databridge --transport streamable-http --port 8000
```

With the same bearer value in the client terminal, make a tool call and inspect the results. Audit reads default to the latest 50 rows and accept `limit` from 1 to 100. The response carries `Cache-Control: no-store`.

```sh
uv run --locked nova-databridge-client --url http://127.0.0.1:8000/mcp
curl --fail --silent --show-error \
  -H "Authorization: Bearer ${NOVA_MCP_ACCESS_TOKEN}" \
  'http://127.0.0.1:8000/management/audit?limit=10'
curl --fail --silent --show-error \
  -H "Authorization: Bearer ${NOVA_MCP_ACCESS_TOKEN}" \
  http://127.0.0.1:8000/metrics
```

The operating-system account that owns the audit file can also inspect it directly in read-only mode.

```sh
sqlite3 -readonly "${NOVA_AUDIT_DB_PATH:-data/local/audit.sqlite3}" \
  'SELECT completed_at, request_id, identity, operation, status, error_class
   FROM audit_events ORDER BY completed_at DESC LIMIT 10;'
```

## Metrics

The endpoint emits Prometheus text format 0.0.4. Use the admin bearer with Prometheus' `authorization.credentials_file` setting and restrict the token file to the scraper's OS account. [Prometheus text format](https://prometheus.io/docs/instrumenting/exposition_formats/) · [Prometheus authorization configuration](https://prometheus.io/docs/prometheus/latest/configuration/configuration/#authorization)

| Metric | Meaning |
| --- | --- |
| `nova_databridge_requests_total` | Completed observed requests, by transport and kind |
| `nova_databridge_tool_executions_total` | Successful and failed tool executions. Requests rejected before execution have their own counters. |
| `nova_databridge_unauthorized_requests_total` | Authorization denials |
| `nova_databridge_request_duration_seconds` | Cumulative latency histogram, in seconds |
| `nova_databridge_active_requests` | Requests currently handled by an observed application operation |
| `nova_databridge_timeouts_total` | Execution and HTTP request-body deadline failures |
| `nova_databridge_rate_limit_rejections_total` | Local ingress, discovery, and execution rate-limit rejections |
| `nova_databridge_audit_write_failures_total` | Completed events that the running process could not persist |

Metric labels contain only fixed values for transport, request kind, execution status, and histogram bucket. Each server process keeps its own metrics, which reset when that process restarts. A timed-out request leaves the active gauge when its handler returns. Backend work can retain a separate execution slot until it finishes. An audit store unavailable at launch prevents startup. A runtime SQLite write failure leaves the request outcome intact and emits a redacted stderr alert and write-failure metric.

Run the combined audit, security, and transport tests with `uv run --locked pytest tests/test_observability.py tests/test_security.py tests/test_transports.py`. The real listener tests require loopback socket permission.
