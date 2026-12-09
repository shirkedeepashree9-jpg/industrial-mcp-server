"""Versioned JSON resources for the approved operational catalogs."""

import asyncio
from typing import Literal

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel

from nova_databridge.contracts import OPERATIONAL_QUERY_TYPES
from nova_databridge.database.models import Dataset, EquipmentInventory
from nova_databridge.database.repository import DatabaseAdapter
from nova_databridge.database.schema import DATASETS, PRIMARY_KEYS, READ_COLUMNS
from nova_databridge.documents import DocumentBackend
from nova_databridge.security import current_request


DATABASE_SCHEMA_URI = "nova://database/schema"
EQUIPMENT_CATALOG_URI = "nova://equipment/catalog"
DOCUMENT_CATALOG_URI = "nova://documents/catalog"

TABLE_DESCRIPTIONS = {
    "plants": "Fictional plant identifiers and names.",
    "equipment_types": "Equipment type identifiers and names used in the inventory.",
    "machine_instances": "Plant-qualified machines, equipment types, and line numbers.",
    "measurement_types": "Sensor metric names and units.",
    "sensor_readings": "Recorded sensor samples by machine, UTC timestamp, and metric.",
    "maintenance_logs": "Maintenance activities, outcomes, and optional source references.",
    "incident_records": "Incident observations, optional fault codes, dispositions, and source references.",
    "historical_work_orders": "Historical work orders, incident links, and opening and closing times.",
}
DATABASE_VERSIONS = {dataset: version for (_, version), dataset in DATASETS.items()}


class ApprovedTable(BaseModel):
    name: str
    description: str
    allowed_columns: dict[str, str]
    primary_key: tuple[str, ...]


class ApprovedSchema(BaseModel):
    schema_version: Literal[1] = 1
    synthetic: Literal[True] = True
    dataset: Dataset
    database_schema_version: int
    tables: tuple[ApprovedTable, ...]
    supported_query_types: tuple[str, ...] = OPERATIONAL_QUERY_TYPES


class EquipmentCatalog(EquipmentInventory):
    schema_version: Literal[1] = 1
    synthetic: Literal[True] = True
    database_schema_version: int


def register_resources(
    server: FastMCP[None],
    database: DatabaseAdapter,
    documents: DocumentBackend,
) -> None:
    @server.resource(
        DATABASE_SCHEMA_URI,
        name="operational_database_schema",
        mime_type="application/json",
    )
    async def database_schema() -> str:
        """List approved SQLite tables, columns, and predefined operational query types."""
        dataset = await asyncio.to_thread(database.validate_schema)
        tables = tuple(
            ApprovedTable(
                name=name,
                description=TABLE_DESCRIPTIONS[name],
                allowed_columns=columns,
                primary_key=PRIMARY_KEYS[name],
            )
            for name, columns in READ_COLUMNS.items()
        )
        return ApprovedSchema(
            dataset=dataset,
            database_schema_version=DATABASE_VERSIONS[dataset],
            tables=tables,
        ).model_dump_json()

    @server.resource(
        EQUIPMENT_CATALOG_URI, name="equipment_catalog", mime_type="application/json"
    )
    async def equipment_catalog() -> str:
        """List authorized fictional plant machines, equipment types, and observed sensor types."""
        context = current_request()
        inventory = await asyncio.to_thread(
            database.equipment_inventory,
            allowed_plants=context.allowed_plants,
            allowed_machines=context.allowed_machines,
        )
        return EquipmentCatalog(
            **inventory.model_dump(),
            database_schema_version=DATABASE_VERSIONS[inventory.dataset],
        ).model_dump_json()

    @server.resource(
        DOCUMENT_CATALOG_URI,
        name="synthetic_document_catalog",
        mime_type="application/json",
    )
    async def documents_catalog() -> str:
        """List authorized synthetic document versions, categories, and source availability."""
        return (await documents.catalog()).model_dump_json()
