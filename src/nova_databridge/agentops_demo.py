"""Run equivalent direct and MCP evidence operations with Snap AgentOps models."""

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial
from hashlib import file_digest
from importlib.metadata import version
import json
from math import ceil
import os
from pathlib import Path
import platform
from statistics import median
import sys
from time import perf_counter_ns, time
from uuid import uuid4

from mcp import StdioServerParameters
from nova_agentops.models import Investigation, Settings
from nova_agentops.tools.contracts import ToolResult, TrustedAccess
from nova_agentops.tools.documents import (
    DocumentExcerpt,
    DocumentSearchInput,
    DocumentSearchTool,
)
from nova_agentops.tools.operational import OperationalDataInput, OperationalDataTool

from nova_databridge.agentops import (
    AgentOpsMCP,
    Connect,
    document_queries,
    document_records,
)
from nova_databridge.client import connect_http, connect_stdio
from nova_databridge.documents import StandaloneDocuments


MACHINE = "AUR-NVM-101-01"
ACCESS = TrustedAccess(
    equipment_types=frozenset({"NVM-101"}),
    document_roles=frozenset({"Maintenance Planner"}),
    machine_grants=frozenset({("AUR", MACHINE)}),
)


class DirectDocuments:
    """Supply the same Nova corpus to AgentOps' real in-process document tool."""

    name = "synthetic_documents"

    def __init__(self) -> None:
        self.backend = StandaloneDocuments()

    async def search(
        self, request: DocumentSearchInput, roles, access: TrustedAccess
    ) -> list[DocumentExcerpt]:
        records = []
        for grant, query in document_queries(request, access):
            if grant.role in roles:
                records.extend(
                    document_records(
                        await self.backend.search(query), grant, request.limit
                    )
                )
        return records[: request.limit]


def stage(settings: Settings, *, diagnostic: bool) -> Investigation:
    return Investigation(
        id=str(uuid4()),
        scenario="nova-demo-01",
        status="diagnosing" if diagnostic else "researching",
        approved=True if diagnostic else None,
        deadline=time() + settings.time_limit_ms / 1000,
    )


def measure(samples: list[float]) -> dict[str, float]:
    return {
        "p50_ms": round(median(samples), 3),
        "p95_ms": round(sorted(samples)[ceil(len(samples) * 0.95) - 1], 3),
    }


