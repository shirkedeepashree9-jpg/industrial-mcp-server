"""Bounded, plant-scoped queries over a read-only SQLite snapshot."""

import os
import sqlite3
from collections.abc import Iterator, Set
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic

from pydantic import ValidationError

from nova_databridge.database.models import (
    MAX_RESULTS,
    METRIC_UNITS,
    CatalogSensor,
    DatabasePage,
    Dataset,
    EquipmentCatalogEntry,
    EquipmentInventory,
    HistoryQuery,
    IncidentRecord,
    MachineRecord,
    MaintenanceRecord,
    PlantQuery,
    PlantRecord,
    RecordT,
    SensorQuery,
    SensorReading,
    WorkOrderRecord,
)
from nova_databridge.database.schema import (
    DEFAULT_DATABASE_PATH,
    READ_COLUMNS,
    identify_dataset,
)
from nova_databridge.security import CURRENT_REQUEST, require_scope


PLANTS = """
    SELECT plant_id AS source_id, plant_id, name
    FROM plants WHERE plant_id = :plant_id
    ORDER BY plant_id LIMIT :fetch_limit
"""
MACHINES = """
    SELECT m.machine_id AS source_id, m.plant_id, m.machine_id, m.type_id,
           e.name AS equipment_name, m.line_number
    FROM machine_instances AS m JOIN equipment_types AS e ON e.type_id = m.type_id
    WHERE m.plant_id = :plant_id
    ORDER BY m.machine_id LIMIT :fetch_limit
"""
MACHINE_DETAILS = """
    SELECT m.machine_id AS source_id, m.plant_id, m.machine_id, m.type_id,
           e.name AS equipment_name, m.line_number
    FROM machine_instances AS m JOIN equipment_types AS e ON e.type_id = m.type_id
    WHERE m.plant_id = :plant_id AND m.machine_id = :machine_id
"""
CATALOG_SENSORS = """
    SELECT DISTINCT r.metric, t.unit
    FROM sensor_readings AS r JOIN measurement_types AS t ON t.metric = r.metric
    JOIN machine_instances AS m ON m.machine_id = r.machine_id
    WHERE m.plant_id = :plant_id AND r.machine_id = :machine_id
    ORDER BY r.metric
"""
SENSOR_READINGS = """
    SELECT s.machine_id || '/' || s.observed_at || '/' || s.metric AS source_id,
           m.plant_id, s.machine_id, s.observed_at, s.metric, t.unit, s.value
    FROM sensor_readings AS s JOIN machine_instances AS m ON m.machine_id = s.machine_id
    JOIN measurement_types AS t ON t.metric = s.metric
    WHERE m.plant_id = :plant_id AND s.machine_id = :machine_id AND s.metric = :metric
          AND s.observed_at >= :start AND s.observed_at < :end
    ORDER BY s.observed_at LIMIT :fetch_limit
"""
MAINTENANCE_HISTORY = """
    SELECT l.log_id AS source_id, m.plant_id, l.machine_id, l.logged_at AS observed_at,
           l.activity, l.outcome, l.inspection_note, l.source_artifact_id
    FROM maintenance_logs AS l JOIN machine_instances AS m ON m.machine_id = l.machine_id
    WHERE m.plant_id = :plant_id AND l.machine_id = :machine_id
          AND l.logged_at >= :start AND l.logged_at < :end
"""
MAINTENANCE_LOGS = (
    MAINTENANCE_HISTORY + "ORDER BY l.logged_at, l.log_id LIMIT :fetch_limit"
)
NEWEST_MAINTENANCE_LOGS = (
    MAINTENANCE_HISTORY + "ORDER BY l.logged_at DESC, l.log_id LIMIT :fetch_limit"
)
INCIDENT_HISTORY = """
    SELECT i.incident_id AS source_id, m.plant_id, i.machine_id, i.reported_at AS observed_at,
           i.fault_code, i.observation, i.disposition, i.source_artifact_id
    FROM incident_records AS i JOIN machine_instances AS m ON m.machine_id = i.machine_id
    WHERE m.plant_id = :plant_id AND i.machine_id = :machine_id
          AND i.reported_at >= :start AND i.reported_at < :end
"""
INCIDENTS = (
    INCIDENT_HISTORY + "ORDER BY i.reported_at, i.incident_id LIMIT :fetch_limit"
)
NEWEST_INCIDENTS = (
    INCIDENT_HISTORY + "ORDER BY i.reported_at DESC, i.incident_id LIMIT :fetch_limit"
)
WORK_ORDER_HISTORY = """
    SELECT w.work_order_id AS source_id, m.plant_id, w.machine_id, w.opened_at AS observed_at,
           w.incident_id, w.closed_at, w.summary
    FROM historical_work_orders AS w JOIN machine_instances AS m ON m.machine_id = w.machine_id
    WHERE m.plant_id = :plant_id AND w.machine_id = :machine_id
          AND w.opened_at >= :start AND w.opened_at < :end
"""
WORK_ORDERS = (
    WORK_ORDER_HISTORY + "ORDER BY w.opened_at, w.work_order_id LIMIT :fetch_limit"
)
NEWEST_WORK_ORDERS = (
    WORK_ORDER_HISTORY + "ORDER BY w.opened_at DESC, w.work_order_id LIMIT :fetch_limit"
)
MAX_WINDOW_ROWS = 10_000


