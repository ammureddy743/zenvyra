"""Single-worker in-memory job queue for background removal."""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import logging
import threading
import time
import uuid

from bg_engines import BgRemovalResult, process_background_removal
from bg_engines.runtime import BgProcessingCancelled, estimate_seconds
from app.services.memory_guard import (
    log_heavy_end,
    log_heavy_start,
    user_facing_engine_error,
)
from app.services.credit_enforcement import refund_credit

logger = logging.getLogger("zenvyra.bg_jobs")


@dataclass
class BgJob:
    id: str
    owner: str
    raw_bytes: bytes
    tier: str
    params: dict
    width: int
    height: int
    credit_user_id: str | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    status: str = "queued"
    stage: str = "Queued"
    progress: int = 0
    error: str | None = None
    preview: BgRemovalResult | None = None
    result: BgRemovalResult | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def checkpoint(self, stage: str) -> None:
        if self.cancel_event.is_set():
            raise BgProcessingCancelled("Background removal was cancelled.")
        with self.lock:
            if self.status == "refining":
                self.stage = f"Refining to {'Studio' if self.tier == 'pro' else 'Max'} quality: {stage}"
            else:
                self.stage = stage
            self.progress = min(96, self.progress + 2)

    def status_dict(self, queue_position: int) -> dict:
        now = time.time()
        elapsed = max(0.0, now - (self.started_at or now))
        estimate, measured = estimate_seconds(self.tier, self.width * self.height)
        eta = max(0, round(estimate - elapsed)) if self.status in {"queued", "running", "refining"} else 0
        res = self.result or self.preview
        data = {
            "id": self.id,
            "status": self.status,
            "stage": self.stage,
            "progress": self.progress,
            "elapsed": round(elapsed, 1),
            "eta": eta,
            "queue_position": queue_position,
            "preview_ready": self.preview is not None,
            "result_ready": self.result is not None,
            "error": self.error,
            "estimate_measured": measured,
        }
        if res is not None and res.debug_path:
            data["debug_path"] = res.debug_path
        return data


def _user_facing_error(exc: Exception) -> str:
    """Message shown for a failed background-removal job (shared with the sync route)."""
    return user_facing_engine_error(exc, "Background removal")


class BgJobQueueFull(RuntimeError):
    pass


class BgJobRateLimited(RuntimeError):
    pass


_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bg-job")
_jobs: dict[str, BgJob] = {}
_jobs_lock = threading.Lock()
_rate: dict[str, deque[float]] = {}
_RATE_LIMIT = 10
_RATE_WINDOW_S = 60.0
_MAX_ACTIVE_OR_QUEUED = 8


def get_queue_metrics() -> dict[str, int]:
    with _jobs_lock:
        queued = sum(job.status == "queued" for job in _jobs.values())
        active = sum(job.status in {"running", "refining"} for job in _jobs.values())
    return {"queued": queued, "active": active, "capacity": _MAX_ACTIVE_OR_QUEUED}


def submit_job(
    raw_bytes: bytes,
    tier: str,
    params: dict,
    owner: str,
    width: int,
    height: int,
    credit_user_id: str | None = None,
) -> BgJob:
    now = time.time()
    with _jobs_lock:
        for stale_id, stale in list(_jobs.items()):
            if stale.status in {"complete", "error", "cancelled"} and now - stale.created_at > 1800:
                _jobs.pop(stale_id, None)
        recent = _rate.setdefault(owner, deque())
        while recent and recent[0] <= now - _RATE_WINDOW_S:
            recent.popleft()
        if len(recent) >= _RATE_LIMIT:
            raise BgJobRateLimited("Too many background-removal jobs. Please wait a minute and retry.")
        active = sum(j.status in {"queued", "running", "refining"} for j in _jobs.values())
        if active >= _MAX_ACTIVE_OR_QUEUED:
            raise BgJobQueueFull("Background-removal queue is full. Please retry shortly.")
        recent.append(now)
        job = BgJob(uuid.uuid4().hex, owner, raw_bytes, tier, params, width, height, credit_user_id=credit_user_id)
        _jobs[job.id] = job
        _executor.submit(_run_job, job)
        return job


def _run_job(job: BgJob) -> None:
    with job.lock:
        if job.cancel_event.is_set():
            job.status = "cancelled"
            job.stage = "Cancelled"
            job.raw_bytes = b""
            if job.credit_user_id:
                refund_credit(job.credit_user_id)
            return
        job.started_at = time.time()
        job.status = "running"
        job.progress = 2
    log_heavy_start("bg-job", f"{job.width}x{job.height}", job.tier)
    try:
        with job.lock:
            job.stage = "Removing background"
            job.progress = 8

        result = process_background_removal(
            job.raw_bytes,
            tier=job.tier,
            progress_callback=job.checkpoint,
            cancel_check=job.cancel_event.is_set,
            lock_timeout=180.0,
            **job.params,
        )
        with job.lock:
            job.result = result
            job.status = "complete"
            job.progress = 100
            job.stage = "Complete"
        log_heavy_end("bg-job", "complete", result.processing_ms)
    except BgProcessingCancelled as exc:
        with job.lock:
            job.status = "cancelled"
            job.stage = "Cancelled"
            job.error = str(exc)
        log_heavy_end("bg-job", "cancelled", int((time.time() - (job.started_at or time.time())) * 1000))
        if job.credit_user_id:
            refund_credit(job.credit_user_id)
    except Exception as exc:
        logger.exception("Background-removal job %s failed: %s", job.id, exc)
        with job.lock:
            job.status = "error"
            job.stage = "Failed"
            job.error = _user_facing_error(exc)
        log_heavy_end("bg-job", "error", int((time.time() - (job.started_at or time.time())) * 1000))
        if job.credit_user_id:
            refund_credit(job.credit_user_id)
    finally:
        job.raw_bytes = b""


def get_job(job_id: str, owner: str) -> tuple[BgJob | None, int]:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None or job.owner != owner:
            return None, 0
        queued = sorted(
            (j for j in _jobs.values() if j.status == "queued"),
            key=lambda j: j.created_at,
        )
        position = next((i + 1 for i, item in enumerate(queued) if item.id == job_id), 0)
        return job, position


def cancel_job(job_id: str, owner: str) -> BgJob | None:
    job, _ = get_job(job_id, owner)
    if job is None:
        return None
    job.cancel_event.set()
    return job
