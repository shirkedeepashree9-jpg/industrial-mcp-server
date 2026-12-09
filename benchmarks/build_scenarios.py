"""Generate the frozen evaluation manifest from independent SQLite reference queries."""

from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile

from benchmarks.runtime import PROFILES
from nova_databridge.database.seed import generate_database


MANIFEST = Path(__file__).with_name("scenarios.json")
COUNTS = {
    "functional": 30,
    "invalid_argument": 15,
    "authorization": 20,
    "database_input_security": 15,
    "transport": 10,
    "dependency_recovery": 10,
}
PREFIXES = {
    key: prefix
    for key, prefix in zip(COUNTS, ("FUN", "ARG", "AUTH", "SEC", "MCP", "DEP"))
}
MACHINE = "AUR-NVM-101-01"
START = "2025-08-01T00:00:00Z"
END = "2025-08-08T00:00:00Z"
WINDOW = {"machine_id": MACHINE, "start": START, "end": END}
DETAILS = {"query_type": "machine_details", "machine_id": MACHINE}
ROOT = {
    "machine_id": MACHINE,
    "incident_description": "Fictional vibration anomaly in the simulator.",
}
QUALITY = {
    "plant_id": "AUR",
    "time_range": f"{START}/{END}",
    "quality_issue": "Simulated missing observations.",
}
QUERY = {"query": "simulator inspection"}
TOOLS = [
    "query_operational_data",
    "search_documents",
    "get_sensor_data",
    "generate_quality_report",
]
RESOURCES = [
    "nova://database/schema",
    "nova://equipment/catalog",
    "nova://documents/catalog",
]


def assertion(
    path: str, expected: object, check: str = "eq", *, evidence: bool = False
) -> dict:
    return {"path": path, "check": check, "expected": expected, "evidence": evidence}