@dataclass(frozen=True)
class SamplingSchedule:
    start: datetime
    cadence: timedelta
    frames: int


@dataclass(frozen=True)
class WindowEvidence:
    dataset: Dataset
    machine: MachineRecord
    readings: tuple[SensorReading, ...]
    schedule: SamplingSchedule | None
    incidents: tuple[IncidentRecord, ...] = ()
    maintenance: tuple[MaintenanceRecord, ...] = ()


class DatabaseUnavailable(RuntimeError):
    """The configured database could not provide a valid result."""


class DatabaseQueryTimeout(TimeoutError):
    """SQLite work exceeded the configured execution budget."""


class MachineNotFound(LookupError):
    """The scoped machine is absent from the source catalog."""


class WindowTooDense(ValueError):
    """The full window exceeds the analysis row budget."""


def sampling_schedule(
    connection: sqlite3.Connection, dataset: Dataset
) -> SamplingSchedule | None:
    catalog = connection.execute(
        "SELECT name, type FROM pragma_table_xinfo('dataset_metadata', 'main') WHERE hidden = 0"
    )
    if not {("key", "TEXT"), ("value", "TEXT")} <= {tuple(row) for row in catalog}:
        return None
    if (
        connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'dataset_metadata' AND type = 'table'"
        ).fetchone()
        is None
    ):
        return None

    if dataset == "agentops-industrial":
        start_key, end_key, cadence_key = (
            "simulated_start_utc",
            "simulated_end_exclusive_utc",
            "sensor_cadence_hours",
        )
        seed, start, end, frames = (
            "241106",
            "2025-01-15T00:00:00Z",
            "2025-08-01T00:00:00Z",
            556,
        )
    else:
        start_key, end_key, cadence_key = (
            "start_utc",
            "end_exclusive_utc",
            "cadence_hours",
        )
        seed, start, end, frames = (
            "41027",
            "2025-08-01T00:00:00Z",
            "2025-08-08T00:00:00Z",
            21,
        )

    keys = ("seed", start_key, end_key, cadence_key)
    values = dict(
        connection.execute(
            "SELECT key, value FROM dataset_metadata WHERE key IN (?, ?, ?, ?)", keys
        )
    )
    if values != dict(zip(keys, (seed, start, end, "8"), strict=True)):
        return None
    return SamplingSchedule(datetime.fromisoformat(start), timedelta(hours=8), frames)


def authorize_read(
    action: int,
    table: str | None,
    column: str | None,
    database: str | None,
    source: str | None,
) -> int:
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if (
        action == sqlite3.SQLITE_READ
        and database == "main"
        and source is None
        and table in READ_COLUMNS
        and column in READ_COLUMNS[table]
    ):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


