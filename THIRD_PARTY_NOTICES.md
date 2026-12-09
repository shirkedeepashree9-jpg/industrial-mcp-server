# Third-party notices

Nova DataBridge's original source is covered by its [MIT license](LICENSE). The following direct tools and dependencies retain their upstream terms. Python package versions and transitive artifacts are recorded in [uv.lock](uv.lock), and their license files are distributed with their respective packages.

| Component | Use | License and source |
| --- | --- | --- |
| MCP Python SDK 1.30.0 | MCP server and client | MIT per release metadata. [PyPI release](https://pypi.org/project/mcp/1.30.0/) |
| Pydantic 2.14.4 | Input and output models | MIT. [PyPI release](https://pypi.org/project/pydantic/2.14.4/) |
| HTTPX 0.29.0 | HTTP client and ASGI test transport | BSD-3-Clause. [PyPI release](https://pypi.org/project/httpx/0.29.0/) |
| Starlette 1.10.0 and Uvicorn 0.56.0 | Loopback HTTP application and runner | BSD-3-Clause. [Starlette](https://pypi.org/project/starlette/1.10.0/), [Uvicorn](https://pypi.org/project/uvicorn/0.56.0/) |
| AnyIO 4.16.0 and Pytest 9.2.0 | Client stream errors, async test runner, and assertions | MIT. [AnyIO](https://pypi.org/project/anyio/4.16.0/), [Pytest](https://pypi.org/project/pytest/9.2.0/) |
| uv and uv_build 0.13.13 | Dependency locking and packaging | MIT or Apache-2.0. [uv source](https://github.com/astral-sh/uv) |
| CPython 3.11 | Runtime | PSF License Version 2 and bundled notices. [Python 3.11 license](https://docs.python.org/3.11/license.html) |
| Official Python Docker image | Optional container base | Base image contains Debian and Python components under their own terms. [Image notices](https://github.com/docker-library/docs/tree/master/python#license) |
| checkout and setup-python | Optional GitHub Actions | MIT. [checkout license](https://github.com/actions/checkout/blob/v6.0.2/LICENSE), [setup-python license](https://github.com/actions/setup-python/blob/v6.3.0/LICENSE) |
| MCP Inspector 2.17.0 | Optional interoperability check | Apache-2.0 and MIT during upstream's license transition. [Inspector license](https://github.com/modelcontextprotocol/inspector/blob/2.17.0/LICENSE) |
| FastAPI 0.166.0 | Optional dashboard API | MIT. [PyPI release](https://pypi.org/project/fastapi/0.166.0/) |
| React 19.2.4 and React DOM 19.2.4 | Optional dashboard UI | MIT. [React license](https://github.com/facebook/react/blob/v19.2.4/LICENSE) |
| TypeScript 5.9.3 and Vite 7.3.8 | Optional dashboard checks and build | Apache-2.0 and MIT respectively. [TypeScript](https://github.com/microsoft/TypeScript/blob/v5.9.3/LICENSE.txt), [Vite](https://github.com/vitejs/vite/blob/v7.3.8/LICENSE) |
| axe-core 4.10.3 | Optional browser accessibility checks | MPL-2.0. [axe-core license](https://github.com/dequelabs/axe-core/blob/v4.10.3/LICENSE) |
| Ruff 0.14.14 | CI formatting and linting | MIT. [PyPI release](https://pypi.org/project/ruff/0.14.14/) |
| pip-audit 2.10.0 | CI dependency vulnerability scan | Apache-2.0. [PyPI release](https://pypi.org/project/pip-audit/2.10.0/) |
| Gitleaks 8.30.1 | CI credential scans | MIT. [Gitleaks license](https://github.com/gitleaks/gitleaks/blob/v8.30.1/LICENSE) |
| setup-node v7.2.0 | Dashboard CI | MIT. [Action license](https://github.com/actions/setup-node/blob/v7.2.0/LICENSE) |

The standalone database generator reuses the six fictional equipment identifiers and names from the Nova DocIntel corpus 1.0.0 snapshot published by Snap AgentOps. Copyright (c) 2026 Nova DocIntel contributors. The seed code, readings, and event text are original to DataBridge. [Retained MIT notice](src/nova_databridge/database/DOCINTEL_LICENSE.txt), [upstream catalog snapshot](https://github.com/shirkedeepashree9-jpg/Snap-agentops/blob/db60d6a8e99b3122ebfecf10ae6797d75906df04/fixtures/docintel_equipment.json)
