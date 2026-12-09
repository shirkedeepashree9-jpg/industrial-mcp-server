"""Wire tests for the shipped client and both official MCP transports."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
import errno
import json
import os
from pathlib import Path
import socket
import sys
from urllib.parse import urlsplit

import httpx
import pytest
import uvicorn
from mcp import ClientSession, StdioServerParameters, types
from pydantic import AnyUrl

from nova_databridge.client import (
    connect_http,
    connect_stdio,
    run_http,
    run_request,
    run_stdio,
)
from nova_databridge.contracts import DocumentQuery
from nova_databridge.database.repository import DatabaseAdapter
from nova_databridge.database.seed import generate_database
from nova_databridge.documents import StandaloneDocuments
from nova_databridge.security import HttpCredential, SecurityConfig, SecurityLimits
from nova_databridge.server import create_server


pytestmark = pytest.mark.anyio
TOKEN = "transport-test-operator-token"
QUERY = {"query": "simulator inspection"}
CATALOG = AnyUrl("nova://documents/catalog")
PROMPT_ARGS = {
    "machine_id": "AUR-NVM-101-01",
    "incident_description": "Fictional vibration anomaly.",
}
VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def db_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("transport-wire") / "fixture.sqlite3"
    generate_database(path)
    return path


def bind_loopback(sock: socket.socket) -> None:
    try:
        sock.bind(("127.0.0.1", 0))
    except OSError as error:
        if error.errno in {errno.EACCES, errno.EPERM}:
            pytest.skip("This execution environment prohibits local TCP listeners.")
        raise


class SlowDocuments(StandaloneDocuments):
    async def search(self, request: DocumentQuery):
        if request.query == "slow inspection":
            await asyncio.sleep(0.5)
        return await super().search(request)


@asynccontextmanager
async def live_http(db_path: Path) -> AsyncIterator[str]:
    with socket.socket() as sock:
        bind_loopback(sock)
        port = sock.getsockname()[1]
        credentials = (
            HttpCredential(
                identity="wire-operator",
                roles={"engineer", "quality_analyst"},
                allowed_plants={"AUR"},
                token=TOKEN,
            ),
        )
        config = SecurityConfig(
            http=credentials,
            limits=SecurityLimits(execution_timeout_s=0.25, http_body_timeout_s=0.25),
        )
        app = create_server(
            port=port,
            database=DatabaseAdapter(db_path),
            documents=SlowDocuments(),
            security_config=config,
        ).streamable_http_app()
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=port,
                access_log=False,
                proxy_headers=False,
                log_config=None,
            )
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        task.result()
                        pytest.fail("The loopback MCP server stopped during startup.")
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=5)


def stdio_settings(db_path: Path) -> dict[str, str]:
    return {
        "NOVA_DATABASE_PATH": str(db_path),
        "NOVA_STDIO_IDENTITY": "wire-operator",
        "NOVA_ALLOWED_PLANTS": "AUR",
    }


@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("protocol_version", VERSIONS)
async def test_official_client_negotiates_and_uses_capabilities(
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
    protocol_version: str,
) -> None:
    monkeypatch.setattr(types, "LATEST_PROTOCOL_VERSION", protocol_version)

    async def check(
        session: ClientSession, initialized: types.InitializeResult
    ) -> None:
        assert initialized.protocolVersion == protocol_version
        assert session.get_server_capabilities() == initialized.capabilities
        discovery, failed = await run_request(
            session, initialized, None, {}, discover=True
        )
        assert not failed and discovery["protocolVersion"] == protocol_version
        assert len(discovery["tools"]["tools"]) == 4
        assert len(discovery["resources"]["resources"]) == 3
        assert len(discovery["prompts"]["prompts"]) == 2

        native = protocol_version >= "2025-06-18"
        assert all(
            ("outputSchema" in tool) == native for tool in discovery["tools"]["tools"]
        )
        raw = await session.call_tool("search_documents", {"request": QUERY})
        assert (raw.structuredContent is not None) == native
        result, failed = await run_request(
            session, initialized, "search_documents", QUERY
        )
        assert not failed and result["data"]["backend"] == "standalone"
        catalog, failed = await run_request(
            session, initialized, None, {}, resource_uri=CATALOG
        )
        assert not failed and catalog["synthetic"] and catalog["schema_version"] == 1
        prompt, failed = await run_request(
            session,
            initialized,
            None,
            PROMPT_ARGS,
            prompt_name="root_cause_analysis",
        )
        assert (
            not failed
            and "fictional Nova Manufacturing"
            in prompt["messages"][0]["content"]["text"]
        )

        invalid, failed = await run_request(
            session, initialized, "search_documents", {}
        )
        assert failed and invalid["error"]["code"] == "invalid_arguments"
        invalid, failed = await run_request(
            session, initialized, None, {}, prompt_name="root_cause_analysis"
        )
        assert failed and invalid["error"]["code"] == types.INVALID_PARAMS

    if transport == "stdio":
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "nova_databridge.server"],
            env=stdio_settings(db_path),
        )
        async with connect_stdio(params) as (session, initialized):
            await check(session, initialized)
    else:
        async with (
            live_http(db_path) as url,
            connect_http(url, token=TOKEN) as (session, initialized),
        ):
            await check(session, initialized)


async def test_client_respects_omitted_capabilities() -> None:
    code = """
import asyncio
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

async def main():
    server = Server('Empty peer')
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())

