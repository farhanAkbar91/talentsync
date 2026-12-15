# TalentSync AI — backend API image (P0)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /srv

ARG INSTALL_AI=false

COPY pyproject.toml ./
COPY app ./app
COPY alembic.ini ./
COPY alembic ./alembic

# Default INSTALL_AI=false keeps image slim for low-memory instances (e.g. Render Free 512 MB).
# Pass --build-arg INSTALL_AI=true on >=1-2 GB RAM instances to bundle CPU-only PyTorch + sentence-transformers.
RUN if [ "$INSTALL_AI" = "true" ]; then \
        pip install --extra-index-url https://download.pytorch.org/whl/cpu ".[ai]"; \
    else \
        pip install .; \
    fi

EXPOSE 8000

# Terapkan migrasi (termasuk CREATE EXTENSION pgvector) sebelum server naik.
# Mendukung $PORT dinamis dari Render (fallback 8000 untuk Docker Compose/lokal).
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
