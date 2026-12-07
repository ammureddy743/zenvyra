from __future__ import annotations

import asyncio
import threading
import time

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from app.routers.media_gen import router
from app.services import background_generation_jobs as jobs
from app.services.image_generator import GeneratedImageResult


@pytest.fixture
def generation_app():
    app = FastAPI()
    app.include_router(router)
    with jobs._jobs_lock:
        jobs._jobs.clear()
        jobs._rate.clear()
    yield app
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with jobs._jobs_lock:
            if not any(job.status in {"queued", "generating"} for job in jobs._jobs.values()):
                break
        time.sleep(0.01)
    with jobs._jobs_lock:
        jobs._jobs.clear()
        jobs._rate.clear()


async def _submit(client: AsyncClient, owner: str):
    return await client.post(
        "/api/v1/generate-background",
        data={"prompt": "soft studio background", "width": "512", "height": "512"},
        headers={"X-Forwarded-For": owner},
    )


async def _wait_for_status(client: AsyncClient, job_id: str, owner: str, expected: str) -> dict:
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        response = await client.get(
            f"/api/v1/generate-background/jobs/{job_id}",
            headers={"X-Forwarded-For": owner},
        )
        assert response.status_code == 200
        status = response.json()
        if status["status"] == expected:
            return status
        await asyncio.sleep(0.01)
    raise AssertionError(f"Job {job_id} did not reach {expected} status")


def test_generation_queue_limits_workers_and_returns_result(
    generation_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    two_workers_started = threading.Event()
    state_lock = threading.Lock()
    active = 0
    max_active = 0

    async def fake_generate_image_from_prompt(**kwargs) -> GeneratedImageResult:
        nonlocal active, max_active
        with state_lock:
            active += 1
            max_active = max(max_active, active)
            if active >= 2:
                two_workers_started.set()
        try:
            while not release.is_set():
                await asyncio.sleep(0.005)
            return GeneratedImageResult(b"fake-image", "image/png", 512, 512, 10)
        finally:
            with state_lock:
                active -= 1

    monkeypatch.setattr(jobs, "generate_image_from_prompt", fake_generate_image_from_prompt)

    async def scenario() -> None:
        transport = ASGITransport(app=generation_app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            owners = [f"192.0.2.{i}" for i in range(1, 7)]
            job_ids: list[str] = []
            try:
                for owner in owners:
                    response = await _submit(client, owner)
                    assert response.status_code == 202
                    job_ids.append(response.json()["job_id"])

                await asyncio.to_thread(two_workers_started.wait, 2)
                assert two_workers_started.is_set()
                assert max_active == 2
                lifecycle = [
                    (
                        await client.get(
                            f"/api/v1/generate-background/jobs/{job_id}",
                            headers={"X-Forwarded-For": owner},
                        )
                    ).json()["status"]
                    for owner, job_id in zip(owners, job_ids, strict=True)
                ]
                assert lifecycle.count("generating") == 2
                assert lifecycle.count("queued") == 4
                overflow = await _submit(client, "192.0.2.20")
                assert overflow.status_code == 503
            finally:
                release.set()

            for owner, job_id in zip(owners, job_ids, strict=True):
                status = await _wait_for_status(client, job_id, owner, "complete")
                assert status["result_ready"] is True
                result = await client.get(
                    f"/api/v1/generate-background/jobs/{job_id}/result",
                    headers={"X-Forwarded-For": owner},
                )
                assert result.status_code == 200
                assert result.content == b"fake-image"

    asyncio.run(scenario())


def test_generation_rate_limit_is_per_forwarded_ip(
    generation_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_generate_image_from_prompt(**kwargs) -> GeneratedImageResult:
        await asyncio.sleep(0.005)
        return GeneratedImageResult(b"fake-image", "image/png", 512, 512, 10)

    monkeypatch.setattr(jobs, "generate_image_from_prompt", fake_generate_image_from_prompt)

    async def scenario() -> None:
        transport = ASGITransport(app=generation_app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            owner = "198.51.100.42"
            for _ in range(jobs._MAX_JOBS_PER_MINUTE):
                response = await _submit(client, owner)
                assert response.status_code == 202
                await _wait_for_status(client, response.json()["job_id"], owner, "complete")

            limited = await _submit(client, owner)
            assert limited.status_code == 429

            another_owner = await _submit(client, "198.51.100.43")
            assert another_owner.status_code == 202

    asyncio.run(scenario())
