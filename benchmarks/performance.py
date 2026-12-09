"""Measure 1,000 MCP calls and the same 1,000 direct-service calls."""

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from itertools import product
import json
from math import ceil
import os
from pathlib import Path
import resource
import sqlite3
from statistics import mean, median
import sys
import tempfile
from time import perf_counter
from typing import Any

from mcp.shared.exceptions import McpError

from benchmarks.docintel import REQUEST, local_docintel
from benchmarks.reporting import capture, metadata, save_rows
from benchmarks.runtime import (
    CONFIG,
    TIMEOUT,
    TOKENS,
    http_server,
    read_tool,
    safe_probe_error,
    stdio_session,
)
from nova_databridge import operations
from nova_databridge.client import connect_http
from nova_databridge.contracts import (
    DocumentQuery,
    OperationalHistoryRequest,
    SensorRequest,
    WindowRequest,
)
from nova_databridge.database.repository import DatabaseAdapter
from nova_databridge.database.seed import SEED, generate_database
from nova_databridge.documents import DocIntelDocuments, StandaloneDocuments
from nova_databridge.server import failure_code


LEVELS = (1, 5, 10, 20)
CELLS = tuple(
    product(
        ("database", "standalone", "live_rag"),
        ("stdio", "streamable-http"),
        ("warm", "cold"),
    )
)
MACHINE = "AUR-NVM-101-01"
WINDOW = {
    "machine_id": MACHINE,
    "start": "2025-08-01T00:00:00Z",
    "end": "2025-08-02T00:00:00Z",
}
DB_WORKLOAD = (
    (
        "query_operational_data",
        OperationalHistoryRequest(query_type="maintenance_history", **WINDOW),
        operations.query_operational_data,
    ),
    (
        "get_sensor_data",
        SensorRequest(sensor_type="vibration", limit=3, **WINDOW),
        operations.get_sensor_data,
    ),
    (
        "generate_quality_report",
        WindowRequest(**WINDOW),
        operations.generate_quality_report,
    ),
)


@dataclass(frozen=True)
class Job:
    name: str
    request: Any
    service: Callable | None = None


def jobs(backend: str, size: int) -> list[Job]:
    if backend == "database":
        return [Job(*DB_WORKLOAD[i % len(DB_WORKLOAD)]) for i in range(size)]
    query = DocumentQuery.model_validate(
        REQUEST
        if backend == "live_rag"
        else {
            "query": REQUEST["query"],
            "document_id": "NDB-MNT-NVM-101",
            "top_k": 3,
        }
    )
    return [Job("search_documents", query) for _ in range(size)]


def allocations(total: int, rotation: int) -> list[int]:
    base, extra = divmod(total, len(CELLS))
    return [
        base + int((position - rotation) % len(CELLS) < extra)
        for position in range(len(CELLS))
    ]


@dataclass(frozen=True)
class Usage:
    self_cpu: float
    child_cpu: float
    self_peak_rss_bytes: int
    child_peak_rss_bytes: int


def usage() -> Usage:
    own, child = (
        resource.getrusage(scope)
        for scope in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)
    )
    scale = 1 if sys.platform == "darwin" else 1024
    return Usage(
        own.ru_utime + own.ru_stime,
        child.ru_utime + child.ru_stime,
        own.ru_maxrss * scale,
        child.ru_maxrss * scale,
    )


def process_rss(pid: int | None) -> int | None:
    if pid is None:
        return None
    value = capture(["ps", "-o", "rss=", "-p", str(pid)])
    return int(value) * 1024 if value and value.isdigit() else None


def child_usage() -> dict[int, tuple[float, int]]:
    samples = {}
    for row in (
        capture(["ps", "-ax", "-o", "pid=,ppid=,time=,rss="]) or ""
    ).splitlines():
        parts = row.split()
        if len(parts) != 4:
            continue
        pid, parent, cpu, rss = parts
        if parent == str(os.getpid()):
            try:
                seconds = sum(
                    float(part) * 60**i
                    for i, part in enumerate(reversed(cpu.split(":")))
                )
                samples[int(pid)] = (seconds, int(rss) * 1024)
            except ValueError:
                continue
    return samples


