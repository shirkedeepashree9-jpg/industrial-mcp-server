"""Trusted local identities, capability authorization, and request budgets."""

import asyncio
import os
from collections import Counter, defaultdict, deque
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from secrets import compare_digest
from time import monotonic
from typing import Annotated, Literal, Self, TypeVar

from mcp.server.streamable_http import MCP_SESSION_ID_HEADER
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    model_validator,
)
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from nova_databridge.database.models import MachineId, PlantId
from nova_databridge.observability import Observability, RequestSpan, RequestStart


Role = Literal["viewer", "engineer", "quality_analyst", "admin"]
Capability = Literal["tool", "resource", "prompt"]
Identity = Annotated[
    str,
    Field(
        strict=True,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$",
    ),
]
SecurityCode = Literal[
    "access_denied",
    "rate_limited",
    "server_busy",
    "timeout",
    "response_too_large",
    "unknown_tool",
    "unknown_prompt",
    "resource_not_found",
]
UNKNOWN_CAPABILITY: dict[Capability, SecurityCode] = {
    "tool": "unknown_tool",
    "prompt": "unknown_prompt",
    "resource": "resource_not_found",
}
T = TypeVar("T")

ROLE_CAPABILITIES: dict[Role, dict[Capability, frozenset[str]]] = {
    "viewer": {
        "tool": frozenset(),
        "resource": frozenset({"nova://documents/catalog"}),
        "prompt": frozenset(),
    },
    "engineer": {
        "tool": frozenset(
            {"query_operational_data", "search_documents", "get_sensor_data"}
        ),
        "resource": frozenset(
            {
                "nova://database/schema",
                "nova://equipment/catalog",
                "nova://documents/catalog",
            }
        ),
        "prompt": frozenset({"root_cause_analysis"}),
    },
    "quality_analyst": {
        "tool": frozenset(
            {
                "query_operational_data",
                "search_documents",
                "get_sensor_data",
                "generate_quality_report",
            }
        ),
        "resource": frozenset(
            {
                "nova://database/schema",
                "nova://equipment/catalog",
                "nova://documents/catalog",
            }
        ),
        "prompt": frozenset({"data_quality_investigation"}),
    },
}
ROLE_CAPABILITIES["admin"] = {
    kind: frozenset().union(
        *(permissions[kind] for permissions in ROLE_CAPABILITIES.values())
    )
    for kind in ("tool", "resource", "prompt")
}


class Principal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    identity: Identity
    roles: frozenset[Role] = Field(min_length=1, max_length=4)
    allowed_plants: frozenset[PlantId] = Field(default=frozenset(), max_length=100)
    allowed_machines: frozenset[MachineId] | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def check_machine_scopes(self) -> Self:
        if self.allowed_machines is not None and any(
            machine.split("-", 1)[0] not in self.allowed_plants
            for machine in self.allowed_machines
        ):
            raise ValueError(
                "Every configured machine must belong to a configured plant."
            )
        return self


class HttpCredential(Principal):
    token: SecretStr = Field(min_length=16, max_length=512)


class SecurityLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    requests_per_minute: int = Field(default=60, strict=True, ge=1, le=6000)
    http_requests_per_minute: int = Field(default=240, strict=True, ge=1, le=12000)
    max_concurrent: int = Field(default=8, strict=True, ge=1, le=64)
    execution_timeout_s: float = Field(default=5.0, gt=0, le=30, allow_inf_nan=False)
    http_body_timeout_s: float = Field(default=5.0, gt=0, le=30, allow_inf_nan=False)
    max_response_bytes: int = Field(
        default=48 * 1024, strict=True, ge=1024, le=48 * 1024
    )


class SecurityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    stdio: Principal | None = None
    http: tuple[HttpCredential, ...] = Field(default=(), max_length=64)
    limits: SecurityLimits = Field(default_factory=SecurityLimits)

    @model_validator(mode="after")
    def check_http_credentials(self) -> Self:
        tokens = [entry.token.get_secret_value() for entry in self.http]
        identities = {entry.identity for entry in self.http}
        if len(identities) != len(self.http) or len(set(tokens)) != len(tokens):
            raise ValueError("HTTP identities and bearer tokens must be distinct.")
        if any(
            not value.isascii()
            or any(char.isspace() or not char.isprintable() for char in value)
            for value in tokens
        ):
            raise ValueError(
                "Bearer tokens must contain printable ASCII without whitespace."
            )
        return self

    @classmethod
    def configured(
        cls,
        *,
        access_token: str | None = None,
        document_token: str | None = None,
        allowed_plants: frozenset[str] | None = None,
    ) -> Self:
        configured = os.getenv("NOVA_SECURITY_CONFIG")
        if configured is not None:
            try:
                return cls.model_validate_json(configured)
            except ValidationError:
                raise ValueError("Invalid NOVA_SECURITY_CONFIG.") from None

        plants = (
            allowed_plants
            if allowed_plants is not None
            else frozenset(
                plant.strip()
                for plant in os.getenv("NOVA_ALLOWED_PLANTS", "AUR").split(",")
                if plant.strip()
            )
        )
        roles = frozenset({"engineer", "quality_analyst"})
        identity = os.getenv("NOVA_STDIO_IDENTITY")
        operator_token = (
            access_token
            if access_token is not None
            else os.getenv("NOVA_MCP_ACCESS_TOKEN")
        )
        viewer_token = (
            document_token
            if document_token is not None
            else os.getenv("NOVA_MCP_DOCUMENT_TOKEN")
        )
        if operator_token and operator_token == viewer_token:
            raise ValueError(
                "The operator and document-reader bearer tokens must be different."
            )
        try:
            stdio = (
                Principal(identity=identity, roles=roles, allowed_plants=plants)
                if identity
                else None
            )
            credentials = []
            if operator_token:
                credentials.append(
                    HttpCredential(
                        identity="local-operator",
                        roles=roles,
                        allowed_plants=plants,
                        token=operator_token,
                    )
                )
            if viewer_token:
                credentials.append(
                    HttpCredential(
                        identity="local-document-reader",
                        roles={"viewer"},
                        token=viewer_token,
                    )
                )
            return cls(stdio=stdio, http=tuple(credentials))
        except ValidationError:
            raise ValueError(
                "Invalid local credential or scope configuration."
            ) from None


@dataclass(frozen=True)
class RequestContext:
    identity: str
    roles: frozenset[Role]
    allowed_plants: frozenset[str]
    allowed_machines: frozenset[str] | None
    correlation_id: str
    deadline: float


CURRENT_REQUEST: ContextVar[RequestContext | None] = ContextVar(
    "nova_request", default=None
)


class SecurityError(Exception):
    def __init__(self, code: SecurityCode) -> None:
        super().__init__(code)
        self.code = code


def permits(roles: frozenset[Role], kind: Capability, name: str) -> bool:
    return any(name in ROLE_CAPABILITIES[role][kind] for role in roles)


def require_scope(
    context: RequestContext, plant_id: str, machine_id: str | None = None
) -> None:
    if plant_id not in context.allowed_plants or (
        machine_id is not None
        and (
            machine_id.split("-", 1)[0] != plant_id
            or (
                context.allowed_machines is not None
                and machine_id not in context.allowed_machines
            )
        )
    ):
        raise SecurityError("access_denied")


def current_request() -> RequestContext:
    context = CURRENT_REQUEST.get()
    if context is None:
        raise SecurityError("access_denied")
    return context


class RateWindow:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.hits: deque[float] = deque()

    def admit(self, now: float) -> bool:
        while self.hits and self.hits[0] <= now - 60:
            self.hits.popleft()
        if len(self.hits) >= self.limit:
            return False
        self.hits.append(now)
        return True


class SecurityController:
    def __init__(self, config: SecurityConfig) -> None:
        self.config = config
        self.limits = config.limits
        self.requests = defaultdict(lambda: RateWindow(self.limits.requests_per_minute))
        self.discovery = defaultdict(
            lambda: RateWindow(self.limits.requests_per_minute)
        )
        self.active: set[asyncio.Task] = set()

    def authenticate(self, headers: Headers | None) -> Principal | None:
        if headers is None:
            return self.config.stdio
        values = headers.getlist("authorization")
        if len(values) != 1 or len(values[0]) > 519:
            return None
        scheme, _, credential = values[0].partition(" ")
        if scheme.lower() != "bearer":
            return None
        supplied = credential.encode("utf-8")
        for configured in self.config.http:
            if compare_digest(
                supplied, configured.token.get_secret_value().encode("ascii")
            ):
                return configured
        return None

    def may_discover(self, principal: Principal | None, kind: Capability) -> bool:
        return principal is not None and self.discovery[principal.identity, kind].admit(
            monotonic()
        )

    async def execute(
        self,
        principal: Principal | None,
        kind: Capability,
        name: str,
        known: bool,
        correlation_id: str,
        operation: Callable[[RequestContext], Awaitable[T]],
    ) -> T:
        if principal is None:
            raise SecurityError("access_denied")
        now = monotonic()
        if not self.requests[principal.identity].admit(now):
            raise SecurityError("rate_limited")
        if not known:
            raise SecurityError(UNKNOWN_CAPABILITY[kind])
        if not permits(principal.roles, kind, name):
            raise SecurityError("access_denied")
        if len(self.active) >= self.limits.max_concurrent:
            raise SecurityError("server_busy")
        context = RequestContext(
            principal.identity,
            principal.roles,
            principal.allowed_plants,
            principal.allowed_machines,
            correlation_id,
            now + self.limits.execution_timeout_s,
        )

        async def run() -> T:
            token = CURRENT_REQUEST.set(context)
            try:
                return await operation(context)
            finally:
                CURRENT_REQUEST.reset(token)

        task = asyncio.create_task(run())
        self.active.add(task)
        task.add_done_callback(self._finished)
        try:
            return await asyncio.wait_for(
                asyncio.shield(task), timeout=max(0, context.deadline - monotonic())
            )
        except TimeoutError:
            raise SecurityError("timeout") from None

    def _finished(self, task: asyncio.Task) -> None:
        self.active.discard(task)
        if not task.cancelled():
            task.exception()  # A timed-out caller may no longer be awaiting the operation.


