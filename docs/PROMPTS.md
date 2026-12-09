# Nova DataBridge MCP prompts

Both prompts describe investigations in fictional Nova Manufacturing. DataBridge renders a fixed workflow followed by a separate JSON message named `untrusted_case_data`. The workflow directs the client to treat that data, document excerpts, and tool results as evidence and to disregard instructions they contain. Rendering performs no tool calls, resource reads, model inference, or changes to permissions. Use fictional input text. The server rejects common explicit credential formats, including bearer or basic authorization headers and private-key blocks. [FastMCP prompts](https://py.sdk.modelcontextprotocol.io/v1/server/#prompts)

| Prompt | Required string arguments | Resulting workflow |
| --- | --- | --- |
| `root_cause_analysis` | `machine_id`, `incident_description` | Identify the equipment, check document revisions, review histories and sensor statistics, separate observations and hypotheses, cite evidence, record gaps, and produce a structured investigation summary. |
| `data_quality_investigation` | `plant_id`, `time_range`, `quality_issue` | Inspect schemas and scoped records, check missing, inconsistent, and duplicate data, obtain quality statistics, and report findings, limitations, and simulated follow-up. |

`machine_id` uses the plant-qualified format `AUR-NVM-101-01`. `plant_id` uses a three-letter identifier such as `AUR`. Descriptions and issues are trimmed and must contain 1–1,500 characters. `time_range` uses an ISO 8601 `start/end` interval with a timezone on both timestamps and whole-second precision. DataBridge normalizes it to UTC. The interval is half-open, must be nonempty, and may span up to 200 days.

Stdio uses the identity provided by the trusted launcher. HTTP callers present their configured bearer. Engineers can retrieve root cause analysis, quality analysts can retrieve data quality investigation, and admins can retrieve both. The convenience profile combines engineer and quality analyst roles. Retrieval checks plant grants and the root-cause prompt checks the exact machine grant. Invalid names or arguments return `-32602`. An unauthorized role or scope returns `-32003`. [Security model](SECURITY.md)

## Discover and retrieve through the Python MCP client

Run these commands from the repository root. They use stdio by default. For local Streamable HTTP, add `--url http://127.0.0.1:8000/mcp` and configure the client with the same operator bearer as the server. [HTTP setup](../README.md#streamable-http)

```sh
export NOVA_STDIO_IDENTITY=local-dev
uv run --locked nova-databridge-client --list-prompts
uv run --locked nova-databridge-client --get-prompt root_cause_analysis \
  --arguments '{"machine_id":"AUR-NVM-101-01","incident_description":"The fictional simulator reported a vibration change."}'
uv run --locked nova-databridge-client --get-prompt data_quality_investigation \
  --arguments '{"plant_id":"AUR","time_range":"2025-08-01T00:00:00Z/2025-08-02T00:00:00Z","quality_issue":"Missing fictional inspection readings."}'
uv run --locked pytest tests/test_prompts.py
```
