"""Generate a reproducible fictional DataBridge SQLite dataset."""

import argparse
import json
import random
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from nova_databridge.database.models import METRIC_UNITS
from nova_databridge.database.schema import (
    DEFAULT_DATABASE_PATH,
    READ_COLUMNS,
    SCHEMA_VERSION,
    STANDALONE_APPLICATION_ID,
)


SEED = 41027
START = datetime(2025, 8, 1, tzinfo=UTC)
END = START + timedelta(days=7)
CADENCE = timedelta(hours=8)
PLANTS = (("AUR", "Aurora Reach"), ("BRI", "Briar Hollow"), ("CIR", "Cirrus Vale"))
# Fictional identifiers and names from the MIT-licensed Nova DocIntel catalog.
EQUIPMENT = (
    ("NVM-101", "Lumen Axial Sorter"),
    ("NVM-102", "Kestrel Seal Verifier"),
    ("NVM-103", "Morrow Index Carousel"),
    ("NVM-104", "Vesper Ribbon Mapper"),
    ("NVM-105", "Sable Gauge Array"),
    ("NVM-106", "Juniper Transfer Cell"),
)
BASELINES = {
    "temperature": 31.0,
    "vibration": 1.5,
    "pressure": 95.0,
    "quality_score": 88.0,
}


def timestamp(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def readings(
    machines: list[tuple[str, str, str, int]],
) -> Iterator[tuple[str, str, str, float]]:
    rng = random.Random(SEED)
    for machine_number, (machine_id, _, _, _) in enumerate(machines, start=1):
        for frame in range((END - START) // CADENCE):
            observed_at = timestamp(START + frame * CADENCE)
            for metric in METRIC_UNITS:
                if metric == "operating_hours":
                    value = float(50 * machine_number + frame * 3)
                else:
                    value = round(BASELINES[metric] * (0.95 + rng.random() / 10), 2)
                yield machine_id, observed_at, metric, value


def populate(connection: sqlite3.Connection) -> None:
    metadata = {
        "dataset": "databridge-standalone",
        "classification": "Fictional synthetic data",
        "seed": str(SEED),
        "start_utc": timestamp(START),
        "end_exclusive_utc": timestamp(END),
        "cadence_hours": str(CADENCE // timedelta(hours=1)),
        "catalog_attribution": "Nova DocIntel contributors, corpus 1.0.0 (MIT)",
        "compatibility_reference": "Snap AgentOps db60d6a8e99b3122ebfecf10ae6797d75906df04",
    }
    machines = [
        (f"{plant_id}-{type_id}-01", plant_id, type_id, line_number)
        for plant_id, _ in PLANTS
        for line_number, (type_id, _) in enumerate(EQUIPMENT, start=7)
    ]
    connection.executemany(
        "INSERT INTO dataset_metadata VALUES (?, ?)", metadata.items()
    )
    connection.executemany("INSERT INTO plants VALUES (?, ?)", PLANTS)
    connection.executemany("INSERT INTO equipment_types VALUES (?, ?)", EQUIPMENT)
    connection.executemany(
        "INSERT INTO machine_instances VALUES (?, ?, ?, ?)", machines
    )
    connection.executemany(
        "INSERT INTO measurement_types VALUES (?, ?)", METRIC_UNITS.items()
    )
    connection.executemany(
        "INSERT INTO sensor_readings VALUES (?, ?, ?, ?)", readings(machines)
    )

    for number, (machine_id, _, _, _) in enumerate(machines, start=1):
        suffix = f"DB-{number:04d}"
        incident_id = f"INC-{suffix}"
        event = START + timedelta(days=(number - 1) % 7, hours=8)
        connection.executemany(
            "INSERT INTO maintenance_logs VALUES (?, ?, ?, ?, ?, NULL, NULL)",
            (
                (
                    f"MNT-{suffix}-A",
                    machine_id,
                    timestamp(event - CADENCE),
                    "Fixture inspection",
                    "Logged",
                ),
                (
                    f"MNT-{suffix}-B",
                    machine_id,
                    timestamp(event + CADENCE),
                    "Simulator replay",
                    "Logged",
                ),
            ),
        )
        connection.execute(
            "INSERT INTO incident_records VALUES (?, ?, ?, NULL, ?, NULL, NULL)",
            (
                incident_id,
                machine_id,
                timestamp(event),
                "The simulator recorded an unexpected status transition.",
            ),
        )
        connection.execute(
            "INSERT INTO historical_work_orders VALUES (?, ?, ?, ?, ?, ?)",
            (
                f"WO-{suffix}",
                machine_id,
                incident_id,
                timestamp(event + timedelta(hours=1)),
                timestamp(event + timedelta(hours=4)),
                "Reviewed the simulated transition in the training ledger.",
            ),
        )


def generate_database(destination: Path) -> dict[str, int]:
    """Publish a complete fixture without overwriting an existing file."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(destination)

    schema = files(__package__).joinpath("standalone.sql").read_text(encoding="utf-8")
    with TemporaryDirectory(
        prefix=".databridge-seed-", dir=destination.parent
    ) as temp_dir:
        staged = Path(temp_dir) / "industrial.sqlite3"
        with closing(sqlite3.connect(staged)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(f"PRAGMA application_id = {STANDALONE_APPLICATION_ID}")
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.executescript(schema)
            populate(connection)
            if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RuntimeError(
                    "The generated database failed its SQLite integrity check."
                )
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise RuntimeError(
                    "The generated database contains invalid foreign keys."
                )
            counts = {
                table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in READ_COLUMNS
            }
        destination.hardlink_to(staged)
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_DATABASE_PATH)
    args = parser.parse_args()
    try:
        counts = generate_database(args.output)
    except FileExistsError:
        parser.exit(
            1,
            f"Destination already exists: {args.output}. Choose a new --output path.\n",
        )
    print(json.dumps({"database": str(args.output), "record_counts": counts}, indent=2))


if __name__ == "__main__":
    main()
