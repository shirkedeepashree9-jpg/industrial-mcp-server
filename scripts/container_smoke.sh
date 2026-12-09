#!/usr/bin/env bash
# Exercise the release image and Compose services in an isolated test project.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"
python="${NOVA_TEST_PYTHON:-.venv/bin/python}"
scratch=$(mktemp -d)
export NOVA_HOST_PORT
NOVA_HOST_PORT=$("$python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
export NOVA_MCP_ACCESS_TOKEN
NOVA_MCP_ACCESS_TOKEN=$("$python" -c 'from secrets import token_urlsafe; print(token_urlsafe(32))')
if [[ "${GITHUB_ACTIONS:-}" == true ]]; then
  printf '::add-mask::%s\n' "$NOVA_MCP_ACCESS_TOKEN"
fi
unset NOVA_MCP_DOCUMENT_TOKEN NOVA_DOCINTEL_URL NOVA_DOCINTEL_ALLOWED_ORIGINS NOVA_DOCINTEL_BEARER_TOKEN
export NOVA_SECURITY_CONFIG
NOVA_SECURITY_CONFIG=$("$python" -c '
import json, os
print(json.dumps({"http": [{"identity": "container-ci", "roles": ["admin"],
                           "allowed_plants": ["AUR"], "token": os.environ["NOVA_MCP_ACCESS_TOKEN"]}]}))
')
compose=(docker compose --project-name "nova-ci-$$" -f compose.yaml)
trap '"${compose[@]}" down --volumes --remove-orphans; rm -rf -- "$scratch"' EXIT

"${compose[@]}" up --build --wait --wait-timeout 90
"$python" -m nova_databridge.client --discover --stdio \
  docker run --rm -i --network none -e NOVA_STDIO_IDENTITY=container-ci nova-databridge:local > "$scratch/stdio.json"
"$python" -c 'import json, sys; data = json.load(open(sys.argv[1])); assert len(data["tools"]["tools"]) == 4' "$scratch/stdio.json"
verify_request() {
  "$python" - "$NOVA_HOST_PORT" <<'PY'
import asyncio
import os
import sys

from nova_databridge.client import connect_http


async def verify():
    port = sys.argv[1]
    async with connect_http(f"http://127.0.0.1:{port}/mcp", token=os.environ["NOVA_MCP_ACCESS_TOKEN"]) as (client, initial):
        assert initial.protocolVersion == "2025-11-25"
        assert len((await client.list_tools()).tools) == 4
        assert len((await client.list_resources()).resources) == 3
        assert len((await client.list_prompts()).prompts) == 2
        result = await client.call_tool(
            "query_operational_data", {"request": {"query_type": "machine_details", "machine_id": "AUR-NVM-101-01"}},
        )
        assert not result.isError and result.structuredContent["data"]["records"][0]["source_id"] == "AUR-NVM-101-01"
        assert result.structuredContent["synthetic"] is True


asyncio.run(verify())
PY
}
audit_count() {
  "${compose[@]}" exec -T databridge /opt/venv/bin/python -c '
import sqlite3
with sqlite3.connect("file:/var/lib/nova/audit/audit.sqlite3?mode=ro", uri=True) as db:
    print(db.execute("SELECT COUNT(*) FROM audit_events WHERE status = ? AND kind = ?", ("succeeded", "tool")).fetchone()[0])
'
}

verify_request
before=$(audit_count)
test "$before" -ge 1
"${compose[@]}" stop databridge
container=$("${compose[@]}" ps -q --all databridge)
case "$(docker inspect --format '{{.State.ExitCode}}' "$container")" in
  0|143) ;;
  *) printf '%s\n' 'DataBridge exited abnormally during Compose shutdown.' >&2; exit 1 ;;
esac
"${compose[@]}" up --wait --wait-timeout 90
test "$(audit_count)" -ge "$before"

# The same bind-mount boundary also works with a fresh standalone fixture in CI.
export NOVA_AGENTOPS_DB="$scratch/industrial.sqlite3"
"$python" -m nova_databridge.database.seed --output "$NOVA_AGENTOPS_DB"
chmod 0444 "$NOVA_AGENTOPS_DB"
override=("${compose[@]}" -f compose.agentops.yaml)
"${override[@]}" up --wait --wait-timeout 90
container=$("${override[@]}" ps -q databridge)
test "$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/opt/nova/import/industrial.sqlite3"}}{{.RW}}{{end}}{{end}}' "$container")" = false
test "$(docker inspect --format '{{.Config.User}}' "$container")" = "10001:10001"
verify_request
test "$(audit_count)" -gt "$before"
printf '%s\n' 'Compose readiness, MCP discovery, read-only mount, non-root identity, shutdown, and audit persistence passed.'
