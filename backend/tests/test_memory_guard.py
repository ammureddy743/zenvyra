import io
from pathlib import Path
import sys

from fastapi.testclient import TestClient
from PIL import Image
import pytest

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.main import app


def _tiny_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (180, 190, 200)).save(buf, format="PNG")
    return buf.getvalue()


def test_health_supports_both_get_and_head() -> None:
    client = TestClient(app)
    get_resp = client.get("/health")
    assert get_resp.status_code == 200
    assert get_resp.json()["status"] == "ok"

    head_resp = client.head("/health")
    assert head_resp.status_code == 200


def test_low_ram_container_blocks_heavy_stages_with_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CONTAINER_MEMORY_LIMIT_MB", "512")
    client = TestClient(app)
    raw = _tiny_png()

    for url, data in (
        ("/api/v1/upscale", {"scale": "2"}),
        ("/api/v1/upscale/process", {"scale": "4"}),
        ("/api/v1/remove-background", {"tier": "pro"}),
        ("/api/bg/process", {"tier": "pro"}),
        ("/api/bg/process", {"tier": "ultra"}),
    ):
        resp = client.post(
            url,
            files={"file": ("sample.png", raw, "image/png")},
            data=data,
        )
        assert resp.status_code == 503, f"Expected 503 for {url} {data}, got {resp.status_code}"
        body = resp.json()
        assert "too small" in body["error"].lower()
        assert body["detail"] == body["error"]
