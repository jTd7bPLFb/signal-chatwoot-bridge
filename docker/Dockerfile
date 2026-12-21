# Signal <-> Chatwoot bridge image.
#
# Build context is the parent directory (the bridge sources live there):
#   docker build -f docker/Dockerfile -t signal-chatwoot-bridge .
# or just let docker-compose.yml build it (context: ..).

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY bridge.py /app/bridge.py

# The bridge listens on 0.0.0.0 inside the container (HOST env); the compose
# network is the boundary. Nothing is published to the host.
ENV HOST=0.0.0.0 \
    PORT=8099

EXPOSE 8099

# Non-root.
RUN useradd --system --uid 10001 --create-home bridge
USER bridge

CMD ["python", "bridge.py"]
