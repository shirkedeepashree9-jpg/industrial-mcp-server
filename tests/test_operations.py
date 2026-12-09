"""Check statistics, coverage, provenance, and absent fields against SQLite."""

from contextlib import closing
from datetime import datetime, timedelta
import os
from pathlib import Path
import sqlite3

import pytest

from nova_databridge.contracts import SensorRequest, WindowRequest
from nova_databridge.database.repository import DatabaseAdapter
from nova_databridge.database.seed import generate_database
from nova_databridge.operations import generate_quality_report, get_sensor_data


BASE = {
    "machine_id": "AUR-NVM-101-01",
    "start": "2025-08-01T00:00:00Z",
    "end": "2025-08-02T00:00:00Z",
}


def test_statistics_use_all_stored_values_with_a_truncated_page(tmp_path: Path) -> None:
    file = tmp_path / "data.sqlite3"
    generate_database(file)
    with closing(sqlite3.connect(file)) as writer, writer:
        writer.execute(
            "UPDATE sensor_readings SET value = ? WHERE machine_id = ? AND metric = ? AND observed_at = ?",
            (10.0, BASE["machine_id"], "temperature", "2025-08-01T00:00:00Z"),
        )
        writer.execute(
            "UPDATE sensor_readings SET value = ? WHERE machine_id = ? AND metric = ? AND observed_at = ?",
            (30.0, BASE["machine_id"], "temperature", "2025-08-01T16:00:00Z"),
        )
        writer.execute(
            "DELETE FROM sensor_readings WHERE machine_id = ? AND metric = ? AND observed_at = ?",
            (BASE["machine_id"], "temperature", "2025-08-01T08:00:00Z"),
        )

    request = SensorRequest.model_validate(
        BASE | {"sensor_type": "temperature", "limit": 1}
    )
    data = get_sensor_data(DatabaseAdapter(file), request, {"AUR"})
    assert data.truncated and len(data.readings) == 1
    assert data.readings[0].value == 10.0
    result = data.summary
    assert (result.count, result.minimum, result.maximum, result.mean) == (
        2,
        10.0,
        30.0,
        20.0,
    )
    assert result.coverage.expected_count == 3 and result.coverage.missing_count == 1
    assert result.coverage.missing_timestamps == (
        datetime.fromisoformat("2025-08-01T08:00:00Z"),
    )


def test_absent_schedule_and_missing_quality_are_explicit(tmp_path: Path) -> None:
    file = tmp_path / "data.sqlite3"
    generate_database(file)
    with closing(sqlite3.connect(file)) as writer, writer:
        writer.execute("DELETE FROM dataset_metadata WHERE key = 'seed'")
        writer.execute("DELETE FROM sensor_readings WHERE metric = 'quality_score'")
        writer.execute("UPDATE maintenance_logs SET outcome = NULL")

    data = generate_quality_report(
        DatabaseAdapter(file), WindowRequest.model_validate(BASE), {"AUR"}
    )
    assert data.quality_score.count == 0 and data.quality_score.mean is None
    assert data.quality_score.coverage.status == "schedule_unavailable"
    assert data.quality_score.coverage.missing_count is None
    assert (
        data.incidents.count == 1
        and data.maintenance.count == 2
        and data.maintenance.missing_outcome == 2
    )
    assert data.maintenance.by_outcome == ()
    assert set(data.unavailable_metrics) == {
        "pass_rate",
        "defect_rate",
        "production_yield",
    }
    assert {item.table for item in data.evidence} == {
        "maintenance_logs",
        "incident_records",
    }


def test_agentops_controlled_gap_and_unmonitored_dates() -> None:
    if not (path := os.getenv("NOVA_TEST_AGENTOPS_DB")):
        pytest.skip(
            "Set NOVA_TEST_AGENTOPS_DB to the pinned AgentOps generator output."
        )
    adapter = DatabaseAdapter(path)
    gap = datetime.fromisoformat("2025-01-15T00:00:00Z") + timedelta(hours=220 * 8)
    request = SensorRequest(
        machine_id="BRI-NVM-102-01",
        sensor_type="temperature",
        start=gap,
        end=gap + timedelta(hours=8),
    )
    report = get_sensor_data(adapter, request, {"BRI"})
    assert report.summary.count == 0 and report.summary.coverage.missing_timestamps == (
        gap,
    )

    after_last_frame = SensorRequest.model_validate(
        BASE
        | {
            "sensor_type": "temperature",
            "start": "2025-07-24T00:00:00Z",
            "end": "2025-07-25T00:00:00Z",
        }
    )
    report = get_sensor_data(adapter, after_last_frame, {"AUR"})
    assert (
        report.summary.coverage.status == "outside_schedule"
        and report.summary.coverage.missing_count == 0
    )
