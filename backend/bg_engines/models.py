"""Segmentation model access. Keeps ONE ONNX session in memory at a time (important on small servers)."""
from __future__ import annotations

import gc
import logging
import os
import threading
from pathlib import Path
from typing import Any, cast

import numpy as np
from PIL import Image
from PIL.Image import Image as PILImage

_SESSIONS: dict[str, Any] = {}
_logger = logging.getLogger("zenvyra.bg.models")
_SEGMENT_TRACE = threading.local()
_DEFAULT_MODEL_BY_TIER = {
    "quick": "u2netp",
    "balanced": "isnet-general-use",
    "portrait": "u2net_human_seg",
    "pro": "birefnet-general",
    "ultra": "birefnet-general",
}
_default_tier = os.getenv("DEFAULT_BG_MODEL", "pro").strip().lower()
_PRIMARY_MODEL = _DEFAULT_MODEL_BY_TIER.get(_default_tier, "isnet-general-use")


def _free_ram_gb() -> float:
    try:
        from .common import available_ram_gb

        return available_ram_gb()
    except Exception:
        return 0.0


_CACHED_MODELS = {_PRIMARY_MODEL, "u2net_human_seg"}


ALLOCATION_FAILURE_MARKERS = (
    "failed to allocate memory",
    "allocate memory for requested buffer",
    "out of memory",
    "bad_alloc",
    "bad allocation",       # ORT model-load failure spelling (std::bad_alloc .what() on MSVC)
    "bfc_arena",
    "bfcarena",
    "allocaterawinternal",
    "allocate",
    "cannot allocate",
    "memoryerror",
)

# Free RAM each model needs to load and run, from its .onnx size plus working
# room (roughly file size x 1.6). Measured file sizes: birefnet-general 928 MB,
# birefnet-general-fp16 ~464 MB, birefnet-general-lite 213 MB, isnet 170 MB,
# u2net_human_seg 168 MB, u2netp 4.4 MB.
# Free physical RAM a model needs, from MEASURED peak working set on
# golden/saree_hair.jpg (1065x1600), not from the .onnx file size.
#
# Peak COMMIT is far larger than peak working set - u2netp reserves 1406 MB of
# commit but only ever touches 481 MB - because ONNX Runtime's BFC arena
# reserves address space it never faults in. Gating on commit would reject
# every model on a normal laptop, so these are working-set figures:
#
#     u2netp            481 MB    4.98 s
#     u2net             707 MB    4.58 s
#     u2net_human_seg   708 MB    6.14 s
#     isnet-general-use 830 MB    7.81 s
#
# Each gate sits below the measured figure because Windows and Linux both
# reclaim page cache and other processes' working sets under pressure; a model
# needing 830 MB runs fine, and in 7.8 s, with 610 MB nominally free. The
# birefnet figures are estimates: none of them would load on the 5.8 GB test
# machine (birefnet-general-lite demanded 5.4 GB of commit and failed), so they
# stay conservative rather than pretend to a measurement.
_MODEL_MIN_FREE_GB = {
    "birefnet-general": 3.0,
    "bria-rmbg": 3.2,
    "birefnet-portrait": 3.0,
    "birefnet-general-fp16": 2.0,
    "birefnet-general-lite": 2.0,
    "isnet-general-use": 0.82,
    "u2net": 0.70,
    "u2net_human_seg": 0.70,
    "u2netp": 0.48,
}



def affordable_model(model: str, ram_gb: float | None = None) -> str:
    """Heaviest model in `model`'s fallback chain that fits the free RAM.

    Picking up front avoids a slow doomed load of a 928 MB model, and keeps a
    capable backbone instead of collapsing to u2netp: on a machine with 0.5 GB
    free, isnet (170 MB) runs comfortably and is far better than u2netp.
    """
    from .common import effective_ram_gb

    # u2netp is the floor: it is what runs when nothing else fits, so it is
    # never gated out, however little is free.
    ram = effective_ram_gb(ram_gb)
    current = model
    seen: set[str] = set()
    while current not in seen:
        seen.add(current)
        nxt = _MODEL_FALLBACK.get(current)
        if ram >= _MODEL_MIN_FREE_GB.get(current, 1.0) or nxt is None:
            return current
        current = nxt
    return current


def can_run(model: str, ram_gb: float | None = None) -> bool:
    """True when `model` itself fits, i.e. affordable_model would not downgrade it.

    Engines call this before loading the person model as a second opinion.
    They used to hardcode `available_ram_gb() >= 1.5`, which is more than
    double u2net_human_seg's measured 708 MB working set, so on any modest
    machine the second model never ran. That is expensive in both directions:
    the person model is the only one that sees a white fleece hat against a
    white wall (0.709 vs 0.317 for the general model), and without it there is
    no consensus to strip what the general model hallucinates (a retail shelf
    at 0.602 that the person model correctly rejects at 0.087).
    """
    return affordable_model(model, ram_gb) == model


