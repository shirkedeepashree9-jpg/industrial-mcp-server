"""Loopback HTTP readiness and process shutdown contracts used by Compose."""

import asyncio
from datetime import timedelta
import os
from pathlib import Path
import signal
import socket
import sys
from tempfile import TemporaryDirectory

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from benchmarks.runtime import stop_process, wait_for_listener
from nova_databridge.client import connect_http
from nova_databridge.database.repository import DatabaseAdapter
from nova_databridge.database.seed import generate_database
from nova_databridge.server import create_server
from test_transports import bind_loopback


pytestmark = pytest.mark.anyio
TOKEN = "fixture-container-operator-token"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_readiness_and_sdk_accept_only_loopback_hosts_on_the_published_port(
    tmp_path: Path,
) -> None:
    db = tmp_path / "synthetic.sqlite3"
    generate_database(db)
    app = create_server(
        database=DatabaseAdapter(db),
        access_token=TOKEN,
        bind_host="0.0.0.0",
        published_port=8765,
    ).streamable_http_app()
    base = "http://127.0.0.1:8765"
    headers = {"Authorization": f"Bearer {TOKEN}", "Origin": base}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=base,
            headers=headers,
        ) as http,
    ):
        assert (await http.get("/healthz")).json() == {"status": "ready"}
        assert (
            await http.get("/healthz", headers={"Host": "outside.invalid:8765"})
        ).status_code == 421
        async with streamable_http_client(f"{base}/mcp", http_client=http) as (
            read,
            write,
            _,
        ):
            async with ClientSession(
                read, write, read_timeout_seconds=timedelta(seconds=5)
            ) as client:
                assert (await client.initialize()).protocolVersion == "2025-11-25"
                assert len((await client.list_tools()).tools) == 4


async def test_readiness_reports_missing_operational_fixture_without_leaking_paths(
    tmp_path: Path,
) -> None:
    database = DatabaseAdapter(tmp_path / "missing.sqlite3")
    app = create_server(database=database).streamable_http_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as http,
    ):
        response = await http.get("/healthz")
        assert response.status_code == 503
        assert response.json() == {"status": "unavailable"}
    assert not database.path.exists()


async def test_http_process_drains_an_active_tool_on_sigterm(tmp_path: Path) -> None:
    with socket.socket() as sock:
        bind_loopback(sock)
        port = sock.getsockname()[1]
    fixture = tmp_path / "synthetic.sqlite3"
    generate_database(fixture)
    signal_file = tmp_path / "active"
    # The fixture marks precisely when an authorized document request enters its backend.
    code = """
import asyncio
from pathlib import Path
import sys

from nova_databridge.documents import StandaloneDocuments
from nova_databridge.server import create_server


class DelayedDocuments(StandaloneDocuments):
    async def search(self, request):
        Path(sys.argv[2]).touch()
        await asyncio.sleep(0.65)
        return await super().search(request)


asyncio.run(create_server(port=int(sys.argv[1]), documents=DelayedDocuments()).run_streamable_http_async())
"""
    with TemporaryDirectory(prefix="nova-container-test-") as directory:
        environment = dict(os.environ)
        environment.pop("NOVA_SECURITY_CONFIG", None)
        environment.update(
            NOVA_MCP_ACCESS_TOKEN=TOKEN,
            NOVA_DATABASE_PATH=str(fixture),
            NOVA_AUDIT_DB_PATH=str(Path(directory) / "audit.sqlite3"),
        )
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            code,
            str(port),
            str(signal_file),
            env=environment,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await wait_for_listener(port, process)
            async with connect_http(f"http://127.0.0.1:{port}/mcp", token=TOKEN) as (
                client,
                _,
            ):
                # Populate the SDK's validation cache before closing the listener.
                await client.list_tools()
                async with asyncio.timeout(5):
                    pending = asyncio.create_task(
                        client.call_tool(
                            "search_documents",
                            {"request": {"query": "simulator inspection"}},
                        )
                    )
                    while not signal_file.exists():
                        await asyncio.sleep(0.02)
                    process.send_signal(signal.SIGTERM)
                    result = await pending
            assert not result.isError and result.structuredContent["data"]["hits"]
            assert await asyncio.wait_for(process.wait(), timeout=6) in {
                0,
                -signal.SIGTERM,
            }
        finally:
            await stop_process(process)
