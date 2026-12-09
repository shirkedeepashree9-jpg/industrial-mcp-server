"""Read-only projections of recorded evaluation and performance artifacts."""

from collections import defaultdict
from pathlib import Path
from statistics import median
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError


class ResultModel(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)


class Metric(ResultModel):
    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    missing: int = Field(ge=0)


class PerformanceGroup(ResultModel):
    backend: Literal["database", "standalone", "live_rag"]
    transport: Literal["stdio", "streamable-http"]
    temperature: Literal["cold", "warm"]
    concurrency: int = Field(ge=1)
    path: Literal["direct", "mcp"]
    successful: int = Field(ge=0)
    failed: int = Field(ge=0)
    p50_ms: float | None = Field(ge=0)
    p95_ms: float | None = Field(ge=0)
    requests_per_second: float = Field(ge=0)
    paired_overhead_ms: float | None = None

    @property
    def key(self) -> tuple[str, str, str, int]:
        return self.backend, self.transport, self.temperature, self.concurrency


class Measurement(ResultModel):
    pair: str | None = None
    phase: Literal["warmup", "measured"]
    status: Literal["ok", "failed"]
    path: Literal["direct", "mcp"]
    backend: str
    transport: str
    temperature: str
    concurrency: int
    evidence_matches: bool | None = None
    latency_ms: float | None = None


class EvaluationReport(BaseModel):
    metrics: dict[str, Metric] | None = None
    groups: list[PerformanceGroup] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


METRICS = TypeAdapter(dict[str, Metric])
GROUPS = TypeAdapter(Annotated[list[PerformanceGroup], Field(max_length=1000)])
REQUESTS = TypeAdapter(Annotated[list[Measurement], Field(max_length=10_000)])


def read_json(path: Path, adapter: TypeAdapter, max_bytes: int):
    with path.open("rb") as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("Artifact exceeds dashboard limit.")
    return adapter.validate_json(raw)


def paired_overheads(rows: list[Measurement]) -> dict[tuple[str, str, str, int], float]:
    matched: dict[str, list[Measurement]] = defaultdict(list)
    for row in rows:
        if (
            row.phase == "measured"
            and row.pair
            and row.evidence_matches is True
            and row.status == "ok"
            and row.latency_ms is not None
        ):
            matched[row.pair].append(row)
    samples: dict[tuple[str, str, str, int], list[float]] = defaultdict(list)
    for pair in matched.values():
        if len(pair) != 2 or {row.path for row in pair} != {"mcp", "direct"}:
            continue
        direct, mcp = sorted(pair, key=lambda row: row.path)
        key = (mcp.backend, mcp.transport, mcp.temperature, mcp.concurrency)
        if key == (
            direct.backend,
            direct.transport,
            direct.temperature,
            direct.concurrency,
        ):
            samples[key].append(mcp.latency_ms - direct.latency_ms)
    return {key: median(differences) for key, differences in samples.items()}


def load_evaluation(root: Path) -> EvaluationReport:
    report = EvaluationReport()
    paths = (
        (
            "metrics",
            root / "local-evaluation" / "metrics.json",
            METRICS,
            64 * 1024,
            "Evaluation metrics",
        ),
        (
            "groups",
            root / "local-1000-final" / "groups.json",
            GROUPS,
            512 * 1024,
            "Performance groups",
        ),
    )
    for field, path, adapter, size, label in paths:
        try:
            setattr(report, field, read_json(path, adapter, size))
        except FileNotFoundError:
            report.notes.append(
                f"{label} are missing. Run the corresponding evaluation command."
            )
        except (OSError, ValidationError, ValueError):
            report.notes.append(f"{label} could not be loaded.")
    if report.groups:
        try:
            rows = read_json(
                root / "local-1000-final" / "requests.json", REQUESTS, 8 * 1024 * 1024
            )
            overheads = paired_overheads(rows)
            for group in report.groups:
                group.paired_overhead_ms = (
                    overheads.get(group.key) if group.path == "mcp" else None
                )
        except (OSError, ValidationError, ValueError):
            report.notes.append("Paired request samples are unavailable.")
    return report
