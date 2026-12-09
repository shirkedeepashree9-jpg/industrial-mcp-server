"""Known SQLite layouts and the columns approved for operational reads."""

import sqlite3
from pathlib import Path

from nova_databridge.database.models import Dataset


DEFAULT_DATABASE_PATH = Path("data/local/industrial.sqlite3")
AGENTOPS_APPLICATION_ID = 1313818177
STANDALONE_APPLICATION_ID = 0x4E444231
SCHEMA_VERSION = 1
DATASETS: dict[tuple[int, int], Dataset] = {
    (AGENTOPS_APPLICATION_ID, 1): "agentops-industrial",
    (STANDALONE_APPLICATION_ID, SCHEMA_VERSION): "databridge-standalone",
}

# Columns used by the queries, with their expected SQLite types.
READ_COLUMNS = {
    "plants": {"plant_id": "TEXT", "name": "TEXT"},
    "equipment_types": {"type_id": "TEXT", "name": "TEXT"},
    "machine_instances": {
        "machine_id": "TEXT",
        "plant_id": "TEXT",
        "type_id": "TEXT",
        "line_number": "INTEGER",
    },
    "measurement_types": {"metric": "TEXT", "unit": "TEXT"},
    "sensor_readings": {
        "machine_id": "TEXT",
        "observed_at": "TEXT",
        "metric": "TEXT",
        "value": "REAL",
    },
    "maintenance_logs": {
        "log_id": "TEXT",
        "machine_id": "TEXT",
        "logged_at": "TEXT",
        "activity": "TEXT",
        "outcome": "TEXT",
        "inspection_note": "TEXT",
        "source_artifact_id": "TEXT",
    },
    "incident_records": {
        "incident_id": "TEXT",
        "machine_id": "TEXT",
        "reported_at": "TEXT",
        "fault_code": "TEXT",
        "observation": "TEXT",
        "disposition": "TEXT",
        "source_artifact_id": "TEXT",
    },
    "historical_work_orders": {
        "work_order_id": "TEXT",
        "machine_id": "TEXT",
        "incident_id": "TEXT",
        "opened_at": "TEXT",
        "closed_at": "TEXT",
        "summary": "TEXT",
    },
}
PRIMARY_KEYS = {
    "plants": ("plant_id",),
    "equipment_types": ("type_id",),
    "machine_instances": ("machine_id",),
    "measurement_types": ("metric",),
    "sensor_readings": ("machine_id", "observed_at", "metric"),
    "maintenance_logs": ("log_id",),
    "incident_records": ("incident_id",),
    "historical_work_orders": ("work_order_id",),
}


class DatabaseSchemaError(ValueError):
    """The configured file does not use a supported operational SQLite layout."""


def identify_dataset(connection: sqlite3.Connection) -> Dataset:
    application_id = connection.execute("PRAGMA main.application_id").fetchone()[0]
    user_version = connection.execute("PRAGMA main.user_version").fetchone()[0]
    dataset = DATASETS.get((application_id, user_version))
    if dataset is None:
        raise DatabaseSchemaError(
            f"Unsupported database application_id {application_id}, user_version {user_version}. "
            "Use a supported AgentOps industrial or DataBridge standalone database."
        )

    strict_tables = {
        name
        for schema, name, kind, _, _, strict in connection.execute("PRAGMA table_list")
        if schema == "main" and kind == "table" and strict
    }
    for table, expected_columns in READ_COLUMNS.items():
        if table not in strict_tables:
            raise DatabaseSchemaError(f"Expected a STRICT table named {table}.")
        columns = connection.execute(
            "SELECT name, type, pk FROM pragma_table_xinfo(?, 'main') WHERE hidden = 0",
            (table,),
        ).fetchall()
        declared = {column: kind for column, kind, _ in columns}
        if any(
            declared.get(column) != kind for column, kind in expected_columns.items()
        ):
            raise DatabaseSchemaError(
                f"Table {table} has missing or incompatible columns."
            )
        actual_keys = {column: position for column, _, position in columns if position}
        expected_keys = {
            column: position for position, column in enumerate(PRIMARY_KEYS[table], 1)
        }
        if actual_keys != expected_keys:
            raise DatabaseSchemaError(f"Table {table} has an incompatible primary key.")
    return dataset
