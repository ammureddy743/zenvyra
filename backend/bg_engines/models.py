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


def _session(name: str) -> Any:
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


def segment_with_model(img: PILImage, model: str, max_side: int) -> tuple[np.ndarray, str]:
    """Return a soft mask and the model that produced it, including memory fallback."""
    from rembg import remove
    from .runtime import timed

    def run_model(model_name: str) -> np.ndarray:
        work: PILImage = img.convert("RGB")
        if max(work.size) > max_side:
            work = work.copy()
            work.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        m = cast(PILImage, remove(work, session=_session(model_name), only_mask=True, post_process_mask=False))
        m = m.convert("L")
        if m.size != img.size:
            m = m.resize(img.size, Image.Resampling.BICUBIC)
        return np.asarray(m, dtype=np.float32) / 255.0

    try:
        mask = timed(f"model:{model}", lambda: run_model(model))
        _SEGMENT_TRACE.model = model
        return mask, model
    except Exception as exc:
        message = str(exc).lower()
        is_memory_error = isinstance(exc, MemoryError) or any(
            marker in message
            for marker in ("failed to allocate memory", "allocate memory for requested buffer", "out of memory", "bad_alloc")
        )
        fallback = {
            "birefnet-general": "isnet-general-use",
            "isnet-general-use": "u2netp",
            "u2net_human_seg": "u2netp",
        }.get(model)
        if not is_memory_error or fallback is None:
            raise

        _logger.warning("Model %s ran out of memory; retrying this image with %s", model, fallback)
        free(keep_primary=False)
        gc.collect()
        mask = timed(f"model:{fallback}:memory_fallback", lambda: run_model(fallback))
        _SEGMENT_TRACE.model = fallback
        return mask, fallback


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