asyncio.run(main())
"""
    params = StdioServerParameters(command=sys.executable, args=["-c", code])
    async with connect_stdio(params) as (session, initialized):
        discovery, failed = await run_request(
            session, initialized, None, {}, discover=True
        )
        assert not failed
        assert {"tools", "resources", "prompts"}.isdisjoint(discovery)
        denial, failed = await run_request(
            session, initialized, None, {}, list_prompts=True
        )
        assert failed and denial["error"]["code"] == "unsupported_capability"


async def test_stdio_protocol_stdout_and_audit_stderr(db_path: Path) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "nova_databridge.server",
        "--transport",
        "stdio",
        env=os.environ | stdio_settings(db_path),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert (
        process.stdin is not None
        and process.stdout is not None
        and process.stderr is not None
    )

    async def send(message: dict) -> None:
        process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        await process.stdin.drain()

    try:
        async with asyncio.timeout(5):
            await send(
                {
                    "id": 0,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": VERSIONS[-1],
                        "capabilities": {},
                        "clientInfo": {"name": "wire-test", "version": "1"},
                    },
                }
            )
            assert (
                json.loads(await process.stdout.readline())["result"]["protocolVersion"]
                == VERSIONS[-1]
            )
            await send({"method": "notifications/initialized"})
            await send(
                {
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "search_documents",
                        "arguments": {"request": QUERY},
                    },
                }
            )
            assert (
                json.loads(await process.stdout.readline())["result"][
                    "structuredContent"
                ]["status"]
                == "ok"
            )
            process.stdin.close()
            assert await process.stdout.read() == b""
            audit = await process.stderr.readline()
            assert b"name=search_documents outcome=ok" in audit
            assert await process.wait() == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def test_stdio_connection_errors(tmp_path: Path) -> None:
    missing, failed = await run_stdio([str(tmp_path / "nonexistent-server")], None, {})
    assert failed and missing["error"]["code"] == "connection_failed"
    timeout = timedelta(seconds=0.15)
    stalled, failed = await run_stdio(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        None,
        {},
        timeout=timeout,
    )
    assert failed and stalled["error"]["code"] == "connection_timeout"


async def test_http_connection_failure() -> None:
    with socket.socket() as sock:
        bind_loopback(sock)
        port = sock.getsockname()[1]
    reply, failed = await run_http(
        f"http://127.0.0.1:{port}/mcp", None, {}, timeout=timedelta(seconds=1)
    )
    assert failed and reply["error"]["code"] == "connection_failed"


async def test_http_stateless_auth_and_protocol_errors(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NOVA_MCP_ACCESS_TOKEN", raising=False)
    async with live_http(db_path) as url:
        denied, failed = await run_http(url, "search_documents", QUERY)
        assert failed and denied["error"]["code"] == "access_denied"
        monkeypatch.setenv("NOVA_MCP_ACCESS_TOKEN", TOKEN)
        payload, failed = await run_http(url, "search_documents", QUERY)
        assert not failed and payload["status"] == "ok"

        async with httpx.AsyncClient(
            headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {TOKEN}",
            },
            trust_env=False,
        ) as http:
            initialize = {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": VERSIONS[-1],
                    "capabilities": {},
                    "clientInfo": {"name": "wire-test", "version": "1"},
                },
            }
            response = await http.post(url, json=initialize)
            assert (
                response.status_code == 200 and "Mcp-Session-Id" not in response.headers
            )
            call = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            response = await http.post(
                url, json=call, headers={"Mcp-Session-Id": "foreign-session"}
            )
            assert (
                response.status_code == 400
                and response.json()["error"] == "unsupported_session"
            )
            response = await http.post(
                url, json=call, headers={"MCP-Protocol-Version": "2000-01-01"}
            )
            assert (
                response.status_code == 400
                and "Unsupported protocol version"
                in response.json()["error"]["message"]
            )
            response = await http.post(url, json=call)
            assert len(response.json()["result"]["tools"]) == 4
            assert all(
                "outputSchema" not in tool
                for tool in response.json()["result"]["tools"]
            )
            response = await http.post(
                url, content=b"{", headers={"Content-Type": "application/json"}
            )
            assert (
                response.status_code == 400
                and response.json()["error"]["code"] == types.PARSE_ERROR
            )
            response = await http.post(url, content=b" " * 16_385)
            assert response.status_code == 413


async def test_http_recovers_from_disconnect_and_timeouts(db_path: Path) -> None:
    async with live_http(db_path) as url:
        host, port = urlsplit(url).hostname, urlsplit(url).port
        prefix = (
            f"POST /mcp HTTP/1.1\r\nHost: {host}:{port}\r\nContent-Type: application/json\r\n"
            "Accept: application/json, text/event-stream\r\nContent-Length: 100\r\n\r\n{"
        ).encode()
        # More interrupted uploads than HTTP ingress slots would permit if slots leaked.
        for _ in range(6):
            _, writer = await asyncio.open_connection(host, port)
            writer.write(prefix)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        reader, writer = await asyncio.open_connection(host, port)
        try:
            writer.write(prefix)
            await writer.drain()
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2)
            assert headers.startswith(b"HTTP/1.1 408")
        finally:
            writer.close()
            await writer.wait_closed()

        async with connect_http(url, token=TOKEN) as (session, initialized):
            timeout, failed = await run_request(
                session, initialized, "search_documents", {"query": "slow inspection"}
            )
            assert failed and timeout["error"]["code"] == "timeout"
            result, failed = await run_request(
                session, initialized, "search_documents", QUERY
            )
            assert not failed and result["status"] == "ok"
