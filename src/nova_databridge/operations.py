"""Operational lookups and full-window statistics over synthetic records."""

from collections import Counter
from collections.abc import Iterable, Set
from statistics import mean

from nova_databridge.contracts import (
    CategoryCount,
    EvidenceReference,
    IncidentSummary,
    MachineDetailsRequest,
    MaintenanceSummary,
    MeasurementSummary,
    OperationalData,
    OperationalRequest,
    QualityData,
    SampleCoverage,
    SensorData,
    SensorRequest,
    WindowRequest,
)
from nova_databridge.database.models import (
    METRIC_UNITS,
    HistoryQuery,
    Metric,
    SensorQuery,
)
from nova_databridge.database.repository import DatabaseAdapter, WindowEvidence


def query_operational_data(
    database: DatabaseAdapter,
    request: OperationalRequest,
    allowed_plants: Set[str],
) -> OperationalData:
    machine = database.read_machine(
        request.plant_id, request.machine_id, allowed_plants=allowed_plants
    )
    if isinstance(request, MachineDetailsRequest):
        return OperationalData(
            dataset=machine.dataset,
            query_type=request.query_type,
            records=machine.records,
            truncated=False,
        )

    query = HistoryQuery(
        plant_id=request.plant_id,
        machine_id=request.machine_id,
        start=request.start,
        end=request.end,
        limit=request.limit,
    )
    readers = {
        "maintenance_history": database.read_maintenance_logs,
        "incident_history": database.read_incidents,
        "work_order_history": database.read_work_orders,
    }
    page = readers[request.query_type](
        query, allowed_plants=allowed_plants, newest_first=request.newest_first
    )
    return OperationalData(
        dataset=page.dataset,
        query_type=request.query_type,
        records=page.records,
        truncated=page.truncated,
    )


def sample_coverage(window: WindowEvidence, request: WindowRequest) -> SampleCoverage:
    schedule = window.schedule
    if schedule is None:
        return SampleCoverage(
            status="schedule_unavailable",
            expected_count=None,
            observed_expected_count=None,
            missing_count=None,
            missing_timestamps=(),
            missing_timestamps_truncated=False,
            off_schedule_count=None,
        )

    schedule_end = schedule.start + schedule.frames * schedule.cadence
    if request.end <= schedule.start or request.start >= schedule_end:
        status = "outside_schedule"
    elif request.start < schedule.start or request.end > schedule_end:
        status = "partial_schedule_overlap"
    else:
        status = "scheduled"
    slots = (schedule.start + i * schedule.cadence for i in range(schedule.frames))
    expected = {slot for slot in slots if request.start <= slot < request.end}
    observed = {reading.observed_at for reading in window.readings}
    missing = sorted(expected - observed)
    return SampleCoverage(
        status=status,
        expected_count=len(expected),
        observed_expected_count=len(observed & expected),
        missing_count=len(missing),
        missing_timestamps=tuple(missing[:20]),
        missing_timestamps_truncated=len(missing) > 20,
        off_schedule_count=len(observed - expected),
    )


def summarize(
    window: WindowEvidence, request: WindowRequest, metric: Metric
) -> MeasurementSummary:
    values = [reading.value for reading in window.readings]
    return MeasurementSummary(
        unit=METRIC_UNITS[metric],
        count=len(values),
        minimum=min(values, default=None),
        maximum=max(values, default=None),
        mean=mean(values) if values else None,
        coverage=sample_coverage(window, request),
    )


def get_sensor_data(
    database: DatabaseAdapter, request: SensorRequest, allowed_plants: Set[str]
) -> SensorData:
    query = SensorQuery(
        plant_id=request.plant_id,
        machine_id=request.machine_id,
        start=request.start,
        end=request.end,
        metric=request.sensor_type,
    )
    window = database.read_window(query, allowed_plants=allowed_plants)
    return SensorData(
        dataset=window.dataset,
        machine_id=window.machine.machine_id,
        sensor_type=request.sensor_type,
        start=request.start,
        end=request.end,
        readings=window.readings[: request.limit],
        truncated=len(window.readings) > request.limit,
        summary=summarize(window, request, request.sensor_type),
    )


def count_categories(values: Iterable[str]) -> tuple[tuple[CategoryCount, ...], int]:
    counts = sorted(Counter(values).items(), key=lambda pair: (-pair[1], pair[0]))
    return (
        tuple(
            CategoryCount(category=category, count=count)
            for category, count in counts[:10]
        ),
        sum(count for _, count in counts[10:]),
    )


def generate_quality_report(
    database: DatabaseAdapter, request: WindowRequest, allowed_plants: Set[str]
) -> QualityData:
    query = SensorQuery(
        plant_id=request.plant_id,
        machine_id=request.machine_id,
        start=request.start,
        end=request.end,
        metric="quality_score",
    )
    window = database.read_window(
        query, allowed_plants=allowed_plants, include_operational=True
    )
    activities, other_activities = count_categories(
        record.activity for record in window.maintenance
    )
    outcomes, other_outcomes = count_categories(
        record.outcome for record in window.maintenance if record.outcome is not None
    )
    missing_fault = sum(record.fault_code is None for record in window.incidents)
    evidence = tuple(
        EvidenceReference(
            table=table, source_id=record.source_id, observed_at=record.observed_at
        )
        for table, records in (
            ("sensor_readings", window.readings),
            ("incident_records", window.incidents),
            ("maintenance_logs", window.maintenance),
        )
        for record in records[:5]
    )
    return QualityData(
        dataset=window.dataset,
        machine_id=window.machine.machine_id,
        start=request.start,
        end=request.end,
        quality_score=summarize(window, request, "quality_score"),
        incidents=IncidentSummary(
            count=len(window.incidents),
            with_fault_code=len(window.incidents) - missing_fault,
            missing_fault_code=missing_fault,
            missing_disposition=sum(
                record.disposition is None for record in window.incidents
            ),
        ),
        maintenance=MaintenanceSummary(
            count=len(window.maintenance),
            missing_outcome=sum(
                record.outcome is None for record in window.maintenance
            ),
            missing_inspection_note=sum(
                record.inspection_note is None for record in window.maintenance
            ),
            by_activity=activities,
            by_outcome=outcomes,
            other_activity_records=other_activities,
            other_outcome_records=other_outcomes,
        ),
        unavailable_metrics=("pass_rate", "defect_rate", "production_yield"),
        evidence=evidence,
    )
