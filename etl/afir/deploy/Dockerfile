FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PATH="/app/.venv/bin:$PATH" \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never

# Copy uv binary from the official multi-arch image (supports linux/arm64).
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Run as non-root; UID 1000 matches the default host user on Raspberry Pi OS
# so bind-mounted files in /data stay readable and writable on the host.
RUN groupadd --gid 1000 afir \
    && useradd --uid 1000 --gid afir --create-home --shell /usr/sbin/nologin afir

WORKDIR /app

# Install locked runtime dependencies first so code edits reuse this layer.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --python /usr/local/bin/python3

COPY --chown=afir:afir etl ./etl

RUN mkdir -p /data /secrets \
    && chown afir:afir /data /secrets

USER afir

CMD ["python", "-m", "etl.afir.collector.main"]
