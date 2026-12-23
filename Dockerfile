FROM python:3.13-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
# Packages before code: a code change then reuses this layer instead of
# storing another copy of numpy and opencv.
COPY requirements-min.txt ./
RUN pip install --no-cache-dir -r requirements-min.txt
COPY src/ ./src/
COPY scripts/ ./scripts/
COPY static/ ./static/

ENV PYTHONPATH=/app/src
# Which code this image runs; see "Deploy" in readme.md.
ARG GATEWAY_VERSION=unknown
ENV GATEWAY_VERSION=$GATEWAY_VERSION
LABEL org.opencontainers.image.revision=$GATEWAY_VERSION
EXPOSE 8090
CMD ["python3", "scripts/ap_gateway.py", "--camera", "192.168.169.1:6123", "--listen", "0.0.0.0", "--port", "8090"]
