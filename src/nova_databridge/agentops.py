"""Optional adapter for Snap AgentOps' standalone typed evidence tools."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
import json
from math import isfinite
from time import time
from typing import Protocol, TypeVar

from mcp import types
from nova_agentops.models import Investigation, Settings
from nova_agentops.store import record
from nova_agentops.tools.contracts import (
    Call,
    DocumentRole,
    ErrorCode,
    ToolFailure,
    ToolResult,
    TrustedAccess,
)
from nova_agentops.tools.documents import DocumentExcerpt, DocumentSearchInput
from nova_agentops.tools.operational import (
    IncidentRecord,
    MaintenanceRecord,
    OperationalDataInput,
    OperationalRecord,
)
from pydantic import BaseModel, ValidationError

from nova_databridge.client import STRUCTURED_OUTPUT_SINCE, describe_connection_failure
from nova_databridge.contracts import (
    DocumentData,
    DocumentQuery,
    DocumentResponse,
    OperationalHistoryRequest,
    OperationalResponse,
    ToolResponse,
)
from nova_databridge.database.models import IncidentRecord as BridgeIncident
from nova_databridge.database.models import MaintenanceRecord as BridgeMaintenance


DOCUMENT_TOOL = "search_documents"
OPERATIONAL_TOOL = "query_operational_data"
HISTORY_MODELS = {
    "maintenance_history": (BridgeMaintenance, MaintenanceRecord),
    "incident_history": (BridgeIncident, IncidentRecord),
}
ATTEMPT_EVENTS = {
    DOCUMENT_TOOL: "research.documents.attempt",
    OPERATIONAL_TOOL: "diagnostic.operational.attempt",
}
T = TypeVar("T")
ResultData = TypeVar("ResultData", bound=BaseModel)


class MCPSession(Protocol):
    async def list_tools(
        self, *, params: types.PaginatedRequestParams | None = None
    ) -> types.ListToolsResult: ...

    async def call_tool(self, name: str, arguments: dict) -> types.CallToolResult: ...


Connect = Callable[
    [], AbstractAsyncContextManager[tuple[MCPSession, types.InitializeResult]]
]


@dataclass(frozen=True)
class DocumentGrant:
    machine_type_id: str
    role: DocumentRole
    document_id: str
    version: str
    artifact_id: str
    page: int
    chunk_id: str


# An explicit mapping for the two current excerpts in the bundled Nova corpus.
DOCUMENT_GRANTS = (
    DocumentGrant(
        "NVM-101",
        "Maintenance Planner",
        "NDB-MNT-NVM-101",
        "2.0",
        "NDB-MNT-NVM-101-v2.0",
        2,
        "NDB-MNT-NVM-101-v2.0-p2",
    ),
    DocumentGrant(
        "NVM-105",
        "Quality Reviewer",
        "NDB-QA-NVM-105",
        "1.0",
        "NDB-QA-NVM-105-v1.0",
        1,
        "NDB-QA-NVM-105-v1.0-p1",
    ),
)


def document_queries(
    request: DocumentSearchInput,
    access: TrustedAccess,
) -> tuple[tuple[DocumentGrant, DocumentQuery], ...]:
    roles = access.document_roles
    if request.role_filter is not None:
        roles = roles.intersection((request.role_filter,))
    if request.machine_type_id not in access.equipment_types or not roles:
        raise ToolFailure("access_denied")
    return tuple(
        (
            grant,
            DocumentQuery(
                query=request.query,
                document_id=grant.document_id,
                version=grant.version,
                top_k=request.limit,
            ),
        )
        for grant in DOCUMENT_GRANTS
        if grant.machine_type_id == request.machine_type_id and grant.role in roles
    )


def document_records(
    data: DocumentData, grant: DocumentGrant, limit: int
) -> list[DocumentExcerpt]:
    if (
        data.backend != "standalone"
        or data.score_kind != "token_overlap_fraction"
        or len(data.hits) > limit
    ):
        raise ToolFailure("malformed_response")
    records = []
    for hit in data.hits:
        if (
            hit.document_id,
            hit.version,
            hit.artifact_id,
            hit.page_number,
            hit.chunk_id,
        ) != (
            grant.document_id,
            grant.version,
            grant.artifact_id,
            grant.page,
            grant.chunk_id,
        ):
            raise ToolFailure("malformed_response")
        records.append(
            DocumentExcerpt(
                document_id=hit.document_id,
                machine_type_id=grant.machine_type_id,
                version=hit.version,
                artifact_id=hit.artifact_id,
                source_id=hit.chunk_id,
                page=hit.page_number,
                excerpt=hit.source_excerpt,
            )
        )
    return records


def _stage_tool(run: Investigation) -> str | None:
    if run.scenario != "nova-demo-01":
        return None
    if run.status == "researching" and run.approved is None:
        return DOCUMENT_TOOL
    if run.status == "diagnosing" and run.approved is True:
        return OPERATIONAL_TOOL
    return None


@dataclass(frozen=True)
class Discovery:
    tools: tuple[str, ...] = ()
    error: ErrorCode | None = None


async def _discover(
    session: MCPSession, initialized: types.InitializeResult
) -> set[str]:
    if initialized.capabilities.tools is None:
        return set()
    if initialized.protocolVersion < STRUCTURED_OUTPUT_SINCE:
        raise ToolFailure("malformed_response")
    available, seen = set(), set()
    cursor = None
    # A bounded scan allows paginated discovery without following a server-controlled loop.
    for _ in range(4):
        response = await session.list_tools(
            params=types.PaginatedRequestParams(cursor=cursor) if cursor else None
        )
        for tool in response.tools:
            if tool.name in seen:
                raise ToolFailure("malformed_response")
            seen.add(tool.name)
            if (
                tool.name in ATTEMPT_EVENTS
                and tool.outputSchema is not None
                and tool.annotations is not None
                and tool.annotations.readOnlyHint is True
            ):
                available.add(tool.name)
        cursor = response.nextCursor
        if not cursor:
            return available
    raise ToolFailure("input_limit")


def _remote_failure(code: str) -> ErrorCode:
    return {
        "access_denied": "access_denied",
        "upstream_denied": "access_denied",
        "timeout": "timeout",
        "database_unavailable": "database_unavailable",
        "upstream_unavailable": "connection_error",
        "window_too_dense": "input_limit",
        "response_too_large": "input_limit",
        "invalid_arguments": "input_limit",
        "unknown_tool": "malformed_response",
        "invalid_upstream_response": "malformed_response",
    }.get(code, "upstream_error")


def _transport_failure(error: Exception) -> ToolFailure:
    payload, _ = describe_connection_failure(error)
    detail = payload["error"]
    code = (
        detail.get("data", {}).get("code")
        if isinstance(detail.get("data"), dict)
        else None
    )
    if code == "access_denied" or detail.get("status") in {401, 403}:
        return ToolFailure("access_denied")
    if detail["code"] == "connection_timeout":
        return ToolFailure("timeout")
    if detail["code"] in {"connection_failed", "connection_closed"} or detail.get(
        "status"
    ) in {429, 502, 503, 504}:
        return ToolFailure("connection_error")
    if detail["code"] in {"invalid_response", "unsupported_protocol"}:
        return ToolFailure("malformed_response")
    return ToolFailure("upstream_error")


class AgentOpsMCP:
    """Bind the initialized MCP client to the caller's AgentOps stage and grants."""

    def __init__(
        self,
        connect: Connect,
        settings: Settings,
        *,
        timeout_s: float = 2.0,
        max_attempts: int = 2,
    ) -> None:
        if not isfinite(timeout_s) or not 0 < timeout_s <= 30:
            raise ValueError(
                "The bridge timeout must be greater than zero and at most 30 seconds."
            )
        if type(max_attempts) is not int or not 1 <= max_attempts <= 2:
            raise ValueError("Choose one or two MCP attempts per operation.")
        self.connect = connect
        self.settings = settings
        self.timeout_s = timeout_s
        self.max_attempts = max_attempts

    def _time_remaining(self, run: Investigation) -> float:
        now = time()
        if run.deadline is None or not isfinite(run.deadline) or run.deadline <= now:
            raise ToolFailure("timeout")
        return min(self.timeout_s, run.deadline - now)

    async def _with_session(
        self,
        action: Callable[[MCPSession, types.InitializeResult], Awaitable[T]],
    ) -> T:
        try:
            async with self.connect() as (session, initialized):
                try:
                    return await action(session, initialized)
                except ToolFailure as error:
                    local_failure = error
        except Exception as error:
            raise _transport_failure(error) from None
        raise local_failure

    async def discover(self, run: Investigation, *, access: TrustedAccess) -> Discovery:
        name = _stage_tool(run)
        if name == DOCUMENT_TOOL and not any(
            grant.machine_type_id in access.equipment_types
            and grant.role in access.document_roles
            for grant in DOCUMENT_GRANTS
        ):
            name = None
        if name == OPERATIONAL_TOOL and not access.machine_grants:
            name = None
        if name is None:
            return Discovery(error="access_denied")
        try:
            async with asyncio.timeout(self._time_remaining(run)):
                available = await self._with_session(_discover)
            return (
                Discovery((name,))
                if name in available
                else Discovery(error="access_denied")
            )
        except TimeoutError:
            return Discovery(error="timeout")
        except ToolFailure as error:
            return Discovery(error=error.code)

    @staticmethod
    def _authorize_stage(run: Investigation, name: str) -> None:
        if _stage_tool(run) != name:
            raise ToolFailure("access_denied")

    def _charge_text(self, run: Investigation, units: int) -> None:
        if run.usage.token_units + units > self.settings.token_limit:
            raise ToolFailure("input_limit")
        run.usage.token_units += units

    async def _call(
        self,
        run: Investigation,
        name: str,
        request: DocumentQuery | OperationalHistoryRequest,
        result_model: type[ToolResponse[ResultData]],
    ) -> ResultData:
        arguments = {"request": request.model_dump(mode="json", exclude_none=True)}

        async def submit(
            session: MCPSession, initialized: types.InitializeResult
        ) -> types.CallToolResult:
            if name not in await _discover(session, initialized):
                raise ToolFailure("access_denied")
            self._authorize_stage(run, name)
            self._time_remaining(run)
            if (
                run.usage.tool_calls >= self.settings.tool_limit
                or run.usage.simulated_cost_units >= self.settings.cost_limit
            ):
                raise ToolFailure("input_limit")
            self._charge_text(
                run,
                len(
                    json.dumps(
                        arguments, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                ),
            )
            run.usage.tool_calls += 1
            run.usage.simulated_cost_units += 1
            record(run, ATTEMPT_EVENTS[name])
            try:
                return await session.call_tool(name, arguments)
            except RuntimeError as error:
                if str(error).startswith(
                    (
                        "Invalid structured content returned by tool",
                        "Invalid schema for tool",
                        f"Tool {name} has an output schema",
                    )
                ):
                    raise ToolFailure("malformed_response") from None
                raise

        for attempt in range(self.max_attempts):
            try:
                raw = await self._with_session(submit)
                if (
                    raw.structuredContent is None
                    or raw.structuredContent.get("synthetic") is not True
                ):
                    raise ToolFailure("malformed_response")
                try:
                    payload = result_model.model_validate(raw.structuredContent)
                except ValidationError:
                    raise ToolFailure("malformed_response") from None
                if raw.isError != (payload.status == "error"):
                    raise ToolFailure("malformed_response")
                if payload.error is not None:
                    raise ToolFailure(_remote_failure(payload.error.code))
                if payload.data is None:
                    raise ToolFailure("malformed_response")
                return payload.data
            except ToolFailure as error:
                if (
                    error.code not in {"timeout", "connection_error"}
                    or attempt + 1 == self.max_attempts
                ):
                    raise
                await asyncio.sleep(0.05)
        raise AssertionError("MCP attempt budget must be positive")

    async def search_documents(
        self,
        request: DocumentSearchInput | Mapping[str, object],
        *,
        run: Investigation,
        access: TrustedAccess,
    ) -> ToolResult[DocumentExcerpt]:
        request = DocumentSearchInput.model_validate(request)
        call = Call()
        try:
            self._authorize_stage(run, DOCUMENT_TOOL)
            requests = document_queries(request, access)
            records = []
            async with asyncio.timeout(self._time_remaining(run)):
                for grant, query in requests:
                    data = await self._call(run, DOCUMENT_TOOL, query, DocumentResponse)
                    records.extend(document_records(data, grant, request.limit))
            records = records[: request.limit]
            self._charge_text(
                run,
                sum(len(item.model_dump_json().encode("utf-8")) for item in records),
            )
        except TimeoutError:
            return ToolResult[DocumentExcerpt](
                status="error",
                adapter="synthetic_documents",
                error="timeout",
                **call.metadata(),
            )
        except ToolFailure as error:
            return ToolResult[DocumentExcerpt](
                status="error",
                adapter="synthetic_documents",
                error=error.code,
                **call.metadata(),
            )
        return ToolResult[DocumentExcerpt](
            status="success" if records else "empty",
            adapter="synthetic_documents",
            records=records,
            **call.metadata(),
        )

    async def query_operational(
        self,
        request: OperationalDataInput | Mapping[str, object],
        *,
        run: Investigation,
        access: TrustedAccess,
    ) -> ToolResult[OperationalRecord]:
        request = OperationalDataInput.model_validate(request)
        call = Call()
        try:
            self._authorize_stage(run, OPERATIONAL_TOOL)
            if (request.plant_id, request.machine_id) not in access.machine_grants:
                raise ToolFailure("access_denied")
            if request.query_type not in HISTORY_MODELS:
                raise ToolFailure("input_limit")
            try:
                query = OperationalHistoryRequest(
                    query_type=request.query_type,
                    machine_id=request.machine_id,
                    start=request.start,
                    end=request.end,
                    limit=request.limit,
                    newest_first=True,
                )
            except ValidationError:
                raise ToolFailure("input_limit") from None
            if query.plant_id != request.plant_id:
                raise ToolFailure("access_denied")
            async with asyncio.timeout(self._time_remaining(run)):
                data = await self._call(
                    run, OPERATIONAL_TOOL, query, OperationalResponse
                )
            source_model, target_model = HISTORY_MODELS[query.query_type]
            if data.query_type != query.query_type or len(data.records) > query.limit:
                raise ToolFailure("malformed_response")
            records = []
            for item in data.records:
                if (
                    not isinstance(item, source_model)
                    or (item.plant_id, item.machine_id)
                    != (query.plant_id, query.machine_id)
                    or not query.start <= item.observed_at < query.end
                ):
                    raise ToolFailure("malformed_response")
                records.append(
                    target_model.model_validate(item.model_dump(exclude={"plant_id"}))
                )
            self._charge_text(
                run,
                sum(len(item.model_dump_json().encode("utf-8")) for item in records),
            )
        except TimeoutError:
            return ToolResult[OperationalRecord](
                status="error",
                adapter="synthetic_sqlite",
                error="timeout",
                **call.metadata(),
            )
        except ToolFailure as error:
            return ToolResult[OperationalRecord](
                status="error",
                adapter="synthetic_sqlite",
                error=error.code,
                **call.metadata(),
            )
        return ToolResult[OperationalRecord](
            status="success" if records else "empty",
            adapter="synthetic_sqlite",
            records=records,
            **call.metadata(),
        )
