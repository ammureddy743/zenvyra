"""
bg_engines: five independent background-removal engines behind one entry point.

    from bg_engines import process_background_removal
    result = process_background_removal(raw_bytes, tier="pro")

Tiers: quick | balanced | portrait | pro | ultra
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Literal

import numpy as np
from PIL import Image, ImageOps

from .common import available_ram_gb, finalize_edges, free_memory
from .engines import ENGINES, EngineUnavailable

Tier = Literal["quick", "balanced", "portrait", "pro", "ultra"]
ExportFormat = Literal["png", "jpeg"]

MAX_SIDE = 2400                      # cap input size: protects server memory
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

    img = ImageOps.exif_transpose(Image.open(BytesIO(raw_bytes))).convert("RGB")
    if max(img.size) > MAX_SIDE:
        img.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
    width, height = img.size

    warning = None
    used = tier
    with _LOCK:
        try:
            ram = available_ram_gb()
            out = None
            while out is None:
                engine = ENGINES[used]
                try:
                    engine.check_resources(ram)
                    out = engine.run(img)
                except (EngineUnavailable, MemoryError) as exc:
                    if engine.fallback is None:
                        # last resort: the lightest engine
                        if used != "quick":
                            used_prev, used = used, "quick"
                            warning = f"{used_prev} unavailable ({exc}); used quick."
                            continue
                        raise
                    warning = f"{used} unavailable ({exc}); used {engine.fallback}."
                    used = engine.fallback
            alpha = finalize_edges(out.alpha, feather, smooth, shift_edge)
            rgb = out.rgb
        finally:
            free_memory()

    buf = BytesIO()
    if export_format == "jpeg":
        bg = np.array(_parse_hex(bg_color), dtype=np.float32) / 255.0
        comp = rgb * alpha[..., None] + bg[None, None, :] * (1 - alpha[..., None])
        Image.fromarray(np.clip(np.rint(comp * 255), 0, 255).astype(np.uint8), "RGB").save(
            buf, "JPEG", quality=96, subsampling=0, optimize=True
        )
        ctype = "image/jpeg"
    else:
        a8 = np.clip(np.rint(alpha * 255), 0, 255).astype(np.uint8)
        rgb8 = np.clip(np.rint(rgb * 255), 0, 255).astype(np.uint8)
        rgb8[a8 == 0] = 255
        Image.fromarray(np.dstack([rgb8, a8]), "RGBA").save(buf, "PNG", compress_level=1)
        ctype = "image/png"

    ms = int((time.perf_counter() - started) * 1000)
    log = out.log
    print(f"[bg] tier={tier}->{used} model={out.model_used} {width}x{height} {ms}ms | " + " | ".join(log))
    return BgRemovalResult(buf.getvalue(), ctype, width, height, out.model_used, tier, used, warning, ms, log)
