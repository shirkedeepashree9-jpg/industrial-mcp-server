"""FastMCP server and local command-line entry point."""

import argparse
import asyncio
import json
import logging
import os
import sqlite3
from collections.abc import Awaitable, Callable, Iterable
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from typing import Any, TypeVar

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ResourceError, ToolError
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.streamable_http import MCP_PROTOCOL_VERSION_HEADER
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import McpError
from mcp.types import (
    DEFAULT_NEGOTIATED_VERSION,
    INVALID_PARAMS,
    CallToolResult,
    ErrorData,
    GetPromptResult,
    ListToolsRequest,
    Prompt,
    Resource,
    TextContent,
    Tool,
    ToolAnnotations,
)
from pydantic import AnyUrl, TypeAdapter, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from nova_databridge import operations
from nova_databridge.contracts import (
    DocumentQuery,
    DocumentResponse,
    ErrorCode,
    OperationalRequest,
    OperationalResponse,
    QualityResponse,
    SensorRequest,
    SensorResponse,
    ToolFailure,
    ToolResponse,
    WindowRequest,
)
from nova_databridge.database.repository import (
    DatabaseAdapter,
    DatabaseQueryTimeout,
    DatabaseUnavailable,
    MachineNotFound,
    WindowTooDense,
)
from nova_databridge.database.schema import DatabaseSchemaError
from nova_databridge.documents import (
    DocumentBackend,
    DocumentBackendError,
    configured_documents,
)
from nova_databridge.management import Management
from nova_databridge.observability import (
    AuditStore,
    Observability,
    RequestKind,
    RequestSpan,
    Transport,
)
from nova_databridge.prompts import PROMPT_ARGUMENT_MODELS, register_prompts
from nova_databridge.resources import (
    DATABASE_SCHEMA_URI,
    DOCUMENT_CATALOG_URI,
    EQUIPMENT_CATALOG_URI,
    register_resources,
)
from nova_databridge.security import (
    Capability,
    LocalHTTPGuard,
    Principal,
    RequestContext,
    SecurityConfig,
    SecurityController,
    SecurityCode,
    SecurityError,
    current_request,
    permits,
    require_scope,
)


LOGGER = logging.getLogger(__name__)
T = TypeVar("T")
MAX_RESULT_BYTES = 48 * 1024
LEGACY_VERSIONS = {"2024-11-05", "2025-03-26"}
RESOURCE_COLLECTIONS = {
    DATABASE_SCHEMA_URI: "tables",
    DOCUMENT_CATALOG_URI: "documents",
    EQUIPMENT_CATALOG_URI: "machines",
}
TOOL_COLLECTIONS = {
    "query_operational_data": "records",
    "search_documents": "hits",
    "get_sensor_data": "readings",
    "generate_quality_report": "evidence",
}
INPUT_MODELS = {
    "query_operational_data": TypeAdapter(OperationalRequest),
    "search_documents": TypeAdapter(DocumentQuery),
    "get_sensor_data": TypeAdapter(SensorRequest),
    "generate_quality_report": TypeAdapter(WindowRequest),
}
FAILURE_MESSAGES: dict[ErrorCode, str] = {
    "invalid_arguments": "The request does not match the advertised input schema.",
    "unknown_tool": "The requested tool is unavailable.",
    "access_denied": "The caller is not authorized for this operation.",
    "machine_not_found": "No machine matches the requested catalog identifier.",
    "database_unavailable": "The configured synthetic database could not be read.",
    "timeout": "The operation exceeded its execution budget.",
    "window_too_dense": "Use a smaller time window for this machine.",
    "upstream_unavailable": "DocIntel retrieval is unavailable.",
    "upstream_denied": "DocIntel rejected the configured service credential or scope.",
    "upstream_rate_limited": "DocIntel temporarily limited retrieval requests.",
    "invalid_upstream_response": "DocIntel returned an invalid or oversized search response.",
    "response_too_large": "Use a smaller result limit or a narrower window.",
    "internal_error": "The tool could not complete its operation.",
    "rate_limited": "The request rate limit was reached.",
    "server_busy": "The server is at its execution concurrency limit.",
}
SECURITY_PROTOCOL_ERRORS: dict[SecurityCode, tuple[int, str]] = {
    "unknown_tool": (INVALID_PARAMS, FAILURE_MESSAGES["unknown_tool"]),
    "unknown_prompt": (INVALID_PARAMS, "Unknown prompt."),
    "resource_not_found": (-32002, "Resource not found."),
    "access_denied": (-32003, FAILURE_MESSAGES["access_denied"]),
    "rate_limited": (-32004, FAILURE_MESSAGES["rate_limited"]),
    "server_busy": (-32005, FAILURE_MESSAGES["server_busy"]),
    "timeout": (-32006, FAILURE_MESSAGES["timeout"]),
    "response_too_large": (-32000, FAILURE_MESSAGES["response_too_large"]),
}