class RequestBodyTimeout(Exception):
    pass


class RequestBodyDisconnected(Exception):
    pass


class LocalHTTPGuard:
    """Apply ingress limits and reject invalid origins before passing them to the SDK."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        host_names: tuple[str, ...],
        security: SecurityController,
        observability: Observability,
    ) -> None:
        self.app = app
        self.host_names = host_names
        self.origins = tuple(f"http://{host}" for host in host_names)
        self.security = security
        self.observability = observability
        limits = security.limits
        self.rate = {
            management: RateWindow(limits.http_requests_per_minute)
            for management in (False, True)
        }
        self.limit = limits.max_concurrent * 4
        self.body_timeout_s = limits.http_body_timeout_s
        self.active: Counter[bool] = Counter()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = RequestStart()
        headers = Headers(scope=scope)
        hosts, origins = headers.getlist("host"), headers.getlist("origin")
        mcp = scope["path"] == "/mcp"
        management = scope["path"] in {"/metrics", "/management/audit"}

        async def reject(code: str, *, rejected: bool = True) -> str:
            principal = (
                None
                if code in {"invalid_host", "invalid_origin"}
                else self.security.authenticate(headers)
            )
            span = RequestSpan(
                "streamable_http",
                "ingress",
                "mcp_http" if mcp else "local_http",
                principal.identity if principal is not None else None,
                start=start,
            )
            span.fail(code, rejected=rejected)
            await self.observability.finish(span)
            return span.request_id

        status = 200
        code = "ok"
        if len(hosts) != 1 or hosts[0] not in self.host_names:
            status, code = 421, "invalid_host"
        elif len(origins) > 1 or (origins and origins[0] not in self.origins):
            status, code = 403, "invalid_origin"
        elif not self.rate[management].admit(monotonic()):
            status, code = 429, "rate_limited"
        elif self.active[management] >= self.limit:
            status, code = 503, "server_busy"
        elif mcp and headers.getlist(MCP_SESSION_ID_HEADER):
            status, code = 400, "unsupported_session"
        if status != 200:
            request_id = await reject(code)
            await JSONResponse(
                {"error": code, "request_id": request_id}, status_code=status
            )(scope, receive, send)
            return
        self.active[management] += 1
        deadline = asyncio.get_running_loop().time() + self.body_timeout_s
        body_complete = False

        async def receive_with_body_deadline() -> Message:
            nonlocal body_complete
            if body_complete:
                return await receive()
            try:
                async with asyncio.timeout_at(deadline):
                    message = await receive()
            except TimeoutError as error:
                raise RequestBodyTimeout from error
            if message["type"] == "http.disconnect":
                raise RequestBodyDisconnected
            body_complete = message["type"] == "http.request" and not message.get(
                "more_body", False
            )
            return message

        async def send_with_rejections(message: Message) -> None:
            if mcp and message["type"] == "http.response.start":
                status_code = message["status"]
                if status_code in {400, 406, 413, 415}:
                    code = (
                        "request_too_large"
                        if status_code == 413
                        else "invalid_mcp_request"
                    )
                    request_id = await reject(code)
                    message = dict(
                        message,
                        headers=[
                            *message.get("headers", []),
                            (b"x-request-id", request_id.encode("ascii")),
                        ],
                    )
                elif status_code >= 500:
                    await reject("transport_error", rejected=False)
            await send(message)

        try:
            await self.app(scope, receive_with_body_deadline, send_with_rejections)
        except RequestBodyTimeout:
            request_id = await reject("request_body_timeout", rejected=False)
            response = JSONResponse(
                {"error": "request_body_timeout", "request_id": request_id},
                status_code=408,
                headers={"Connection": "close"},
            )
            await response(scope, receive, send)
        except RequestBodyDisconnected:
            await reject("client_disconnected", rejected=False)
        finally:
            self.active[management] -= 1
