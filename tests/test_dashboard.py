"""Optional gateway tests. The wire case exercises a real DataBridge backend."""

import json
from pathlib import Path
import socket

import httpx
import pytest

pytest.importorskip(
    "fastapi", reason="Install the optional dashboard extra to test its API."
)

from benchmarks.runtime import PROFILES, TOKENS, http_server, settings
from nova_databridge.dashboard import create_app, mcp_endpoint
from nova_databridge.dashboard_results import load_evaluation
from nova_databridge.database.seed import generate_database
from nova_databridge.security import SecurityConfig
from test_transports import bind_loopback


pytestmark = pytest.mark.anyio
ORIGIN = "http://127.0.0.1:8400"
BROWSER = {"Origin": ORIGIN}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def auth_config(folder: Path) -> SecurityConfig:
    return SecurityConfig.model_validate_json(
        settings(folder / "db", folder / "audit")["NOVA_SECURITY_CONFIG"]
    )


def test_endpoint_is_limited_to_the_configured_loopback_mcp_path() -> None:
    assert str(mcp_endpoint("http://127.0.0.1:9123/mcp")) == "http://127.0.0.1:9123/mcp"
    for endpoint in (
        "https://example.invalid:8000/mcp",
        "http://127.0.0.1:8000/other",
        "http://user:pass@127.0.0.1:8000/mcp",
        "http://127.0.0.1:8000/mcp?token=redacted",
    ):
        with pytest.raises(ValueError):
            mcp_endpoint(endpoint)


async def test_authentication_origin_and_role_checks(tmp_path: Path) -> None:
    app = create_app(config=auth_config(tmp_path), results=tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN
    ) as http:
        assert (await http.get("/api/evaluation")).status_code == 401
        assert (
            await http.post("/api/session", json={"token": TOKENS["viewer"]})
        ).status_code == 403
        assert (
            await http.get("/api/session", headers={"Host": "outside.invalid"})
        ).status_code == 421
        forged = await http.post(
            "/api/session",
            headers=BROWSER,
            json={"token": "unknown-local-credential", "role": "admin"},
        )
        assert (
            forged.status_code == 422 and "unknown-local-credential" not in forged.text
        )
        signin = await http.post(
            "/api/session", headers=BROWSER, json={"token": TOKENS["viewer"]}
        )
        assert signin.json()["identity"] == PROFILES["viewer"]["identity"]
        assert TOKENS["viewer"] not in signin.text + signin.headers["set-cookie"]
        assert all(
            flag in signin.headers["set-cookie"]
            for flag in ("HttpOnly", "SameSite=strict", "Path=/api")
        )
        audit = await http.get("/api/audit")
        assert audit.status_code == 403
        called = await http.post(
            "/api/tools/call",
            headers=BROWSER,
            json={"tool": "search_documents", "arguments": {"query": "inspection"}},
        )
        assert called.status_code == 403
        results = (await http.get("/api/evaluation")).json()
        assert (
            results["metrics"] is None
            and results["groups"] == []
            and len(results["notes"]) == 2
        )
        assert (await http.delete("/api/session", headers=BROWSER)).status_code == 204
        assert (await http.get("/api/session")).status_code == 401