def failure_code(error: BaseException | None) -> ErrorCode:
    if isinstance(error, DocumentBackendError):
        return error.code
    if isinstance(error, PermissionError):
        return "access_denied"
    if isinstance(error, MachineNotFound):
        return "machine_not_found"
    if isinstance(error, WindowTooDense):
        return "window_too_dense"
    if isinstance(error, DatabaseQueryTimeout):
        return "timeout"
    if isinstance(error, (DatabaseSchemaError, DatabaseUnavailable)):
        return "database_unavailable"
    return "internal_error"


def failure_payload(code: ErrorCode) -> dict[str, Any]:
    failure = ToolFailure(code=code, message=FAILURE_MESSAGES[code])
    return ToolResponse(status="error", error=failure).model_dump(mode="json")


def protocol_error(number: int, code: str, message: str) -> McpError:
    return McpError(ErrorData(code=number, message=message, data={"code": code}))


class ToolsServer(FastMCP[None]):
    """Use FastMCP registration and add a strict request envelope and local access policy."""

    def __init__(
        self,
        *,
        port: int,
        config: SecurityConfig,
        audit: AuditStore,
        database: DatabaseAdapter,
        bind_host: str,
        published_port: int | None,
    ) -> None:
        self.security = SecurityController(config)
        self.observability = Observability(audit)
        self.management = Management(self.security, self.observability)
        self.database = database
        ports = {port} if published_port is None else {port, published_port}
        self.host_names = tuple(
            f"{host}:{number}"
            for number in sorted(ports)
            for host in ("127.0.0.1", "localhost")
        )
        super().__init__(
            "Nova DataBridge",
            host=bind_host,
            port=port,
            streamable_http_path="/mcp",
            json_response=True,
            stateless_http=True,
            max_request_body_size=16_384,
            transport_security=TransportSecuritySettings(
                allowed_hosts=list(self.host_names),
                allowed_origins=[f"http://{host}" for host in self.host_names],
            ),
        )

    def streamable_http_app(self) -> Starlette:
        app = super().streamable_http_app()
        app.router.routes.extend(self.management.routes())
        app.router.routes.append(Route("/healthz", self.ready, methods=["GET"]))
        self._guard_http(app, self.host_names)
        return app

    async def ready(self, _request: Request) -> JSONResponse:
        try:
            await asyncio.to_thread(self.database.validate_schema)
            await asyncio.to_thread(self.observability.store.ready)
        except (
            DatabaseSchemaError,
            DatabaseUnavailable,
            DatabaseQueryTimeout,
            OSError,
            sqlite3.Error,
        ):
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ready"})

    def _guard_http(self, app: Starlette, host_names: tuple[str, ...]) -> None:
        app.add_middleware(
            LocalHTTPGuard,
            host_names=host_names,
            security=self.security,
            observability=self.observability,
        )

    def _http_server(self, app: Starlette, port: int, *, host: str = "127.0.0.1"):
        import uvicorn

        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            proxy_headers=False,
            access_log=False,
            log_config=None,
            timeout_graceful_shutdown=1
            + int(
                max(
                    self.security.limits.http_body_timeout_s,
                    self.security.limits.execution_timeout_s,
                )
            ),
        )
        return uvicorn.Server(config)

    async def run_streamable_http_async(self) -> None:
        await self._http_server(
            self.streamable_http_app(), self.settings.port, host=self.settings.host
        ).serve()

    async def run_stdio_with_management(self, port: int) -> None:
        app = Starlette(routes=self.management.routes())
        self._guard_http(app, (f"127.0.0.1:{port}", f"localhost:{port}"))
        management = self._http_server(app, port)
        stdio = asyncio.create_task(self.run_stdio_async())
        listener = asyncio.create_task(management.serve())
        try:
            done, _ = await asyncio.wait(
                (stdio, listener), return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                task.result()
        finally:
            management.should_exit = True
            stdio.cancel()
            await asyncio.gather(stdio, listener, return_exceptions=True)

    def _uses_legacy_protocol(self) -> bool:
        try:
            context = self.get_context().request_context
        except ValueError:
            return False
        request = context.request
        if request is not None:
            return (
                request.headers.get(
                    MCP_PROTOCOL_VERSION_HEADER, DEFAULT_NEGOTIATED_VERSION
                )
                in LEGACY_VERSIONS
            )
        params = context.session.client_params
        return params is not None and params.protocolVersion in LEGACY_VERSIONS

    def _observation(
        self, kind: RequestKind, operation: str
    ) -> tuple[Principal | None, RequestSpan]:
        transport: Transport = "stdio"
        try:
            request = self.get_context().request_context.request
        except ValueError:
            principal = None
        else:
            if request is not None:
                transport = "streamable_http"
            principal = self.security.authenticate(
                request.headers if request is not None else None
            )
        return principal, RequestSpan(
            transport,
            kind,
            operation,
            principal.identity if principal is not None else None,
        )

    async def _dispatch(
        self,
        kind: Capability,
        name: str,
        known: bool,
        action: Callable[[RequestContext], Awaitable[T]],
        record_count: Callable[[T], int],
    ) -> tuple[T, str]:
        principal, span = self._observation(kind, name if known else "unknown")

        async def authorized(context: RequestContext) -> T:
            span.authorization = "allowed"
            return await action(context)

        async with self.observability.observe(span):
            try:
                result = await self.security.execute(
                    principal, kind, name, known, span.request_id, authorized
                )
                span.succeed(record_count(result))
                return result, span.request_id
            except SecurityError as error:
                if error.code == "server_busy":
                    span.authorization = "allowed"
                span.fail(
                    error.code,
                    rejected=error.code not in {"timeout", "response_too_large"},
                )
                number, message = SECURITY_PROTOCOL_ERRORS[error.code]
                raise McpError(
                    ErrorData(
                        code=number,
                        message=message,
                        data={"code": error.code, "request_id": span.request_id},
                    )
                ) from None
            except McpError as error:
                code = error.error.data["code"]
                span.fail(code, rejected=code == "access_denied")
                raise McpError(
                    error.error.model_copy(
                        update={
                            "data": error.error.data | {"request_id": span.request_id},
                        }
                    )
                ) from None
            except asyncio.CancelledError:
                span.fail("client_disconnected")
                raise
            except Exception:
                raise McpError(
                    ErrorData(
                        code=-32000,
                        message="The operation could not complete.",
                        data={"code": "internal_error", "request_id": span.request_id},
                    )
                ) from None
            finally:
                actor = (
                    sha256(principal.identity.encode("ascii")).hexdigest()[:12]
                    if principal is not None
                    else "unverified"
                )
                LOGGER.info(
                    "request_id=%s identity_hash=%s capability=%s name=%s outcome=%s duration_ms=%.3f",
                    span.request_id,
                    actor,
                    kind,
                    span.operation,
                    span.error_class or "ok",
                    (perf_counter() - span.start.monotonic) * 1000,
                )

    def _check_response_size(self, encoded: str) -> None:
        if len(encoded.encode("utf-8")) > min(
            MAX_RESULT_BYTES, self.security.limits.max_response_bytes
        ):
            raise SecurityError("response_too_large")

    async def _discover(
        self,
        kind: Capability,
        operation: str,
        list_items: Callable[[], Awaitable[list[T]]],
        name: Callable[[T], str],
    ) -> list[T]:
        principal, span = self._observation("discovery", operation)
        async with self.observability.observe(span):
            if principal is None:
                span.fail("access_denied", rejected=True)
                return []
            if not self.security.may_discover(principal, kind):
                span.fail("rate_limited", rejected=True)
                return []
            span.authorization = "allowed"
            visible = [
                item
                for item in await list_items()
                if permits(principal.roles, kind, name(item))
            ]
            span.succeed(len(visible))
            return visible

    async def list_resources(self) -> list[Resource]:
        return await self._discover(
            "resource",
            "resources/list",
            super().list_resources,
            lambda resource: str(resource.uri),
        )

    async def read_resource(self, uri: AnyUrl | str) -> Iterable[ReadResourceContents]:
        async def read(context: RequestContext) -> list[ReadResourceContents]:
            try:
                parts = list(await super(ToolsServer, self).read_resource(uri))
            except ResourceError:
                raise protocol_error(
                    -32000,
                    "resource_unavailable",
                    "The configured resource source is unavailable.",
                ) from None
            self._check_response_size(
                json.dumps([part.content for part in parts], ensure_ascii=True)
            )
            for part in parts:
                part.meta = {"request_id": context.correlation_id}
            return parts

        operation = str(uri)
        result, _ = await self._dispatch(
            "resource",
            operation,
            operation in RESOURCE_COLLECTIONS,
            read,
            lambda parts: sum(
                len(json.loads(part.content)[RESOURCE_COLLECTIONS[operation]])
                for part in parts
            ),
        )
        return result

    async def list_prompts(self) -> list[Prompt]:
        return await self._discover(
            "prompt", "prompts/list", super().list_prompts, lambda prompt: prompt.name
        )

    async def get_prompt(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> GetPromptResult:
        async def render(context: RequestContext) -> GetPromptResult:
            try:
                case = PROMPT_ARGUMENT_MODELS[name].model_validate(
                    {} if arguments is None else arguments
                )
            except ValidationError:
                raise protocol_error(
                    INVALID_PARAMS, "invalid_arguments", "Invalid prompt arguments."
                ) from None
            require_scope(context, case.plant_id, getattr(case, "machine_id", None))
            result = await super(ToolsServer, self).get_prompt(name, case.model_dump())
            result.meta = {"request_id": context.correlation_id}
            self._check_response_size(result.model_dump_json())
            return result

        result, _ = await self._dispatch(
            "prompt",
            name,
            name in PROMPT_ARGUMENT_MODELS,
            render,
            lambda prompt: len(prompt.messages),
        )
        return result

    async def list_tools(self, request: ListToolsRequest) -> list[Tool]:
        # The SDK passes None for its internal tool-definition cache refresh.
        if request is None:
            return await super().list_tools()
        legacy = self._uses_legacy_protocol()
        return [
            tool.model_copy(
                update={
                    "inputSchema": tool.inputSchema | {"additionalProperties": False},
                    "outputSchema": None if legacy else tool.outputSchema,
                }
            )
            for tool in await self._discover(
                "tool", "tools/list", super().list_tools, lambda tool: tool.name
            )
        ]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        started = perf_counter()

        async def invoke(context: RequestContext) -> dict[str, Any]:
            payload = await self._invoke(context, name, arguments)
            payload["request_id"] = context.correlation_id
            payload["duration_ms"] = round((perf_counter() - started) * 1000, 3)
            self._check_response_size(json.dumps(payload, ensure_ascii=True))
            return payload

        try:
            payload, _ = await self._dispatch(
                "tool",
                name,
                name in INPUT_MODELS,
                invoke,
                lambda result: len(result["data"][TOOL_COLLECTIONS[name]]),
            )
        except McpError as error:
            payload = failure_payload(error.error.data["code"]) | {
                "request_id": error.error.data["request_id"]
            }
            payload["duration_ms"] = round((perf_counter() - started) * 1000, 3)
        encoded = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
        return CallToolResult(
            isError=payload["status"] == "error",
            content=[TextContent(type="text", text=encoded)],
            structuredContent=None if self._uses_legacy_protocol() else payload,
        )

    async def _invoke(
        self, context: RequestContext, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if set(arguments) != {"request"} or not isinstance(arguments["request"], dict):
            raise protocol_error(
                INVALID_PARAMS,
                "invalid_arguments",
                FAILURE_MESSAGES["invalid_arguments"],
            )
        try:
            request = INPUT_MODELS[name].validate_python(arguments["request"])
        except ValidationError:
            raise protocol_error(
                INVALID_PARAMS,
                "invalid_arguments",
                FAILURE_MESSAGES["invalid_arguments"],
            ) from None
        if name != "search_documents":
            require_scope(context, request.plant_id, request.machine_id)
        try:
            _, payload = await super().call_tool(name, arguments)
        except ToolError as error:
            code = failure_code(error.__cause__)
            raise protocol_error(-32000, code, FAILURE_MESSAGES[code]) from None
        return payload


def create_server(
    *,
    port: int = 8000,
    database: DatabaseAdapter | None = None,
    documents: DocumentBackend | None = None,
    allowed_plants: frozenset[str] | None = None,
    access_token: str | None = None,
    document_token: str | None = None,
    security_config: SecurityConfig | None = None,
    audit_path: str | Path | None = None,
    bind_host: str = "127.0.0.1",
    published_port: int | None = None,
) -> ToolsServer:
    database = database if database is not None else DatabaseAdapter()
    documents = documents if documents is not None else configured_documents()
    config = (
        security_config
        if security_config is not None
        else SecurityConfig.configured(
            access_token=access_token,
            document_token=document_token,
            allowed_plants=allowed_plants,
        )
    )
    if bind_host not in {"127.0.0.1", "0.0.0.0"} or (
        published_port is not None and not 1 <= published_port <= 65535
    ):
        raise ValueError("Invalid MCP listener configuration.")
    server = ToolsServer(
        port=port,
        config=config,
        audit=AuditStore.configured(database.path, audit_path),
        database=database,
        bind_host=bind_host,
        published_port=published_port,
    )

    read_only = ToolAnnotations(
        readOnlyHint=True, idempotentHint=True, openWorldHint=False
    )

    @server.tool(annotations=read_only, structured_output=True)
    async def query_operational_data(
        request: OperationalRequest,
    ) -> OperationalResponse:
        """Read synthetic machine details, maintenance, incidents, or work orders using predefined queries."""
        data = await asyncio.to_thread(
            operations.query_operational_data,
            database,
            request,
            current_request().allowed_plants,
        )
        return OperationalResponse(data=data)

    @server.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True, idempotentHint=True, openWorldHint=True
        ),
        structured_output=True,
    )
    async def search_documents(request: DocumentQuery) -> DocumentResponse:
        """Search authorized synthetic documents and return ranked excerpts with revision and page references."""
        return DocumentResponse(data=await documents.search(request))

    @server.tool(annotations=read_only, structured_output=True)
    async def get_sensor_data(request: SensorRequest) -> SensorResponse:
        """Read bounded synthetic sensor samples and summarize the full requested window and its coverage."""
        data = await asyncio.to_thread(
            operations.get_sensor_data,
            database,
            request,
            current_request().allowed_plants,
        )
        return SensorResponse(data=data)

    @server.tool(annotations=read_only, structured_output=True)
    async def generate_quality_report(request: WindowRequest) -> QualityResponse:
        """Summarize synthetic quality readings, incident and maintenance records, and unavailable metrics."""
        data = await asyncio.to_thread(
            operations.generate_quality_report,
            database,
            request,
            current_request().allowed_plants,
        )
        return QualityResponse(data=data)

    register_resources(server, database, documents)
    register_prompts(server)
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Nova DataBridge MCP server.")
    parser.add_argument(
        "--transport", choices=("stdio", "streamable-http"), default="stdio"
    )
    parser.add_argument("--port", type=int, default=os.getenv("NOVA_MCP_PORT", "8000"))
    parser.add_argument(
        "--bind-host", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1"
    )
    parser.add_argument(
        "--published-port", type=int, help="loopback host port published by a container"
    )
    parser.add_argument(
        "--management-port",
        type=int,
        help="optional loopback metrics and audit listener for stdio",
    )
    options = parser.parse_args()
    if not 1 <= options.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if options.transport != "streamable-http" and (
        options.bind_host != "127.0.0.1" or options.published_port is not None
    ):
        parser.error("--bind-host and --published-port require Streamable HTTP")
    if options.management_port is not None and (
        options.transport != "stdio" or not 1 <= options.management_port <= 65535
    ):
        parser.error("--management-port requires stdio and a port between 1 and 65535")

    handler = logging.StreamHandler()
    handler.addFilter(
        lambda record: record.name in {__name__, "nova_databridge.observability"}
    )
    logging.basicConfig(
        level=logging.INFO, handlers=[handler], format="%(message)s", force=True
    )
    try:
        server = create_server(
            port=options.port,
            bind_host=options.bind_host,
            published_port=options.published_port,
        )
    except (ValueError, OSError, sqlite3.Error):
        parser.exit(2, "Invalid Nova DataBridge server configuration.\n")
    if options.management_port is None:
        server.run(transport=options.transport)
    else:
        asyncio.run(server.run_stdio_with_management(options.management_port))


if __name__ == "__main__":
    main()
