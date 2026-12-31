FROM python:3.12-slim AS build

ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_PROGRESS=1
WORKDIR /app
RUN python -m pip install --no-cache-dir uv==0.13.17
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable
COPY alembic.ini ./
COPY migrations ./migrations
COPY scripts ./scripts

FROM python:3.12-slim AS runtime
ENV PATH="/opt/venv/bin:${PATH}" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONHASHSEED=random
RUN groupadd --system --gid 10001 metal-ai && useradd --system --uid 10001 --gid metal-ai --home-dir /app --no-create-home metal-ai
WORKDIR /app
COPY --from=build --chown=metal-ai:metal-ai /opt/venv /opt/venv
COPY --from=build --chown=metal-ai:metal-ai /app/alembic.ini /app/alembic.ini
COPY --from=build --chown=metal-ai:metal-ai /app/migrations /app/migrations
COPY --from=build --chown=metal-ai:metal-ai /app/scripts /app/scripts
USER 10001:10001
ENTRYPOINT ["python", "-m", "metal_intelligence"]
CMD ["db-check"]
