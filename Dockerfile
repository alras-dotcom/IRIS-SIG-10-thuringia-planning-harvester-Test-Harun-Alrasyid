# IRIS-SIG-10 Thuringia Planning Harvester
# Multi-stage image: runtime (default) and test (pytest).
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app

WORKDIR /app

RUN groupadd --gid 10001 iris \
    && useradd --uid 10001 --gid iris --create-home iris

COPY requirements.txt requirements-dev.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY src ./src
COPY sql ./sql
COPY tests/fixtures ./tests/fixtures
COPY pytest.ini ./

RUN mkdir -p /app/evidence && chown -R iris:iris /app

USER iris

CMD ["python", "-m", "src.main", "--mode", "fixture", "--dry-run", "--output-json", "/app/evidence/dry_run.json"]

# Test target:
#   docker build --target test -t iris-sig-10-test .
#   docker run --rm iris-sig-10-test
FROM base AS test

USER root
RUN python -m pip install --no-cache-dir -r requirements-dev.txt
COPY tests ./tests
USER iris

CMD ["python", "-m", "pytest", "-q"]

# The runtime stage is last so `docker build .` produces the production image.
FROM base AS runtime
