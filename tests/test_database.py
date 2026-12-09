"""Exercise the SQLite boundary against generated fictional databases."""

import hashlib
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from pydantic import ValidationError

from nova_databridge.database import repository
from nova_databridge.database.models import (
    Dataset,
    HistoryQuery,
    PlantQuery,
    SensorQuery,
)
from nova_databridge.database.repository import (
    DatabaseAdapter,
    DatabaseQueryTimeout,
    DatabaseUnavailable,
)
from nova_databridge.database.schema import DatabaseSchemaError
from nova_databridge.database.seed import generate_database


STANDALONE_COUNTS = {
    "plants": 3,
    "equipment_types": 6,
    "machine_instances": 18,
    "measurement_types": 5,
    "sensor_readings": 1890,
    "maintenance_logs": 36,
    "incident_records": 18,
    "historical_work_orders": 18,
}
AGENTOPS_COUNTS = {
    **STANDALONE_COUNTS,
    "sensor_readings": 50_024,
    "maintenance_logs": 300,
    "incident_records": 150,
    "historical_work_orders": 100,
}
GRANTS = frozenset({"AUR"})
WINDOW = {
    "plant_id": "AUR",
    "machine_id": "AUR-NVM-101-01",
    "start": "2025-08-01T00:00:00Z",
    "end": "2025-08-08T00:00:00Z",
}


@pytest.fixture(scope="module")
def seed_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("databridge-db") / "fixture #.sqlite3"
    assert generate_database(path) == STANDALONE_COUNTS
    return path


@pytest.fixture
def mutable_db(seed_db: Path, tmp_path: Path) -> Path:
    return Path(shutil.copyfile(seed_db, tmp_path / "mutable.sqlite3"))


def test_seed_is_reproducible_and_refuses_overwrite(
    seed_db: Path, tmp_path: Path
) -> None:
    rebuilt = tmp_path / "rebuilt.sqlite3"
    assert generate_database(rebuilt) == STANDALONE_COUNTS
    assert (
        hashlib.sha256(seed_db.read_bytes()).digest()
        == hashlib.sha256(rebuilt.read_bytes()).digest()
    )
    with pytest.raises(FileExistsError):
        generate_database(rebuilt)