class DatabaseAdapter:
    """Use operator configuration and grant sets supplied by trusted server code."""

    def __init__(
        self, path: str | Path | None = None, *, timeout_s: float = 1.0
    ) -> None:
        if not 0 < timeout_s <= 10:
            raise ValueError(
                "Database timeout must be greater than zero and at most ten seconds."
            )
        configured_path = (
            path
            if path is not None
            else os.getenv("NOVA_DATABASE_PATH", str(DEFAULT_DATABASE_PATH))
        )
        self.path = Path(configured_path).expanduser().resolve()
        self._uri = self.path.as_uri() + "?mode=ro"
        self._timeout_s = timeout_s

    def validate_schema(self) -> Dataset:
        """Identify the configured database using only schema metadata."""
        with self._snapshot() as connection:
            return identify_dataset(connection)

    def list_plants(
        self, query: PlantQuery, *, allowed_plants: Set[str]
    ) -> DatabasePage[PlantRecord]:
        return self._read(query, allowed_plants, PLANTS, PlantRecord)

    def list_machines(
        self, query: PlantQuery, *, allowed_plants: Set[str]
    ) -> DatabasePage[MachineRecord]:
        return self._read(query, allowed_plants, MACHINES, MachineRecord)

    def equipment_inventory(
        self,
        *,
        allowed_plants: Set[str],
        allowed_machines: Set[str] | None = None,
    ) -> EquipmentInventory:
        """List equipment and observed sensor types within the trusted plant grants."""
        if (context := CURRENT_REQUEST.get()) is not None:
            allowed_plants = allowed_plants & context.allowed_plants
            if context.allowed_machines is not None:
                allowed_machines = (
                    context.allowed_machines
                    if allowed_machines is None
                    else allowed_machines & context.allowed_machines
                )
        with self._snapshot() as connection:
            dataset = identify_dataset(connection)
            self._restrict_reads(connection)
            records: list[MachineRecord] = []
            if allowed_machines is None:
                for plant_id in sorted(allowed_plants):
                    parameters = {
                        "plant_id": plant_id,
                        "fetch_limit": MAX_RESULTS + 1 - len(records),
                    }
                    records.extend(
                        self._fetch(connection, MACHINES, parameters, MachineRecord)
                    )
                    if len(records) > MAX_RESULTS:
                        break
            else:
                for machine_id in sorted(allowed_machines):
                    plant_id = machine_id.split("-", 1)[0]
                    if plant_id in allowed_plants:
                        records.extend(
                            self._fetch(
                                connection,
                                MACHINE_DETAILS,
                                {"plant_id": plant_id, "machine_id": machine_id},
                                MachineRecord,
                            )
                        )
                    if len(records) > MAX_RESULTS:
                        break

            machines = tuple(
                self._catalog_entry(connection, machine)
                for machine in records[:MAX_RESULTS]
            )
            return EquipmentInventory(
                dataset=dataset, machines=machines, truncated=len(records) > MAX_RESULTS
            )

    def read_machine(
        self, plant_id: str, machine_id: str, *, allowed_plants: Set[str]
    ) -> DatabasePage[MachineRecord]:
        self._require_plant(plant_id, allowed_plants, machine_id)
        with self._snapshot() as connection:
            dataset = identify_dataset(connection)
            self._restrict_reads(connection)
            machine = self._find_machine(
                connection, {"plant_id": plant_id, "machine_id": machine_id}
            )
            return DatabasePage[MachineRecord](
                dataset=dataset, records=(machine,), truncated=False
            )

    def read_sensor_readings(
        self, query: SensorQuery, *, allowed_plants: Set[str]
    ) -> DatabasePage[SensorReading]:
        return self._read(query, allowed_plants, SENSOR_READINGS, SensorReading)

    def read_maintenance_logs(
        self,
        query: HistoryQuery,
        *,
        allowed_plants: Set[str],
        newest_first: bool = False,
    ) -> DatabasePage[MaintenanceRecord]:
        sql = NEWEST_MAINTENANCE_LOGS if newest_first else MAINTENANCE_LOGS
        return self._read(query, allowed_plants, sql, MaintenanceRecord)

    def read_incidents(
        self,
        query: HistoryQuery,
        *,
        allowed_plants: Set[str],
        newest_first: bool = False,
    ) -> DatabasePage[IncidentRecord]:
        sql = NEWEST_INCIDENTS if newest_first else INCIDENTS
        return self._read(query, allowed_plants, sql, IncidentRecord)

    def read_work_orders(
        self,
        query: HistoryQuery,
        *,
        allowed_plants: Set[str],
        newest_first: bool = False,
    ) -> DatabasePage[WorkOrderRecord]:
        sql = NEWEST_WORK_ORDERS if newest_first else WORK_ORDERS
        return self._read(query, allowed_plants, sql, WorkOrderRecord)

    def read_window(
        self,
        query: SensorQuery,
        *,
        allowed_plants: Set[str],
        include_operational: bool = False,
    ) -> WindowEvidence:
        """Read complete bounded inputs for statistics from a single database snapshot."""
        self._require_plant(query.plant_id, allowed_plants, query.machine_id)
        parameters = query.model_dump(mode="json", exclude={"limit"})
        parameters["fetch_limit"] = MAX_WINDOW_ROWS + 1
        with self._snapshot() as connection:
            dataset = identify_dataset(connection)
            schedule = sampling_schedule(connection, dataset)
            self._restrict_reads(connection)
            machine = self._find_machine(connection, parameters)
            readings = self._fetch(
                connection, SENSOR_READINGS, parameters, SensorReading
            )
            if not include_operational:
                return WindowEvidence(dataset, machine, readings, schedule)
            incidents = self._fetch(connection, INCIDENTS, parameters, IncidentRecord)
            maintenance = self._fetch(
                connection, MAINTENANCE_LOGS, parameters, MaintenanceRecord
            )
            return WindowEvidence(
                dataset, machine, readings, schedule, incidents, maintenance
            )

    @contextmanager
    def _snapshot(self) -> Iterator[sqlite3.Connection]:
        deadline = monotonic() + self._timeout_s
        if (context := CURRENT_REQUEST.get()) is not None:
            deadline = min(deadline, context.deadline)

        def expired() -> bool:
            return monotonic() >= deadline

        try:
            with closing(sqlite3.connect(self._uri, uri=True, timeout=0)) as connection:
                connection.set_progress_handler(expired, 100)
                connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16_384)
                connection.execute("PRAGMA query_only = ON")
                connection.execute("PRAGMA trusted_schema = OFF")
                connection.execute("BEGIN")
                yield connection
                if expired():
                    raise DatabaseQueryTimeout(
                        "The database query exceeded its time budget."
                    )
        except sqlite3.Error as error:
            if (
                expired()
                or getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT
            ):
                raise DatabaseQueryTimeout(
                    "The database query exceeded its time budget."
                ) from None
            raise DatabaseUnavailable(
                "The configured database could not be read."
            ) from None

    def _read(
        self,
        query: PlantQuery,
        allowed_plants: Set[str],
        sql: str,
        record_type: type[RecordT],
    ) -> DatabasePage[RecordT]:
        self._require_plant(
            query.plant_id, allowed_plants, getattr(query, "machine_id", None)
        )
        parameters = query.model_dump(mode="json", exclude={"limit"})
        parameters["fetch_limit"] = query.limit + 1

        with self._snapshot() as connection:
            dataset = identify_dataset(connection)
            self._restrict_reads(connection)
            records = self._fetch(connection, sql, parameters, record_type)
            return DatabasePage(
                dataset=dataset,
                records=records[: query.limit],
                truncated=len(records) > query.limit,
            )

    @staticmethod
    def _require_plant(
        plant_id: str, allowed_plants: Set[str], machine_id: str | None = None
    ) -> None:
        if plant_id not in allowed_plants:
            raise PermissionError("Database access denied for the requested plant.")
        if (context := CURRENT_REQUEST.get()) is not None:
            require_scope(context, plant_id, machine_id)

    @staticmethod
    def _restrict_reads(connection: sqlite3.Connection) -> None:
        connection.set_authorizer(authorize_read)
        connection.row_factory = sqlite3.Row

    @staticmethod
    def _catalog_entry(
        connection: sqlite3.Connection, machine: MachineRecord
    ) -> EquipmentCatalogEntry:
        types = connection.execute(
            CATALOG_SENSORS,
            {"plant_id": machine.plant_id, "machine_id": machine.machine_id},
        )
        sensors = tuple(
            CatalogSensor(metric=metric, unit=unit)
            for metric, unit in types
            if METRIC_UNITS.get(metric) == unit
        )
        return EquipmentCatalogEntry(
            machine_id=machine.machine_id,
            plant_id=machine.plant_id,
            type_id=machine.type_id,
            equipment_name=machine.equipment_name,
            line_number=machine.line_number,
            sensor_types=sensors,
        )

    def _find_machine(
        self, connection: sqlite3.Connection, parameters: dict[str, object]
    ) -> MachineRecord:
        machines = self._fetch(connection, MACHINE_DETAILS, parameters, MachineRecord)
        if not machines:
            raise MachineNotFound(
                "No machine matches the requested plant and identifier."
            )
        return machines[0]

    @staticmethod
    def _fetch(
        connection: sqlite3.Connection,
        sql: str,
        parameters: dict[str, object],
        record_type: type[RecordT],
    ) -> tuple[RecordT, ...]:
        rows = connection.execute(sql, parameters).fetchall()
        if len(rows) > MAX_WINDOW_ROWS:
            raise WindowTooDense("Use a smaller time window for this machine.")
        try:
            return tuple(record_type.model_validate(dict(row)) for row in rows)
        except ValidationError:
            raise DatabaseUnavailable(
                "A database record does not match the expected contract."
            ) from None
