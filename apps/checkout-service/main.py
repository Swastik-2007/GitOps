"""Target microservice: checkout-service.

Provides /health, /metrics, and /trigger-oom endpoints to reliably simulate
an OOMKilled (exit code 137) container crash under tight K8s memory limits.
"""

import logging
import os
import time
from fastapi import FastAPI, Query, Response

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("checkout-service")

app = FastAPI(title="Checkout Service", version="1.0.0")

# Hold references so GC cannot reclaim allocated memory during /trigger-oom
_leaked_buffers: list[bytearray] = []
_request_count: int = 0


@app.get("/health")
def health() -> dict:
    """Liveness and readiness probe endpoint."""
    global _request_count
    _request_count += 1
    allocated_mb = sum(len(b) for b in _leaked_buffers) / (1024 * 1024)
    return {
        "status": "healthy",
        "service": "checkout-service",
        "version": os.getenv("APP_VERSION", "1.0.0"),
        "allocated_mb": round(allocated_mb, 2),
    }


@app.get("/metrics")
def metrics() -> Response:
    """Minimal Prometheus exposition endpoint."""
    allocated_bytes = sum(len(b) for b in _leaked_buffers)
    body = (
        "# HELP checkout_requests_total Total HTTP requests\n"
        "# TYPE checkout_requests_total counter\n"
        f"checkout_requests_total {_request_count}\n"
        "# HELP checkout_leaked_bytes Bytes held in memory buffer\n"
        "# TYPE checkout_leaked_bytes gauge\n"
        f"checkout_leaked_bytes {allocated_bytes}\n"
    )
    return Response(content=body, media_type="text/plain; version=0.0.4")


@app.post("/trigger-oom")
@app.get("/trigger-oom")
def trigger_oom(
    chunk_mb: int = Query(default=32, ge=1, le=256),
    max_chunks: int = Query(default=64, ge=1, le=128),
) -> dict:
    """Reliably exhaust container memory to trigger OOMKilled (exit code 137)."""
    logger.warning("OOM simulation triggered: allocating %dMB chunks", chunk_mb)
    chunk_bytes = chunk_mb * 1024 * 1024
    for i in range(max_chunks):
        buf = bytearray(chunk_bytes)
        # Touch pages so the Linux kernel actually commits RSS physical pages
        for offset in range(0, chunk_bytes, 4096):
            buf[offset] = 1
        _leaked_buffers.append(buf)
        logger.info("Allocated chunk %d (%d MB total)", i + 1, (i + 1) * chunk_mb)
        time.sleep(0.1)

    return {
        "status": "allocated",
        "total_mb": len(_leaked_buffers) * chunk_mb,
    }
