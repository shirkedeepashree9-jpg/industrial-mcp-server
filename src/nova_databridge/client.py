"""Independent Nova DataBridge client using the official MCP SDK."""

import argparse
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
import json
import math
import os
import sys
from typing import Any, TypedDict, Unpack

import anyio
import httpx
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from pydantic import AnyUrl, ValidationError


REQUEST_TIMEOUT = timedelta(seconds=10)
STRUCTURED_OUTPUT_SINCE = "2025-06-18"
DEFAULT_TOOL = "search_documents"
LOCAL_SETTINGS = (
    "NOVA_DATABASE_PATH",
    "NOVA_ALLOWED_PLANTS",
    "NOVA_DOCINTEL_URL",
    "NOVA_DOCINTEL_BEARER_TOKEN",
    "NOVA_DOCINTEL_ALLOWED_ORIGINS",
    "NOVA_STDIO_IDENTITY",
    "NOVA_SECURITY_CONFIG",
    "NOVA_AUDIT_DB_PATH",
    "NOVA_AUDIT_RETENTION_DAYS",
)
ClientResult = tuple[dict[str, Any], bool]


class RequestOptions(TypedDict, total=False):
    discover: bool
    resource_uri: AnyUrl | None
    list_resources: bool
    prompt_name: str | None
    list_prompts: bool


@asynccontextmanager
async def connect_stdio(
    server: StdioServerParameters,
    *,
    timeout: timedelta = REQUEST_TIMEOUT,
) -> AsyncIterator[tuple[ClientSession, types.InitializeResult]]:
    """Start a subprocess and yield its initialized session and negotiated capabilities."""
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timeout) as session:
            yield session, await session.initialize()


