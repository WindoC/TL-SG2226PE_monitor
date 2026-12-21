FROM ghcr.io/astral-sh/uv:0.11.21 AS uv
FROM python:3.13-slim

COPY --from=uv /uv /usr/local/bin/uv
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
WORKDIR /app

COPY pyproject.toml uv.lock README.md LICENSE .python-version ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

RUN groupadd --gid 10001 converter \
    && useradd --uid 10001 --gid 10001 --no-create-home converter
USER 10001:10001
ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 9100/tcp 161/udp
ENTRYPOINT ["tplink-switch-converter", "--no-env-file"]
