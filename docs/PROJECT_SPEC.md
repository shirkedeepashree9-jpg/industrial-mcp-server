# Project specification

## Purpose

Nova DataBridge is Project 4 of an AI engineering portfolio for the fictional Nova Manufacturing. It turns industrial evidence into discoverable, typed MCP capabilities. A client should be able to query maintenance and incident history, retrieve technical references with provenance, and read sensor observations using standard MCP messages. The project is designed for local evaluation with synthetic data and zero paid API usage.

The portfolio question is whether one MCP interface can serve independent clients while preserving access boundaries and source provenance across three data types. The finished project will demonstrate this with protocol conformance checks, negative authorization tests, reproducible datasets, and measured latency under controlled load.

## Capability contract

| Kind | Name or URI | Contract | Status |
| --- | --- | --- | --- |
| Tool | `query_operational_data` | Reads machine details, maintenance, incidents, or work orders through predefined queries with stable source IDs. | Implemented |
| Tool | `search_documents` | Retrieves ranked source excerpts with document and artifact IDs, revisions, and pages from the selected backend. | Implemented |
| Tool | `get_sensor_data` | Reads bounded observations and calculates statistics and coverage over the selected machine, sensor, and time window. | Implemented |
| Tool | `generate_quality_report` | Summarizes observed quality scores, incidents, and maintenance with provenance and unavailable metrics. | Implemented |
| Resource | `nova://database/schema` | Approved SQLite tables, column types, and predefined query types. | Implemented |
| Resource | `nova://equipment/catalog` | Plant-scoped equipment inventory and observed sensor types with units. | Implemented |
| Resource | `nova://documents/catalog` | Authorized synthetic document metadata, revisions, and source availability. | Implemented |
| Prompt | `root_cause_analysis` | Takes a machine ID and synthetic incident description and guides a structured investigation with evidence, hypotheses, and gaps. | Implemented |
| Prompt | `data_quality_investigation` | Takes a fictional plant, time range, and quality issue and guides schema inspection, data checks, and simulated follow-up. | Implemented |

The two prompts assemble reusable messages for clients. They require no model invocation by DataBridge. Prompt output and evidence remain informational because the dataset is fictional.

## Acceptance criteria

| Area | Phase 1 | Portfolio completion |
| --- | --- | --- |
| Interface | One discoverable health tool with a structured result and rejected malformed inputs. | Four tools, three resources, two prompts, and stable validated contracts. |
| Interoperability | Python smoke client and MCP Inspector can call the tool over stdio and Streamable HTTP. | Both clients exercise authorized tool, resource, and prompt operations. |
| Data | Health result runs independently of other projects. | Seeded SQLite data, synthetic technical documents, and reproducible sensor series. Optional licensed sibling imports retain provenance. |
| Access controls | Loopback HTTP with SDK Host and Origin checks and a body cap. | Authenticated identities, role-based authorization, read-only SQL with parameter binding and allowlists, audit logging, rate limits, and execution deadlines. |
| Verification | Pytest integration and starter transport security tests, locked dependencies, local Docker and CI definitions. | Full security and integration suite, containerized operation, and repeatable benchmark evidence. |

The current implementation targets development machines. It supports a deterministic standalone fixture and read-only compatibility with the AgentOps industrial SQLite profile. The four tools, three resources, and two prompts are available over both local transports. Enterprise network deployment remains planned. [Database contract](DATA_DICTIONARY.md) · [Tools](TOOLS.md) · [Resources](RESOURCES.md) · [Prompts](PROMPTS.md)
