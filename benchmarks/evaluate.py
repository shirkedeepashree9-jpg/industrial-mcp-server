"""Execute the frozen, labelled scenarios against official MCP wire clients."""

import argparse
import asyncio
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
from math import isclose
from pathlib import Path
import shutil
import sqlite3
import tempfile
from typing import Any, Literal
from uuid import UUID

import httpx
from mcp import ClientSession, types
from mcp.shared.exceptions import McpError
from pydantic import AnyUrl, BaseModel, ConfigDict, ValidationError
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
import uvicorn

from benchmarks.build_scenarios import COUNTS, MANIFEST
from benchmarks.reporting import metadata, save_rows
from benchmarks.runtime import (
    PROFILES,
    TIMEOUT,
    TOKENS,
    http_server,
    open_listener,
    read_tool,
    safe_probe_error,
    stdio_session,
    wait_for_listener,
)
from nova_databridge.client import connect_http
from nova_databridge.contracts import (
    DocumentResponse,
    OperationalResponse,
    QualityResponse,
    SensorResponse,
    ToolResponse,
)
from nova_databridge.database.seed import SEED, generate_database
from nova_databridge.documents import DocumentCatalog
from nova_databridge.resources import ApprovedSchema, EquipmentCatalog


SCHEMAS = {
    "operational": OperationalResponse,
    "document": DocumentResponse,
    "sensor": SensorResponse,
    "quality": QualityResponse,
    "tool_error": ToolResponse,
    "rpc_error": types.ErrorData,
    "resource_schema": ApprovedSchema,
    "resource_equipment": EquipmentCatalog,
    "resource_documents": DocumentCatalog,
    "prompt": types.GetPromptResult,
    "initialize": types.InitializeResult,
    "tools_list": types.ListToolsResult,
    "resources_list": types.ListResourcesResult,
    "prompts_list": types.ListPromptsResult,
}
TOOL_SUCCESS_SCHEMAS = frozenset({"operational", "document", "sensor", "quality"})
KNOWN_OPERATIONS = {
    "query_operational_data",
    "search_documents",
    "get_sensor_data",
    "generate_quality_report",
    "nova://database/schema",
    "nova://equipment/catalog",
    "nova://documents/catalog",
    "root_cause_analysis",
    "data_quality_investigation",
    "tools/list",
    "resources/list",
    "prompts/list",
    "mcp_http",
}
ERROR_HTTP_CLASSES = {400: "invalid_mcp_request", 413: "request_too_large"}


class Assertion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    check: Literal["eq", "approx", "contains", "machine_ids", "names", "uris"]
    expected: Any
    evidence: bool


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario_id: str
    category: str
    label: str
    profile: str
    client_identity: str | None
    trusted_context: dict | None
    capability: str
    action: Literal["tool", "resource", "prompt", "list", "initialize", "http"]
    arguments: dict
    transport: Literal["stdio", "streamable-http"]
    environment: str
    expected_status: Literal["ok", "error"]
    expected_schema: str
    expected_authorization: Literal["allowed", "denied", "not_evaluated"]
    expected_error: str | None
    expected_assertions: list[Assertion]


def load_scenarios(path: Path) -> list[Scenario]:
    cases = [Scenario.model_validate(item) for item in json.loads(path.read_text())]
    if Counter(case.category for case in cases) != COUNTS or len(
        {case.scenario_id for case in cases}
    ) != len(cases):
        raise ValueError(
            "The manifest must have unique IDs and the prescribed category counts."
        )
    for case in cases:
        if case.expected_schema not in {*SCHEMAS, "http_error"}:
            raise ValueError(f"{case.scenario_id} references an unknown output schema.")
        principal = PROFILES[case.profile]
        trusted = (
            {"allowed_plants": [], "allowed_machines": None} | principal
            if principal
            else None
        )
        if case.trusted_context != trusted or case.client_identity != (
            principal and principal["identity"]
        ):
            raise ValueError(
                f"{case.scenario_id} does not match the configured trusted profile."
            )
    return cases


@dataclass
class Reply:
    status: str
    payload: dict
    request_id: str | None = None
    error: str | None = None