@asynccontextmanager
async def connect_http(
    url: str,
    *,
    token: str | None = None,
    timeout: timedelta = REQUEST_TIMEOUT,
) -> AsyncIterator[tuple[ClientSession, types.InitializeResult]]:
    """Connect to a Streamable HTTP endpoint using an optional bearer credential."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(
        timeout=timeout.total_seconds(), trust_env=False, headers=headers
    ) as http:
        async with streamable_http_client(url, http_client=http) as (read, write, _):
            async with ClientSession(
                read, write, read_timeout_seconds=timeout
            ) as session:
                yield session, await session.initialize()


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _failure(code: str, message: str, **details: Any) -> ClientResult:
    return {"error": {"code": code, "message": message, **details}}, True


def describe_connection_failure(error: Exception) -> ClientResult:
    if isinstance(error, ExceptionGroup):
        failures = [describe_connection_failure(cause) for cause in error.exceptions]
        return failures[0]
    if isinstance(error, McpError):
        if error.error.code == 408 and error.error.message.startswith(
            "Timed out while waiting for response"
        ):
            return _failure(
                "connection_timeout", "The MCP peer exceeded the client deadline."
            )
        if (
            error.error.code == types.CONNECTION_CLOSED
            and error.error.message == "Connection closed"
        ):
            return _failure("connection_closed", "The MCP peer closed the connection.")
        return {"error": error.error.model_dump(mode="json", exclude_none=True)}, True
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return _failure(
            "connection_timeout", "The MCP peer exceeded the client deadline."
        )
    if isinstance(error, httpx.HTTPStatusError):
        return _failure(
            "http_error",
            "The HTTP endpoint rejected the MCP request.",
            status=error.response.status_code,
        )
    if isinstance(
        error,
        (
            OSError,
            anyio.BrokenResourceError,
            anyio.ClosedResourceError,
            httpx.RequestError,
            httpx.InvalidURL,
        ),
    ):
        return _failure(
            "connection_failed", "The MCP endpoint or subprocess could not be reached."
        )
    if isinstance(error, ValidationError):
        return _failure(
            "invalid_response", "The MCP peer returned an invalid response."
        )
    if isinstance(error, RuntimeError) and str(error).startswith(
        "Unsupported protocol version from the server:"
    ):
        return _failure(
            "unsupported_protocol",
            "The MCP peer negotiated an unsupported protocol version.",
        )
    raise error


async def run_request(
    session: ClientSession,
    initialized: types.InitializeResult,
    tool: str | None,
    arguments: dict[str, Any],
    *,
    discover: bool = False,
    resource_uri: AnyUrl | None = None,
    list_resources: bool = False,
    prompt_name: str | None = None,
    list_prompts: bool = False,
) -> ClientResult:
    try:
        capabilities = initialized.capabilities
        if discover:
            discovery = initialized.model_dump(mode="json", exclude_none=True)
            if capabilities.tools is not None:
                discovery["tools"] = (await session.list_tools()).model_dump(
                    mode="json", exclude_none=True
                )
            if capabilities.resources is not None:
                discovery["resources"] = (await session.list_resources()).model_dump(
                    mode="json", exclude_none=True
                )
            if capabilities.prompts is not None:
                discovery["prompts"] = (await session.list_prompts()).model_dump(
                    mode="json", exclude_none=True
                )
            return discovery, False
        if list_prompts or prompt_name is not None:
            if capabilities.prompts is None:
                return _failure(
                    "unsupported_capability", "The MCP peer did not advertise prompts."
                )
            prompt = (
                await session.list_prompts()
                if list_prompts
                else await session.get_prompt(prompt_name, arguments)
            )
            return prompt.model_dump(mode="json", exclude_none=True), False
        if list_resources or resource_uri is not None:
            if capabilities.resources is None:
                return _failure(
                    "unsupported_capability",
                    "The MCP peer did not advertise resources.",
                )
            if resource_uri is None:
                return (await session.list_resources()).model_dump(
                    mode="json", exclude_none=True
                ), False
            resource = await session.read_resource(resource_uri)
            if len(resource.contents) == 1 and isinstance(
                content := resource.contents[0], types.TextResourceContents
            ):
                if (
                    content.mimeType == "application/json"
                    and (payload := _json_object(content.text)) is not None
                ):
                    return payload, False
            return resource.model_dump(mode="json", exclude_none=True), False
        if capabilities.tools is None:
            return _failure(
                "unsupported_capability", "The MCP peer did not advertise tools."
            )
        if tool is None:
            return (await session.list_tools()).model_dump(
                mode="json", exclude_none=True
            ), False
        result = await session.call_tool(tool, {"request": arguments})
        if (
            initialized.protocolVersion >= STRUCTURED_OUTPUT_SINCE
            and result.structuredContent is not None
        ):
            return result.structuredContent, result.isError
        if len(result.content) == 1 and isinstance(
            content := result.content[0], types.TextContent
        ):
            if (payload := _json_object(content.text)) is not None:
                return payload, result.isError
        return result.model_dump(mode="json", exclude_none=True), result.isError
    except McpError as error:
        return describe_connection_failure(error)


async def run_stdio(
    command: list[str] | None,
    tool: str | None,
    arguments: dict[str, Any],
    *,
    timeout: timedelta = REQUEST_TIMEOUT,
    **request_options: Unpack[RequestOptions],
) -> ClientResult:
    if command is None:
        env = {name: os.environ[name] for name in LOCAL_SETTINGS if name in os.environ}
        server = StdioServerParameters(
            command=sys.executable, args=["-m", "nova_databridge.server"], env=env
        )
    else:
        server = StdioServerParameters(command=command[0], args=command[1:])
    try:
        async with connect_stdio(server, timeout=timeout) as (session, initialized):
            return await run_request(
                session, initialized, tool, arguments, **request_options
            )
    except Exception as error:
        return describe_connection_failure(error)


async def run_http(
    url: str,
    tool: str | None,
    arguments: dict[str, Any],
    *,
    timeout: timedelta = REQUEST_TIMEOUT,
    **request_options: Unpack[RequestOptions],
) -> ClientResult:
    try:
        async with connect_http(
            url, token=os.getenv("NOVA_MCP_ACCESS_TOKEN"), timeout=timeout
        ) as (session, initialized):
            return await run_request(
                session, initialized, tool, arguments, **request_options
            )
    except Exception as error:
        return describe_connection_failure(error)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Discover and use Nova DataBridge MCP tools, resources, and prompts."
    )
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument(
        "--discover",
        action="store_true",
        help="show negotiated protocol and discover all advertised capabilities",
    )
    operation.add_argument("--list", action="store_true", help="list tools and schemas")
    operation.add_argument("--tool", default=DEFAULT_TOOL, help="tool to call")
    operation.add_argument(
        "--list-resources",
        action="store_true",
        help="list resources visible to the caller",
    )
    operation.add_argument(
        "--read-resource", type=AnyUrl, metavar="URI", help="read a resource"
    )
    operation.add_argument(
        "--list-prompts",
        action="store_true",
        help="list available investigation prompts",
    )
    operation.add_argument(
        "--get-prompt",
        metavar="NAME",
        help="render a prompt using its string arguments",
    )
    parser.add_argument(
        "--arguments", help="JSON object containing tool or prompt arguments"
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=REQUEST_TIMEOUT.total_seconds(),
        metavar="SECONDS",
        help="positive client request timeout in seconds (default: 10)",
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--url", help="Streamable HTTP endpoint URL")
    target.add_argument(
        "--stdio",
        nargs=argparse.REMAINDER,
        metavar="COMMAND",
        help="stdio server command and arguments (place last)",
    )
    options = parser.parse_args()
    if options.stdio == []:
        parser.error("--stdio requires a command")
    if not math.isfinite(options.timeout) or options.timeout <= 0:
        parser.error("--timeout must be a positive number of seconds")
    try:
        timeout = timedelta(seconds=options.timeout)
    except OverflowError:
        parser.error(
            "--timeout must be a positive number of seconds representable as a duration"
        )
    if not timeout:
        parser.error("--timeout must be at least one microsecond")

    tool = None if options.list else options.tool
    arguments = (
        {"query": "simulator inspection"}
        if tool == DEFAULT_TOOL and options.get_prompt is None
        else {}
    )
    if options.arguments is not None:
        arguments = _json_object(options.arguments)
        if arguments is None:
            parser.error("--arguments must be a JSON object")
    if options.get_prompt is not None and any(
        not isinstance(value, str) for value in arguments.values()
    ):
        parser.error("prompt arguments must be JSON string values")
    request_options: RequestOptions = {
        "discover": options.discover,
        "resource_uri": options.read_resource,
        "list_resources": options.list_resources,
        "prompt_name": options.get_prompt,
        "list_prompts": options.list_prompts,
    }
    if options.url:
        payload, failed = asyncio.run(
            run_http(options.url, tool, arguments, timeout=timeout, **request_options)
        )
    else:
        payload, failed = asyncio.run(
            run_stdio(
                options.stdio, tool, arguments, timeout=timeout, **request_options
            )
        )
    print(json.dumps(payload, ensure_ascii=False))
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
