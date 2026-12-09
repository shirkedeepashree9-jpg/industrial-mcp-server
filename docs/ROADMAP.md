# Roadmap

| Phase | Deliverables | Evidence for completion |
| --- | --- | --- |
| 1. Protocol scaffold | Python 3.11 packaging, locked dependencies, `health_check`, two local transports, smoke client, Dockerfile, and test workflow. | Validate schemas and input errors over both transports. Use MCP Inspector to discover and call the tool. |
| 2. Synthetic evidence | The standalone seed, SQLite and DocIntel adapters, standalone document fixtures, four MCP tools, three MCP resources, and two investigation prompts are implemented. | Check scoped discovery and retrieval across both transports, citations, full-window summaries, and standalone execution. [Tool evidence](TOOLS.md) · [Resource evidence](RESOURCES.md) · [Prompt evidence](PROMPTS.md) |
| 3. Security | Local authentication, centralized role and scope checks, correlation IDs, redacted request logging, ingress limits, and bounded execution are implemented. | Test access decisions, injection-shaped inputs, payload sizes, rate limits, concurrency, timeout behavior, and redaction. [Threat model](SECURITY.md) |
| 4. Evaluation and packaging | The local harness runs 100 labelled scenarios and a paired 1,000-request benchmark. The server image, loopback Compose stack, CI gates, and publication checklist are prepared. The container runtime smoke awaits a Docker host. | Reproduce the evaluation and workload with the [benchmark guide](BENCHMARKING.md). Follow the [release checklist](RELEASE_CHECKLIST.md) for deployment verification. |

## Benchmark protocol

Pin the source revision, Python and SDK versions, dataset seed, row counts, and fixture checksum. Record OS, CPU, memory, transport, query mix, concurrency, and client/server settings. The current benchmark covers indexed time windows, document searches, and quality reports. It records startup separately from tool-call time and uses a fixed warm-up and request allocation at each concurrency level.

Collect raw timings and operation outcomes over a monotonic clock. Report p50, p95, and p99 latency for successful requests, throughput, counts, timeout rates, and error rates. Keep errors visible in the report and distinguish client and server failures where possible. Record whether caches were warm and whether rate limits were enabled. A useful comparison isolates one variable per run, such as transport or authorization checks. Phase 1 records functional test results only.