class Direct:
    def __init__(self, path: Path, rag: tuple[str, str] | None) -> None:
        self.database = DatabaseAdapter(path)
        self.documents = (
            DocIntelDocuments(*rag) if rag is not None else StandaloneDocuments()
        )

    async def call(self, job: Job) -> dict:
        if job.service is None:
            result = await self.documents.search(job.request)
        else:
            result = await asyncio.to_thread(
                job.service, self.database, job.request, frozenset({"AUR"})
            )
        return result.model_dump(mode="json")


def evidence_hash(data: dict) -> str:
    return sha256(
        json.dumps(
            data,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


async def run_batch(
    work: list[Job],
    concurrency: int,
    execute: Callable[[int, Job, dict], Awaitable[dict]],
) -> tuple[list[dict], float, Usage, Usage]:
    gate = asyncio.Semaphore(concurrency)

    async def invoke(index: int, job: Job) -> dict:
        async with gate:
            started = perf_counter()
            span = {
                "index": index,
                "operation": job.name,
                "arguments": job.request.model_dump(mode="json"),
                "session_start_ms": None,
                "service_ms": None,
                "request_id": None,
                "wire_attempted": False,
            }
            try:
                payload = await execute(index, job, span)
                span.update(
                    status="ok", error=None, evidence_sha256=evidence_hash(payload)
                )
            except Exception as error:
                span.update(
                    status="failed", error=classify(error), evidence_sha256=None
                )
            span["latency_ms"] = (perf_counter() - started) * 1000
            return span

    start_usage = usage()
    now = perf_counter()
    rows = await asyncio.gather(*(invoke(index, job) for index, job in enumerate(work)))
    return rows, perf_counter() - now, start_usage, usage()


class ToolCallError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code


def classify(error: Exception) -> str:
    if isinstance(error, ExceptionGroup):
        failures = [classify(cause) for cause in error.exceptions]
        for code in (
            "rate_limited",
            "upstream_rate_limited",
            "timeout",
            "client_timeout",
            "connection_error",
        ):
            if code in failures:
                return code
        return failures[0]
    if isinstance(error, ToolCallError):
        return error.code
    if isinstance(error, McpError):
        return "client_timeout" if error.error.code == 408 else "mcp_protocol_error"
    raw = safe_probe_error(error)
    backend = failure_code(error)
    return (
        backend if raw == type(error).__name__ and backend != "internal_error" else raw
    )


@asynccontextmanager
async def remote(path: Path, audit: Path, transport: str, rag: tuple[str, str] | None):
    if transport == "stdio":
        async with stdio_session(path, audit, rag=rag) as connection:
            yield connection
    else:
        async with (
            http_server(path, audit, rag=rag) as endpoint,
            connect_http(
                endpoint,
                token=TOKENS["admin"],
                timeout=TIMEOUT,
            ) as connection,
        ):
            yield connection


async def mcp_call(session, job: Job, span: dict) -> dict:
    span["wire_attempted"] = True
    started = perf_counter()
    try:
        payload, request_id = await read_tool(
            session, job.name, {"request": job.request.model_dump(mode="json")}
        )
        span["request_id"] = request_id
        if payload["status"] != "ok":
            raise ToolCallError(payload["error"]["code"])
        return payload["data"]
    finally:
        span["service_ms"] = (perf_counter() - started) * 1000


def percentile(samples: list[float], value: float) -> float | None:
    return sorted(samples)[ceil(len(samples) * value) - 1] if samples else None


def summarize(
    rows: list[dict], elapsed: float, start: Usage, end: Usage, rag_pid: int | None
) -> dict:
    ok = [row for row in rows if row["status"] == "ok"]
    samples = [row["latency_ms"] for row in ok]
    return {
        "measured": len(rows),
        "successful": len(ok),
        "failed": len(rows) - len(ok),
        "timeouts": sum(row["error"] in {"timeout", "client_timeout"} for row in rows),
        "rate_limits": sum(
            row["error"] in {"rate_limited", "upstream_rate_limited"} for row in rows
        ),
        "mean_ms": mean(samples) if samples else None,
        "p50_ms": median(samples) if samples else None,
        "p95_ms": percentile(samples, 0.95),
        "p99_ms": percentile(samples, 0.99),
        "wall_s": elapsed,
        "requests_per_second": len(rows) / elapsed,
        "successes_per_second": len(ok) / elapsed,
        "driver_cpu_s": end.self_cpu - start.self_cpu,
        "reaped_children_cpu_s": end.child_cpu - start.child_cpu,
        "driver_peak_rss_bytes": end.self_peak_rss_bytes,
        "children_peak_rss_bytes": end.child_peak_rss_bytes,
        "docintel_rss_end_bytes": process_rss(rag_pid),
    }


async def run(args: argparse.Namespace) -> None:
    args.output.mkdir(parents=True, exist_ok=True)
    raw, summary, excluded = [], [], []
    async with AsyncExitStack() as stack:
        temporary = stack.enter_context(
            tempfile.TemporaryDirectory(prefix="nova-performance-")
        )
        scratch = Path(temporary)
        path = (
            args.database.resolve() if args.database else scratch / "industrial.sqlite3"
        )
        if args.database is None:
            row_counts = generate_database(path)
        else:
            tables = (
                "plants",
                "machine_instances",
                "sensor_readings",
                "maintenance_logs",
                "incident_records",
                "historical_work_orders",
            )
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
                row_counts = {
                    table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in tables
                }
        meta = metadata(path) | {
            "dataset_rows": row_counts,
            "seed": SEED if args.database is None else None,
            "concurrency_levels": LEVELS,
            "planned_per_level_per_path": args.per_level,
            "warmup_per_warm_cell_per_path": 3,
            "security_limits": CONFIG.model_dump(),
            "client_read_timeout_s": TIMEOUT.total_seconds(),
            "rag": {"state": "not_configured"},
            "missing_measurements": [
                "Live DocIntel CPU is outside the driver/child phase counters; a per-cell end RSS observation is recorded where available.",
                "Peak RSS from getrusage is cumulative. Warm server CPU and RSS require a ps sample while the child is alive.",
            ],
        }
        rag = None
        if args.docintel_checkout:
            checkout = args.docintel_checkout.resolve()
            try:
                rag, description = await stack.enter_async_context(
                    local_docintel(
                        checkout,
                        args.docintel_assets or checkout / "data/local",
                        args.docintel_python or checkout / "backend/.venv/bin/python",
                        args.output / "docintel.log",
                        args.docintel_site_packages,
                    )
                )
                meta["rag"] = description
            except Exception as error:
                meta["rag"] = {
                    "state": "failed_preflight",
                    "classification": safe_probe_error(error),
                    "log": "docintel.log",
                }
        (args.output / "environment.json").write_text(json.dumps(meta, indent=2) + "\n")

        for level_index, concurrency in enumerate(LEVELS):
            for part, ((backend, transport, temperature), count) in enumerate(
                zip(CELLS, allocations(args.per_level, level_index * 3))
            ):
                case = {
                    "backend": backend,
                    "transport": transport,
                    "temperature": temperature,
                    "concurrency": concurrency,
                }
                if count == 0:
                    continue
                if backend == "live_rag" and rag is None:
                    excluded.append(
                        case
                        | {"planned_per_path": count, "reason": meta["rag"]["state"]}
                    )
                    continue
                upstream = rag if backend == "live_rag" else None
                work = jobs(backend, count)
                cell = scratch / f"{concurrency}-{part}"
                cell.mkdir()
                warm_direct = Direct(path, upstream)

                async def direct_call(_index: int, job: Job, span: dict) -> dict:
                    service = (
                        warm_direct if temperature == "warm" else Direct(path, upstream)
                    )
                    started = perf_counter()
                    try:
                        return await service.call(job)
                    finally:
                        span["service_ms"] = (perf_counter() - started) * 1000

                async def cold_mcp(index: int, job: Job, span: dict) -> dict:
                    started = perf_counter()
                    async with remote(
                        path, cell / f"request-{index}.sqlite3", transport, upstream
                    ) as (session, info):
                        span.update(
                            protocol=info.protocolVersion,
                            session_start_ms=(perf_counter() - started) * 1000,
                        )
                        return await mcp_call(session, job, span)

                async def warm_mcp_batch():
                    started_usage, started = usage(), perf_counter()
                    try:
                        async with remote(
                            path, cell / "warm.sqlite3", transport, upstream
                        ) as (session, info):

                            async def invoke(_index: int, job: Job, span: dict) -> dict:
                                span["protocol"] = info.protocolVersion
                                return await mcp_call(session, job, span)

                            warmup, *_ = await run_batch(jobs(backend, 3), 1, invoke)
                            before = child_usage()
                            measurements = await run_batch(work, concurrency, invoke)
                            after = child_usage()
                            pids = (before.keys() & after.keys()) - {
                                meta["rag"].get("server_pid")
                            }
                            server_stats = (
                                {
                                    "warm_server_cpu_s": sum(
                                        max(0.0, after[pid][0] - before[pid][0])
                                        for pid in pids
                                    ),
                                    "warm_server_rss_end_bytes": sum(
                                        after[pid][1] for pid in pids
                                    ),
                                }
                                if pids
                                else {}
                            )
                            return measurements, warmup, server_stats
                    except Exception as error:
                        # Keep a row for each unavailable measured slot, even if initialization failed.
                        failed = [
                            {
                                "index": i,
                                "operation": job.name,
                                "arguments": job.request.model_dump(mode="json"),
                                "status": "failed",
                                "error": classify(error),
                                "latency_ms": None,
                                "wire_attempted": False,
                                "evidence_sha256": None,
                            }
                            for i, job in enumerate(work)
                        ]
                        return (
                            (failed, perf_counter() - started, started_usage, usage()),
                            [],
                            {},
                        )

                async def phase(method: str):
                    server_stats = {}
                    if method == "direct":
                        warmup = []
                        if temperature == "warm":
                            warmup, *_ = await run_batch(
                                jobs(backend, 3), 1, direct_call
                            )
                        measurements = await run_batch(work, concurrency, direct_call)
                    elif temperature == "warm":
                        measurements, warmup, server_stats = await warm_mcp_batch()
                    else:
                        measurements, warmup = (
                            await run_batch(work, concurrency, cold_mcp),
                            [],
                        )
                    rows, elapsed, start, end = measurements
                    cell_summary = summarize(
                        rows,
                        elapsed,
                        start,
                        end,
                        meta["rag"].get("server_pid") if upstream else None,
                    )
                    summary.append(
                        case
                        | {
                            "path": method,
                            "warmup_failed": sum(
                                row["status"] == "failed" for row in warmup
                            ),
                        }
                        | cell_summary
                        | server_stats
                    )
                    raw.extend(
                        case | {"path": method, "phase": "warmup"} | row
                        for row in warmup
                    )
                    return rows

                compared = {}
                for method in (
                    ("direct", "mcp")
                    if (part + level_index) % 2 == 0
                    else ("mcp", "direct")
                ):
                    compared[method] = await phase(method)
                for direct, mcp in zip(compared["direct"], compared["mcp"]):
                    matches = (
                        direct["evidence_sha256"] == mcp["evidence_sha256"]
                        if direct["status"] == mcp["status"] == "ok"
                        else None
                    )
                    pair = f"{concurrency}-{part}-{direct['index']}"
                    for method, row in (("direct", direct), ("mcp", mcp)):
                        raw.append(
                            case
                            | {
                                "path": method,
                                "phase": "measured",
                                "pair": pair,
                                "evidence_matches": matches,
                            }
                            | row
                        )
                print(
                    f"{concurrency:2} {backend:10} {transport:15} {temperature}: {count} pairs",
                    flush=True,
                )
                save_rows(args.output, "requests", raw)
                save_rows(args.output, "groups", summary)
        save_rows(args.output, "missing_groups", excluded)
        report(args.output, raw, summary, excluded, meta)


def report(
    output: Path, raw: list[dict], groups: list[dict], excluded: list[dict], meta: dict
) -> None:
    def number(value: float | None) -> str:
        return f"{value:.2f}" if value is not None else "—"

    items = [row for row in raw if row["phase"] == "measured"]
    lines = [
        "# Nova DataBridge performance benchmark",
        "",
        f"Recorded {len(items)} measured rows. Live DocIntel: `{meta['rag']['state']}`.",
        "",
        "Successful-call latency is in milliseconds. Throughput includes failed measured calls.",
        "",
        "| Backend | Transport | State | C | Path | OK / Failed | TO / RL | Mean | p50 | p95 | p99 | req/s | CPU s | Driver peak MiB | Warm server RSS MiB | DocIntel RSS MiB |",
        "| --- | --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in groups:
        cells = [
            row[key]
            for key in ("backend", "transport", "temperature", "concurrency", "path")
        ]
        cells += [
            f"{row['successful']} / {row['failed']}",
            f"{row['timeouts']} / {row['rate_limits']}",
        ]
        cells += [
            number(row[key])
            for key in ("mean_ms", "p50_ms", "p95_ms", "p99_ms", "requests_per_second")
        ]
        cells += [
            number(
                row["driver_cpu_s"]
                + row["reaped_children_cpu_s"]
                + row.get("warm_server_cpu_s", 0)
            )
        ]
        cells += [
            number(row[key] / 2**20 if row.get(key) is not None else None)
            for key in (
                "driver_peak_rss_bytes",
                "warm_server_rss_end_bytes",
                "docintel_rss_end_bytes",
            )
        ]
        lines.append("| " + " | ".join(map(str, cells)) + " |")
    lines += [
        "",
        "## Paired overhead",
        "",
        "Median MCP minus direct latency uses comparable successful rows with identical evidence.",
        "",
        "| Backend | Transport | State | C | Matched pairs | Median added ms |",
        "| --- | --- | --- | ---: | ---: | ---: |",
    ]
    pairs = {row["pair"]: row for row in items if row["path"] == "direct"}
    for row in groups:
        if row["path"] != "mcp":
            continue
        keys = ("backend", "transport", "temperature", "concurrency")
        selected = [
            item
            for item in items
            if item["path"] == "mcp"
            and item["evidence_matches"] is True
            and all(item[key] == row[key] for key in keys)
        ]
        extra = [
            item["latency_ms"] - pairs[item["pair"]]["latency_ms"] for item in selected
        ]
        line = [str(row[key]) for key in keys] + [
            str(len(extra)),
            number(median(extra) if extra else None),
        ]
        lines.append("| " + " | ".join(line) + " |")
    lines += ["", "## Failures and missing measurements", ""]
    failures = [row for row in raw if row["status"] != "ok"]
    for error in sorted({row["error"] for row in failures}):
        rows = [row for row in failures if row["error"] == error]
        lines.append(
            f"- `{error}` occurred in {len(rows)} rows, including {sum(row['phase'] == 'warmup' for row in rows)} warm-ups."
        )
    mismatches = sum(
        row["path"] == "mcp" and row["evidence_matches"] is False for row in items
    )
    lines += [
        f"- Evidence mismatches among paired successful requests: {mismatches}.",
        f"- Unexecuted groups: {len(excluded)}. See `missing_groups.json` for plans and reasons.",
        "- Every failure is retained in `requests.json` and `requests.csv`. Resource observations and settings are in `groups.json` and `environment.json`.",
        "",
        "## Warm median latency by concurrency",
        "",
    ]
    charts = []
    for backend in ("database", "standalone", "live_rag"):
        values = {method: [] for method in ("direct", "stdio", "streamable-http")}
        for level in LEVELS:
            candidates = [
                row
                for row in items
                if row["backend"] == backend
                and row["temperature"] == "warm"
                and row["concurrency"] == level
                and row["status"] == "ok"
            ]
            for method in values:
                samples = [
                    row["latency_ms"]
                    for row in candidates
                    if (
                        row["path"] == "direct"
                        if method == "direct"
                        else row["path"] == "mcp" and row["transport"] == method
                    )
                ]
                if samples:
                    values[method].append(round(median(samples), 3))
        if not all(len(series) == len(LEVELS) for series in values.values()):
            continue
        chart = "\n".join(
            (
                "xychart-beta",
                f'    title "{backend} p50 (direct, stdio, HTTP)"',
                "    x-axis [1, 5, 10, 20]",
                '    y-axis "milliseconds"',
                *(f"    line {series}" for series in values.values()),
            )
        )
        (output / f"{backend}-warm-p50.mmd").write_text(chart + "\n")
        charts.append(f"```mermaid\n{chart}\n```")
    lines.extend(charts)
    (output / "benchmark.md").write_text("\n".join(lines) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--docintel-checkout", type=Path)
    parser.add_argument("--docintel-assets", type=Path)
    parser.add_argument("--docintel-python", type=Path)
    parser.add_argument("--docintel-site-packages", type=Path)
    parser.add_argument(
        "--per-level",
        type=int,
        default=250,
        help="measured slots per concurrency; smaller values are smoke runs",
    )
    args = parser.parse_args()
    if args.per_level < 1:
        parser.error("--per-level must be positive")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