def test_all_approved_tables_return_structured_evidence(
    seed_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOVA_DATABASE_PATH", str(seed_db))
    adapter = DatabaseAdapter()
    assert adapter.validate_schema() == "databridge-standalone"
    plant_query = PlantQuery(plant_id="AUR")
    history = HistoryQuery.model_validate(WINDOW)
    sensor = SensorQuery.model_validate(WINDOW | {"metric": "temperature"})

    plants = adapter.list_plants(plant_query, allowed_plants=GRANTS)
    machines = adapter.list_machines(plant_query, allowed_plants=GRANTS)
    readings = adapter.read_sensor_readings(sensor, allowed_plants=GRANTS)
    logs = adapter.read_maintenance_logs(history, allowed_plants=GRANTS)
    incidents = adapter.read_incidents(history, allowed_plants=GRANTS)
    orders = adapter.read_work_orders(history, allowed_plants=GRANTS)

    assert plants.records[0].source_id == "AUR"
    assert plants.records[0].observed_at is None
    assert len(machines.records) == 6
    assert machines.records[0].source_id == "AUR-NVM-101-01"
    assert machines.records[0].equipment_name == "Lumen Axial Sorter"
    assert machines.records[0].observed_at is None
    assert len(readings.records) == 21
    first = readings.model_dump(mode="json")["records"][0]
    assert first["source_id"] == "AUR-NVM-101-01/2025-08-01T00:00:00Z/temperature"
    assert first["observed_at"] == WINDOW["start"]
    assert first["unit"] == "degC"
    assert [row.source_id for row in logs.records] == ["MNT-DB-0001-A", "MNT-DB-0001-B"]
    assert logs.records[0].observed_at < incidents.records[0].observed_at
    assert incidents.records[0].source_id == "INC-DB-0001"
    assert orders.records[0].source_id == "WO-DB-0001"
    assert orders.records[0].incident_id == incidents.records[0].source_id
    assert (
        incidents.records[0].observed_at
        < orders.records[0].observed_at
        < orders.records[0].closed_at
    )


def test_sensor_windows_are_half_open_and_results_are_bounded(seed_db: Path) -> None:
    adapter = DatabaseAdapter(seed_db)
    sensor = SensorQuery.model_validate(WINDOW | {"metric": "pressure", "limit": 2})
    limited = adapter.read_sensor_readings(sensor, allowed_plants=GRANTS)
    assert len(limited.records) == 2 and limited.truncated is True

    bounded = SensorQuery.model_validate(
        WINDOW
        | {
            "metric": "pressure",
            "limit": 2,
            "start": "2025-08-01T10:00:00+02:00",
            "end": "2025-08-02T00:00:00Z",
        }
    )
    page = adapter.read_sensor_readings(bounded, allowed_plants=GRANTS)
    assert [row.observed_at.hour for row in page.records] == [8, 16]
    assert page.truncated is False


@pytest.mark.parametrize(
    "override",
    [
        {"sql": "SELECT 1"},
        {"metric": "unknown"},
        {"machine_id": "AUR-NVM-101-01'"},
        {"limit": 101},
        {"limit": "10"},
        {"start": "2025-08-01T00:00:00"},
        {"start": "2025-08-01T00:00:00.1Z"},
        {"end": "2025-08-01T00:00:00Z"},
        {"end": "2026-08-08T00:00:00Z"},
    ],
)
def test_rejects_unapproved_query_inputs(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SensorQuery.model_validate(WINDOW | {"metric": "pressure"} | override)


def test_requires_plant_grant_and_scopes_machine_join(seed_db: Path) -> None:
    adapter = DatabaseAdapter(seed_db)
    with pytest.raises(PermissionError):
        adapter.list_machines(PlantQuery(plant_id="BRI"), allowed_plants=GRANTS)
    history = HistoryQuery.model_validate(WINDOW | {"machine_id": "BRI-NVM-101-01"})
    assert not adapter.read_incidents(history, allowed_plants=GRANTS).records


def test_schema_checks_app_id_version_table_kind_and_columns(mutable_db: Path) -> None:
    adapter = DatabaseAdapter(mutable_db)
    with closing(sqlite3.connect(mutable_db)) as writer:
        writer.execute("PRAGMA user_version = 2")
        with pytest.raises(DatabaseSchemaError, match="user_version 2"):
            adapter.validate_schema()

        writer.execute("PRAGMA user_version = 1")
        writer.execute("PRAGMA application_id = 0")
        with pytest.raises(DatabaseSchemaError, match="application_id 0"):
            adapter.validate_schema()

        writer.execute("PRAGMA application_id = 1313818177")
        writer.execute("ALTER TABLE sensor_readings RENAME COLUMN value TO other_value")
        with pytest.raises(DatabaseSchemaError, match="incompatible columns"):
            adapter.validate_schema()

        writer.execute("ALTER TABLE sensor_readings RENAME TO reading_rows")
        writer.execute("CREATE VIEW sensor_readings AS SELECT * FROM reading_rows")
        with pytest.raises(
            DatabaseSchemaError, match="STRICT table named sensor_readings"
        ):
            adapter.validate_schema()


def test_missing_database_is_not_created(tmp_path: Path) -> None:
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(DatabaseUnavailable, match="could not be read"):
        DatabaseAdapter(path).validate_schema()
    assert not path.exists()


def test_connection_and_projection_exclude_unapproved_data(mutable_db: Path) -> None:
    with closing(sqlite3.connect(mutable_db)) as writer, writer:
        writer.execute("CREATE TABLE evaluation_labels (ground_truth TEXT)")
        writer.execute("ALTER TABLE incident_records ADD COLUMN internal_secret TEXT")
        writer.execute(
            "UPDATE incident_records SET internal_secret = ?", ("test-only-secret",)
        )

    adapter = DatabaseAdapter(mutable_db)
    original = mutable_db.read_bytes()
    with adapter._snapshot() as reader:
        assert reader.execute("PRAGMA query_only").fetchone()[0] == 1
        assert reader.execute("PRAGMA trusted_schema").fetchone()[0] == 0
        reader.execute("PRAGMA query_only = OFF")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.execute("UPDATE plants SET name = 'changed'")

        reader.set_authorizer(repository.authorize_read)
        for sql in (
            "SELECT ground_truth FROM evaluation_labels",
            "SELECT internal_secret FROM incident_records",
        ):
            with pytest.raises(sqlite3.DatabaseError, match="prohibited"):
                reader.execute(sql)

    result = adapter.read_incidents(
        HistoryQuery.model_validate(WINDOW), allowed_plants=GRANTS
    )
    assert "test-only-secret" not in result.model_dump_json()
    assert mutable_db.read_bytes() == original


def test_incompatible_sensor_unit_is_rejected(mutable_db: Path) -> None:
    with closing(sqlite3.connect(mutable_db)) as writer, writer:
        writer.execute(
            "UPDATE measurement_types SET unit = 'F' WHERE metric = 'temperature'"
        )
    request = SensorQuery.model_validate(WINDOW | {"metric": "temperature"})
    with pytest.raises(DatabaseUnavailable, match="expected contract"):
        DatabaseAdapter(mutable_db).read_sensor_readings(request, allowed_plants=GRANTS)


def test_sqlite_progress_handler_interrupts_query(
    seed_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema_checked = False
    expired_checks = 0
    original = repository.identify_dataset

    def identify(connection: sqlite3.Connection) -> Dataset:
        nonlocal schema_checked
        dataset = original(connection)
        schema_checked = True
        return dataset

    def clock() -> float:
        nonlocal expired_checks
        if schema_checked:
            expired_checks += 1
            return 2.0
        return 0.0

    monkeypatch.setattr(repository, "identify_dataset", identify)
    monkeypatch.setattr(repository, "monotonic", clock)
    request = SensorQuery.model_validate(WINDOW | {"metric": "temperature"})
    with pytest.raises(DatabaseQueryTimeout):
        DatabaseAdapter(seed_db, timeout_s=1).read_sensor_readings(
            request, allowed_plants=GRANTS
        )
    assert (
        expired_checks >= 2
    )  # SQLite's callback and the interrupted-query error handler.


def test_public_agentops_generator_output() -> None:
    path = os.getenv("NOVA_TEST_AGENTOPS_DB")
    if path is None:
        pytest.skip(
            "Set NOVA_TEST_AGENTOPS_DB to the pinned AgentOps generator output."
        )

    adapter = DatabaseAdapter(path)
    assert adapter.validate_schema() == "agentops-industrial"
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        actual = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in AGENTOPS_COUNTS
        }
    assert actual == AGENTOPS_COUNTS

    catalog = PlantQuery(plant_id="AUR")
    history = HistoryQuery.model_validate(
        WINDOW
        | {
            "start": "2025-01-15T00:00:00Z",
            "end": "2025-08-01T00:00:00Z",
        }
    )
    sensor = SensorQuery.model_validate(
        history.model_dump() | {"metric": "temperature", "limit": 100}
    )
    assert (
        adapter.list_plants(catalog, allowed_plants=GRANTS).records[0].source_id
        == "AUR"
    )
    assert (
        adapter.list_machines(catalog, allowed_plants=GRANTS).records[0].type_id
        == "NVM-101"
    )
    readings = adapter.read_sensor_readings(sensor, allowed_plants=GRANTS)
    assert len(readings.records) == 100 and readings.truncated
    assert readings.records[0].unit == "degC"
    assert adapter.read_maintenance_logs(history, allowed_plants=GRANTS).records
    assert adapter.read_incidents(history, allowed_plants=GRANTS).records
    assert adapter.read_work_orders(history, allowed_plants=GRANTS).records
