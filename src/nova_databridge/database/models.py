"""Validated inputs and records for the SQLite adapter."""

from datetime import UTC, datetime, timedelta
import re
from typing import Annotated, Generic, Literal, Self, TypeVar

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SerializeAsAny,
    field_validator,
    model_validator,
)


MAX_RESULTS = 100

Dataset = Literal["agentops-industrial", "databridge-standalone"]
Metric = Literal[
    "temperature", "vibration", "pressure", "operating_hours", "quality_score"
]
METRIC_UNITS: dict[Metric, str] = {
    "temperature": "degC",
    "vibration": "mm/s",
    "pressure": "kPa",
    "operating_hours": "h",
    "quality_score": "points",
}
PlantId = Annotated[str, Field(strict=True, pattern=r"^[A-Z]{3}$")]
MachineId = Annotated[
    str, Field(strict=True, pattern=r"^[A-Z]{3}-NVM-[0-9]{3}-[0-9]{2}$")
]
RecordId = Annotated[str, Field(strict=True, min_length=1, max_length=128)]
RecordText = Annotated[str, Field(strict=True, max_length=1024)]
UTC_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def require_stored_timestamp(value: object) -> str:
    if not isinstance(value, str) or not UTC_TIMESTAMP.fullmatch(value):
        raise ValueError("Stored timestamps must use whole-second UTC text.")
    return value


StoredTimestamp = Annotated[AwareDatetime, BeforeValidator(require_stored_timestamp)]


def require_datetime_input(value: object) -> str | datetime:
    if isinstance(value, datetime) or (isinstance(value, str) and "T" in value):
        return value
    raise ValueError("Provide an ISO 8601 timestamp with a timezone.")


InputTimestamp = Annotated[AwareDatetime, BeforeValidator(require_datetime_input)]


class PlantQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    plant_id: PlantId
    limit: int = Field(default=50, strict=True, ge=1, le=MAX_RESULTS)


class TimeWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    start: InputTimestamp
    end: InputTimestamp

    @field_validator("start", "end")
    @classmethod
    def normalize_timestamp(cls, value: datetime) -> datetime:
        if value.microsecond:
            raise ValueError("Use whole-second timestamps.")
        try:
            return value.astimezone(UTC)
        except OverflowError as error:
            raise ValueError("Timestamp is outside the UTC range.") from error

    @model_validator(mode="after")
    def check_window(self) -> Self:
        if not timedelta(0) < self.end - self.start <= timedelta(days=200):
            raise ValueError("Use a nonempty window of at most 200 days.")
        return self


class HistoryQuery(PlantQuery, TimeWindow):
    machine_id: MachineId


class SensorQuery(HistoryQuery):
    metric: Metric


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: RecordId
    plant_id: PlantId


class PlantRecord(Record):
    name: RecordText
    observed_at: None = None


class MachineRecord(Record):
    machine_id: MachineId
    type_id: RecordId
    equipment_name: RecordText
    line_number: int = Field(strict=True, gt=0)
    observed_at: None = None


class CatalogSensor(BaseModel):
    metric: Metric
    unit: str


class EquipmentCatalogEntry(BaseModel):
    machine_id: MachineId
    plant_id: PlantId
    type_id: RecordId
    equipment_name: RecordText
    line_number: int
    sensor_types: tuple[CatalogSensor, ...] = Field(max_length=len(METRIC_UNITS))


class EquipmentInventory(BaseModel):
    dataset: Dataset
    machines: tuple[EquipmentCatalogEntry, ...] = Field(max_length=MAX_RESULTS)
    truncated: bool


class EventRecord(Record):
    machine_id: MachineId
    observed_at: StoredTimestamp


class SensorReading(EventRecord):
    metric: Metric
    unit: RecordId
    value: float = Field(ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def check_unit(self) -> Self:
        if self.unit != METRIC_UNITS[self.metric]:
            raise ValueError("The stored unit differs from the metric's expected unit.")
        return self


class MaintenanceRecord(EventRecord):
    activity: RecordText
    outcome: RecordText | None
    inspection_note: RecordText | None
    source_artifact_id: RecordId | None


class IncidentRecord(EventRecord):
    fault_code: RecordId | None
    observation: RecordText
    disposition: RecordText | None
    source_artifact_id: RecordId | None


class WorkOrderRecord(EventRecord):
    incident_id: RecordId | None
    closed_at: StoredTimestamp
    summary: RecordText


RecordT = TypeVar("RecordT", bound=Record)


class DatabasePage(BaseModel, Generic[RecordT]):
    dataset: Dataset
    records: tuple[SerializeAsAny[RecordT], ...] = Field(max_length=MAX_RESULTS)
    truncated: bool
