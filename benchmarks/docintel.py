"""Optional live DocIntel startup from a prepared, read-only local checkout."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import tempfile

import httpx

from benchmarks.runtime import (
    SYSTEM_ENV,
    open_listener,
    stop_process,
    wait_for_listener,
)


REQUEST = {
    "query": "Lumen Axial Sorter maintenance interval",
    "document_id": "NOV-MNT-NVM-101",
    "top_k": 3,
}


@asynccontextmanager
async def local_docintel(
    checkout: Path,
    assets: Path,
    python: Path,
    log_path: Path,
    site_packages: Path | None = None,
) -> AsyncIterator[tuple[tuple[str, str], dict]]:
    backend = checkout.resolve() / "backend"
    source = assets.resolve()
    with (
        tempfile.TemporaryDirectory(prefix="nova-live-rag-") as directory,
        log_path.open("wb") as log,
    ):
        local = Path(directory)
        for file in ("ingestion.sqlite3", "embeddings.sqlite3"):
            shutil.copyfile(source / file, local / file)
        shutil.copytree(source / "qdrant", local / "qdrant")
        env = SYSTEM_ENV | {
            "PYTHONPATH": os.pathsep.join(
                str(path) for path in (backend, site_packages) if path is not None
            ),
            "PYTHONDONTWRITEBYTECODE": "1",
            "NOVA_JWT_SECRET": secrets.token_urlsafe(48),
            "NOVA_API_DB": str(local / "ingestion.sqlite3"),
            "NOVA_API_CACHE": str(local / "embeddings.sqlite3"),
            "NOVA_API_QDRANT_PATH": str(local / "qdrant"),
            "NOVA_API_MODEL_DIR": str(source / "minilm"),
            "NOVA_API_CONCURRENCY": "24",
            "NOVA_API_RATE_LIMIT": "4000",
            "NOVA_API_IP_RATE_LIMIT": "6000",
        }
        token_process = await asyncio.create_subprocess_exec(
            str(python),
            "-m",
            "nova_docintel.api",
            "token",
            "--subject",
            "local-databridge-eval",
            "--role",
            "maintenance",
            "--seconds",
            "3600",
            cwd=backend,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=log,
        )
        stdout, _ = await token_process.communicate()
        if token_process.returncode != 0:
            raise RuntimeError("DocIntel token generation failed. See the startup log.")
        token = stdout.decode().strip()
        with open_listener() as listener:
            port = listener.getsockname()[1]
        process = await asyncio.create_subprocess_exec(
            str(python),
            "-m",
            "uvicorn",
            "nova_docintel.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--workers",
            "1",
            "--no-access-log",
            "--no-proxy-headers",
            cwd=backend,
            env=env,
            stdout=log,
            stderr=log,
        )
        try:
            await wait_for_listener(port, process, timeout=40)
            origin = f"http://127.0.0.1:{port}"
            async with httpx.AsyncClient(
                base_url=origin, trust_env=False, timeout=15
            ) as http:
                response = await http.post(
                    "/api/v1/search",
                    headers={"Authorization": f"Bearer {token}"},
                    json=REQUEST | {"strategy": "bm25"},
                )
                if response.status_code != 200 or not response.json().get("hits"):
                    raise RuntimeError(
                        f"DocIntel BM25 probe did not return evidence (HTTP {response.status_code})."
                    )
            revision = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                str(checkout),
                "rev-parse",
                "HEAD",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            version, _ = await revision.communicate()
            index_hash = hashlib.sha256()
            for path in sorted((source / "qdrant").rglob("*")):
                if path.is_file() and path.name != ".lock":
                    index_hash.update(path.relative_to(source).as_posix().encode())
                    with path.open("rb") as source_file:
                        index_hash.update(
                            hashlib.file_digest(source_file, "sha256").digest()
                        )
            yield (
                (origin, token),
                {
                    "state": "verified_live_bm25",
                    "revision": version.decode().strip()
                    if revision.returncode == 0
                    else None,
                    "catalog_sha256": hashlib.sha256(
                        (source / "ingestion.sqlite3").read_bytes()
                    ).hexdigest(),
                    "qdrant_index_sha256": index_hash.hexdigest(),
                    "concurrency_limit": 24,
                    "requests_per_minute": 4000,
                    "ip_requests_per_minute": 6000,
                    "server_pid": process.pid,
                },
            )
        finally:
            await stop_process(process)