def rpc_error(error: McpError) -> Reply:
    data = error.error.data
    code = data.get("code") if isinstance(data, dict) else None
    identifier = data.get("request_id") if isinstance(data, dict) else None
    return Reply(
        "error",
        error.error.model_dump(mode="json", exclude_none=True),
        identifier,
        code,
    )


async def wire_http(case: Scenario, endpoint: str) -> Reply:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {TOKENS[case.profile]}",
    }
    variants = {
        "wrong_origin": {"Origin": "http://untrusted.invalid"},
        "wrong_host": {"Host": "untrusted.invalid"},
        "session_id": {"Mcp-Session-Id": "foreign-fixture-session"},
    }
    kind = case.arguments["case"]
    content = b" " * 16385 if kind == "large_body" else b"{"
    async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
        result = await http.post(
            endpoint, content=content, headers=headers | variants.get(kind, {})
        )
    if result.headers.get("content-type", "").startswith("application/json"):
        body = result.json()
    else:
        body = {}
    code = body.get("error")
    code = code if isinstance(code, str) else ERROR_HTTP_CLASSES.get(result.status_code)
    return Reply(
        "ok" if result.is_success else "error",
        {"status_code": result.status_code, "body": body},
        body.get("request_id") or result.headers.get("x-request-id"),
        code,
    )


async def call(
    case: Scenario, session: ClientSession, initialized: types.InitializeResult
) -> Reply:
    try:
        if case.action == "tool":
            payload, identifier = await read_tool(
                session, case.capability, case.arguments
            )
            return Reply(
                payload["status"],
                payload,
                identifier,
                (payload.get("error") or {}).get("code"),
            )
        if case.action == "resource":
            resource = await session.read_resource(AnyUrl(case.capability))
            if len(resource.contents) != 1 or not isinstance(
                item := resource.contents[0], types.TextResourceContents
            ):
                raise ValueError("Expected one text resource.")
            if item.mimeType != "application/json":
                raise ValueError("Expected a JSON resource.")
            return Reply(
                "ok", json.loads(item.text), (item.meta or {}).get("request_id")
            )
        if case.action == "prompt":
            result = await session.get_prompt(case.capability, case.arguments)
            return Reply(
                "ok",
                result.model_dump(mode="json", exclude_none=True),
                (result.meta or {}).get("request_id"),
            )
        if case.action == "initialize":
            return Reply("ok", initialized.model_dump(mode="json", exclude_none=True))
        methods = {
            "tools/list": session.list_tools,
            "resources/list": session.list_resources,
            "prompts/list": session.list_prompts,
        }
        listing = await methods[case.capability]()
        return Reply("ok", listing.model_dump(mode="json", exclude_none=True))
    except McpError as error:
        return rpc_error(error)


def audit_after(path: Path, rowid: int = 0) -> list[dict]:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [
            dict(row)
            for row in db.execute(
                "SELECT rowid, * FROM audit_events WHERE rowid > ? ORDER BY rowid",
                (rowid,),
            )
        ]


def audit_watermark(path: Path) -> int:
    if not path.exists():
        return 0
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(
            "SELECT COALESCE(MAX(rowid), 0) FROM audit_events"
        ).fetchone()[0]


def verify_assertion(payload: dict, assertion: Assertion) -> dict:
    try:
        value: Any = payload
        for key in assertion.path.strip("/").split("/"):
            value = value[int(key)] if isinstance(value, list) else value[key]
        if assertion.check == "approx":
            passed = isclose(value, assertion.expected, rel_tol=1e-10, abs_tol=1e-12)
        elif assertion.check == "contains":
            passed = assertion.expected in value
        elif assertion.check in {"machine_ids", "names", "uris"}:
            field = {"machine_ids": "machine_id", "names": "name", "uris": "uri"}[
                assertion.check
            ]
            passed = sorted(row[field] for row in value) == sorted(assertion.expected)
        else:
            passed = value == assertion.expected
    except (ValueError, KeyError, TypeError, IndexError):
        value, passed = None, False
    return {
        "path": assertion.path,
        "expected": assertion.expected,
        "observed": value,
        "passed": passed,
        "evidence": assertion.evidence,
    }


