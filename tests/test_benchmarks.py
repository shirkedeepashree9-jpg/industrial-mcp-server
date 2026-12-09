"""Regression checks for the standalone evaluation and measurement harness."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3

from benchmarks.build_scenarios import MANIFEST, build
from benchmarks.evaluate import load_scenarios
from benchmarks.performance import (
    CELLS,
    LEVELS,
    ToolCallError,
    Usage,
    allocations,
    classify,
    summarize,
)
from nova_databridge.database.seed import generate_database


def test_frozen_labels_rebuild_from_independent_sqlite_queries(tmp_path: Path) -> None:
    database = tmp_path / "industrial.sqlite3"
    generate_database(database)
    with closing(
        sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    ) as connector:
        assert build(connector) == json.loads(MANIFEST.read_text())
    assert len(load_scenarios(MANIFEST)) == 100


def test_request_allocation_covers_every_backend_transport_and_state() -> None:
    assert LEVELS == (1, 5, 10, 20)
    assert len(CELLS) == 12
    for level_index in range(len(LEVELS)):
        count = allocations(250, level_index * 3)
        assert len(count) == len(CELLS) and sum(count) == 250
        assert min(count) == 20 and max(count) == 21


def test_timeouts_and_rate_limits_remain_out_of_success_latency() -> None:
    assert (
        classify(
            ExceptionGroup(
                "transport cleanup", [ToolCallError("upstream_rate_limited")]
            )
        )
        == "upstream_rate_limited"
    )
    assert (
        classify(ExceptionGroup("transport cleanup", [TimeoutError()]))
        == "client_timeout"
    )
    rows = [
        {"status": "ok", "latency_ms": 1.0, "error": None},
        {"status": "ok", "latency_ms": 3.0, "error": None},
        {"status": "failed", "latency_ms": 80.0, "error": "timeout"},
        {"status": "failed", "latency_ms": None, "error": "upstream_rate_limited"},
    ]
    baseline = Usage(1.0, 0.0, 50, 0)
    end = Usage(1.5, 0.25, 100, 25)
    summary = summarize(rows, 1.0, baseline, end, None)
    assert summary["successful"] == summary["failed"] == 2
    assert summary["timeouts"] == summary["rate_limits"] == 1
    assert summary["mean_ms"] == summary["p50_ms"] == 2.0
    assert summary["p95_ms"] == summary["p99_ms"] == 3.0
    assert (
        summary["requests_per_second"] == 4.0 and summary["successes_per_second"] == 2.0
    )
