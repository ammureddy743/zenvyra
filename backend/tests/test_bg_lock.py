import io
from pathlib import Path
import sys

from fastapi.testclient import TestClient
from PIL import Image
import pytest

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import bg_engines
from app.main import app


def test_remove_background_returns_503_when_worker_lock_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BusyLock:
        def acquire(self, timeout: float = 0.0) -> bool:
            return False

        def release(self) -> None:
            pass

    monkeypatch.setattr(bg_engines, "_LOCK", _BusyLock())

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (200, 200, 200)).save(buf, format="PNG")

    client = TestClient(app)
    resp = client.post(
        "/api/v1/remove-background",
        files={"file": ("sample.png", buf.getvalue(), "image/png")},
        data={"tier": "quick"},
    )
    assert resp.status_code == 503
    assert "busy" in resp.json()["detail"].lower()