async def test_mcp_wire_discovery_validation_execution_and_audit(
    tmp_path: Path,
) -> None:
    with socket.socket() as sock:
        bind_loopback(sock)
    db = tmp_path / "industrial.sqlite3"
    audit = tmp_path / "industrial-audit.sqlite3"
    generate_database(db)
    async with http_server(db, audit) as endpoint:
        app = create_app(
            config=auth_config(tmp_path), endpoint=endpoint, results=tmp_path
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN
        ) as http:
            assert (
                await http.post(
                    "/api/session", headers=BROWSER, json={"token": TOKENS["scoped"]}
                )
            ).status_code == 200
            registry = (await http.get("/api/registry")).json()
            assert registry["protocol"] == "2025-11-25"
            assert {
                item["name"]
                for item in registry["capabilities"]
                if item["kind"] == "tool"
            } == {
                "query_operational_data",
                "search_documents",
                "get_sensor_data",
            }
            search = next(
                item
                for item in registry["capabilities"]
                if item["name"] == "search_documents"
            )
            assert (
                search["input_schema"]["properties"]["request"]
                and search["output_schema"]
            )
            assert search["roles"] == ["admin", "engineer", "quality_analyst"]
            invalid = await http.post(
                "/api/tools/call",
                headers=BROWSER,
                json={
                    "tool": "search_documents",
                    "arguments": {"query": 321},
                },
            )
            assert (
                invalid.status_code == 422
                and invalid.json()["error"]["code"] == "invalid_arguments"
            )

            denied = await http.post(
                "/api/tools/call",
                headers=BROWSER,
                json={
                    "tool": "query_operational_data",
                    "arguments": {
                        "query_type": "machine_details",
                        "machine_id": "BRI-NVM-101-01",
                    },
                },
            )
            assert denied.json()["structured"]["error"]["code"] == "access_denied"
            result = await http.post(
                "/api/tools/call",
                headers=BROWSER,
                json={
                    "tool": "search_documents",
                    "arguments": {"query": "simulator inspection", "top_k": 3},
                },
            )
            live = result.json()
            assert not live["is_error"] and live["elapsed_ms"] > 0
            assert live["structured"]["data"]["hits"][0]["chunk_id"]
            await http.post(
                "/api/session", headers=BROWSER, json={"token": TOKENS["admin"]}
            )
            rows = (await http.get("/api/audit")).json()["events"]
            by_id = {row["request_id"]: row for row in rows}
            assert (
                by_id[live["structured"]["request_id"]]["identity"]
                == PROFILES["scoped"]["identity"]
            )
            assert (
                by_id[denied.json()["structured"]["request_id"]]["authorization"]
                == "denied"
            )


async def test_unavailable_mcp_response_is_explicit(tmp_path: Path) -> None:
    with socket.socket() as sock:
        bind_loopback(sock)
        port = sock.getsockname()[1]
    app = create_app(
        config=auth_config(tmp_path), endpoint=f"http://127.0.0.1:{port}/mcp"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN
    ) as http:
        await http.post(
            "/api/session", headers=BROWSER, json={"token": TOKENS["admin"]}
        )
        failure = await http.get("/api/registry")
    assert (
        failure.status_code == 503
        and failure.json()["error"]["code"] == "mcp_unavailable"
    )


def test_evaluation_projects_only_matching_measured_evidence(tmp_path: Path) -> None:
    metrics = tmp_path / "local-evaluation"
    performance = tmp_path / "local-1000-final"
    metrics.mkdir()
    performance.mkdir()
    (metrics / "metrics.json").write_text(
        json.dumps(
            {"Correct rejection rate": {"numerator": 4, "denominator": 5, "missing": 0}}
        )
    )
    pair = {
        "phase": "measured",
        "status": "ok",
        "backend": "database",
        "transport": "stdio",
        "temperature": "warm",
        "concurrency": 1,
        "evidence_matches": True,
    }
    group = {
        "backend": "database",
        "transport": "stdio",
        "temperature": "warm",
        "concurrency": 1,
        "successful": 1,
        "failed": 0,
        "p50_ms": 3.2,
        "p95_ms": 3.2,
        "requests_per_second": 120,
    }
    (performance / "groups.json").write_text(
        json.dumps([group | {"path": "mcp", "server_token": "must-not-return"}])
    )
    (performance / "requests.json").write_text(
        json.dumps(
            [
                pair | {"pair": "matched", "path": "mcp", "latency_ms": 8},
                pair | {"pair": "matched", "path": "direct", "latency_ms": 3},
                pair
                | {
                    "pair": "warmup",
                    "path": "mcp",
                    "phase": "warmup",
                    "latency_ms": 900,
                },
                pair
                | {
                    "pair": "warmup",
                    "path": "direct",
                    "phase": "warmup",
                    "latency_ms": 3,
                },
                pair
                | {
                    "pair": "different",
                    "path": "mcp",
                    "evidence_matches": False,
                    "latency_ms": 500,
                },
                pair
                | {
                    "pair": "different",
                    "path": "direct",
                    "evidence_matches": False,
                    "latency_ms": 2,
                },
            ]
        )
    )
    report = load_evaluation(tmp_path)
    assert report.metrics["Correct rejection rate"].numerator == 4
    assert report.groups[0].paired_overhead_ms == 5
    assert "must-not-return" not in report.model_dump_json()
