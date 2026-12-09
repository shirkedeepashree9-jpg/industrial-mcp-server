"""Optional loopback FastAPI gateway for the DataBridge developer console."""

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import escape
import json
import os
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic, perf_counter
from typing import Annotated, Any, Literal, TypeVar

try:
    from fastapi import Depends, FastAPI, Request, Response
    from fastapi.responses import HTMLResponse, JSONResponse
except ModuleNotFoundError as error:
    if error.name != "fastapi":
        raise
    raise SystemExit(
        "Install the optional dashboard with uv sync --locked --extra dashboard."
    ) from None

import httpx
from mcp import ClientSession, types
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
)
from starlette.datastructures import Headers
from starlette.staticfiles import StaticFiles

from nova_databridge.client import connect_http, describe_connection_failure
from nova_databridge.dashboard_results import EvaluationReport, load_evaluation
from nova_databridge.security import (
    ROLE_CAPABILITIES,
    Capability,
    Principal,
    RateWindow,
    Role,
    SecurityConfig,
    SecurityController,
    permits,
)
from nova_databridge.server import INPUT_MODELS


COOKIE = "nova_databridge_session"
SESSION_SECONDS = 1800
MAX_SESSIONS = 128
MCP_BUDGET = 12
MAX_BODY = 16_384
MUTATIONS = {"POST", "PUT", "PATCH", "DELETE"}
T = TypeVar("T", bound=BaseModel)
R = TypeVar("R")


class APIError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        self.status = status
        self.code = code
        self.message = message


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SignIn(StrictModel):
    token: SecretStr = Field(min_length=16, max_length=512)


class Invocation(StrictModel):
    tool: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
    arguments: dict[str, Any]


class SessionView(BaseModel):
    identity: str
    roles: list[Role]
    can_read_audit: bool


class PromptArgument(BaseModel):
    name: str
    description: str | None = None
    required: bool = False


class CapabilityView(BaseModel):
    kind: Capability
    name: str
    title: str | None = None
    description: str = ""
    roles: list[Role]
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    uri: str | None = None
    mime_type: str | None = None
    arguments: list[PromptArgument] | None = None


class Registry(BaseModel):
    server: str
    protocol: str
    capabilities: list[CapabilityView]


class ToolOutput(BaseModel):
    is_error: bool
    elapsed_ms: float
    structured: dict[str, Any]


class AuditEvent(BaseModel):
    request_id: str
    identity: str | None
    transport: str
    kind: str
    operation: str
    authorization: Literal["allowed", "denied", "not_evaluated"]
    status: Literal["succeeded", "failed", "rejected"]
    started_at: datetime
    completed_at: datetime
    latency_ms: float
    returned_records: int
    error_class: str | None


class AuditPage(BaseModel):
    events: list[AuditEvent] = Field(max_length=100)


@dataclass
class Session:
    principal: Principal
    token: SecretStr
    expires: float
    requests: RateWindow

    @property
    def admin(self) -> bool:
        return "admin" in self.principal.roles

    def view(self) -> SessionView:
        return SessionView(
            identity=self.principal.identity,
            roles=sorted(self.principal.roles),
            can_read_audit=self.admin,
        )


def roles_for(kind: Capability, name: str) -> list[Role]:
    return sorted(
        role
        for role, capabilities in ROLE_CAPABILITIES.items()
        if name in capabilities[kind]
    )


def mcp_endpoint(value: str) -> httpx.URL:
    url = httpx.URL(value)
    if (
        url.scheme != "http"
        or url.host != "127.0.0.1"
        or not url.port
        or url.path != "/mcp"
        or url.query
        or url.fragment
        or url.userinfo
    ):
        raise ValueError(
            "The dashboard MCP endpoint must be http://127.0.0.1:<port>/mcp."
        )
    return url


async def bounded_json(request: Request, model: type[T]) -> T:
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "application/json"
    ):
        raise APIError(415, "invalid_content_type", "Send a JSON request.")
    raw = bytearray()
    try:
        async with asyncio.timeout(4):
            async for chunk in request.stream():
                if len(raw) + len(chunk) > MAX_BODY:
                    raise APIError(
                        413, "request_too_large", "The request exceeds 16 KiB."
                    )
                raw.extend(chunk)
    except TimeoutError:
        raise APIError(
            408, "request_timeout", "The request body arrived too slowly."
        ) from None
    try:
        return model.model_validate_json(raw)
    except ValidationError:
        raise APIError(
            422, "invalid_request", "Check the request fields and try again."
        ) from None


