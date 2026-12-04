"""Single-worker in-memory job queue for image upscaling."""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import threading
import time
import uuid

from app.services.memory_guard import log_heavy_end, log_heavy_start
from app.services.upscaler import (
    UpscaleCancelled,
    UpscaleResult,
    process_upscale,
)


@dataclass
class UpscaleJob:
    id: str
    owner: str
    raw_bytes: bytes
    params: dict
    width: int
    height: int
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    status: str = "queued"
    stage: str = "Queued"
    progress: int = 0
    error: str | None = None
    result: UpscaleResult | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def update_progress(self, stage: str, progress: int) -> None:
        if self.cancel_event.is_set():
            raise UpscaleCancelled("Image upscaling was cancelled.")
        with self.lock:
            self.stage = stage
            self.progress = max(self.progress, min(98, int(progress)))

    def status_dict(self, queue_position: int) -> dict:
        now = time.time()
        elapsed = max(0.0, now - (self.started_at or self.created_at))
        return {
            "id": self.id,
            "status": self.status,
            "stage": self.stage,
            "progress": self.progress,
            "elapsed": round(elapsed, 1),
            "queue_position": queue_position,
            "result_ready": self.result is not None,
            "error": self.error,
        }


class UpscaleJobQueueFull(RuntimeError):
    pass


class UpscaleJobRateLimited(RuntimeError):
    pass


_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="upscale-job")
_jobs: dict[str, UpscaleJob] = {}
_jobs_lock = threading.Lock()
_rate: dict[str, deque[float]] = {}
_RATE_LIMIT = 10
_RATE_WINDOW_S = 60.0
_MAX_ACTIVE_OR_QUEUED = 6


def submit_upscale_job(
    raw_bytes: bytes,
    params: dict,
    owner: str,
    width: int,
    height: int,
) -> UpscaleJob:
    now = time.time()
    with _jobs_lock:
        for stale_id, stale in list(_jobs.items()):
            if (
                stale.status in {"complete", "error", "cancelled"}
                and now - stale.created_at > 1800
            ):
                _jobs.pop(stale_id, None)
        recent = _rate.setdefault(owner, deque())
        while recent and recent[0] <= now - _RATE_WINDOW_S:
            recent.popleft()
        if len(recent) >= _RATE_LIMIT:
            raise UpscaleJobRateLimited(
                "Too many upscale jobs. Please wait a minute and retry."
            )
        active = sum(j.status in {"queued", "running"} for j in _jobs.values())
        if active >= _MAX_ACTIVE_OR_QUEUED:
            raise UpscaleJobQueueFull(
                "Upscale queue is full. Please retry shortly."
            )
        recent.append(now)
        job = UpscaleJob(uuid.uuid4().hex, owner, raw_bytes, params, width, height)
        _jobs[job.id] = job
        _executor.submit(_run_upscale_job, job)
        return job


def _run_upscale_job(job: UpscaleJob) -> None:
    with job.lock:
        if job.cancel_event.is_set():
            job.status = "cancelled"
            job.stage = "Cancelled"
            job.raw_bytes = b""
            return
        job.started_at = time.time()
        job.status = "running"
        job.stage = "Starting"
        job.progress = 2
    log_heavy_start("upscale-job", f"{job.width}x{job.height}", f"{job.params.get('scale', 2)}x")
    try:
        result = process_upscale(
            job.raw_bytes,
            progress_callback=job.update_progress,
            cancel_check=job.cancel_event.is_set,
            **job.params,
        )
        with job.lock:
            job.result = result
            job.status = "complete"
            job.progress = 100
            job.stage = "Complete"
        log_heavy_end("upscale-job", "complete", result.processing_ms)
    except UpscaleCancelled as exc:
        with job.lock:
            job.status = "cancelled"
            job.stage = "Cancelled"
            job.error = str(exc)
        log_heavy_end("upscale-job", "cancelled", int((time.time() - (job.started_at or time.time())) * 1000))
    except Exception as exc:
        with job.lock:
            job.status = "error"
            job.stage = "Failed"
            job.error = str(exc)
        log_heavy_end("upscale-job", "error", int((time.time() - (job.started_at or time.time())) * 1000))
    finally:
        job.raw_bytes = b""


def get_upscale_job(job_id: str, owner: str) -> tuple[UpscaleJob | None, int]:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None or job.owner != owner:
            return None, 0
        queued = sorted(
            (j for j in _jobs.values() if j.status == "queued"),
            key=lambda j: j.created_at,
        )
        position = next(
            (i + 1 for i, item in enumerate(queued) if item.id == job_id), 0
        )
        return job, position


def cancel_upscale_job(job_id: str, owner: str) -> UpscaleJob | None:
    job, _ = get_upscale_job(job_id, owner)
    if job is None:
        return None
    job.cancel_event.set()
    return job
