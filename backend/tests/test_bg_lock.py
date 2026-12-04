import io
from pathlib import Path
import sys
import threading

from fastapi.testclient import TestClient
from PIL import Image
import pytest

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import bg_engines
from bg_engines.runtime import BgProcessingCancelled, request_runtime
from app.main import app
from app.services import bg_jobs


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


def test_async_worker_lock_waits_for_release_and_respects_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sem = threading.Semaphore(1)
    assert sem.acquire(blocking=False)
    monkeypatch.setattr(bg_engines, "_LOCK", sem)

    stages: list[str] = []
    releaser = threading.Timer(0.15, sem.release)
    releaser.start()
    try:
        with request_runtime({}, stages.append, lambda: False):
            bg_engines._acquire_worker_lock(2.0)
        sem.release()
    finally:
        releaser.cancel()

    assert stages == ["Waiting for active cutout to finish"]

    assert sem.acquire(blocking=False)
    cancelled = False
    try:
        with request_runtime({}, None, lambda: True):
            try:
                bg_engines._acquire_worker_lock(2.0)
            except BgProcessingCancelled:
                cancelled = True
    finally:
        sem.release()

    assert cancelled is True


def test_bg_jobs_run_job_passes_extended_lock_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_timeouts: list[float | None] = []

    def _fake_process(raw_bytes: bytes, **kwargs):
        captured_timeouts.append(kwargs.get("lock_timeout"))
        return bg_engines.BgRemovalResult(
            b"png", "image/png", 10, 10, "mock", "balanced", "balanced", None, 1, []
        )

    monkeypatch.setattr(bg_jobs, "process_background_removal", _fake_process)
    job = bg_jobs.BgJob("job1", "owner", b"raw", "balanced", {"export_format": "png"}, 10, 10)
    bg_jobs._run_job(job)

    assert job.status == "complete"
    assert captured_timeouts == [180.0]
