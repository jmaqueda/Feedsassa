# Tausendsassa Discord Bot - Docker Image
# Base image pinned by digest: a tag can be re-pushed with other contents, a
# digest can't. Dependabot proposes new digests; keep both Dockerfiles on the
# same one.
FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# System packages: only curl (for debugging). Every Python dependency ships a
# wheel or is pure Python, so no compiler is needed.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get clean

# Copy requirements first for better caching
COPY requirements.txt .

# Install Python dependencies.
# --require-hashes: pip refuses a file whose SHA-256 isn't in the list.
# --only-binary: wheels only, so no library's own setup code runs here.
RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements.txt

# Copy application code
COPY bot.py .
COPY core/ ./core/
COPY cogs/ ./cogs/
COPY db/ ./db/
COPY scripts/health_check.py ./scripts/
COPY resources/commands.md ./resources/
#COPY pb.png .

# Create necessary directories
RUN mkdir -p /app/logs /app/data /app/config

# Create non-root user for security
# UID 1000 is pinned: deploy/setup-ubuntu.sh gives the mounted logs/ and
# data/ folders to this UID on the host.
RUN useradd --uid 1000 --create-home --shell /bin/bash botuser \
    && chown -R botuser:botuser /app
USER botuser

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD python scripts/health_check.py || exit 1

# Run the bot
CMD ["python", "bot.py"]
