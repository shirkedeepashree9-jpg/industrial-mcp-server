"""Private audit storage and bounded Prometheus instrumentation."""

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import astuple, dataclass, field
from datetime import UTC, datetime, timedelta
import logging
import os
from pathlib import Path
import sqlite3
import stat
from time import perf_counter
from typing import Literal
from uuid import uuid4

import anyio


LOGGER = logging.getLogger(__name__)
DEFAULT_AUDIT_PATH = Path("data/local/audit.sqlite3")
AUDIT_APPLICATION_ID = 0x4E444241
AUDIT_SCHEMA_VERSION = 1
Transport = Literal["stdio", "streamable_http"]
RequestKind = Literal[
    "tool", "resource", "prompt", "discovery", "ingress", "management"
]
Decision = Literal["allowed", "denied", "not_evaluated"]
Status = Literal["succeeded", "failed", "rejected"]
BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)
TRANSPORTS = ("stdio", "streamable_http")
MCP_KINDS = ("tool", "resource", "prompt", "discovery")
REQUEST_LABELS = (
    *((transport, kind) for transport in TRANSPORTS for kind in MCP_KINDS),
    ("streamable_http", "ingress"),
    ("streamable_http", "management"),
)
ERROR_CLASSES = frozenset(
    {
        "access_denied",
        "invalid_arguments",
        "unknown_tool",
        "unknown_prompt",
        "resource_not_found",
        "machine_not_found",
        "database_unavailable",
        "timeout",
        "window_too_dense",
        "upstream_unavailable",
        "upstream_denied",
        "upstream_rate_limited",
        "invalid_upstream_response",
        "response_too_large",
        "resource_unavailable",
        "internal_error",
        "rate_limited",
        "server_busy",
        "invalid_host",
        "invalid_origin",
        "unsupported_session",
        "request_body_timeout",
        "client_disconnected",
        "invalid_mcp_request",
        "request_too_large",
        "transport_error",
        "audit_unavailable",
    }
)


def utc_stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class RequestStart:
    wall: datetime = field(default_factory=lambda: datetime.now(UTC))
    monotonic: float = field(default_factory=perf_counter)


@dataclass(frozen=True)
class AuditEvent:
    request_id: str
    identity: str | None
    transport: Transport
    kind: RequestKind
    operation: str
    authorization: Decision
    status: Status
    started_at: str
    completed_at: str
    latency_ms: float
    returned_records: int
    error_class: str | None


@dataclass
class RequestSpan:
    transport: Transport
    kind: RequestKind
    operation: str
    identity: str | None
    start: RequestStart = field(default_factory=RequestStart)
    request_id: str = field(default_factory=lambda: uuid4().hex)
    authorization: Decision = "not_evaluated"
    status: Status = "failed"
    returned_records: int = 0
    error_class: str | None = "internal_error"

    def succeed(self, records: int = 0) -> None:
        self.status = "succeeded"
        self.returned_records = records
        self.error_class = None

    def fail(self, code: str, *, rejected: bool = False) -> None:
        self.error_class = code if code in ERROR_CLASSES else "internal_error"
        self.status = "rejected" if rejected else "failed"
        if code == "access_denied":
            self.authorization = "denied"

    def complete(self) -> AuditEvent:
        return AuditEvent(
            self.request_id,
            self.identity,
            self.transport,
            self.kind,
            self.operation,
            self.authorization,
            self.status,
            utc_stamp(self.start.wall),
            utc_stamp(datetime.now(UTC)),
            round(max(0.0, perf_counter() - self.start.monotonic) * 1000, 3),
            self.returned_records,
            self.error_class,
        )


CREATE_EVENTS = """
CREATE TABLE audit_events (
    request_id TEXT PRIMARY KEY,
    identity TEXT,
    transport TEXT NOT NULL CHECK (transport IN ('stdio', 'streamable_http')),
    kind TEXT NOT NULL,
    operation TEXT NOT NULL,
    authorization TEXT NOT NULL CHECK (authorization IN ('allowed', 'denied', 'not_evaluated')),
    status TEXT NOT NULL CHECK (status IN ('succeeded', 'failed', 'rejected')),
    started_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    latency_ms REAL NOT NULL CHECK (latency_ms >= 0),
    returned_records INTEGER NOT NULL CHECK (returned_records >= 0),
    error_class TEXT
)
"""
INSERT_EVENT = """
INSERT INTO audit_events (
    request_id, identity, transport, kind, operation, authorization, status, started_at,
    completed_at, latency_ms, returned_records, error_class
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
DELETE_EXPIRED = "DELETE FROM audit_events WHERE completed_at < ?"
READ_EVENTS = """
SELECT request_id, identity, transport, kind, operation, authorization, status, started_at,
       completed_at, latency_ms, returned_records, error_class