async def run(
    database: Path,
    connect: Connect,
    samples: int,
    warmup: int,
    transport: str,
) -> dict:
    settings = Settings(_env_file=None)
    direct_documents = DocumentSearchTool(DirectDocuments())
    direct_database = OperationalDataTool(database)
    mcp = AgentOpsMCP(connect, settings)
    document_query = DocumentSearchInput(
        query="simulator inspection", machine_type_id="NVM-101", limit=3
    )
    workloads = [
        ("document_search", document_query, direct_documents.call),
        *(
            (
                kind,
                OperationalDataInput(
                    query_type=kind,
                    plant_id="AUR",
                    machine_id=MACHINE,
                    limit=3,
                    start="2025-01-01T00:00:00Z",
                    end="2025-07-20T00:00:00Z",
                ),
                direct_database.call,
            )
            for kind in ("maintenance_history", "incident_history")
        ),
    ]

    discovery = {}
    for diagnostic in (False, True):
        available = await mcp.discover(
            stage(settings, diagnostic=diagnostic), access=ACCESS
        )
        if available.error:
            raise RuntimeError(f"MCP discovery failed: {available.error}")
        discovery["diagnostic" if diagnostic else "research"] = available.tools

    async def evidence(
        bridge: AgentOpsMCP, request, diagnostic: bool
    ) -> tuple[ToolResult, int]:
        investigation = stage(settings, diagnostic=diagnostic)
        call = bridge.query_operational if diagnostic else bridge.search_documents
        result = await call(request, run=investigation, access=ACCESS)
        return result, investigation.usage.tool_calls

    async def timed(call: Callable[[], Awaitable]) -> tuple[object, float]:
        started = perf_counter_ns()
        value = await call()
        return value, (perf_counter_ns() - started) / 1_000_000

    results = {}
    started = perf_counter_ns()
    async with connect() as connection:
        initialized_ms = (perf_counter_ns() - started) / 1_000_000
        _, initialized = connection

        @asynccontextmanager
        async def reuse_connection():
            yield connection

        warm_bridge = AgentOpsMCP(reuse_connection, settings)
        for label, request, direct_tool in workloads:
            diagnostic = label != "document_search"
            timings = {"direct": [], "mcp_new_session": [], "mcp_reused_session": []}
            attempts = {"mcp_new_session": 0, "mcp_reused_session": 0}
            for iteration in range(warmup + samples):
                methods = (
                    ("direct", partial(direct_tool, request, access=ACCESS)),
                    ("mcp_new_session", partial(evidence, mcp, request, diagnostic)),
                    (
                        "mcp_reused_session",
                        partial(evidence, warm_bridge, request, diagnostic),
                    ),
                )
                iteration_results = {}
                for name, operation in (
                    *methods[iteration % 3 :],
                    *methods[: iteration % 3],
                ):
                    outcome, milliseconds = await timed(operation)
                    if iteration >= warmup:
                        timings[name].append(milliseconds)
                    if name != "direct":
                        outcome, count = outcome
                        if count != 1:
                            raise RuntimeError(
                                f"{label} issued {count} MCP call attempts instead of one"
                            )
                        if iteration >= warmup:
                            attempts[name] += count
                    if outcome.status != "success":
                        raise RuntimeError(
                            f"{label} {name} returned {outcome.status} ({outcome.error})"
                        )
                    iteration_results[name] = [
                        row.model_dump(mode="json") for row in outcome.records
                    ]
                direct_records = iteration_results["direct"]
                if any(
                    records != direct_records for records in iteration_results.values()
                ):
                    raise RuntimeError(
                        f"{label} evidence differed between direct and MCP paths"
                    )

            results[label] = {
                "records": direct_records,
                "mcp_attempts": attempts,
                "measurements": {
                    name: measure(values) for name, values in timings.items()
                },
                "raw_samples_ms": timings,
            }
    with database.open("rb") as source:
        fixture_sha256 = file_digest(source, "sha256").hexdigest()
    return {
        "transport": transport,
        "protocol_version": initialized.protocolVersion,
        "python": platform.python_version(),
        "mcp_sdk": version("mcp"),
        "os": platform.platform(),
        "architecture": platform.machine(),
        "fixture_sha256": fixture_sha256,
        "initialized_ms": round(initialized_ms, 3),
        "samples": samples,
        "warmup_per_path": warmup,
        "discovery": discovery,
        "operations": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database",
        type=Path,
        required=True,
        help="path to the Snap AgentOps synthetic industrial SQLite file",
    )
    parser.add_argument(
        "--url",
        help="use a running Streamable HTTP server connected to the same dataset",
    )
    parser.add_argument("--samples", type=int, default=15)
    parser.add_argument("--warmup", type=int, default=2)
    options = parser.parse_args()
    if not options.database.is_file():
        parser.error(
            "--database must point to a readable synthetic AgentOps SQLite file"
        )
    if options.samples < 1 or options.warmup < 0:
        parser.error("use at least one sample and a nonnegative warm-up count")
    if options.url:
        connect = partial(
            connect_http,
            options.url,
            token=os.environ.get("NOVA_MCP_ACCESS_TOKEN"),
            timeout=timedelta(seconds=1),
        )
    else:
        config = {
            "stdio": {
                "identity": "agentops-demo",
                "roles": ["engineer"],
                "allowed_plants": ["AUR"],
                "allowed_machines": [MACHINE],
            }
        }
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "nova_databridge.server"],
            env={
                "NOVA_DATABASE_PATH": str(options.database.resolve()),
                "NOVA_SECURITY_CONFIG": json.dumps(config),
            },
        )
        connect = partial(connect_stdio, parameters, timeout=timedelta(seconds=1))
    try:
        result = asyncio.run(
            run(
                options.database,
                connect,
                options.samples,
                options.warmup,
                "streamable-http" if options.url else "stdio",
            )
        )
    except RuntimeError as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
