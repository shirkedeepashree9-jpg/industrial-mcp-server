CREATE TABLE dataset_metadata (
    key TEXT PRIMARY KEY NOT NULL,
    value TEXT NOT NULL
) STRICT;

CREATE TABLE plants (
    plant_id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL
) STRICT;

CREATE TABLE equipment_types (
    type_id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL
) STRICT;

CREATE TABLE machine_instances (
    machine_id TEXT PRIMARY KEY NOT NULL,
    plant_id TEXT NOT NULL REFERENCES plants(plant_id),
    type_id TEXT NOT NULL REFERENCES equipment_types(type_id),
    line_number INTEGER NOT NULL CHECK (line_number > 0),
    UNIQUE (plant_id, line_number)
) STRICT;

CREATE TABLE measurement_types (
    metric TEXT PRIMARY KEY NOT NULL,
    unit TEXT NOT NULL
) STRICT;

CREATE TABLE sensor_readings (
    machine_id TEXT NOT NULL REFERENCES machine_instances(machine_id),
    observed_at TEXT NOT NULL,
    metric TEXT NOT NULL REFERENCES measurement_types(metric),
    value REAL NOT NULL CHECK (value >= 0),
    PRIMARY KEY (machine_id, observed_at, metric)
) STRICT;

CREATE TABLE maintenance_logs (
    log_id TEXT PRIMARY KEY NOT NULL,
    machine_id TEXT NOT NULL REFERENCES machine_instances(machine_id),
    logged_at TEXT NOT NULL,
    activity TEXT NOT NULL,
    outcome TEXT,
    inspection_note TEXT,
    source_artifact_id TEXT
) STRICT;

CREATE TABLE incident_records (
    incident_id TEXT PRIMARY KEY NOT NULL,
    machine_id TEXT NOT NULL REFERENCES machine_instances(machine_id),
    reported_at TEXT NOT NULL,
    fault_code TEXT,
    observation TEXT NOT NULL,
    disposition TEXT,
    source_artifact_id TEXT,
    UNIQUE (incident_id, machine_id)
) STRICT;

CREATE TABLE historical_work_orders (
    work_order_id TEXT PRIMARY KEY NOT NULL,
    machine_id TEXT NOT NULL REFERENCES machine_instances(machine_id),
    incident_id TEXT,
    opened_at TEXT NOT NULL,
    closed_at TEXT NOT NULL CHECK (closed_at >= opened_at),
    summary TEXT NOT NULL,
    FOREIGN KEY (incident_id, machine_id) REFERENCES incident_records(incident_id, machine_id)
) STRICT;

CREATE INDEX maintenance_machine_time ON maintenance_logs(machine_id, logged_at, log_id);
CREATE INDEX incident_machine_time ON incident_records(machine_id, reported_at, incident_id);
CREATE INDEX work_order_machine_time ON historical_work_orders(machine_id, opened_at, work_order_id);
