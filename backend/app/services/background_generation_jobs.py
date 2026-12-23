"""Short-lived in-memory jobs for prompt-generated replacement backgrounds."""
from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import logging
import threading
import time
import uuid

from app.services.image_generator import (
    GeneratedImageResult,
    UpstreamImageServiceError,
    generate_image_from_prompt,
)
from app.services.credit_enforcement import refund_credit

logger = logging.getLogger("zenvyra.background_generation")


@dataclass
class BackgroundGenerationJob:
    id: str
    owner: str
    prompt: str
    style: str
    width: int
    height: int
    credit_user_id: str | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    status: str = "queued"
    error: str | None = None
    result: GeneratedImageResult | None = None

    def status_dict(self, queue_position: int) -> dict:
        return {
            "job_id": self.id,
            "status": self.status,
            "queue_position": queue_position,
            "error": self.error,
            "result_ready": self.result is not None,
        }


class BackgroundGenerationQueueFull(RuntimeError):
    pass


class BackgroundGenerationRateLimited(RuntimeError):
    pass


_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ai-background")
_jobs: dict[str, BackgroundGenerationJob] = {}
_jobs_lock = threading.Lock()
_rate: dict[str, deque[float]] = {}
_MAX_ACTIVE_OR_QUEUED = 6
_MAX_JOBS_PER_MINUTE = 8
_MAX_STORED_JOBS = 100
_RATE_WINDOW_S = 60.0
_JOB_TTL_S = 900.0


def get_queue_metrics() -> dict[str, int]:
    with _jobs_lock:
        queued = sum(job.status == "queued" for job in _jobs.values())
        active = sum(job.status == "generating" for job in _jobs.values())
    return {"queued": queued, "active": active, "capacity": _MAX_ACTIVE_OR_QUEUED}


def submit_background_job(
    prompt: str,
    style: str,
    width: int,
    height: int,
    owner: str,
    credit_user_id: str | None = None,
) -> BackgroundGenerationJob:
    now = time.time()
    with _jobs_lock:
        for job_id, old_job in list(_jobs.items()):
            if old_job.finished_at is not None and now - old_job.finished_at > _JOB_TTL_S:
                _jobs.pop(job_id, None)
        for client, timestamps in list(_rate.items()):
            while timestamps and timestamps[0] <= now - _RATE_WINDOW_S:
                timestamps.popleft()
            if not timestamps:
                _rate.pop(client, None)
        recent = _rate.setdefault(owner, deque())
        while recent and recent[0] <= now - _RATE_WINDOW_S:
            recent.popleft()
        if len(recent) >= _MAX_JOBS_PER_MINUTE:
            raise BackgroundGenerationRateLimited("Too many background generations. Please wait a minute and retry.")
        active = sum(job.status in {"queued", "generating"} for job in _jobs.values())
        if active >= _MAX_ACTIVE_OR_QUEUED:
            raise BackgroundGenerationQueueFull("Background generation is busy. Please retry shortly.")
        if len(_jobs) >= _MAX_STORED_JOBS:
            terminal = sorted(
                (job for job in _jobs.values() if job.status not in {"queued", "generating"}),
                key=lambda job: job.finished_at or job.created_at,
            )
            for old_job in terminal[: len(_jobs) - _MAX_STORED_JOBS + 1]:
                _jobs.pop(old_job.id, None)
            if len(_jobs) >= _MAX_STORED_JOBS:
                raise BackgroundGenerationQueueFull("Background generation is busy. Please retry shortly.")
        recent.append(now)

        job = BackgroundGenerationJob(
            id=uuid.uuid4().hex,
            owner=owner,
            prompt=prompt,
            style=style,
            width=width,
            height=height,
            credit_user_id=credit_user_id,
        )
        _jobs[job.id] = job
        _executor.submit(_run_job, job)
        return job


def _run_job(job: BackgroundGenerationJob) -> None:
    job.started_at = time.time()
    job.status = "generating"
    try:
        job.result = asyncio.run(
            generate_image_from_prompt(
                prompt=job.prompt,
                style=job.style,
                width=job.width,
                height=job.height,
            )
        )
        job.status = "complete"
    except UpstreamImageServiceError as exc:
        # The free upstream services time out and fault routinely. That is an
        # operational condition, not a defect, so it is logged without a
        # traceback and the user is told what actually happened.
        logger.warning("Prompt background generation unavailable (job=%s): %s", job.id, exc)
        job.status = "error"
        job.error = (
            "The image service is busy and did not return an image in time. "
            "Please try again in a minute."
        )
        if job.credit_user_id:
            refund_credit(job.credit_user_id)
    except Exception:
        logger.exception("Prompt background generation failed (job=%s)", job.id)
        job.status = "error"
        job.error = "Background generation failed. Please try again."
        if job.credit_user_id:
            refund_credit(job.credit_user_id)
    finally:
        job.finished_at = time.time()
        job.prompt = ""


def get_background_job(job_id: str, owner: str) -> tuple[BackgroundGenerationJob | None, int]:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None or job.owner != owner:
            return None, 0
        queued = sorted(
            (item for item in _jobs.values() if item.status == "queued"),
            key=lambda item: item.created_at,
        )
        position = next((i + 1 for i, item in enumerate(queued) if item.id == job_id), 0)
        return job, position
