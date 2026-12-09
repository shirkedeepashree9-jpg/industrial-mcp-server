# Nova DataBridge contributor instructions

- Use Python 3.11 and the official MCP SDK version pinned in `pyproject.toml`. Match the installed SDK and official versioned documentation before changing MCP APIs.
- Run `uv sync --locked --python 3.11` and `uv run --locked pytest` from the repository root. Update `uv.lock` with dependency changes.
- Keep MCP handlers small. Validate wire values with Pydantic and access domain data through typed interfaces.
- Use synthetic data with recorded provenance and a compatible license. Keep source credentials, local databases, generated outputs, and confidential or proprietary material out of Git.
- Reserve stdio stdout for MCP messages. Send operational logs to stderr. Keep the starter HTTP server on loopback.
- Future SQLite adapters must use read-only connections, fixed query templates, and bound parameters. Require authorization at every data access boundary.
- Keep capability counts and verification claims accurate. Report benchmark values only with a reproducible run and its conditions.
- Ask for approval before pushing to GitHub or deploying publicly.
