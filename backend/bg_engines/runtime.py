"""Per-request timing, progress and cancellation context for background removal."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import statistics
import threading
import time
from typing import Callable, Generator


class BgProcessingCancelled(RuntimeError):
    pass


_timings: ContextVar[dict[str, float] | None] = ContextVar("bg_timings", default=None)
_checkpoint: ContextVar[Callable[[str], None] | None] = ContextVar("bg_checkpoint", default=None)
_cancel_check: ContextVar[Callable[[], bool] | None] = ContextVar("bg_cancel_check", default=None)
_speed_lock = threading.Lock()
_speed_samples: dict[tuple[str, str], list[float]] = {}
_DEFAULT_SECONDS_PER_MP = {"quick": 5.0, "balanced": 8.0, "portrait": 10.0, "pro": 16.0, "ultra": 28.0}


@contextmanager
def request_runtime(
    timings: dict[str, float],
    checkpoint: Callable[[str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> Generator[None, None, None]:
    timing_token = _timings.set(timings)
    checkpoint_token = _checkpoint.set(checkpoint)
    cancel_token = _cancel_check.set(cancel_check)
    try:
        yield
    finally:
        _cancel_check.reset(cancel_token)
        _checkpoint.reset(checkpoint_token)
        _timings.reset(timing_token)


def check_cancelled() -> None:
    fn = _cancel_check.get()
    if fn is not None and fn():
        raise BgProcessingCancelled("Background removal was cancelled.")


def has_cancel_check() -> bool:
    return _cancel_check.get() is not None


def checkpoint(stage: str) -> None:
    callback = _checkpoint.get()
    if callback is not None:
        callback(stage)


def add_timing(name: str, seconds: float) -> None:
    values = _timings.get()
    if values is not None:
        values[name] = values.get(name, 0.0) + max(0.0, seconds)


def timed(name: str, fn, /, *args, **kwargs):
    checkpoint(name)
    start = time.perf_counter()
    try:
        return fn(*args, **kwargs)
    finally:
        add_timing(name, time.perf_counter() - start)


def timed_stage(name: str):
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            return timed(name, fn, *args, **kwargs)

        return wrapped

    return decorate


def timed_request(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        callback = kwargs.pop("progress_callback", None)
        cancel_check = kwargs.pop("cancel_check", None)
        timings: dict[str, float] = {}
        started = time.perf_counter()

        def progress(stage: str) -> None:
            if cancel_check is not None and cancel_check():
                raise BgProcessingCancelled("Background removal was cancelled.")
            if callback is not None:
                callback(stage)

        with request_runtime(timings, progress, cancel_check):
            result = fn(*args, **kwargs)
        timings["total"] = time.perf_counter() - started
        result.timings = timings
        result.device = "CPU"
        mp = max(0.01, result.width * result.height / 1_000_000.0)
        with _speed_lock:
            for stage, seconds in timings.items():
                # Parent timers contain their children (for example engine:pro
                # contains matting and cleanup). Keep estimates based on leaf
                # stages so historical medians do not double-count work.
                if stage != "total" and not stage.startswith("engine:") and stage != "union" and seconds > 0:
                    values = _speed_samples.setdefault((result.tier_used, stage), [])
                    values.append(seconds / mp)
                    del values[:-30]
        stages = ", ".join(f"{k}={v:.3f}s" for k, v in timings.items() if k != "total")
        print(
            f"[bg-timing] tier={result.tier_requested}->{result.tier_used} device=CPU "
            f"image={result.width}x{result.height} working={result.working_size[0]}x{result.working_size[1]} "
            f"stages=[{stages}] total={timings['total']:.3f}s"
        )
        return result

    return wrapped


def estimate_seconds(tier: str, pixels: int) -> tuple[float, bool]:
    mp = max(0.01, pixels / 1_000_000.0)
    with _speed_lock:
        stage_rates = [
            statistics.median(values)
            for (sample_tier, _), values in _speed_samples.items()
            if sample_tier == tier and values
        ]
    if stage_rates:
        return sum(stage_rates) * mp, True
    return _DEFAULT_SECONDS_PER_MP.get(tier, 16.0) * mp, False
