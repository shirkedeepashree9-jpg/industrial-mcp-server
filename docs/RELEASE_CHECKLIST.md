# GitHub release checklist

Candidate version `0.9.0`. Target repository `industrial-mcp-server`. Publication requires the repository owner's explicit approval.

## Engineering review

| Check | Local evidence on 2026-12-10 |
| --- | --- |
| Locked installation, formatting, and linting | Python 3.11.18 with uv 0.13.13, the optional dashboard and CI dependency groups, and Ruff 0.14.14. The npm lockfile installed successfully. |
| MCP interoperability and schemas | Official SDK 1.30.0 passed both transports across four negotiated revisions. Typed invocation, resource and prompt tests passed. Inspector 2.17.0 initialized and listed tools through both transports. |
| Read-only evidence and provenance | Standalone fixture built from seed 41027. The Snap AgentOps generator fixture passed the database contract. Operational connections use read-only SQLite and a fixed SQL allowlist. Tests proved the operational database was byte-for-byte unchanged after audited requests. |
| Authorization, redaction, and observability | Role, cross-plant, cross-machine, validation, ingress, audit, and redaction tests passed. Evaluation matched 98/98 auditable events and observed 0/15 unauthorized executions and 0/15 unauthorized disclosures. |
| Failure cases and smoke benchmark | 100/100 labeled cases passed. The smoke workload succeeded on 32 MCP calls and 32 direct matches. The 16 live DocIntel cells were excluded by the standalone smoke plan. |
| HTTP readiness and process shutdown | Published-port Host and Origin behavior passed. A missing database returned HTTP 503 with a fixed message. A live local process completed an active MCP request during SIGTERM shutdown. |
| Python and dashboard suites | 155 Python tests, five TypeScript model tests, and one live Chrome run exercised the dashboard with a real MCP backend. Type checking and the Vite production build passed. |
| Dependencies and notices | The locked Python export and frontend lockfile passed the vulnerability scans. Direct dependency license metadata or shipped notices matched the project notices. Dependency and base-image license files retain their upstream terms. |
| Credentials | Gitleaks 8.30.1 reported zero findings in the non-ignored publication candidate. The repository had zero reachable commits and no loose or packed Git objects to scan. |
| Container and workflow validation | Both Compose configurations passed Compose CLI 5.8.1 validation. The override resolved to a read-only mount and the host bind resolved to 127.0.0.1. The Docker registry returned the pinned base image digest and Linux amd64 and arm64 manifests. actionlint 1.7.12 validated the workflow file. |

## Checks still needed

- [ ] Run `bash scripts/container_smoke.sh` on a Docker Engine 28+ host. The local Compose CLI reached configuration validation and then reported the absent Docker daemon socket. The runtime smoke job is defined for GitHub Actions.
- [ ] Run the configured GitHub Actions workflow on the intended repository and retain its results before tagging.
- [ ] Repeat Gitleaks after the first commit and before the release tag. The history check covers all reachable refs.
- [ ] If the release announces container-to-DocIntel operation, verify the exact HTTPS or opt-in host-network topology. Native local DocIntel BM25 retrieval was measured. The container topology remains unverified.
- [ ] Keep AgentOps dashboard adoption and external MCP product integrations outside the release claims until those exact clients are verified. The native AgentOps database contract and standalone evidence adapter were exercised.

## Before approval

- [ ] Review the final README, capability names, fictional-company disclaimer, known limitations, and the benchmark comparison conditions.
- [ ] Confirm the package version and intended tag and review the diff of the publication candidate. Include code, manifests, license notices, and synthetic provenance. Keep local configuration, metrics data, audit files, dependency directories, and raw generated artifacts outside Git.
- [ ] Review dependency and secret scan results. Resolve any findings and rerun the gates.
- [ ] Prepare release notes covering stdio and Streamable HTTP, the Compose setup, optional integrations, verification, limitations, and cost measurements.
- [ ] If attaching benchmark evidence as release assets, include the configuration, hashes, sample counts, failure and missing-measurement rates, and sanitized raw data. Check artifacts for bearer values and unnecessary local metadata.

## After explicit approval

- [ ] Stage the reviewed candidate, create the release commit, and run checks against that exact revision.
- [ ] Push to the approved repository and confirm the CI jobs succeed.
- [ ] Tag the verified commit and review a GitHub release draft before making it visible.
- [ ] Verify the archive, license, checksums, and documented copy-paste commands on a clean checkout.

The CI workflow validates the source and build locally on its runner. GitHub release and registry publication are separate operator actions.
