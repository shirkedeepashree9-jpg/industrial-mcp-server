# Optional developer dashboard

The local FastAPI gateway serves the built React and TypeScript dashboard from one origin. The MCP server runs independently and keeps the existing CLI, tools, resources, prompts, and transports. The dashboard connects to its Streamable HTTP endpoint using the official Python MCP client.

## Start locally

Use Python 3.11 and Node.js 22.18 or newer. From the repository root, install the optional Python extra and build the frontend.

```sh
uv sync --locked --extra dashboard
npm --prefix frontend ci
npm --prefix frontend run build
```

Generate the standalone operational fixture if it is absent. Then configure a local admin identity and start both listeners. Keep the token and security configuration in your shell.

```sh
.venv/bin/python -m nova_databridge.database.seed --output data/local/industrial.sqlite3
export NOVA_MCP_ACCESS_TOKEN="$(.venv/bin/python -c 'from secrets import token_urlsafe; print(token_urlsafe(32))')"
export NOVA_SECURITY_CONFIG="$(.venv/bin/python - <<'PY'
import json
import os

print(json.dumps({"http": [{
    "identity": "dashboard-admin",
    "roles": ["admin"],
    "allowed_plants": ["AUR"],
    "token": os.environ["NOVA_MCP_ACCESS_TOKEN"],
}]}))
PY
)"
uv run --locked --extra dashboard nova-databridge --transport streamable-http --port 8000 &
NOVA_DASHBOARD_MCP_PID=$!
uv run --locked --extra dashboard nova-databridge-dashboard
```

Open [the local dashboard](http://127.0.0.1:8400/) and sign in with the local bearer. When finished, stop the dashboard with Ctrl+C and stop the MCP process with `kill "$NOVA_DASHBOARD_MCP_PID"`. Reuse an existing server by sharing its trusted `NOVA_SECURITY_CONFIG` with the gateway. Set `NOVA_DASHBOARD_MCP_URL` or pass `--mcp-url` to select another literal loopback address ending in `/mcp`.

For frontend development, run the gateway with `--dev` and start `npm --prefix frontend run dev`. Vite serves `http://127.0.0.1:5173` and proxies `/api` to the gateway on port 8400. The normal single-origin build has separate Host and Origin checks, disabled public API docs, and a content security policy.

## Pages and access

| Page | Source and policy |
| --- | --- |
| Capability Registry | Discovers tool schemas, resources, and prompts through the authenticated MCP session. Role badges show the roles permitted by the existing authorization policy. Plant and machine grants apply to scoped capabilities. |
| Tool Playground | Validates JSON and the selected tool's input model before making the real MCP call. DataBridge checks the original user's role and data scope again. The page shows the structured result, evidence IDs, server execution time, and gateway round-trip time including session setup. |
| Audit & Security | The gateway and DataBridge's management endpoint both require an admin. The page filters the latest 100 events by outcome, authorization, timeout, or rate limit. Requests rejected by the dashboard gateway are outside the MCP audit. |
| Evaluation Dashboard | Signed-in users can view aggregates from the existing evaluation and performance reports. The page computes median overhead from matching measured MCP and direct responses in the raw results. |

The browser submits the bearer once over the local sign-in request. The gateway holds it in a bounded in-memory session and returns an opaque HttpOnly, SameSite=Strict cookie. Sessions expire after 30 minutes and reset when the gateway restarts. The dashboard bundles no bearer credentials and uses no browser storage for them. The gateway uses the same credential for upstream requests and requires a matching Origin on state-changing browser requests. Use the dashboard on a trusted local machine.

## Recorded benchmark files

The dashboard reads only these files relative to `--results`, which defaults to `benchmarks/results`:

- `local-evaluation/metrics.json`
- `local-1000-final/groups.json`
- `local-1000-final/requests.json`

Missing or invalid reports produce an unavailable state. Run the existing workloads to create the real files and refresh the page. [Benchmark commands](BENCHMARKING.md)

## Tests

```sh
uv run --locked --extra dashboard pytest tests/test_dashboard.py
npm --prefix frontend test
npm --prefix frontend run build
DASHBOARD_TEST_URL=http://127.0.0.1:8400/ \
DASHBOARD_TEST_TOKEN="$NOVA_MCP_ACCESS_TOKEN" \
npm --prefix frontend run test:browser
```

The Chrome test expects the running production build, an admin credential, a standalone DataBridge document fixture, and actual benchmark files. On systems with Chrome at a different path, set `CHROME_BIN` to its executable. It checks all four pages, MCP execution, audit filtering, the mobile layout, and selected WCAG rules with axe-core.

## Visual asset

`frontend/public/inspection-cell.jpg` is original fictional equipment imagery generated with the built-in imagegen tool. The image was resized and encoded for the dashboard bundle.

> Use case: photorealistic-natural. Asset type: panoramic hero photo for a professional industrial developer console. A realistic, clean fictional smart-manufacturing workstation with a brushed-metal automated precision inspection station, glass guarding and a robotic sensor fixture, subtle cyan indicator LEDs, and orderly industrial cabling. Moody deep midnight navy and muted petrol teal lighting, dignified photographic realism, polished enterprise editorial photography, dark enough for a website banner. Compose the focal machinery on the right half, with the left half largely dark navy softly blurred negative space for text added in HTML. Wide landscape crop with enough top and bottom safe area for a short panoramic banner. No text, numbers, logos, people, floating UI, particles, or watermarks.
