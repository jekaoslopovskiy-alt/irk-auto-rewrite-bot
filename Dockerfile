FROM python:3.11-slim

WORKDIR /app

# Install system dependencies for Pillow, asyncpg, and networking
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    libjpeg-dev \
    zlib1g-dev \
    curl \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Copy packaging and install dependencies
COPY pyproject.toml .
RUN pip install --no-cache-dir --upgrade pip setuptools wheel && \
    pip install --no-cache-dir .

# Copy application code and migrations
COPY src/ ./src/
COPY alembic/ ./alembic/
COPY alembic.ini .

# Create media storage directory
RUN mkdir -p /app/media

ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONPATH=/app

# Run alembic migrations with retries to prevent DB startup race condition, then start pipeline
CMD ["sh", "-c", \
  "for i in 1 2 3 4 5; do \
    alembic upgrade head && break || \
    (echo \"Alembic migration attempt $i failed (DB starting up?), retrying in 3s...\" && sleep 3); \
  done && exec python -m src.main"]
