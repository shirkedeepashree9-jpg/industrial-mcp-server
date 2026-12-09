# Operational data dictionary

Both profiles represent fictional Nova Manufacturing. The adapter returns the source profile, source record IDs, and event timestamps so callers can retain provenance across the two datasets.

## Verified layouts and counts

The upstream reference is Snap AgentOps revision `db60d6a8e99b3122ebfecf10ae6797d75906df04`. DataBridge checked the public schema, generator, and data dictionary against that checkout and ran the generator against a fresh output path. The row counts below come from that database and a generated DataBridge fixture. [AgentOps schema](https://github.com/shirkedeepashree9-jpg/Snap-agentops/blob/db60d6a8e99b3122ebfecf10ae6797d75906df04/sql/industrial_schema.sql), [generator](https://github.com/shirkedeepashree9-jpg/Snap-agentops/blob/db60d6a8e99b3122ebfecf10ae6797d75906df04/scripts/seed_industrial.py), [data dictionary](https://github.com/shirkedeepashree9-jpg/Snap-agentops/blob/db60d6a8e99b3122ebfecf10ae6797d75906df04/docs/DATA_DICTIONARY.md)

| Approved dataset | Physical SQLite table | AgentOps rows | Standalone rows |
| --- | --- | ---: | ---: |
| Plants | `plants` | 3 | 3 |
| Machines | `machine_instances` | 18 | 18 |
| Sensor readings | `sensor_readings` | 50,024 | 1,890 |
| Maintenance logs | `maintenance_logs` | 300 | 36 |
| Incidents | `incident_records` | 150 | 18 |
| Work orders | `historical_work_orders` | 100 | 18 |

| Auxiliary table | AgentOps rows | Standalone rows | Adapter use |
| --- | ---: | ---: | --- |
| `equipment_types` | 6 | 6 | Join for machine type name |
| `measurement_types` | 5 | 5 | Join for sensor unit |
| `dataset_metadata` | 10 | 8 | Offline provenance |
| `equipment_specifications` | 12 | — | AgentOps catalog |
| `fault_codes` | 12 | — | AgentOps catalog |
| `maintenance_intervals` | 12 | — | AgentOps catalog |
| `maintenance_revisions` | 2 | — | AgentOps catalog |

AgentOps' `industrial.sqlite3` has `application_id=1313818177` and `user_version=1`. Its separate `agentops.sqlite3` investigation-state database has `application_id=0`, `user_version=0`, and an `investigations` table. DataBridge rejects that profile. DataBridge standalone has `application_id=0x4E444231` and `user_version=1`. Reads verify the profile, required `STRICT` tables, projected column types, and primary keys. Compatible extra columns are excluded from projections. The adapter requires SQLite 3.37 or newer.

The three machine-scoped history tables use different physical timestamp column names. Sensor readings use a composite key and carry their units in a lookup table. The actual AgentOps temperature unit is `degC`, displayed as °C in its prose documentation. The adapter returns `degC` as stored. AgentOps' declared interval ends on `2025-08-01T00:00:00Z`, exclusive, and the last generated sensor frame is `2025-07-19T00:00:00Z`. An absent reading has no row.

## Structured records

| Python operation | `source_id` | `observed_at` | Additional fields |
| --- | --- | --- | --- |
| `list_plants` | `plant_id` | `null` | `name` |
| `list_machines` | `machine_id` | `null` | `machine_id`, `type_id`, `equipment_name`, `line_number` |
| `read_sensor_readings` | `machine_id/observed_at/metric` | `sensor_readings.observed_at` | `machine_id`, `metric`, `unit`, `value` |
| `read_maintenance_logs` | `log_id` | `logged_at` | `machine_id`, `activity`, `outcome`, `inspection_note`, `source_artifact_id` |
| `read_incidents` | `incident_id` | `reported_at` | `machine_id`, `fault_code`, `observation`, `disposition`, `source_artifact_id` |
| `read_work_orders` | `work_order_id` | `opened_at` | `machine_id`, `incident_id`, `closed_at`, `summary` |

Each record includes `plant_id`. The two catalogs have no source observation timestamp. An event timestamp is serialized as whole-second UTC text. Optional operational fields preserve SQLite `NULL`. Record identity is the source profile, logical dataset, and `source_id` together, since catalog IDs are shared across fixtures.

Catalog reads use `PlantQuery` for a single authorized plant. History reads use `HistoryQuery` for a machine and an inclusive-start, exclusive-end window of up to 200 days. `SensorQuery` also requires a metric. The supported metric and unit pairs are `temperature`/`degC`, `vibration`/`mm/s`, `pressure`/`kPa`, `operating_hours`/`h`, and `quality_score`/`points`. The adapter normalizes timezone-aware input bounds to UTC. Catalog rows sort by ID. History rows sort by timestamp and then source ID.

Every operation returns a page with `dataset`, `records`, and `truncated`. The default limit is 50 rows and the maximum is 100. An extra row determines the truncation flag. The SQLite length limit is 16 KiB per value or encoded row, and output IDs and text have field limits. The default query budget is one second, configurable in Python up to ten seconds. A SQLite progress callback interrupts expired work and a final check covers short queries. SQLite lock contention fails immediately. Missing files and unreadable or invalid record data produce database errors without including stored values.

The adapter exposes recorded observations and operational fields. It has no queries for AgentOps evaluation cases, ground-truth labels, or the investigation-state store. App code supplies trusted plant grants separately from user query values. [Security model](SECURITY.md)

## Generate and verify the standalone fixture

```sh
uv run --locked python -m nova_databridge.database.seed --output data/local/industrial.sqlite3
uv run --locked pytest
```

Use a fresh destination for each rebuild. The generator creates and checks the database in a staging directory on the same filesystem and publishes it only after successful integrity and foreign-key checks. The adapter defaults to `data/local/industrial.sqlite3`. Set `NOVA_DATABASE_PATH` or pass a `path` to `DatabaseAdapter` to select a different local file. An explicit path takes precedence.

The seed is `41027`. The standalone interval is `2025-08-01T00:00:00Z` through `2025-08-08T00:00:00Z` exclusive, with 21 frames at eight-hour cadence. Three plants (`AUR`, `BRI`, `CIR`) each have the six types `NVM-101` through `NVM-106` and use the same machine ID convention as AgentOps, such as `AUR-NVM-101-01`. The fixture reuses the fictional equipment names from the MIT-licensed Nova DocIntel corpus 1.0.0 snapshot. DataBridge generates its own readings, observations, and work-order text. Dataset metadata records the seed, interval, and catalog attribution. [Upstream catalog](https://github.com/shirkedeepashree9-jpg/Snap-agentops/blob/db60d6a8e99b3122ebfecf10ae6797d75906df04/fixtures/docintel_equipment.json), [retained license](../src/nova_databridge/database/DOCINTEL_LICENSE.txt)

The AgentOps generator uses seed `241106`. The generated database records DocIntel corpus version `1.0.0` and the registry and catalog snapshot SHA-256 digests in `dataset_metadata`. The benchmark evaluation registry is external to this database. [AgentOps provenance and evaluation](https://github.com/shirkedeepashree9-jpg/Snap-agentops/blob/db60d6a8e99b3122ebfecf10ae6797d75906df04/docs/DATA_DICTIONARY.md)

## Verify against the AgentOps generator

With a checkout at the pinned AgentOps revision, run the following from the DataBridge repository root. The regular test suite uses the standalone fixture. The environment variable enables an extra test that checks all six adapter reads against the pinned upstream generator output.

```sh
agentops_root=/path/to/Snap-agentops
agentops_fixture_dir=$(mktemp -d)
(cd "$agentops_root" && python3.11 scripts/seed_industrial.py --output "$agentops_fixture_dir/industrial.sqlite3")
NOVA_TEST_AGENTOPS_DB="$agentops_fixture_dir/industrial.sqlite3" uv run --locked pytest
```
