# Evaluation and performance benchmarking

The two runners answer different questions. The evaluation checks expected behaviour, including intentional rejections and failure recovery. The performance runner uses valid inputs to compare equivalent direct service calls and calls through MCP.

## Run the evaluation

```sh
uv sync --locked --python 3.11
uv run --locked python -m benchmarks.evaluate --output benchmarks/results/local-evaluation
```

[The frozen scenario manifest](../benchmarks/scenarios.json) contains 30 functional cases, 15 invalid-input cases, 20 authorization cases, 15 database and input-security cases, 10 transport cases, and 10 dependency and recovery cases. Each specifies a trusted profile, action, input, expected status, response schema, authorization decision, and deterministic assertions where applicable. Operational reference values come from separate parameterized queries against a newly seeded SQLite fixture. Document cases pin artifact IDs and physical pages. The [manifest generator](../benchmarks/build_scenarios.py) can regenerate the labels with `uv run --locked python -m benchmarks.build_scenarios`.

The official Python MCP client uses actual stdio subprocesses and a localhost Streamable HTTP listener. Dependency cases swap missing and incompatible SQLite files for a valid fixture on the same servers. A separate synthetic loopback HTTP service injects upstream 503, 429, and malformed JSON responses, then resumes healthy responses. The configured MCP origin and authorization remain fixed during recovery. The performance runner uses the real DocIntel service for its live BM25 measurements.

The evaluation joins audit rows to response correlation IDs. For discovery, which returns no request ID, it matches a new event by operation while requests run sequentially. Initialization is outside the product's audit scope, so completeness covers 98 cases. Unauthorized execution uses the server's audit status as evidence of dispatch. Unauthorized disclosure inspects the actual response for records or unexpected fields. Each metric records its numerator, denominator, and unavailable observations.

## Run the performance benchmark

```sh
uv run --locked python -m benchmarks.performance --output benchmarks/results/local-1000-final
```

