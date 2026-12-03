# Tausendsassa Discord Bot - Docker Image
FROM python:3.11-slim

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# System packages: only curl (for debugging). Every Python dependency ships a
# wheel or is pure Python, so no compiler is needed. ffmpeg is not installed:
# it was only used for the RedGifs → GIF conversion, which is limited to the
# upstream developer's server (media_downloader logs a warning and falls back
# to the MP4 if it ever runs). Add it back if you enable that for your server.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get clean

# Copy requirements first for better caching
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir asyncpg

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
