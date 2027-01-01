FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY pipeline/ pipeline/
COPY mcp_server/ mcp_server/
# NOTE: pymupdf4llm (and its pymupdf dependency) is a build-time/OCR-pipeline
# dependency (document text extraction) with no role at serve time (remote.py
# only reads the already-built DB + does refresh/rebuild via pipeline.db.build,
# which does not touch pymupdf). It ships anyway because pyproject.toml has a
# single dependency list. A dep-group split (serve vs. pipeline) is a possible
# follow-up to shrink the image.
RUN uv sync --frozen --no-dev
COPY deploy/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENV PATH="/app/.venv/bin:$PATH" \
    MT_LEG_REPO_ROOT=/data/repo \
    PYTHONUNBUFFERED=1
EXPOSE 8080
ENTRYPOINT ["/entrypoint.sh"]
