"""
bg_engines: five independent background-removal engines behind one entry point.

    from bg_engines import process_background_removal
    result = process_background_removal(raw_bytes, tier="pro")

Tiers: quick | balanced | portrait | pro | ultra
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Literal

import numpy as np
from PIL import Image, ImageOps

from .common import (
    available_ram_gb,
    finalize_edges,
    free_memory,
    refine_alpha_guided_strips,
    resize_f32,
    upsample_rgb_strip,
)
from .engines import ENGINES, EngineUnavailable
from .stages import STAGE_BY_ID, STAGES, normalize_format

Tier = Literal["quick", "balanced", "portrait", "pro", "ultra"]
ExportFormat = Literal["png", "jpeg", "mask"]

STRIP_ROWS = 1024
TIER_WORK_SIDE: dict[str, int] = {
    "quick": 1600,
    "balanced": 1800,
    "portrait": 2000,
    "pro": 2400,
    "ultra": 3000,
}
_LOCK = threading.Semaphore(1)       # one request at a time on small servers

# Map your existing UI option labels / old model ids to tiers
UI_TO_TIER = {
    "Quick Draft (Fastest)": "quick",
    "Balanced Studio": "balanced",
    "Portrait & People": "portrait",
    "Pro Quality (Recommended)": "pro",
    "Ultra HD (8 GB+ RAM)": "ultra",
}


@dataclass
class BgRemovalResult:
    image_bytes: bytes
    content_type: str
    width: int
    height: int
    model_used: str
    tier_requested: str
    tier_used: str
    quality_warning: str | None
    processing_ms: int
    log: list[str]


def _parse_hex(c: str) -> tuple[int, int, int]:
    c = c.strip().lstrip("#")
    try:
        return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    except Exception:
        return 255, 255, 255


def _max_output_side(ram_gb: float, stage_max_px: int = 6000) -> int:
    raw_env = os.getenv("BG_MAX_OUTPUT_SIDE")
    if raw_env is not None:
        try:
            cap = min(stage_max_px, max(64, int(raw_env)))
        except ValueError:
            cap = stage_max_px
    else:
        cap = stage_max_px
    return min(cap, 3600) if ram_gb < 3.0 else cap


def _composite_strips_u8(
    img_u8: np.ndarray,
    alpha: np.ndarray,
    clean_rgb: np.ndarray,
    export_format: ExportFormat,
    bg_color: str,
) -> np.ndarray:
    """Build final uint8 image in 1024-row strips using exact original RGB inside subject."""
    height, width, _ = img_u8.shape
    channels = 3 if export_format == "jpeg" else 4
    out_u8 = np.empty((height, width, channels), dtype=np.uint8)
    bg = np.array(_parse_hex(bg_color), dtype=np.float32) / 255.0 if export_format == "jpeg" else None

    for y0 in range(0, height, STRIP_ROWS):
        y1 = min(height, y0 + STRIP_ROWS)
        strip_orig_u8 = img_u8[y0:y1]
        strip_a = alpha[y0:y1]
        edge = (strip_a > 0.01) & (strip_a < 0.97)

        if edge.any():
            clean_strip = upsample_rgb_strip(clean_rgb, width, height, y0, y1)
            orig_f32 = strip_orig_u8.astype(np.float32) / 255.0
            w_clean = np.where(edge, np.clip((0.97 - strip_a) / 0.12, 0.0, 1.0), 0.0).astype(np.float32)
            strip_rgb_f32 = (1.0 - w_clean[..., None]) * orig_f32 + w_clean[..., None] * clean_strip
        elif bg is not None:
            strip_rgb_f32 = strip_orig_u8.astype(np.float32) / 255.0
        else:
            strip_rgb_f32 = None

        if bg is not None and strip_rgb_f32 is not None:
            comp = strip_rgb_f32 * strip_a[..., None] + bg[None, None, :] * (1.0 - strip_a[..., None])
            out_u8[y0:y1] = np.clip(np.rint(comp * 255.0), 0, 255).astype(np.uint8)
        else:
            if strip_rgb_f32 is not None:
                rgb_u8 = np.clip(np.rint(strip_rgb_f32 * 255.0), 0, 255).astype(np.uint8)
            else:
                rgb_u8 = strip_orig_u8.copy()
            a8 = np.clip(np.rint(strip_a * 255.0), 0, 255).astype(np.uint8)
            rgb_u8[a8 == 0] = 255
            out_u8[y0:y1, :, :3] = rgb_u8
            out_u8[y0:y1, :, 3] = a8

    return out_u8


def process_background_removal(
    raw_bytes: bytes,
    tier: Tier = "pro",
    export_format: ExportFormat = "png",
    bg_color: str = "#ffffff",
    feather: float = 0.0,
    smooth: float = 0.0,
    shift_edge: int = 0,
) -> BgRemovalResult:
    started = time.perf_counter()
    tier = UI_TO_TIER.get(tier, tier)  # accept UI labels too
    if tier not in ENGINES:
        raise ValueError(f"unknown tier {tier!r}; use one of {list(ENGINES)}")

    stage_features = STAGE_BY_ID[tier]["features"]
    stage_max_px = int(stage_features["max_output_px"])
    if not stage_features["edge_sliders"]:
        feather = 0.0
        smooth = 0.0
        shift_edge = 0

    img = ImageOps.exif_transpose(Image.open(BytesIO(raw_bytes))).convert("RGB")
    warning = None
    used = tier
    with _LOCK:
        try:
            ram = available_ram_gb()
            max_out = _max_output_side(ram, stage_max_px=stage_max_px)
            if max(img.size) > max_out:
                img.thumbnail((max_out, max_out), Image.Resampling.LANCZOS)
            width, height = img.size

            work_cache: dict[int, Image.Image] = {}
            out = None
            work_side_used = max(width, height)
            while out is None:
                engine = ENGINES[used]
                try:
                    engine.check_resources(ram)
                    target_side = min(max(width, height), TIER_WORK_SIDE[used])
                    if target_side >= max(width, height):
                        work_img = img
                    else:
                        if target_side not in work_cache:
                            w_copy = img.copy()
                            w_copy.thumbnail((target_side, target_side), Image.Resampling.LANCZOS)
                            work_cache[target_side] = w_copy
                        work_img = work_cache[target_side]
                    work_side_used = max(work_img.size)
                    out = engine.run(work_img)
                except (EngineUnavailable, MemoryError) as exc:
                    if engine.fallback is None:
                        if used != "quick":
                            used_prev, used = used, "quick"
                            warning = f"{used_prev} unavailable ({exc}); used quick."
                            continue
                        raise
                    warning = f"{used} unavailable ({exc}); used {engine.fallback}."
                    used = engine.fallback
            work_cache.clear()

            img_u8 = np.asarray(img, dtype=np.uint8)
            alpha_full = resize_f32(out.alpha, (width, height))
            scale_ratio = max(width, height) / float(max(1, work_side_used))
            gf_radius = max(3, min(8, round(4.0 * scale_ratio)))
            alpha_refined = refine_alpha_guided_strips(
                img_u8, alpha_full, radius=gf_radius, eps=1.5e-4, strip_rows=STRIP_ROWS
            )
            alpha = finalize_edges(alpha_refined, feather, smooth, shift_edge)
            if export_format == "mask":
                out_u8 = np.clip(np.rint(alpha * 255.0), 0, 255).astype(np.uint8)
            else:
                out_u8 = _composite_strips_u8(img_u8, alpha, out.rgb, export_format, bg_color)
        finally:
            free_memory()

    buf = BytesIO()
    if export_format == "mask":
        Image.fromarray(out_u8, "L").save(buf, "PNG", compress_level=1)
        ctype = "image/png"
    elif export_format == "jpeg":
        Image.fromarray(out_u8, "RGB").save(buf, "JPEG", quality=96, subsampling=0, optimize=True)
        ctype = "image/jpeg"
    else:
        Image.fromarray(out_u8, "RGBA").save(buf, "PNG", compress_level=1)
        ctype = "image/png"

    ms = int((time.perf_counter() - started) * 1000)
    log = out.log
    print(f"[bg] tier={tier}->{used} model={out.model_used} out={width}x{height} {ms}ms | " + " | ".join(log))
    return BgRemovalResult(buf.getvalue(), ctype, width, height, out.model_used, tier, used, warning, ms, log)
