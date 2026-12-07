from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image
import pytest

from app.main import app
from app.routers import bg_studio
from app.services import bg_jobs, credit_enforcement


def test_reserve_credit_validates_user_and_returns_remaining(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict]] = []

    class FakeAuth:
        @staticmethod
        def get_user(token: str):
            assert token == "valid-token"
            return SimpleNamespace(user=SimpleNamespace(id="user-123"))

    class FakeClient:
        auth = FakeAuth()

        @staticmethod
        def rpc(name: str, args: dict):
            calls.append((name, args))
            return SimpleNamespace(execute=lambda: SimpleNamespace(data=7))

    monkeypatch.setattr(credit_enforcement, "_client", lambda: FakeClient())

    assert credit_enforcement.reserve_credit("valid-token") == ("user-123", 7)
    assert calls == [("consume_credit", {"p_user_id": "user-123"})]


def test_reserve_credit_maps_empty_balance(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeAuth:
        @staticmethod
        def get_user(_token: str):
            return SimpleNamespace(user=SimpleNamespace(id="user-123"))

    class FakeClient:
        auth = FakeAuth()

        @staticmethod
        def rpc(_name: str, _args: dict):
            def execute():
                raise RuntimeError("Daily free credits exhausted")
            return SimpleNamespace(execute=execute)

    monkeypatch.setattr(credit_enforcement, "_client", lambda: FakeClient())
    with pytest.raises(credit_enforcement.CreditLimitReached):
        credit_enforcement.reserve_credit("valid-token")


@pytest.mark.anyio
async def test_bg_queue_rejection_refunds_reserved_credit(
    monkeypatch: pytest.MonkeyPatch,
    anyio_backend: str,
) -> None:
    refund = Mock()
    monkeypatch.setattr(bg_studio, "credit_enforcement_configured", lambda: True)
    monkeypatch.setattr(bg_studio, "reserve_credit", lambda _token: ("user-123", 6))
    monkeypatch.setattr(bg_studio, "refund_credit", refund)
    monkeypatch.setattr(bg_studio, "is_low_ram_container", lambda: False)
    monkeypatch.setattr(bg_studio, "read_and_validate_bg_image", _fake_read_image)
    monkeypatch.setattr(bg_studio, "submit_job", Mock(side_effect=bg_studio.BgJobQueueFull("queue full")))
    monkeypatch.setattr(bg_studio, "estimate_seconds", lambda *_args: (1.0, True))

    async with _async_client() as client:
        response = await client.post(
            "/api/bg/process",
            headers={"Authorization": "Bearer valid-token"},
            files={"file": ("test.png", _png_bytes(), "image/png")},
        )

    assert response.status_code == 503
    refund.assert_called_once_with("user-123")


def test_failed_bg_worker_refunds_reserved_credit(monkeypatch: pytest.MonkeyPatch) -> None:
    refund = Mock()
    monkeypatch.setattr(bg_jobs, "refund_credit", refund)
    monkeypatch.setattr(bg_jobs, "log_heavy_start", lambda *_args: None)
    monkeypatch.setattr(bg_jobs, "log_heavy_end", lambda *_args: None)
    monkeypatch.setattr(
        bg_jobs,
        "process_background_removal",
        Mock(side_effect=RuntimeError("simulated engine error")),
    )
    job = bg_jobs.BgJob(
        id="job-123",
        owner="client",
        raw_bytes=b"image",
        tier="balanced",
        params={},
        width=100,
        height=100,
        credit_user_id="user-123",
    )

    bg_jobs._run_job(job)

    assert job.status == "error"
    refund.assert_called_once_with("user-123")


def _png_bytes() -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (32, 32), "white").save(output, format="PNG")
    return output.getvalue()


async def _fake_read_image(_file) -> bytes:
    return _png_bytes()


def _async_client():
    from httpx import ASGITransport, AsyncClient

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