# A load failure means the .onnx file itself will not fit in memory, so retrying
# the same model at a lower resolution cannot help - only a smaller model will.
_LOAD_FAILURE_MARKERS = ("load model from", "failed to load model", "inferencesession")


def is_model_load_failure(exc: BaseException) -> bool:
    message = str(exc).lower()
    return any(marker in message for marker in _LOAD_FAILURE_MARKERS)


def is_allocation_failure(exc: BaseException) -> bool:
    """True for Python MemoryError and ONNX Runtime arena allocation failures.

    ONNX Runtime raises a plain RuntimeException (not MemoryError) when its BFC
    arena cannot grow, so every retry path has to recognise it by message.
    """
    if isinstance(exc, MemoryError):
        return True
    message = f"{type(exc).__name__} {exc}".lower()
    return any(marker in message for marker in ALLOCATION_FAILURE_MARKERS)


def _session(name: str, no_arena: bool = False) -> Any:
    """Return a cached ONNX session. `no_arena` builds an uncached, arena-free
    session for retrying an image after an allocation failure."""
    if no_arena:
        import onnxruntime as ort
        from rembg import new_session

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        return new_session(name, sess_opts=opts)
    if name not in _SESSIONS:
        ram = _free_ram_gb()
        keep_primary = ram >= 2.0
        if not keep_primary or (ram < 2.8 and name != _PRIMARY_MODEL) or name not in _CACHED_MODELS:
            free(keep_primary=keep_primary)
        import onnxruntime as ort
        from rembg import new_session

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = min(8, max(1, os.cpu_count() or 1))
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        low_ram = ram < 2.0
        opts.enable_cpu_mem_arena = not low_ram
        opts.enable_mem_pattern = True
        _SESSIONS[name] = new_session(name, sess_opts=opts)
    return _SESSIONS[name]


def free(keep_primary: bool = True) -> None:
    """Drop transient sessions while retaining cached models when RAM permits."""
    ram = _free_ram_gb() if keep_primary else 0.0
    if ram >= 2.8:
        keep = _CACHED_MODELS
    elif ram >= 2.0:
        keep = {_PRIMARY_MODEL}
    else:
        keep = set()
    for name in list(_SESSIONS):
        if name not in keep:
            _SESSIONS.pop(name, None)
    gc.collect()


def warm_default() -> None:
    """Initialize the configured primary model at API startup when RAM permits."""
    if _free_ram_gb() < 2.0:
        return
    # Avoid blocking local development or tests on a network download. Production
    # Docker images pre-cache this model, so startup warms the actual session.
    cache_dir = Path(os.getenv("U2NET_HOME", str(Path.home() / ".u2net")))
    if not cache_dir.exists() or not any(cache_dir.glob("*.onnx")):
        return
    _session(_PRIMARY_MODEL)


# Ordered by weight: birefnet-general is ~928 MB on disk, birefnet-general-lite
# ~213 MB, isnet ~170 MB, u2netp ~4 MB. Dropping straight from the first to the
# last loses far more quality than stepping through the middle rungs.
# Every heavy model must reach u2netp through this chain. A model missing an
# entry is a dead end: affordable_model returns it unchanged, so a 977 MB file
# gets loaded on a 0.6 GB machine and the request dies on a raw ONNX error.
#
# isnet -> u2net -> u2netp, not isnet -> u2netp: dropping straight from a
# 170 MB general model to the 4.4 MB u2netp is the difference between a usable
# cutout and an unusable one, and u2net sits in between at 168 MB and 0.45 GB.
_MODEL_FALLBACK = {
    "birefnet-general": "birefnet-general-lite",
    "birefnet-general-fp16": "birefnet-general-lite",
    "birefnet-portrait": "birefnet-general-lite",
    "bria-rmbg": "birefnet-general-lite",
    "birefnet-general-lite": "isnet-general-use",
    "isnet-general-use": "u2net",
    "u2net": "u2netp",
    "u2net_human_seg": "u2net",
}
def _retry_plan(model: str, max_side: int, load_failed: bool = False) -> list[tuple[str, int]]:
    """Build the ordered (model, max_side) attempts to try after a first failure.

    Only lighter MODELS, never the same model at a lower resolution. Every
    rembg session normalises to its own fixed input before inference -
    u2net to 320x320, birefnet-general to 1024x1024 - and then resizes the
    mask back up, so `max_side` never reaches the graph. Measured on
    golden/saree_hair.jpg, peak commit across 512/768/1024 px varied by about
    10 MB on a 1400 MB total: resolution is not where the memory goes.

    Retrying it anyway is not merely useless, it is expensive: each doomed
    attempt reloads and re-runs the model. A birefnet-general-lite request on
    the 5.8 GB test machine took 105 s to reach isnet-general-use through those
    retries, and nearly all of it was spent failing at smaller sizes.

    `load_failed` therefore no longer changes the plan - it is kept so callers
    that distinguish a load failure from an inference failure still read
    clearly, and so the one remaining difference (nothing to try at the same
    model) stays explicit.
    """
    plan: list[tuple[str, int]] = []
    side = min(max_side, 1024)
    lighter = _MODEL_FALLBACK.get(model)
    seen = {model}
    while lighter is not None and lighter not in seen:
        seen.add(lighter)
        plan.append((lighter, side))
        lighter = _MODEL_FALLBACK.get(lighter)
    return plan


