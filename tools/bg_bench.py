"""Benchmark background-removal tiers at 1, 4 and 12 MP.

Real-model run:
    python tools/bg_bench.py
Repeatable local pipeline run without model downloads:
    python tools/bg_bench.py --stub-segmenter
"""
from __future__ import annotations

import argparse
from io import BytesIO
from pathlib import Path
import sys
import time

import cv2
import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from bg_engines import process_background_removal  # noqa: E402
from bg_engines import models  # noqa: E402

TIERS = ("quick", "balanced", "portrait", "pro", "ultra")
SIZES_MP = (1, 4, 12)


def _photo(width: int, height: int) -> bytes:
    image = Image.new("RGB", (width, height), (145, 162, 170))
    draw = ImageDraw.Draw(image)
    scale = min(width, height) / 1000.0
    for cx, color in ((0.31, (194, 89, 79)), (0.50, (76, 107, 129)), (0.69, (170, 144, 91))):
        x = round(width * cx)
        head = round(75 * scale)
        body_w = round(130 * scale)
        body_h = round(390 * scale)
        y = round(height * 0.22)
        draw.ellipse((x - head, y - head, x + head, y + head), fill=color)
        draw.rounded_rectangle(
            (x - body_w, y + head, x + body_w, y + head + body_h),
            radius=round(30 * scale),
            fill=color,
        )
    buf = BytesIO()
    image.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _stub_segment(img: Image.Image, model: str, max_side: int) -> np.ndarray:
    del model, max_side
    w, h = img.size
    mask = np.zeros((h, w), np.float32)
    for cx in (0.31, 0.50, 0.69):
        x = round(w * cx)
        head = max(5, round(min(w, h) * 0.075))
        y = round(h * 0.22)
        cv2.ellipse(mask, (x, y), (head, head), 0, 0, 360, 1.0, -1)
        cv2.ellipse(mask, (x, y + round(head * 2.8)), (max(head, round(head * 1.7)), round(head * 2.4)), 0, 0, 360, 1.0, -1)
    return cv2.GaussianBlur(mask, (0, 0), max(1.0, min(w, h) * 0.002))


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark all background-removal stages.")
    parser.add_argument("--stub-segmenter", action="store_true", help="Skip ONNX downloads and measure the pipeline with a synthetic group mask.")
    parser.add_argument("--tiers", nargs="+", choices=TIERS, default=list(TIERS))
    parser.add_argument("--sizes", nargs="+", type=int, choices=SIZES_MP, default=list(SIZES_MP))
    args = parser.parse_args()

    if args.stub_segmenter:
        models.segment = _stub_segment
        print("Benchmark mode: stub segmenter (model inference excluded)")
    else:
        print("Benchmark mode: real CPU ONNX models")
    print("MP\ttier\ttotal_s\tstage timings")
    for mp in args.sizes:
        side = round((mp * 1_000_000) ** 0.5)
        width = side
        height = round(mp * 1_000_000 / width)
        raw = _photo(width, height)
        for tier in args.tiers:
            started = time.perf_counter()
            result = process_background_removal(raw, tier=tier)
            timings = result.timings or {}
            stages = ", ".join(f"{name}={seconds:.3f}s" for name, seconds in timings.items() if name != "total")
            print(f"{mp}\t{tier}\t{(time.perf_counter()-started):.3f}s\t{stages}", flush=True)
            del result
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