FROM audit_events WHERE completed_at >= ?
ORDER BY completed_at DESC, request_id DESC LIMIT ?
"""


class AuditStore:
    """Open and retain a database owned by this application."""

    def __init__(
        self, path: str | Path, *, operational_path: Path, retention_days: int = 30
    ) -> None:
        if not 1 <= retention_days <= 3650:
            raise ValueError("Audit retention must be between 1 and 3650 days.")
        self.retention = timedelta(days=retention_days)
        candidate = Path(path).expanduser().absolute()
        if candidate.is_symlink() or candidate.resolve() == operational_path.resolve():
            raise ValueError("The audit database requires a separate regular file.")
        candidate.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        info = candidate.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (
                os.name == "posix"
                and (info.st_uid != os.geteuid() or info.st_mode & 0o077)
            )
        ):
            raise ValueError(
                "The audit database must be a private regular file owned by the server user."
            )
        self.path = candidate.resolve()
        self._initialize()

    @classmethod
    def configured(
        cls, operational_path: Path, path: str | Path | None = None
    ) -> "AuditStore":
        return cls(
            path
            if path is not None
            else os.getenv("NOVA_AUDIT_DB_PATH", str(DEFAULT_AUDIT_PATH)),
            operational_path=operational_path,
            retention_days=int(os.getenv("NOVA_AUDIT_RETENTION_DAYS", "30")),
        )

    @contextmanager
    def _connect(self, *, write: bool) -> Iterator[sqlite3.Connection]:
        mode = "rw" if write else "ro"
        connection = sqlite3.connect(
            f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=0.25
        )
        try:
            connection.execute("PRAGMA trusted_schema = OFF")
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect(write=True) as db:
            db.execute("BEGIN IMMEDIATE")
            application = db.execute("PRAGMA application_id").fetchone()[0]
            schema = db.execute("PRAGMA user_version").fetchone()[0]
            if (
                not application
                and not schema
                and db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None
            ):
                db.execute(CREATE_EVENTS)
                db.execute(
                    "CREATE INDEX audit_events_completed ON audit_events (completed_at, request_id)"
                )
                db.execute(f"PRAGMA application_id = {AUDIT_APPLICATION_ID}")
                db.execute(f"PRAGMA user_version = {AUDIT_SCHEMA_VERSION}")
            elif (application, schema) != (AUDIT_APPLICATION_ID, AUDIT_SCHEMA_VERSION):
                raise ValueError(
                    "The configured file is not a supported Nova DataBridge audit database."
                )
            db.execute(DELETE_EXPIRED, (self._cutoff(),))

    def _cutoff(self) -> str:
        return utc_stamp(datetime.now(UTC) - self.retention)

    def append(self, event: AuditEvent) -> None:
        with self._connect(write=True) as db:
            db.execute(INSERT_EVENT, astuple(event))
            db.execute(DELETE_EXPIRED, (self._cutoff(),))

    def latest(self, limit: int) -> list[dict]:
        with self._connect(write=False) as db:
            db.row_factory = sqlite3.Row
            return [
                dict(row) for row in db.execute(READ_EVENTS, (self._cutoff(), limit))
            ]

    def ready(self) -> None:
        with self._connect(write=False) as db:
            db.execute("SELECT 1 FROM audit_events LIMIT 1").fetchone()


@dataclass
class Latency:
    count: int = 0
    total: float = 0.0
    buckets: list[int] = field(default_factory=lambda: [0] * len(BUCKETS))

    def observe(self, seconds: float) -> None:
        self.count += 1
        self.total += seconds
        for index, boundary in enumerate(BUCKETS):
            if seconds <= boundary:
                self.buckets[index] += 1


class Observability:
    def __init__(self, store: AuditStore) -> None:
        self.store = store
        self.active: Counter[tuple[Transport, RequestKind]] = Counter()
        self.totals: Counter[tuple[Transport, RequestKind]] = Counter()
        self.tool_executions: Counter[tuple[Transport, str]] = Counter()
        self.unauthorized: Counter[Transport] = Counter()
        self.timeouts: Counter[Transport] = Counter()
        self.rate_limits: Counter[Transport] = Counter()
        self.write_failures: Counter[Transport] = Counter()
        self.latencies: dict[tuple[Transport, RequestKind], Latency] = {}

    @asynccontextmanager
    async def observe(self, span: RequestSpan) -> AsyncIterator[RequestSpan]:
        labels = (span.transport, span.kind)
        self.active[labels] += 1
        try:
            yield span
        except asyncio.CancelledError:
            span.fail("client_disconnected")
            raise
        finally:
            self.active[labels] -= 1
            await self.finish(span)

    async def finish(self, span: RequestSpan) -> None:
        event = span.complete()
        labels = (event.transport, event.kind)
        self.totals[labels] += 1
        self.latencies.setdefault(labels, Latency()).observe(event.latency_ms / 1000)
        if event.kind == "tool" and event.status != "rejected":
            self.tool_executions[event.transport, event.status] += 1
        if event.authorization == "denied":
            self.unauthorized[event.transport] += 1
        if event.error_class in {"timeout", "request_body_timeout"}:
            self.timeouts[event.transport] += 1
        if event.error_class == "rate_limited":
            self.rate_limits[event.transport] += 1
        try:
            with anyio.CancelScope(shield=True):
                await asyncio.to_thread(self.store.append, event)
        except (sqlite3.Error, OSError):
            self.write_failures[event.transport] += 1
            LOGGER.error("audit_write_failed request_id=%s", event.request_id)

    def prometheus(self) -> str:
        lines = []

        def family(name: str, kind: str, description: str) -> str:
            metric = f"nova_databridge_{name}"
            lines.extend((f"# HELP {metric} {description}", f"# TYPE {metric} {kind}"))
            return metric

        totals = family("requests_total", "counter", "Completed observed requests.")
        for transport, kind in REQUEST_LABELS:
            lines.append(
                f'{totals}{{transport="{transport}",kind="{kind}"}} {self.totals[transport, kind]}'
            )
        active = family("active_requests", "gauge", "Requests currently being handled.")
        for transport, kind in REQUEST_LABELS:
            lines.append(
                f'{active}{{transport="{transport}",kind="{kind}"}} {self.active[transport, kind]}'
            )
        tools = family(
            "tool_executions_total", "counter", "Tool executions by outcome."
        )
        for transport in TRANSPORTS:
            for status in ("succeeded", "failed"):
                lines.append(
                    f'{tools}{{transport="{transport}",status="{status}"}} {self.tool_executions[transport, status]}'
                )
        for name, description, counts in (
            (
                "unauthorized_requests_total",
                "Requests denied by authorization.",
                self.unauthorized,
            ),
            ("timeouts_total", "Execution and request-body timeouts.", self.timeouts),
            (
                "rate_limit_rejections_total",
                "Requests rejected by local rate limits.",
                self.rate_limits,
            ),
            (
                "audit_write_failures_total",
                "Completed events that could not be stored.",
                self.write_failures,
            ),
        ):
            metric = family(name, "counter", description)
            for transport in TRANSPORTS:
                lines.append(f'{metric}{{transport="{transport}"}} {counts[transport]}')
        latency = family(
            "request_duration_seconds",
            "histogram",
            "Latency of completed observed requests in seconds.",
        )
        for (transport, kind), values in sorted(self.latencies.items()):
            labels = f'transport="{transport}",kind="{kind}"'
            for boundary, count in zip(BUCKETS, values.buckets):
                lines.append(f'{latency}_bucket{{{labels},le="{boundary:g}"}} {count}')
            lines.extend(
                (
                    f'{latency}_bucket{{{labels},le="+Inf"}} {values.count}',
                    f"{latency}_sum{{{labels}}} {values.total:.9f}",
                    f"{latency}_count{{{labels}}} {values.count}",
                )
            )
        return "\n".join(lines) + "\n"
