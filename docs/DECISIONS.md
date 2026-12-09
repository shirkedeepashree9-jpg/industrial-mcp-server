# Architecture decisions

## ADR 001 · Official FastMCP maintenance line

The default `python3` on the implementation machine was Python 3.9.6. A separate Python 3.11.18 interpreter was available. No MCP SDK was installed in that interpreter before setup. An isolated install confirmed that `mcp==1.30.0` exposes `FastMCP`, `ClientSession`, and `streamable_http_client` with HTTPX injection. The official SDK v2 documentation records the rename from `FastMCP` to `MCPServer` and the change to client APIs. Use the pinned v1 maintenance line to meet the FastMCP and HTTPX requirements. Re-evaluate the v2 migration before expanding the deployment surface. [Official v1 documentation](https://py.sdk.modelcontextprotocol.io/v1/), [SDK release](https://github.com/modelcontextprotocol/python-sdk/releases/tag/v1.30.0), [v2 migration guide](https://py.sdk.modelcontextprotocol.io/migration/)

## ADR 002 · Simple transport state

Use a subprocess session for stdio and stateless JSON responses for local Streamable HTTP. The starter tool is deterministic from its request and requires no session state. Elicitations, subscriptions, and resumable sessions would require revisiting this choice.

## ADR 003 · Versioned synthetic data boundaries

Use SQLite and reproducible local fixtures for independent evaluation. Future optional Nova adapters will map external schemas to the same response models and record upstream revision, fixture hash, schema version, and license. Use stable IDs so evaluation cases can join equipment types, plant-specific machine instances, observations, and document artifact versions. [DocIntel data guide](https://github.com/shirkedeepashree9-jpg/document-intelligence-rag/tree/main/data), [AgentOps data dictionary](https://github.com/shirkedeepashree9-jpg/Snap-agentops/blob/main/docs/DATA_DICTIONARY.md)

## ADR 004 · Locked local builds and MIT project license

Lock runtime and development Python dependencies with uv and specify the build backend version in `pyproject.toml`. Use the same lock in local development, CI, and Docker. License original project code and documentation under MIT. Track dependency terms and retain upstream notices for any future imported fixtures.
