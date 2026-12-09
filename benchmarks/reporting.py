"""Reproducible JSON, CSV, Markdown, and Mermaid output."""

import csv
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys


def save_rows(output: Path, stem: str, rows: list[dict]) -> None:
    output.mkdir(parents=True, exist_ok=True)
    (output / f"{stem}.json").write_text(
        json.dumps(rows, indent=2, allow_nan=False) + "\n"
    )
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with (output / f"{stem}.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    key: json.dumps(value, allow_nan=False)
                    if isinstance(value, (dict, list))
                    else value
                    for key, value in row.items()
                }
            )


def capture(command: list[str]) -> str | None:
    if shutil.which(command[0]) is None:
        return None
    try:
        return (
            subprocess.check_output(
                command, stderr=subprocess.DEVNULL, text=True, timeout=5
            ).strip()
            or None
        )
    except (OSError, subprocess.SubprocessError):
        return None


def metadata(
    database: Path, harness: tuple[str, ...] = ("performance.py", "docintel.py")
) -> dict:
    root = Path(__file__).resolve().parents[1]
    sources = sorted(
        (
            *root.glob("src/**/*.py"),
            *root.glob("src/**/*.sql"),
            *(
                root / "benchmarks" / name
                for name in (*harness, "runtime.py", "reporting.py")
            ),
            root / "uv.lock",
        )
    )
    fingerprint = sha256()
    for path in sources:
        fingerprint.update(path.relative_to(root).as_posix().encode())
        fingerprint.update(sha256(path.read_bytes()).digest())
    return {
        "command": ["python", *sys.orig_argv[1:]],
        "os": platform.platform(),
        "hardware": platform.machine(),
        "logical_cpu_count": os.cpu_count(),
        "cpu_model": capture(["sysctl", "-n", "machdep.cpu.brand_string"])
        or platform.processor()
        or None,
        "host_memory_bytes": capture(["sysctl", "-n", "hw.memsize"]),
        "versions": {
            "python": platform.python_version(),
            **{
                name: version(name)
                for name in (
                    "industrial-mcp-server",
                    "mcp",
                    "httpx",
                    "pydantic",
                    "uvicorn",
                )
            },
        },
        "git_revision": capture(["git", "rev-parse", "HEAD"]),
        "source_sha256": fingerprint.hexdigest(),
        "dataset_sha256": sha256(database.read_bytes()).hexdigest(),
    }
