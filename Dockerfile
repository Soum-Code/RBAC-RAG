FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy PATH="/app/.venv/bin:$PATH" HF_HOME=/app/models UV_HTTP_TIMEOUT=300

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache

# Baked in, so the container starts without internet access.
RUN python -c "from sentence_transformers import SentenceTransformer as S; S('sentence-transformers/all-MiniLM-L6-v2')"

COPY src ./src
COPY scripts ./scripts
RUN uv sync --frozen --no-dev --no-editable --no-cache

RUN useradd --system app
USER app
ENV HF_HUB_OFFLINE=1
EXPOSE 8000
CMD ["uvicorn", "--factory", "rbac_rag.main:app_factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
