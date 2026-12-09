"""Check the deterministic, standalone 12-slot-per-level CI workload."""

import argparse
from collections import Counter
import json
from pathlib import Path

from benchmarks.performance import LEVELS


def check(output: Path) -> None:
    requests = json.loads((output / "requests.json").read_text())
    excluded = json.loads((output / "missing_groups.json").read_text())
    expected = Counter(
        (level, backend, transport, temperature, path)
        for level in LEVELS
        for backend in ("database", "standalone")
        for transport in ("stdio", "streamable-http")
        for temperature in ("warm", "cold")
        for path in ("mcp", "direct")
    )
    measured = [row for row in requests if row["phase"] == "measured"]
    actual = Counter(
        (
            row["concurrency"],
            row["backend"],
            row["transport"],
            row["temperature"],
            row["path"],
        )
        for row in measured
    )
    if actual != expected:
        raise SystemExit(
            "Unexpected measured cells in the standalone benchmark smoke run."
        )
    if any(row["status"] != "ok" for row in requests):
        raise SystemExit(
            "A benchmark measurement or warm-up failed. See requests.json."
        )
    if any(row["evidence_matches"] is not True for row in measured):
        raise SystemExit("Direct and MCP evidence differed. See requests.json.")
    if len(excluded) != 16 or any(
        row["backend"] != "live_rag" or row["reason"] != "not_configured"
        for row in excluded
    ):
        raise SystemExit(
            "Expected only the 16 unconfigured live DocIntel cells to be omitted."
        )
    print(
        "Benchmark smoke passed: 32 MCP calls, 32 direct matches, 16 live DocIntel cells omitted."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    check(parser.parse_args().output)
