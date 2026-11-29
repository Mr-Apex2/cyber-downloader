FROM python:3.13-slim

# ffmpeg: merging video+audio, MP3/M4A/WAV/FLAC conversion, cover-art embedding
# deno:   JavaScript runtime that current yt-dlp needs for YouTube
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

# run as a normal user, not root
RUN useradd --create-home --uid 10001 app \
    && mkdir -p /app /tmp/downloads \
    && chown app:app /app /tmp/downloads
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY --chown=app:app . .
USER app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DOWNLOAD_DIR=/tmp/downloads

# ONE worker: job state lives in memory. Threads serve the progress streams.
CMD ["sh", "-c", "exec gunicorn --workers 1 --threads 32 --timeout 3600 --graceful-timeout 30 --bind 0.0.0.0:${PORT:-8080} app:app"]