async def through_mcp(
    endpoint: httpx.URL,
    session: Session,
    action: Callable[[ClientSession, types.InitializeResult], Awaitable[R]],
) -> R:
    try:
        async with (
            asyncio.timeout(MCP_BUDGET),
            connect_http(
                str(endpoint),
                token=session.token.get_secret_value(),
                timeout=timedelta(seconds=MCP_BUDGET - 1),
            ) as (client, initial),
        ):
            return await action(client, initial)
    except Exception as error:
        try:
            failure, _ = describe_connection_failure(error)
        except Exception:
            raise APIError(
                502,
                "invalid_mcp_response",
                "The MCP service returned an unexpected response.",
            ) from None
        code = failure["error"]["code"]
        if code == "connection_timeout":
            raise APIError(
                504, "mcp_timeout", "The MCP service exceeded the dashboard deadline."
            ) from None
        if code in {"connection_failed", "connection_closed", "http_error"}:
            raise APIError(
                503,
                "mcp_unavailable",
                "The MCP service is unavailable. Check the local server and try again.",
            ) from None
        raise APIError(
            502,
            "mcp_request_failed",
            "The MCP service could not complete this request.",
        ) from None


def create_app(
    *,
    config: SecurityConfig | None = None,
    endpoint: str = "http://127.0.0.1:8000/mcp",
    port: int = 8400,
    dist: Path = Path("frontend/dist"),
    results: Path = Path("benchmarks/results"),
    development: bool = False,
) -> FastAPI:
    app = FastAPI(
        title="Nova DataBridge Dashboard",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    upstream = mcp_endpoint(endpoint)
    security = SecurityController(
        config if config is not None else SecurityConfig.configured()
    )
    sessions: dict[str, Session] = {}
    sign_ins = RateWindow(30)
    ports = {port, 5173} if development else {port}
    hosts = {
        f"{host}:{number}" for number in ports for host in ("127.0.0.1", "localhost")
    }

    @app.exception_handler(APIError)
    async def api_error(_request: Request, error: APIError) -> JSONResponse:
        return JSONResponse(
            {"error": {"code": error.code, "message": error.message}},
            status_code=error.status,
        )

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = request.headers.getlist("host")
        origin = request.headers.getlist("origin")
        if len(host) != 1 or host[0] not in hosts:
            response = JSONResponse(
                {
                    "error": {
                        "code": "invalid_host",
                        "message": "Use a local dashboard address.",
                    }
                },
                status_code=421,
            )
        elif (origin or request.method in MUTATIONS) and origin != [
            f"http://{host[0]}"
        ]:
            response = JSONResponse(
                {
                    "error": {
                        "code": "invalid_origin",
                        "message": "Open the dashboard from its local address.",
                    }
                },
                status_code=403,
            )
        else:
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        if not development:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; style-src 'self' 'unsafe-inline'"
            )
        return response

    def current(request: Request) -> Session:
        key = request.cookies.get(COOKIE, "")
        session = sessions.get(key)
        now = monotonic()
        if session is None or session.expires <= now:
            sessions.pop(key, None)
            raise APIError(
                401, "sign_in_required", "Sign in with a local DataBridge credential."
            )
        if not session.requests.admit(now):
            raise APIError(
                429,
                "dashboard_rate_limited",
                "Too many dashboard requests. Try again shortly.",
            )
        return session

    @app.get("/api/session")
    async def session_view(
        session: Annotated[Session, Depends(current)],
    ) -> SessionView:
        return session.view()

    @app.post("/api/session")
    async def sign_in(request: Request, response: Response) -> SessionView:
        now = monotonic()
        if not sign_ins.admit(now):
            raise APIError(
                429,
                "sign_in_rate_limited",
                "Too many sign-in requests. Try again shortly.",
            )
        data = await bounded_json(request, SignIn)
        token = data.token.get_secret_value()
        principal = (
            security.authenticate(Headers({"authorization": f"Bearer {token}"}))
            if token.isascii()
            else None
        )
        if principal is None:
            raise APIError(
                401,
                "invalid_credential",
                "This credential is not authorized by the dashboard.",
            )
        for key in [key for key, session in sessions.items() if session.expires <= now]:
            del sessions[key]
        sessions.pop(request.cookies.get(COOKIE, ""), None)
        if len(sessions) >= MAX_SESSIONS:
            del sessions[next(iter(sessions))]
        key = token_urlsafe(32)
        session = Session(principal, data.token, now + SESSION_SECONDS, RateWindow(120))
        sessions[key] = session
        response.set_cookie(
            COOKIE,
            key,
            max_age=SESSION_SECONDS,
            httponly=True,
            samesite="strict",
            path="/api",
        )
        return session.view()

    @app.delete("/api/session", status_code=204)
    async def sign_out(request: Request) -> Response:
        sessions.pop(request.cookies.get(COOKIE, ""), None)
        response = Response(status_code=204)
        response.delete_cookie(COOKIE, path="/api", httponly=True, samesite="strict")
        return response

    @app.get("/api/registry")
    async def registry(session: Annotated[Session, Depends(current)]) -> Registry:
        async def list_capabilities(
            client: ClientSession, initial: types.InitializeResult
        ) -> Registry:
            found = []
            roles = session.principal.roles
            if initial.capabilities.tools is not None:
                found.extend(
                    CapabilityView(
                        kind="tool",
                        name=item.name,
                        title=item.title,
                        description=item.description or "",
                        input_schema=item.inputSchema,
                        output_schema=item.outputSchema,
                        roles=roles_for("tool", item.name),
                    )
                    for item in (await client.list_tools()).tools
                    if permits(roles, "tool", item.name)
                )
            if initial.capabilities.resources is not None:
                found.extend(
                    CapabilityView(
                        kind="resource",
                        name=item.name,
                        title=item.title,
                        description=item.description or "",
                        uri=str(item.uri),
                        mime_type=item.mimeType,
                        roles=roles_for("resource", str(item.uri)),
                    )
                    for item in (await client.list_resources()).resources
                    if permits(roles, "resource", str(item.uri))
                )
            if initial.capabilities.prompts is not None:
                found.extend(
                    CapabilityView(
                        kind="prompt",
                        name=item.name,
                        title=item.title,
                        description=item.description or "",
                        arguments=[
                            PromptArgument.model_validate(
                                arg.model_dump(exclude_none=True)
                            )
                            for arg in item.arguments or []
                        ],
                        roles=roles_for("prompt", item.name),
                    )
                    for item in (await client.list_prompts()).prompts
                    if permits(roles, "prompt", item.name)
                )
            return Registry(
                server=initial.serverInfo.name,
                protocol=initial.protocolVersion,
                capabilities=found,
            )

        return await through_mcp(upstream, session, list_capabilities)

    @app.post("/api/tools/call")
    async def execute_tool(
        request: Request, session: Annotated[Session, Depends(current)]
    ) -> ToolOutput:
        data = await bounded_json(request, Invocation)
        if (
            not permits(session.principal.roles, "tool", data.tool)
            or data.tool not in INPUT_MODELS
        ):
            raise APIError(
                403, "access_denied", "Your assigned role does not allow this tool."
            )
        try:
            INPUT_MODELS[data.tool].validate_python(data.arguments)
        except ValidationError:
            raise APIError(
                422,
                "invalid_arguments",
                "The arguments do not match this tool's input schema.",
            ) from None

        async def execute(
            client: ClientSession, _initial: types.InitializeResult
        ) -> types.CallToolResult:
            return await client.call_tool(data.tool, {"request": data.arguments})

        started = perf_counter()
        result = await through_mcp(upstream, session, execute)
        elapsed = (perf_counter() - started) * 1000
        structured = result.structuredContent
        if (
            structured is None
            and len(result.content) == 1
            and isinstance(result.content[0], types.TextContent)
        ):
            try:
                structured = json.loads(result.content[0].text)
            except ValueError:
                pass
        if (
            not isinstance(structured, dict)
            or structured.get("synthetic") is not True
            or structured.get("status") != ("error" if result.isError else "ok")
        ):
            raise APIError(
                502,
                "invalid_mcp_response",
                "The tool did not return the expected structured response.",
            )
        return ToolOutput(
            is_error=result.isError, elapsed_ms=round(elapsed, 2), structured=structured
        )

    @app.get("/api/audit")
    async def audit(session: Annotated[Session, Depends(current)]) -> AuditPage:
        if not session.admin:
            raise APIError(
                403, "access_denied", "Audit records require the admin role."
            )
        headers = {"Authorization": f"Bearer {session.token.get_secret_value()}"}
        try:
            async with httpx.AsyncClient(
                timeout=5, trust_env=False, follow_redirects=False, headers=headers
            ) as client:
                response = await client.get(
                    upstream.copy_with(path="/management/audit"), params={"limit": 100}
                )
                if response.status_code in {401, 403}:
                    raise APIError(
                        403,
                        "access_denied",
                        "The MCP server denied access to audit records.",
                    )
                response.raise_for_status()
                return AuditPage.model_validate_json(response.content)
        except (httpx.HTTPError, ValidationError):
            raise APIError(
                503, "audit_unavailable", "The MCP audit service is unavailable."
            ) from None

    @app.get("/api/evaluation")
    async def evaluation(
        _session: Annotated[Session, Depends(current)],
    ) -> EvaluationReport:
        return await asyncio.to_thread(load_evaluation, results)

    if dist.is_dir():
        app.mount("/", StaticFiles(directory=dist, html=True), name="frontend")
    else:

        @app.get("/", response_class=HTMLResponse)
        async def missing_build() -> HTMLResponse:
            return HTMLResponse(
                "<h1>Nova DataBridge</h1><p>Build the UI with <code>npm run build</code> in "
                f"<code>{escape(str(dist.parent.name))}</code>.</p>",
                status_code=503,
            )

    return app


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8400)
    parser.add_argument(
        "--dev", action="store_true", help="allow the loopback Vite proxy"
    )
    parser.add_argument(
        "--mcp-url",
        default=os.environ.get("NOVA_DASHBOARD_MCP_URL", "http://127.0.0.1:8000/mcp"),
    )
    parser.add_argument("--dist", type=Path, default=Path("frontend/dist"))
    parser.add_argument("--results", type=Path, default=Path("benchmarks/results"))
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    try:
        app = create_app(
            endpoint=args.mcp_url,
            port=args.port,
            dist=args.dist,
            results=args.results,
            development=args.dev,
        )
    except (ValueError, httpx.InvalidURL):
        parser.error(
            "Invalid dashboard configuration. Use a configured local MCP endpoint."
        )
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=args.port,
        proxy_headers=False,
        access_log=False,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
