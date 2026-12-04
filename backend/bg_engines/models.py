"""Segmentation model access. Keeps ONE ONNX session in memory at a time (important on small servers)."""
from __future__ import annotations

import gc

import numpy as np
from PIL import Image

_SESSIONS: dict[str, object] = {}


def _session(name: str):
    if name not in _SESSIONS:
        free()
        import onnxruntime as ort
        from rembg import new_session

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 0
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        _SESSIONS[name] = new_session(name, sess_options=opts)
    return _SESSIONS[name]


def free() -> None:
    _SESSIONS.clear()
    gc.collect()


def segment(img: Image.Image, model: str, max_side: int) -> np.ndarray:
    """Return a float32 soft mask in [0,1] at the SIZE OF `img` (model runs at <= max_side)."""
    from rembg import remove

    work = img.convert("RGB")
    if max(work.size) > max_side:
        work = work.copy()
        work.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    m = remove(work, session=_session(model), only_mask=True, post_process_mask=False)
    m = m.convert("L")
    if m.size != img.size:
        m = m.resize(img.size, Image.Resampling.BICUBIC)
    return np.asarray(m, dtype=np.float32) / 255.0
