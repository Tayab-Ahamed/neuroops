FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy all detector code
COPY . .

# Create a non-root user and a writable checkpoint directory for trained models
RUN useradd -u 1001 -m neuroops && \
    mkdir -p /app/checkpoints && \
    chown -R neuroops:neuroops /app

USER neuroops

ENV PORT=8001
EXPOSE $PORT

HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8001/health')" || exit 1

CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port $PORT"]
