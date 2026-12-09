# Container operation

Use Docker Engine 28 or newer and Docker Compose with support for `up --wait`. The Compose file uses a dedicated bridge network and publishes the selected host port on `127.0.0.1`. Its explicit `0.0.0.0` bind is inside the container. Host and Origin checks allow only literal loopback and localhost with the configured ports. Keep the Compose network scoped to trusted services. [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/)

## Standalone mode

The server image builds the synthetic operational database from seed `41027`, makes it read-only, and installs the core Python dependencies from `uv.lock`. Compose runs the server as UID and GID `10001` with a read-only root filesystem, a bounded writable temporary filesystem, and a separately mounted audit volume. The image retains stdio as its default command for direct launches.

```sh
export NOVA_MCP_ACCESS_TOKEN="$(python3 -c 'from secrets import token_urlsafe; print(token_urlsafe(32))')"
docker compose up --build --wait
curl --fail http://127.0.0.1:8000/healthz
uv run --locked nova-databridge-client --url http://127.0.0.1:8000/mcp --discover
docker compose down
```

Use `NOVA_HOST_PORT` when port 8000 is occupied. The Compose command passes that same value to the server's published-port allowlist. `/healthz` indicates that the operational schema and audit store are readable. The protected MCP and admin endpoints retain their ordinary role checks. Readiness is local to DataBridge and leaves live retrieval checks to actual DocIntel requests.

Compose forwards SIGTERM through its init process. Uvicorn stops accepting new connections and drains work within its configured deadline. Compose grants 35 seconds before forced shutdown. A normal `docker compose down` retains the audit volume. Back up or inspect audit data under your admin policy. [Audit configuration](OBSERVABILITY.md)

Direct stdio smoke commands use the same embedded fixture.

```sh
docker build -t nova-databridge:local .
uv run --locked nova-databridge-client --discover --stdio \
  docker run --rm -i --network none -e NOVA_STDIO_IDENTITY=container-local nova-databridge:local
```

## Existing AgentOps data

Export the absolute path of a compatible synthetic SQLite snapshot. Use a completed standalone database or make a snapshot through SQLite backup if the source is live. Make the snapshot readable by UID 10001. The override maps the snapshot as a read-only file and leaves the application audit volume separate.

```sh
export NOVA_AGENTOPS_DB=/absolute/path/to/industrial.sqlite3
docker compose -f compose.yaml -f compose.agentops.yaml config --quiet
docker compose -f compose.yaml -f compose.agentops.yaml up --build --wait
```

The same boundary can use the standalone fixture for a mount test. The AgentOps database revision, schema, and contents are covered by the application contract tests. [Database contract and provenance](DATA_DICTIONARY.md)

## Optional DocIntel

On the bridge network, configure a reachable HTTPS endpoint using the real DocIntel API. Set `NOVA_DOCINTEL_URL` to its exact origin, include that origin in `NOVA_DOCINTEL_ALLOWED_ORIGINS`, and supply the upstream credential in `NOVA_DOCINTEL_BEARER_TOKEN`. An explicit trusted HTTPS endpoint keeps the outbound guard intact. The optional service token and the DataBridge client bearer serve separate purposes. Docker operators with container inspection rights are inside the trust boundary for forwarded environment secrets. Use `docker compose config --quiet` to validate configuration without printing it.

For a DocIntel service listening on the Linux host's literal loopback over plain HTTP, host networking is an opt-in topology. Launch with `docker run --network host` and keep DataBridge's own default loopback bind and a different port from DocIntel. Pass the same operator configuration and persist an audit volume when using that topology. Its availability depends on the Docker host. Containerized cross-project traffic needs an actual topology check before release. [Existing DocIntel connection settings](TOOLS.md) · [Docker host networking](https://docs.docker.com/engine/network/drivers/host/)

## Repeat the container smoke job

```sh
uv sync --locked --no-dev
bash scripts/container_smoke.sh
```

The script uses a unique temporary Compose project, a generated test-only token, and a temporary synthetic snapshot. It verifies startup health, actual MCP discovery and execution, graceful stop, persisted audit records, the non-root runtime identity, and the read-only mount. Its exit trap removes the temporary project and its test volume.
