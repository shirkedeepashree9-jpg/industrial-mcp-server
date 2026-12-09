"""Loopback-only runtime for reproducible evaluation and benchmarks."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
import json
import os
from pathlib import Path
import secrets
import socket
import sys

import httpx
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

from nova_databridge.security import SecurityLimits


TIMEOUT = timedelta(seconds=15)
CONFIG = SecurityLimits(
    max_concurrent=64, requests_per_minute=6000, http_requests_per_minute=12000
)
PROFILES = {
    "admin": {
        "identity": "eval-admin",
        "roles": ["admin"],
        "allowed_plants": ["AUR", "BRI", "CIR"],
    },
    "engineer": {
        "identity": "eval-engineer",
        "roles": ["engineer"],
        "allowed_plants": ["AUR"],
    },
    "quality": {
        "identity": "eval-quality",
        "roles": ["quality_analyst"],
        "allowed_plants": ["AUR"],
    },
    "viewer": {"identity": "eval-viewer", "roles": ["viewer"]},
    "scoped": {
        "identity": "eval-scoped",
        "roles": ["engineer"],
        "allowed_plants": ["AUR"],
        "allowed_machines": ["AUR-NVM-101-01"],
    },
    "anonymous": None,
}
TOKENS = {
    profile: secrets.token_urlsafe(32)
    for profile, grant in PROFILES.items()
    if grant is not None
}
SYSTEM_ENV = {
    key: value for key, value in os.environ.items() if not key.startswith("NOVA_")
}


def open_listener() -> socket.socket:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    return listener


async def wait_for_listener(
    port: int, process: asyncio.subprocess.Process | None = None, timeout: float = 12
) -> None:
    async with asyncio.timeout(timeout):
        while process is None or process.returncode is None:
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", port)
            except OSError:
                await asyncio.sleep(0.02)
            else:
                writer.close()
                await writer.wait_closed()
                return
    raise RuntimeError("The loopback service exited during startup.")


async def stop_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        process.terminate()
    try:
        await asyncio.wait_for(process.wait(), 8)
    except TimeoutError:
        process.kill()
        await process.wait()


def settings(
    database: Path,
    audit: Path,
    *,
    profile: str = "admin",
    rag: tuple[str, str] | None = None,
    limits: SecurityLimits = CONFIG,
) -> dict[str, str]:
    auth = {
        "stdio": PROFILES[profile],
        "http": [
            grant | {"token": TOKENS[name]}
            for name, grant in PROFILES.items()
            if grant is not None
        ],
        "limits": limits.model_dump(),
    }
    environment = {
        "NOVA_DATABASE_PATH": str(database.resolve()),
        "NOVA_AUDIT_DB_PATH": str(audit.resolve()),
        "NOVA_SECURITY_CONFIG": json.dumps(auth),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if rag:
        environment.update(NOVA_DOCINTEL_URL=rag[0], NOVA_DOCINTEL_BEARER_TOKEN=rag[1])
    return environment


@asynccontextmanager
async def http_server(
    database: Path,
    audit: Path,
    *,
    rag: tuple[str, str] | None = None,
    limits: SecurityLimits = CONFIG,
) -> AsyncIterator[str]:
    with open_listener() as listener:
        port = listener.getsockname()[1]
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "nova_databridge.server",
        "--transport",
        "streamable-http",
        "--port",
        str(port),
        env=SYSTEM_ENV | settings(database, audit, rag=rag, limits=limits),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await wait_for_listener(port, process)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        await stop_process(process)


@asynccontextmanager
async def stdio_session(
    database: Path,
    audit: Path,
    *,
    profile: str = "admin",
    rag: tuple[str, str] | None = None,
) -> AsyncIterator[tuple[ClientSession, types.InitializeResult]]:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "nova_databridge.server"],
        env=settings(database, audit, profile=profile, rag=rag),
    )
    with open(os.devnull, "w") as log:
        async with stdio_client(params, errlog=log) as (read, write):
            async with ClientSession(
                read, write, read_timeout_seconds=TIMEOUT
            ) as session:
                yield session, await session.initialize()


async def read_tool(
    session: ClientSession, name: str, arguments: dict
) -> tuple[dict, str | None]:
    result = await session.call_tool(name, arguments)
    payload = result.structuredContent
    if (
        payload is None
        and len(result.content) == 1
        and isinstance(result.content[0], types.TextContent)
    ):
        payload = json.loads(result.content[0].text)
    if not isinstance(payload, dict) or result.isError != (
        payload.get("status") == "error"
    ):
        raise ValueError("Invalid MCP tool envelope.")
    return payload, payload.get("request_id")


def safe_probe_error(error: Exception) -> str:
    if isinstance(error, ExceptionGroup):
        errors = [safe_probe_error(cause) for cause in error.exceptions]
        for kind in ("client_timeout", "connection_error", "invalid_response"):
            if kind in errors:
                return kind
        return errors[0]
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "client_timeout"
    if isinstance(error, (ConnectionError, httpx.RequestError, OSError)):
        return "connection_error"
    if isinstance(error, ValueError):
        return "invalid_response"
    return type(error).__name__