To include live DocIntel, point the benchmark at a prepared source checkout with its locked Python environment, synthetic catalog, embeddings cache, and embedded Qdrant index. The runner copies writable data to a temporary directory, starts DocIntel on a loopback port, issues a local maintenance token, and verifies that BM25 returns at least one hit. It shuts the service down after the run. [DocIntel API and preparation steps](https://github.com/shirkedeepashree9-jpg/document-intelligence-rag/blob/main/docs/REST_API.md)

```sh
export NOVA_DOCINTEL_CHECKOUT=/path/to/document-intelligence-rag
uv run --locked python -m benchmarks.performance \
  --output benchmarks/results/local-1000-final \
  --docintel-checkout "$NOVA_DOCINTEL_CHECKOUT"
```

If the DocIntel virtual environment launcher is unavailable and its locked packages are still present, add `--docintel-python "$PWD/.venv/bin/python" --docintel-site-packages "$NOVA_DOCINTEL_CHECKOUT/backend/.venv/lib/python3.11/site-packages"`. Use matching Python 3.11 runtimes and architectures. `--docintel-assets` selects an alternate prepared asset directory. When live preflight is unavailable, the runner lists unexecuted live slots in `missing_groups.json` and reports the lower measured count. `--per-level 12` is a small smoke run.

### Workload and timing boundaries

- **Sampling.** The default schedules 250 MCP requests at each of concurrency 1, 5, 10, and 20, plus a matched direct call for every measured request. Each level distributes 20 or 21 requests per cell across the three backends, both transports, and warm and cold modes. The order of direct and MCP phases alternates. Warm cells run three unmeasured calls on each route, and the raw data marks these as warm-ups.
- **Request parity.** Direct and MCP pairs use identical parameters and the same underlying database, document fixture, or real DocIntel endpoint. Database cells cycle maintenance history, vibration samples, and a quality report. Both document paths use a fixed query with a corpus-specific document ID. The runner compares a canonical hash of the returned evidence data for every successful pair.
- **Warm and cold.** Warm MCP reuses an initialized process and SDK session. Cold MCP starts a new DataBridge subprocess and initializes a session for every measured request on both transports. Cold direct calls create fresh service objects in the running Python process. DocIntel is already running for both modes. OS file caches persist.
- **Latency and throughput.** Per-request latency starts after worker admission. Cold MCP end-to-end latency includes process startup, initialization, tool call, and teardown. Each batch's elapsed time includes scheduling and all requests. The report uses successful calls for mean, p50, and nearest-rank p95 and p99. It records both attempted and successful requests per second, plus every failure and warm-up failure. A cell of 20 or 21 observations gives a coarse tail estimate.
- **Overhead.** The paired difference measures the whole integration cost. The MCP route adds SDK, protocol, transport, authorization, serialization, and persistent audit work to the same underlying service calls. The direct path invokes the service operations in-process with equivalent trusted scope.
- **Resource measurements.** CPU includes the driver and reaped child processes via `getrusage`, plus warm MCP child CPU from `ps` where available. Driver and reaped-child peak RSS are cumulative high-water observations. Warm MCP worker and live DocIntel RSS are end-of-cell snapshots. Live DocIntel CPU and a simultaneous process-tree peak are unavailable in these runs.

### Outputs

| File | Contents |
| --- | --- |
| `environment.json` | Exact command arguments, source and fixture hashes, operating system, hardware, runtime and SDK versions, dataset row counts, service limits, and live DocIntel provenance |
| `requests.json`, `requests.csv` | Every measured call and warm-up, request parameters, latency, startup and service timing, outcome, error class, and evidence parity |
| `groups.json`, `groups.csv` | Per-backend, transport, state, concurrency and path aggregates, including throughput, quantiles, resource observations, and failure counts |
| `missing_groups.json`, `missing_groups.csv` | Planned cells without measurements and the reasons |
| `benchmark.md`, `*-warm-p50.mmd` | Performance and paired-overhead tables with Mermaid charts |
| Evaluation `scenarios.json`, `scenarios.csv`, `metrics.json`, `evaluation.md` | Per-case labels, observed responses and audit rows, assertion results, rates, and failed cases |

Generated artifacts are kept under the ignored `benchmarks/results/` directory. The checked-in scenario manifest and runners reproduce them locally.

## Recorded checks

The labelled evaluation passed **100/100** scenarios. It correctly rejected **44/44** intentional security and input rejections. It observed **0/15** unauthorized executions and **0/15** data disclosures. **100/100** outputs matched their selected schema, **52/52** evidence references matched, and **98/98** auditable responses had complete events. All ten transport and all ten failure or recovery cases passed.

Two complete local performance runs each executed **1,000 MCP calls and 1,000 matched direct calls**, with 250 measured requests per path at each concurrency. Each run recorded 334 database, 333 standalone document, and 333 live DocIntel calls per path. Every measured request and all 144 warm-ups succeeded in both runs. Every measured pair returned identical evidence data. The measured timeout, rate-limit, and other failure counts were zero.

The runs used macOS 26.6.2 arm64 on an Apple M1 Pro with 10 CPU cores and 16 GiB RAM, Python 3.11.18, MCP SDK 1.30.0, and negotiated MCP protocol `2025-11-25`. The DataBridge fixture used seed `41027`, with SHA-256 `c423ef43381d574db207a5438e5e5df512b562e59b9fb9bb88b5eca41d6bada3`. The real DocIntel service used revision `ab10758f7a12fea71802c8f0c99c4fb2ff3d8eaf` with its prepared synthetic catalog and Qdrant index. The final run's maximum observed driver peak RSS was 102.47 MiB. The highest end-of-cell RSS samples were 79.44 MiB for a warm DataBridge worker and 132.03 MiB for DocIntel.

Median milliseconds at concurrency 1 in the final run. All four levels, quantiles, throughputs, overhead pairs, and CPU observations are in the generated report.

| Backend | Transport | Direct warm | MCP warm | MCP cold |
| --- | --- | ---: | ---: | ---: |
| Database tools | stdio | 0.58 | 11.22 | 309.20 |
| Database tools | Streamable HTTP | 0.55 | 12.85 | 469.05 |
| Standalone documents | stdio | 0.02 | 5.28 | 299.44 |
| Standalone documents | Streamable HTTP | 0.01 | 6.91 | 470.58 |
| Live DocIntel BM25 | stdio | 11.63 | 17.71 | 322.16 |
| Live DocIntel BM25 | Streamable HTTP | 11.71 | 19.90 | 467.86 |

Fresh processes dominated cold latency at concurrency 1. At concurrency 20 the sampled warm live-BM25 median was 124.71 ms over stdio versus 140.80 ms for the corresponding direct phase, and 180.72 ms over HTTP versus 144.01 ms direct. These phases share the same upstream dependencies and execute sequentially, so the latency difference describes this workload and includes local scheduling and upstream queueing.

The recorded commands and settings are in each run's `environment.json`. The first run used `benchmarks/results/local-1000` and the repeat used `benchmarks/results/local-1000-final`. Both result sets are retained locally.
