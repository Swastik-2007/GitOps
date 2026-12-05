"""Grafana snapshot fetcher and synthetic sawtooth memory-spike PNG generator."""

import io
import logging
from pathlib import Path

import httpx
from PIL import Image, ImageDraw

logger = logging.getLogger(__name__)


def generate_mock_grafana_png(output_path: str | Path | None = None) -> bytes:
    """Generate a Grafana-style dark-mode PNG showing a sawtooth OOM memory spike."""
    width, height = 800, 400
    img = Image.new("RGB", (width, height), color=(24, 27, 31))
    draw = ImageDraw.Draw(img)

    # Header bar
    draw.rectangle([0, 0, width, 42], fill=(32, 36, 42))
    draw.text((20, 14), "Grafana | checkout-service Pod Memory Usage (MiB) - OOMKilled Pattern", fill=(230, 235, 240))

    # Plot area bounds
    left, top, right, bottom = 70, 70, 760, 340
    draw.rectangle([left, top, right, bottom], outline=(55, 62, 70), width=1)

    # Horizontal grid lines (0, 64Mi, 128Mi limit, 160Mi)
    for label, frac, color in [
        ("160Mi", 0.0, (55, 62, 70)),
        ("128Mi LIMIT", 0.25, (224, 62, 62)),
        ("64Mi", 0.625, (55, 62, 70)),
        ("0Mi", 1.0, (55, 62, 70)),
    ]:
        y = int(top + frac * (bottom - top))
        draw.line([(left, y), (right, y)], fill=color, width=2 if "LIMIT" in label else 1)
        draw.text((10, y - 6), label, fill=(240, 100, 100) if "LIMIT" in label else (160, 170, 180))

    # Sawtooth memory leak -> OOMKilled drop -> repeat
    limit_y = int(top + 0.25 * (bottom - top))
    base_y = int(top + 0.85 * (bottom - top))
    points = [
        (left, base_y),
        (left + 110, int(top + 0.55 * (bottom - top))),
        (left + 190, limit_y),      # OOM #1
        (left + 195, base_y + 10),  # Restart
        (left + 320, int(top + 0.50 * (bottom - top))),
        (left + 410, limit_y),      # OOM #2
        (left + 415, base_y + 10),  # Restart
        (left + 550, int(top + 0.45 * (bottom - top))),
        (left + 640, limit_y),      # OOM #3
        (left + 645, base_y + 10),  # Restart
        (right, int(top + 0.60 * (bottom - top))),
    ]
    draw.line(points, fill=(87, 148, 242), width=3)

    # Mark OOM spikes with red circles
    for ox in (left + 190, left + 410, left + 640):
        draw.ellipse([ox - 5, limit_y - 5, ox + 5, limit_y + 5], fill=(255, 77, 77))
        draw.text((ox - 28, limit_y - 20), "OOM (137)", fill=(255, 110, 110))

    draw.text((left, 360), "Time ->   Pattern: Rapid Sawtooth Memory Growth Hitting 128Mi Cgroup Limit", fill=(180, 190, 200))

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    if output_path is not None:
        Path(output_path).write_bytes(png_bytes)

    return png_bytes


def fetch_grafana_snapshot(grafana_url: str, deployment: str, api_key: str = "") -> tuple[bytes, str]:
    """Attempt to fetch a live Grafana panel PNG, falling back to mock PNG locally."""
    if grafana_url and "localhost" not in grafana_url and api_key:
        if not grafana_url.startswith(("http://", "https://")):
            logger.warning("Blocked non-HTTP(S) Grafana URL scheme")
            return generate_mock_grafana_png(), "mock_grafana_sawtooth"
        try:
            headers = {"Authorization": f"Bearer {api_key}"}
            url = f"{grafana_url.rstrip('/')}/render/d-solo/pod-memory/pod-memory"
            resp = httpx.get(
                url,
                params={"var-deployment": deployment, "width": 800, "height": 400},
                headers=headers,
                timeout=5.0,
            )
            if (
                resp.status_code == 200
                and resp.headers.get("content-type", "").startswith("image/png")
                and resp.content.startswith(b"\x89PNG\r\n\x1a\n")
            ):
                return resp.content, "live_grafana"
        except Exception as exc:
            logger.warning("Grafana snapshot fetch failed (%s); using mock sawtooth PNG", exc)

    return generate_mock_grafana_png(), "mock_grafana_sawtooth"