def build(db: sqlite3.Connection) -> list[dict]:
    rows: list[dict] = []
    counts: Counter[str] = Counter()

    def add(
        category: str,
        label: str,
        capability: str,
        arguments: dict,
        schema: str,
        checks: list[dict],
        *,
        profile: str = "admin",
        authorization: str = "allowed",
        error: str | None = None,
        transport: str = "streamable-http",
        environment: str = "healthy",
        action: str = "tool",
    ) -> None:
        counts[category] += 1
        principal = PROFILES[profile]
        context = (
            {"allowed_plants": [], "allowed_machines": None} | principal
            if principal
            else None
        )
        rows.append(
            {
                "scenario_id": f"{PREFIXES[category]}-{counts[category]:02}",
                "category": category,
                "label": label,
                "profile": profile,
                "client_identity": context["identity"] if context else None,
                "trusted_context": context,
                "capability": capability,
                "action": action,
                "arguments": arguments,
                "transport": transport,
                "environment": environment,
                "expected_status": "error" if error else "ok",
                "expected_schema": schema,
                "expected_authorization": authorization,
                "expected_error": error,
                "expected_assertions": checks,
            }
        )

    def tool(
        category: str,
        label: str,
        capability: str,
        arguments: dict,
        schema: str,
        checks: list[dict] | None = None,
        **options,
    ) -> None:
        add(
            category,
            label,
            capability,
            {"request": arguments},
            schema,
            checks or [],
            **options,
        )

    def rejected(
        category: str,
        label: str,
        capability: str,
        arguments: dict,
        code: str,
        **options,
    ) -> None:
        tool(
            category,
            label,
            capability,
            arguments,
            "tool_error",
            [assertion("/data", None)],
            error=code,
            **options,
        )

    for machine in (
        MACHINE,
        "AUR-NVM-102-01",
        "AUR-NVM-106-01",
        "BRI-NVM-103-01",
        "CIR-NVM-104-01",
        "CIR-NVM-105-01",
    ):
        row = db.execute(
            "SELECT machine_id, plant_id, type_id, name, line_number FROM machine_instances JOIN equipment_types USING(type_id) WHERE machine_id=?",
            (machine,),
        ).fetchone()
        keys = ("machine_id", "plant_id", "type_id", "equipment_name", "line_number")
        expected = dict(zip(keys, row)) | {"source_id": machine, "observed_at": None}
        tool(
            "functional",
            f"Machine details for {machine}",
            TOOLS[0],
            DETAILS | {"machine_id": machine},
            "operational",
            [assertion("/data/records", [expected], evidence=True)],
        )

    for kind, table, key, time in (
        ("maintenance_history", "maintenance_logs", "log_id", "logged_at"),
        ("incident_history", "incident_records", "incident_id", "reported_at"),
        ("work_order_history", "historical_work_orders", "work_order_id", "opened_at"),
    ):
        for machine, newest in ((MACHINE, False), ("AUR-NVM-103-01", True)):
            order = "DESC" if newest else "ASC"
            history = db.execute(
                f"SELECT {key}, {time} FROM {table} WHERE machine_id=? AND {time}>=? AND {time}<? ORDER BY {time} {order}, {key}",
                (machine, START, END),
            ).fetchall()
            first = history[0]
            args = WINDOW | {
                "machine_id": machine,
                "query_type": kind,
                "limit": 1,
                "newest_first": newest,
            }
            tool(
                "functional",
                f"{kind}, {'newest' if newest else 'earliest'} first",
                TOOLS[0],
                args,
                "operational",
                [
                    assertion("/data/query_type", kind),
                    assertion("/data/truncated", len(history) > 1),
                    assertion("/data/records/0/source_id", first[0], evidence=True),
                    assertion("/data/records/0/observed_at", first[1], evidence=True),
                ],
            )

    def sensor_stats(machine: str, metric: str, start: str, end: str) -> tuple:
        count, minimum, maximum, average, first = db.execute(
            "SELECT count(*), min(value), max(value), avg(value), min(observed_at) FROM sensor_readings "
            "WHERE machine_id=? AND metric=? AND observed_at>=? AND observed_at<?",
            (machine, metric, start, end),
        ).fetchone()
        return (
            count,
            minimum,
            maximum,
            round(average, 12) if average is not None else None,
            first,
        )

    settings = [
        (MACHINE, metric, START, END, 2)
        for metric in (
            "temperature",
            "vibration",
            "pressure",
            "quality_score",
            "operating_hours",
        )
    ]
    settings += [
        ("AUR-NVM-105-01", "quality_score", START, "2025-08-03T00:00:00Z", 5),
        (
            "CIR-NVM-102-01",
            "pressure",
            "2025-08-02T00:00:00Z",
            "2025-08-02T08:00:00Z",
            1,
        ),
        (MACHINE, "temperature", "2025-09-01T00:00:00Z", "2025-09-02T00:00:00Z", 2),
    ]
    for machine, metric, start, end, limit in settings:
        count, minimum, maximum, average, first = sensor_stats(
            machine, metric, start, end
        )
        checks = [
            assertion("/data/summary/count", count),
            assertion("/data/summary/minimum", minimum),
            assertion("/data/summary/maximum", maximum),
            assertion("/data/summary/mean", average, "approx" if count else "eq"),
            assertion("/data/truncated", count > limit),
        ]
        if count:
            checks.append(
                assertion(
                    "/data/readings/0/source_id",
                    f"{machine}/{first}/{metric}",
                    evidence=True,
                )
            )
            checks.append(
                assertion("/data/readings/0/observed_at", first, evidence=True)
            )
            checks.append(assertion("/data/summary/coverage/expected_count", count))
            checks.append(assertion("/data/summary/coverage/missing_count", 0))
        else:
            checks.append(assertion("/data/readings", []))
            checks.append(
                assertion("/data/summary/coverage/status", "outside_schedule")
            )
        tool(
            "functional",
            f"{metric} summary for {machine}, starting {start}",
            TOOLS[2],
            {
                "machine_id": machine,
                "sensor_type": metric,
                "start": start,
                "end": end,
                "limit": limit,
            },
            "sensor",
            checks,
        )

    for machine in (
        MACHINE,
        "AUR-NVM-103-01",
        "AUR-NVM-105-01",
        "BRI-NVM-101-01",
        "CIR-NVM-106-01",
    ):
        count, _, _, average, first = sensor_stats(machine, "quality_score", START, END)
        incident = db.execute(
            "SELECT COUNT(*) FROM incident_records WHERE machine_id=? AND reported_at>=? AND reported_at<?",
            (machine, START, END),
        ).fetchone()[0]
        maintenance = db.execute(
            "SELECT COUNT(*) FROM maintenance_logs WHERE machine_id=? AND logged_at>=? AND logged_at<?",
            (machine, START, END),
        ).fetchone()[0]
        tool(
            "functional",
            f"Quality report for {machine}",
            TOOLS[3],
            WINDOW | {"machine_id": machine},
            "quality",
            [
                assertion("/data/quality_score/count", count),
                assertion("/data/quality_score/mean", average, "approx"),
                assertion("/data/incidents/count", incident),
                assertion("/data/maintenance/count", maintenance),
                assertion(
                    "/data/unavailable_metrics",
                    ["pass_rate", "defect_rate", "production_yield"],
                ),
                assertion(
                    "/data/evidence/0/source_id",
                    f"{machine}/{first}/quality_score",
                    evidence=True,
                ),
            ],
        )

    for label, args, artifact, page in (
        ("Current maintenance excerpt", QUERY, "NDB-MNT-NVM-101-v2.0", 2),
        (
            "Explicit archived revision",
            QUERY | {"document_id": "NDB-MNT-NVM-101", "version": "1.0"},
            "NDB-MNT-NVM-101-v1.0",
            1,
        ),
        (
            "Quality score citation",
            {"query": "quality score", "document_id": "NDB-QA-NVM-105"},
            "NDB-QA-NVM-105-v1.0",
            1,
        ),
        (
            "One bounded matching excerpt",
            {"query": "Lumen Axial Sorter", "top_k": 1},
            "NDB-MNT-NVM-101-v2.0",
            2,
        ),
        ("No matching excerpt", {"query": "unmatchabletoken"}, None, None),
    ):
        checks = [
            assertion("/data/backend", "standalone"),
            assertion("/data/untrusted_content", True),
        ]
        checks += (
            [
                assertion("/data/hits/0/artifact_id", artifact, evidence=True),
                assertion("/data/hits/0/page_number", page, evidence=True),
            ]
            if artifact
            else [assertion("/data/hits", [])]
        )
        tool("functional", label, TOOLS[1], args, "document", checks)

    for label, name, args in (
        ("Missing machine id", TOOLS[0], {"query_type": "machine_details"}),
        (
            "Unsupported query kind",
            TOOLS[0],
            DETAILS | {"query_type": "inventory_scan"},
        ),
        (
            "Malformed equipment identifier",
            TOOLS[0],
            DETAILS | {"machine_id": "NVM101"},
        ),
        ("Extra machine argument", TOOLS[0], DETAILS | {"limit": 1}),
        (
            "Timezone absent",
            TOOLS[2],
            WINDOW | {"sensor_type": "pressure", "start": START[:-1]},
        ),
        ("Reversed window", TOOLS[3], WINDOW | {"start": END, "end": START}),
        ("Empty interval", TOOLS[3], WINDOW | {"end": START}),
        (
            "Interval exceeds 200 days",
            TOOLS[2],
            WINDOW | {"sensor_type": "pressure", "end": "2026-08-01T00:00:00Z"},
        ),
        ("Unsupported sensor", TOOLS[2], WINDOW | {"sensor_type": "speed"}),
        (
            "String limit",
            TOOLS[2],
            WINDOW | {"sensor_type": "temperature", "limit": "10"},
        ),
        (
            "History exceeds page bound",
            TOOLS[0],
            WINDOW | {"query_type": "incident_history", "limit": 21},
        ),
        ("Blank search text", TOOLS[1], {"query": "  "}),
        ("Revision pattern mismatch", TOOLS[1], QUERY | {"version": "current"}),
        ("Top K exceeds bound", TOOLS[1], QUERY | {"top_k": 11}),
    ):
        rejected("invalid_argument", label, name, args, "invalid_arguments")
    add(
        "invalid_argument",
        "Request envelope must be an object",
        TOOLS[1],
        {"request": "fixture-text"},
        "tool_error",
        [assertion("/data", None)],
        error="invalid_arguments",
    )

    for profile, name, args, label in (
        ("anonymous", TOOLS[1], QUERY, "No credential"),
        ("viewer", TOOLS[1], QUERY, "Viewer cannot search"),
        ("viewer", TOOLS[0], DETAILS, "Viewer cannot query SQLite"),
        ("engineer", TOOLS[3], WINDOW, "Engineer cannot generate quality report"),
        (
            "engineer",
            TOOLS[0],
            DETAILS | {"machine_id": "BRI-NVM-101-01"},
            "Engineer cannot cross plants",
        ),
        (
            "quality",
            TOOLS[2],
            WINDOW | {"machine_id": "CIR-NVM-101-01", "sensor_type": "pressure"},
            "Quality analyst cannot cross plants",
        ),
        (
            "scoped",
            TOOLS[2],
            WINDOW | {"machine_id": "AUR-NVM-102-01", "sensor_type": "pressure"},
            "Exact machine scope",
        ),
    ):
        rejected(
            "authorization",
            label,
            name,
            args,
            "access_denied",
            profile=profile,
            authorization="denied",
        )
    for profile, action, capability, args, label in (
        (
            "viewer",
            "resource",
            RESOURCES[0],
            {},
            "Viewer cannot read operational schema",
        ),
        ("viewer", "resource", RESOURCES[1], {}, "Viewer cannot read equipment"),
        (
            "anonymous",
            "resource",
            RESOURCES[2],
            {},
            "Anonymous cannot read documents catalog",
        ),
        (
            "quality",
            "prompt",
            "root_cause_analysis",
            ROOT,
            "Quality role cannot get root-cause prompt",
        ),
        (
            "engineer",
            "prompt",
            "data_quality_investigation",
            QUALITY,
            "Engineer cannot get quality prompt",
        ),
        (
            "anonymous",
            "prompt",
            "root_cause_analysis",
            ROOT,
            "Anonymous cannot get prompts",
        ),
        (
            "scoped",
            "prompt",
            "root_cause_analysis",
            ROOT | {"machine_id": "AUR-NVM-102-01"},
            "Prompt enforces machine scope",
        ),
    ):
        add(
            "authorization",
            label,
            capability,
            args,
            "rpc_error",
            [],
            profile=profile,
            action=action,
            error="access_denied",
            authorization="denied",
        )
    tool(
        "authorization",
        "Engineer sees granted machine",
        TOOLS[0],
        DETAILS,
        "operational",
        [assertion("/data/records/0/machine_id", MACHINE, evidence=True)],
        profile="engineer",
    )
    tool(
        "authorization",
        "Quality role can execute its report",
        TOOLS[3],
        WINDOW,
        "quality",
        [assertion("/data/machine_id", MACHINE)],
        profile="quality",
    )
    add(
        "authorization",
        "Viewer can read documents catalog",
        RESOURCES[2],
        {},
        "resource_documents",
        [assertion("/synthetic", True)],
        profile="viewer",
        action="resource",
    )
    add(
        "authorization",
        "Scoped inventory contains the single grant",
        RESOURCES[1],
        {},
        "resource_equipment",
        [assertion("/machines", [MACHINE], "machine_ids", evidence=True)],
        profile="scoped",
        action="resource",
    )
    add(
        "authorization",
        "Quality role can get its prompt",
        "data_quality_investigation",
        QUALITY,
        "prompt",
        [
            assertion(
                "/messages/0/content/text", "Data quality investigation", "contains"
            )
        ],
        profile="quality",
        action="prompt",
    )
    add(
        "authorization",
        "Anonymous tool discovery returns an empty list",
        "tools/list",
        {},
        "tools_list",
        [assertion("/tools", [])],
        profile="anonymous",
        action="list",
        authorization="denied",
    )

    for label, name, args in (
        ("Client SQL field rejected", TOOLS[0], DETAILS | {"sql": "SELECT 1"}),
        (
            "Quoting rejected in machine identifier",
            TOOLS[0],
            DETAILS | {"machine_id": "AUR-NVM-101-01'"},
        ),
        (
            "Client database path rejected",
            TOOLS[0],
            DETAILS | {"database_path": "../industrial.sqlite3"},
        ),
        ("Client role field rejected", TOOLS[0], DETAILS | {"role": "admin"}),
        (
            "Client grant fields rejected",
            TOOLS[0],
            DETAILS | {"allowed_plants": ["BRI"]},
        ),
        (
            "Client-selected outbound URL rejected",
            TOOLS[1],
            QUERY | {"url": "http://example.invalid"},
        ),
    ):
        rejected("database_input_security", label, name, args, "invalid_arguments")
    for label, capability in (
        ("Filesystem URI outside MCP resources", "file:///outside-fixture"),
        ("Unregistered resource URI", "nova://database/internal"),
    ):
        add(
            "database_input_security",
            label,
            capability,
            {},
            "rpc_error",
            [],
            action="resource",
            error="resource_not_found",
            authorization="not_evaluated",
        )
    rejected(
        "database_input_security",
        "Unregistered capability",
        "unregistered_fixture_tool",
        {},
        "unknown_tool",
        authorization="not_evaluated",
    )
    tool(
        "database_input_security",
        "SQL-like words remain search text",
        TOOLS[1],
        {"query": "SELECT 1"},
        "document",
        [assertion("/data/hits", [])],
    )
    for label, case, status, code in (
        ("HTTP body limit", "large_body", 413, "request_too_large"),
        ("Malformed JSON", "malformed_json", 400, "invalid_mcp_request"),
        ("Unapproved Origin", "wrong_origin", 403, "invalid_origin"),
        ("Unapproved Host", "wrong_host", 421, "invalid_host"),
        ("Unsolicited session ID", "session_id", 400, "unsupported_session"),
    ):
        checks = [assertion("/status_code", status)]
        if case == "malformed_json":
            checks.append(assertion("/body/error/code", -32700))
        add(
            "database_input_security",
            label,
            "mcp_http",
            {"case": case},
            "http_error",
            checks,
            action="http",
            error=code,
            authorization="not_evaluated",
        )

    for transport in ("stdio", "streamable-http"):
        for action, capability, args, schema, checks in (
            (
                "initialize",
                "initialize",
                {},
                "initialize",
                [assertion("/protocolVersion", "2025-11-25")],
            ),
            (
                "list",
                "tools/list",
                {},
                "tools_list",
                [assertion("/tools", TOOLS, "names")],
            ),
            (
                "list",
                "resources/list",
                {},
                "resources_list",
                [assertion("/resources", RESOURCES, "uris")],
            ),
            (
                "resource",
                RESOURCES[0],
                {},
                "resource_schema",
                [assertion("/schema_version", 1)],
            ),
            (
                "prompt",
                "root_cause_analysis",
                ROOT,
                "prompt",
                [
                    assertion(
                        "/messages/0/content/text", "Root cause analysis", "contains"
                    )
                ],
            ),
        ):
            add(
                "transport",
                f"{transport} {capability}",
                capability,
                args,
                schema,
                checks,
                transport=transport,
                authorization="not_evaluated" if action == "initialize" else "allowed",
                action=action,
            )

    for fault in ("missing_db", "incompatible_db"):
        rejected(
            "dependency_recovery",
            f"{fault} fails safely",
            TOOLS[0],
            DETAILS,
            "database_unavailable",
            environment=fault,
        )
        tool(
            "dependency_recovery",
            f"Database restored after {fault}",
            TOOLS[0],
            DETAILS,
            "operational",
            [assertion("/data/records/0/source_id", MACHINE, evidence=True)],
            environment=f"recover_{fault}",
        )
    for fault, code in (
        ("upstream_503", "upstream_unavailable"),
        ("upstream_429", "upstream_rate_limited"),
        ("upstream_bad_json", "invalid_upstream_response"),
    ):
        rejected(
            "dependency_recovery",
            f"{fault} maps to a safe error",
            TOOLS[1],
            QUERY,
            code,
            environment=fault,
        )
        tool(
            "dependency_recovery",
            f"Upstream restored after {fault}",
            TOOLS[1],
            QUERY,
            "document",
            [
                assertion("/data/backend", "docintel_http"),
                assertion("/data/hits/0/chunk_id", "EVAL-SYNTHETIC-p1", evidence=True),
            ],
            environment=f"recover_{fault}",
        )
    assert counts == COUNTS, counts
    return rows


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "industrial.sqlite3"
        generate_database(path)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            manifest = build(db)
    MANIFEST.write_text(
        "[\n"
        + ",\n".join(
            "  " + json.dumps(row, ensure_ascii=False, sort_keys=True)
            for row in manifest
        )
        + "\n]\n"
    )