def segment_with_model(img: PILImage, model: str, max_side: int) -> tuple[np.ndarray, str]:
    """Return a soft mask and the model that produced it.

    On an allocation failure the image is retried at progressively smaller
    resolutions and then with lighter models, each on an arena-free session, so
    a low-memory machine degrades in quality instead of failing the request.
    """
    from rembg import remove
    from .runtime import timed

    affordable = affordable_model(model)
    if affordable != model:
        _logger.info(
            "Model %s needs %.2f GB free; using %s for this image instead.",
            model,
            _MODEL_MIN_FREE_GB.get(model, 1.0),
            affordable,
        )
        model = affordable

    def run_model(model_name: str, side: int, no_arena: bool = False) -> np.ndarray:
        work: PILImage = img.convert("RGB")
        if max(work.size) > side:
            work = work.copy()
            work.thumbnail((side, side), Image.Resampling.LANCZOS)
        session = _session(model_name, no_arena=no_arena)
        m = cast(PILImage, remove(work, session=session, only_mask=True, post_process_mask=False))
        m = m.convert("L")
        if m.size != img.size:
            m = m.resize(img.size, Image.Resampling.BICUBIC)
        return np.asarray(m, dtype=np.float32) / 255.0

    try:
        mask = timed(f"model:{model}", lambda: run_model(model, max_side))
        _SEGMENT_TRACE.model = model
        return mask, model
    except Exception as exc:
        if not is_allocation_failure(exc):
            raise
        first_error = exc

    load_failed = is_model_load_failure(first_error)
    _logger.warning(
        "Model %s could not allocate memory at %dpx (%s); retrying with %s. (%s)",
        model,
        max_side,
        "model load" if load_failed else "inference",
        "lighter models" if load_failed else "smaller sizes then lighter models",
        first_error,
    )

    for attempt_model, attempt_side in _retry_plan(model, max_side, load_failed=load_failed):
        free(keep_primary=False)
        gc.collect()
        label = f"model:{attempt_model}@{attempt_side}:memory_fallback"
        try:
            mask = timed(label, lambda: run_model(attempt_model, attempt_side, no_arena=True))
        except Exception as retry_exc:
            if not is_allocation_failure(retry_exc):
                raise
            _logger.warning(
                "Retry %s at %dpx also could not allocate memory; continuing.",
                attempt_model,
                attempt_side,
            )
            continue
        _logger.info(
            "Recovered from allocation failure: %s at %dpx (requested %s at %dpx).",
            attempt_model,
            attempt_side,
            model,
            max_side,
        )
        _SEGMENT_TRACE.model = attempt_model
        return mask, attempt_model

    free(keep_primary=False)
    gc.collect()
    raise MemoryError(
        f"Not enough memory to segment this image (tried {model} at {max_side}px "
        f"and {len(_retry_plan(model, max_side, load_failed=load_failed))} fallbacks)."
    ) from first_error


def segment(img: PILImage, model: str, max_side: int) -> np.ndarray:
    """Return a float32 soft mask in [0,1] at the SIZE OF `img` (model runs at <= max_side)."""
    clear_segment_trace()
    mask, _ = segment_with_model(img, model, max_side)
    return mask


def clear_segment_trace() -> None:
    """Clear the thread-local actual-model trace before a segmentation call."""
    _SEGMENT_TRACE.model = None


def last_segment_model(default: str) -> str:
    """Return the model used by the latest segmentation call on this thread."""
    return getattr(_SEGMENT_TRACE, "model", None) or default