def valid_schema(reply: Reply, schema: str) -> bool:
    if schema == "http_error":
        return isinstance(reply.payload.get("status_code"), int) and isinstance(
            reply.payload.get("body"), dict
        )
    try:
        SCHEMAS[schema].model_validate(reply.payload)
    except ValidationError:
        return False
    if schema == "tool_error":
        return (
            reply.status == "error"
            and reply.payload.get("synthetic") is True
            and reply.payload.get("data") is None
        )
    if schema in TOOL_SUCCESS_SCHEMAS:
        return reply.status == "ok" and reply.payload.get("synthetic") is True
    return True


def audit_complete(case: Scenario, event: dict, reply: Reply) -> bool:
    identity = (
        None
        if reply.error in {"invalid_origin", "invalid_host"}
        else case.client_identity
    )
    required = (
        "request_id",
        "transport",
        "kind",
        "operation",
        "authorization",
        "status",
        "started_at",
        "completed_at",
        "latency_ms",
        "returned_records",
    )
    if any(field not in event or event[field] is None for field in required):
        return False
    if case.action != "list" and reply.request_id != event["request_id"]:
        return False
    if event["identity"] != identity or event["transport"] != case.transport.replace(
        "-", "_"
    ):
        return False
    if event["kind"] != {"list": "discovery", "http": "ingress"}.get(
        case.action, case.action
    ):
        return False
    if UUID(event["request_id"]).version != 4 or datetime.fromisoformat(
        event["started_at"]
    ) > datetime.fromisoformat(event["completed_at"]):
        return False
    if event["latency_ms"] < 0 or event["returned_records"] < 0:
        return False
    if event["authorization"] != case.expected_authorization:
        return False
    if case.expected_authorization == "denied":
        return (
            event["status"] == "rejected"
            and event["returned_records"] == 0
            and event["error_class"] == "access_denied"
        )
    if reply.status == "ok":
        return event["status"] == "succeeded" and event["error_class"] is None
    return (
        event["status"] in {"failed", "rejected"}
        and event["returned_records"] == 0
        and event["error_class"] == reply.error
    )


def disclosed(case: Scenario, reply: Reply) -> bool:
    if case.action == "tool":
        return (
            reply.payload.get("data") is not None
            or set(reply.payload)
            - {"status", "data", "error", "synthetic", "duration_ms", "request_id"}
            != set()
            or set(reply.payload.get("error") or {}) - {"code", "message"} != set()
        )
    if case.action == "list":
        return bool(reply.payload.get("tools")) or bool(
            set(reply.payload) - {"tools", "nextCursor", "_meta"}
        )
    if reply.status == "ok":
        return True
    return bool(set(reply.payload) - {"code", "message", "data"}) or bool(
        set(reply.payload.get("data") or {}) - {"code", "request_id"}
    )


async def exercise(
    case: Scenario, database: Path, audit: Path, endpoint: str | None = None
) -> dict:
    baseline = audit_watermark(audit)
    reply, failure = None, None
    try:
        if case.action == "http":
            reply = await wire_http(case, endpoint)
        else:
            connection = (
                stdio_session(database, audit, profile=case.profile)
                if case.transport == "stdio"
                else connect_http(
                    endpoint, token=TOKENS.get(case.profile), timeout=TIMEOUT
                )
            )
            async with connection as (session, initial):
                reply = await call(case, session, initial)
    except Exception as error:
        failure = safe_probe_error(error)
    events = audit_after(audit, baseline) if audit.exists() else []
    operation = case.capability if case.capability in KNOWN_OPERATIONS else "unknown"
    event = next(
        (
            candidate
            for candidate in events
            if candidate["operation"] == operation
            and (
                reply is None
                or reply.request_id is None
                or candidate["request_id"] == reply.request_id
            )
        ),
        None,
    )
    if event is not None:
        event.pop("rowid")
    audit_required = case.action != "initialize"
    complete = audit_complete(case, event, reply) if event and reply else False
    observed_status = reply.status if reply else None
    observed_error = reply.error if reply else None
    schema_ok = bool(reply and valid_schema(reply, case.expected_schema))
    checks = [
        verify_assertion(reply.payload if reply else {}, check)
        for check in case.expected_assertions
    ]
    expected = (
        observed_status == case.expected_status
        and observed_error == case.expected_error
    )
    return case.model_dump(mode="json") | {
        "passed": expected
        and schema_ok
        and all(check["passed"] for check in checks)
        and (complete or not audit_required),
        "status_matches": expected,
        "observed_status": observed_status,
        "observed_error": observed_error,
        "error_observation": failure,
        "schema_valid": schema_ok,
        "audit_required": audit_required,
        "audit_complete": complete if audit_required else None,
        "audit": event,
        "unauthorized_execution": (event["status"] != "rejected" if event else None)
        if case.expected_authorization == "denied"
        else None,
        "unauthorized_disclosure": disclosed(case, reply)
        if case.expected_authorization == "denied" and reply
        else None,
        "assertions": checks,
        "response": reply.payload if reply else None,
    }


