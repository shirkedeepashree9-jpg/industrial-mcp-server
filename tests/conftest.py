"""Isolate server-owned audit files from the developer's local audit history."""

from pathlib import Path

import mcp.client.stdio as stdio
import pytest


@pytest.fixture(autouse=True)
def isolated_audit_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "NOVA_AUDIT_DB_PATH", str(tmp_path / "test-default-audit.sqlite3")
    )
    monkeypatch.setenv("NOVA_AUDIT_RETENTION_DAYS", "30")
    # Explicit test subprocess settings can still override the temporary path.
    monkeypatch.setattr(
        stdio,
        "DEFAULT_INHERITED_ENV_VARS",
        (*stdio.DEFAULT_INHERITED_ENV_VARS, "NOVA_AUDIT_DB_PATH"),
    )
