"""Compare Bicubic and Lanczos mask upsampling with the production guided filter.

Example (crop coordinates are in the original image):
  python tools/compare_bg_upsampling.py photo.jpg --crop 1200,180,240,240

The script writes raw_model_mask.png, alpha_bicubic.png, alpha_lanczos.png,
and a 2x comparison_crop.png under the selected output directory. It does not
modify production code or the source image.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageOps
from rembg import remove

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from bg_engines.models import _session
from bg_engines.common import refine_alpha_guided_strips


def parse_crop(value: str) -> tuple[int, int, int, int]:
    try:
        parts = tuple(int(part.strip()) for part in value.split(","))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Crop must be X,Y,W,H integers.") from exc
    if len(parts) != 4 or parts[2] <= 0 or parts[3] <= 0:
        raise argparse.ArgumentTypeError("Crop must be X,Y,W,H with positive width and height.")
    return parts


def resize_mask(
    mask: np.ndarray,
    size: tuple[int, int],
    method: Image.Resampling,
    *,
    clip: bool = True,
) -> np.ndarray:
    image = Image.fromarray(np.asarray(mask, dtype=np.float32), mode="F")
    resized = np.asarray(image.resize(size, method), dtype=np.float32)
    return np.clip(resized, 0.0, 1.0) if clip else resized


def composite(rgb: np.ndarray, alpha: np.ndarray, background: int) -> Image.Image:
    bg = np.full_like(rgb, np.float32(background))
    out = rgb * alpha[..., None] + bg * (1.0 - alpha[..., None])
    return Image.fromarray(np.clip(np.rint(out), 0, 255).astype(np.uint8), mode="RGB")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path, help="Original high-resolution source photo")
    parser.add_argument("--model", default="birefnet-general", help="rembg model (default: birefnet-general)")
    parser.add_argument("--max-side", type=int, default=1280, help="Model input max side (default: 1280)")
    parser.add_argument("--crop", type=parse_crop, required=True, help="Original-image ROI as X,Y,W,H")
    parser.add_argument("--output", type=Path, default=Path("debug/bg_upsampling_compare"))
    args = parser.parse_args()

    original = ImageOps.exif_transpose(Image.open(args.image)).convert("RGB")
    width, height = original.size
    if args.max_side < 64:
        parser.error("--max-side must be at least 64")
    scale = min(1.0, args.max_side / max(width, height))
    work_size = (max(1, round(width * scale)), max(1, round(height * scale)))
    work = original.resize(work_size, Image.Resampling.LANCZOS) if work_size != original.size else original

    raw = remove(work, session=_session(args.model), only_mask=True, post_process_mask=False)
    raw_mask = np.asarray(raw.convert("L"), dtype=np.float32) / 255.0
    if raw_mask.shape != (work.height, work.width):
        raw_mask = resize_mask(raw_mask, work.size, Image.Resampling.BICUBIC)

    bicubic_unclipped = resize_mask(raw_mask, original.size, Image.Resampling.BICUBIC, clip=False)
    lanczos_unclipped = resize_mask(raw_mask, original.size, Image.Resampling.LANCZOS, clip=False)
    bicubic_raw = np.clip(bicubic_unclipped, 0.0, 1.0)
    lanczos_raw = np.clip(lanczos_unclipped, 0.0, 1.0)
    scale_ratio = max(width, height) / float(max(work_size))
    radius = max(2, min(5, round(2.5 * scale_ratio)))
    rgb_u8 = np.asarray(original, dtype=np.uint8)
    bicubic = refine_alpha_guided_strips(rgb_u8, bicubic_raw, radius=radius, eps=5e-5)
    lanczos = refine_alpha_guided_strips(rgb_u8, lanczos_raw, radius=radius, eps=5e-5)

    x, y, crop_w, crop_h = args.crop
    if x < 0 or y < 0 or x + crop_w > width or y + crop_h > height:
        parser.error(f"--crop must fit within the source image ({width}x{height}).")
    args.output.mkdir(parents=True, exist_ok=True)
    Image.fromarray(np.clip(np.rint(raw_mask * 255), 0, 255).astype(np.uint8), mode="L").save(args.output / "raw_model_mask.png")
    Image.fromarray(np.clip(np.rint(bicubic * 255), 0, 255).astype(np.uint8), mode="L").save(args.output / "alpha_bicubic.png")
    Image.fromarray(np.clip(np.rint(lanczos * 255), 0, 255).astype(np.uint8), mode="L").save(args.output / "alpha_lanczos.png")
    np.save(args.output / "raw_model_mask.npy", raw_mask)
    np.save(args.output / "alpha_bicubic.npy", bicubic)
    np.save(args.output / "alpha_lanczos.npy", lanczos)

    rgb_crop = rgb_u8[y:y + crop_h, x:x + crop_w]
    panels = [
        ("Bicubic · black", composite(rgb_crop, bicubic[y:y + crop_h, x:x + crop_w], 0)),
        ("Lanczos · black", composite(rgb_crop, lanczos[y:y + crop_h, x:x + crop_w], 0)),
        ("Bicubic · white", composite(rgb_crop, bicubic[y:y + crop_h, x:x + crop_w], 255)),
        ("Lanczos · white", composite(rgb_crop, lanczos[y:y + crop_h, x:x + crop_w], 255)),
    ]
    panel_w, panel_h = crop_w * 2, crop_h * 2
    canvas = Image.new("RGB", (panel_w * 2, (panel_h + 30) * 2), "#333333")
    draw = ImageDraw.Draw(canvas)
    for index, (label, panel) in enumerate(panels):
        px = (index % 2) * panel_w
        py = (index // 2) * (panel_h + 30)
        panel = panel.resize((panel_w, panel_h), Image.Resampling.NEAREST)
        canvas.paste(panel, (px, py + 30))
        draw.text((px + 8, py + 8), label, fill="white")
    canvas.save(args.output / "comparison_crop.png")

    for name, raw_alpha, filtered in (
        ("Bicubic", bicubic_unclipped, bicubic),
        ("Lanczos", lanczos_unclipped, lanczos),
    ):
        outside = int(((raw_alpha < 0.0) | (raw_alpha > 1.0)).sum())
        edge_pixels = int(((filtered > 0.02) & (filtered < 0.97)).sum())
        print(f"{name}: guided_filter_radius={radius}, out_of_range_pixels={outside}, soft_edge_pixels={edge_pixels}")
    print(f"Saved comparison artifacts to: {args.output.resolve()}")


if __name__ == "__main__":
    main()