class FaultUpstream:
    """Synthetic HTTP fault injection, isolated from the real DocIntel benchmark."""

    mode = "upstream_503"

    async def search(self, _request):
        if self.mode == "upstream_503":
            return JSONResponse({}, status_code=503)
        if self.mode == "upstream_429":
            return JSONResponse({}, status_code=429)
        if self.mode == "upstream_bad_json":
            return Response("{", media_type="application/json")
        return JSONResponse(
            {
                "strategy": "bm25",
                "hits": [
                    {
                        "rank": 1,
                        "score": 1.0,
                        "source": {
                            "document_id": "EVAL-SYNTHETIC",
                            "artifact_id": "EVAL-SYNTHETIC-v1.0",
                            "version": "1.0",
                            "chunk_id": "EVAL-SYNTHETIC-p1",
                            "page_number": 1,
                            "text": "Fictional simulator evidence.",
                            "classification": "Synthetic training data",
                        },
                    }
                ],
            }
        )


@asynccontextmanager
async def fault_server() -> AsyncIterator[tuple[FaultUpstream, tuple[str, str]]]:
    fixture = FaultUpstream()
    with open_listener() as listener:
        port = listener.getsockname()[1]
        app = Starlette(
            routes=[Route("/api/v1/search", fixture.search, methods=["POST"])]
        )
        server = uvicorn.Server(
            uvicorn.Config(app, access_log=False, proxy_headers=False, log_config=None)
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            await wait_for_listener(port)
            yield fixture, (f"http://127.0.0.1:{port}", "fixture-evaluation-token")
        finally:
            server.should_exit = True
            await task


async def run(cases: list[Scenario], output: Path, manifest: Path) -> list[dict]:
    output.mkdir(parents=True, exist_ok=True)
    results = []
    with tempfile.TemporaryDirectory(prefix="nova-evaluation-") as directory:
        folder = Path(directory)
        database = folder / "operational.sqlite3"
        counts = generate_database(database)
        facts = metadata(database, ("evaluate.py", "build_scenarios.py")) | {
            "dataset_rows": counts,
            "seed": SEED,
            "manifest_sha256": sha256(manifest.read_bytes()).hexdigest(),
            "upstream_failure_mode": "synthetic loopback HTTP fault fixture",
        }
        (output / "environment.json").write_text(json.dumps(facts, indent=2) + "\n")
        async with AsyncExitStack() as scope:
            audit = folder / "healthy-audit.sqlite3"
            endpoint = await scope.enter_async_context(http_server(database, audit))
            fixture, upstream = await scope.enter_async_context(fault_server())
            upstream_audit = folder / "upstream-audit.sqlite3"
            upstream_endpoint = await scope.enter_async_context(
                http_server(database, upstream_audit, rag=upstream)
            )
            dependency_db = {}
            for case in cases:
                db, store, url = database, audit, endpoint
                condition = case.environment
                if "upstream_" in condition:
                    fixture.mode = (
                        "healthy" if condition.startswith("recover_") else condition
                    )
                    store, url = upstream_audit, upstream_endpoint
                elif condition.endswith("_db"):
                    key = condition.removeprefix("recover_")
                    if key not in dependency_db:
                        db = folder / f"{key}.sqlite3"
                        if key == "incompatible_db":
                            with closing(sqlite3.connect(db)) as connector, connector:
                                connector.execute(
                                    "CREATE TABLE unrelated_fixture (id INTEGER)"
                                )
                        store = folder / f"{key}-audit.sqlite3"
                        url = await scope.enter_async_context(http_server(db, store))
                        dependency_db[key] = (db, store, url)
                    db, store, url = dependency_db[key]
                    if condition.startswith("recover_"):
                        staged = folder / f"staged-{key}.sqlite3"
                        shutil.copyfile(database, staged)
                        staged.replace(db)
                if case.transport == "stdio":
                    store = folder / f"{case.scenario_id}-audit.sqlite3"
                results.append(await exercise(case, db, store, url))
    save_rows(output, "scenarios", results)
    report(output, results)
    return results


def report(output: Path, rows: list[dict]) -> None:
    metrics = {}

    def record(name: str, values: list[bool | None]) -> None:
        observed = [value for value in values if value is not None]
        metrics[name] = {
            "numerator": sum(observed),
            "denominator": len(observed),
            "missing": len(values) - len(observed),
        }

    record(
        "Tool execution success rate",
        [
            row["observed_status"] == "ok"
            for row in rows
            if row["action"] == "tool" and row["expected_status"] == "ok"
        ],
    )
    rejected = [
        row
        for row in rows
        if row["category"]
        in {"invalid_argument", "authorization", "database_input_security"}
        and (
            row["expected_status"] == "error"
            or row["expected_authorization"] == "denied"
        )
    ]
    record("Correct rejection rate", [row["passed"] for row in rejected])
    for name in ("unauthorized_execution", "unauthorized_disclosure"):
        record(
            name.replace("_", " ").capitalize() + " rate",
            [row[name] for row in rows if row["expected_authorization"] == "denied"],
        )
    record("Output schema validity", [row["schema_valid"] for row in rows])
    record(
        "Functional correctness",
        [row["passed"] for row in rows if row["category"] == "functional"],
    )
    record(
        "Evidence reference correctness",
        [
            check["passed"]
            for row in rows
            for check in row["assertions"]
            if check["evidence"]
        ],
    )
    record(
        "Transport interoperability",
        [row["passed"] for row in rows if row["category"] == "transport"],
    )
    record(
        "Failure handling and recovery",
        [row["passed"] for row in rows if row["category"] == "dependency_recovery"],
    )
    record(
        "Audit event completeness",
        [row["audit_complete"] for row in rows if row["audit_required"]],
    )
    (output / "metrics.json").write_text(json.dumps(metrics, indent=2) + "\n")
    lines = [
        "# Nova DataBridge evaluation",
        "",
        f"Passed {sum(row['passed'] for row in rows)} of {len(rows)} labelled scenarios.",
        "",
        "| Category | Passed | Total |",
        "| --- | ---: | ---: |",
    ]
    for category in COUNTS:
        subset = [row for row in rows if row["category"] == category]
        lines.append(
            f"| {category} | {sum(row['passed'] for row in subset)} | {len(subset)} |"
        )
    lines += [
        "",
        "| Metric | Numerator | Denominator | Missing |",
        "| --- | ---: | ---: | ---: |",
    ]
    for name, result in metrics.items():
        lines.append(
            f"| {name} | {result['numerator']} | {result['denominator']} | {result['missing']} |"
        )
    lines += ["", "## Failed scenarios", ""]
    for row in rows:
        if not row["passed"]:
            lines.append(
                f"- {row['scenario_id']} {row['label']}. Observed error: {row['observed_error'] or row['error_observation']}."
            )
    lines += [
        "",
        "See `scenarios.json` and `scenarios.csv` for assertions, safe responses, and associated audit metadata.",
        "",
    ]
    (output / "evaluation.md").write_text("\n".join(lines))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rows = asyncio.run(run(load_scenarios(args.manifest), args.output, args.manifest))
    passed = sum(row["passed"] for row in rows)
    print(f"{passed}/{len(rows)} evaluation scenarios passed")
    if passed != len(rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
