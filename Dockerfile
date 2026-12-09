FROM python:3.11.18-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1 AS build
WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never
RUN python -m pip install --no-cache-dir uv==0.13.13
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ src/
RUN uv sync --locked --no-dev --no-editable
RUN /opt/venv/bin/python -m nova_databridge.database.seed --output /opt/nova/evidence/industrial.sqlite3 \
    && chmod 0444 /opt/nova/evidence/industrial.sqlite3

FROM python:3.11.18-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1
COPY --from=build /opt/venv /opt/venv
COPY --from=build /opt/nova/evidence /opt/nova/evidence
RUN install -d -o 10001 -g 10001 -m 0700 /var/lib/nova/audit
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    NOVA_DATABASE_PATH=/opt/nova/evidence/industrial.sqlite3 \
    NOVA_AUDIT_DB_PATH=/var/lib/nova/audit/audit.sqlite3
USER 10001:10001
ENTRYPOINT ["/opt/venv/bin/nova-databridge"]
