FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
RUN uv sync --frozen --no-dev
ENV DUCKDB_PATH=/data/crm.duckdb
VOLUME ["/data"]
EXPOSE 8020
CMD ["uv", "run", "--no-dev", "nightjar", "serve", "--host", "0.0.0.0", "--port", "8020"]
