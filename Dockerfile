# Retro Kids TV - container image for cloud hosting (Railway, Render, Fly.io, ...)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY static ./static
COPY config ./config
COPY scripts ./scripts

# Run as an unprivileged user; temporary videos go to /tmp inside the container.
RUN useradd --create-home --uid 10001 rktv
USER rktv

# Hosts provide the port in $PORT. Single process on purpose (one shared channel).
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*' --timeout-graceful-shutdown 5"]
