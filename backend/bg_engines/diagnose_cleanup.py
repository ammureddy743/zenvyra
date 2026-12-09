"""Run four opt-in cleanup variants and save transparent plus composited previews.

Usage (from backend):
    python -m bg_engines.diagnose_cleanup photo.jpg --tier balanced --patch 640,180,80,50
"""
from __future__ import annotations

import argparse
import os
from io import BytesIO
from pathlib import Path

import numpy as np
from PIL import Image, ImageCms, ImageOps

from . import process_background_removal


def _load_srgb(path: Path) -> Image.Image:
    with Image.open(path) as source:
        oriented = ImageOps.exif_transpose(source)
        icc = source.info.get("icc_profile")
        if icc:
            try:
                return ImageCms.profileToProfile(
                    oriented,
                    ImageCms.ImageCmsProfile(BytesIO(icc)),
                    ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")),
                    outputMode="RGB",
                )
            except (ImageCms.PyCMSError, OSError, ValueError):
                pass
        return oriented.convert("RGB")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("--tier", choices=("quick", "balanced", "portrait", "pro", "ultra"), default="balanced")
    parser.add_argument("--output-dir", type=Path, default=Path("cleanup_diagnostics"))
    parser.add_argument("--patch", help="solid hair rectangle in source pixels: x,y,width,height")
    args = parser.parse_args()

    source = _load_srgb(args.image)
    raw_bytes = args.image.read_bytes()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    os.environ["BG_CLEANUP_DIAGNOSTICS"] = "1"
    patch_norm = None
    patch_rect = None
    if args.patch:
        x, y, width, height = (int(v) for v in args.patch.split(","))
        patch_rect = (x, y, width, height)
        patch_norm = ",".join(
            str(v) for v in (x / source.width, y / source.height, width / source.width, height / source.height)
        )
        os.environ["BG_DIAG_PATCH_NORM"] = patch_norm

    variants = (
        ("both_on", False, False),
        ("skip_defringe", True, False),
        ("skip_decontaminate", False, True),
        ("skip_both", True, True),
    )
    gray = (128, 128, 128)
    white = (255, 255, 255)
    for name, skip_defringe, skip_decontaminate in variants:
        os.environ["BG_DIAG_SKIP_DEFRINGE"] = "1" if skip_defringe else "0"
        os.environ["BG_DIAG_SKIP_DECONTAMINATE"] = "1" if skip_decontaminate else "0"
        result = process_background_removal(raw_bytes, tier=args.tier, export_format="png", keep_icc=True)
        cutout = Image.open(BytesIO(result.image_bytes)).convert("RGBA")
        cutout.save(args.output_dir / f"{name}.png")
        for label, color in (("white", white), ("gray", gray)):
            background = Image.new("RGBA", cutout.size, (*color, 255))
            Image.alpha_composite(background, cutout).convert("RGB").save(
                args.output_dir / f"{name}_{label}.png"
            )

        print(f"\n[{name}] tier={result.tier_used}, working_size={result.working_size}")
        for line in result.log:
            if line.startswith("cleanup_diag:") or line.startswith("defringe_light_bg:"):
                print(line)
        if patch_rect:
            x, y, width, height = patch_rect
            x1, y1 = min(cutout.width, x + width), min(cutout.height, y + height)
            out_arr = np.asarray(cutout)
            src_arr = np.asarray(source)
            region_alpha = out_arr[y:y1, x:x1, 3] > 230
            out_rgb = out_arr[y:y1, x:x1, :3][region_alpha]
            src_rgb = src_arr[y:y1, x:x1, :3][region_alpha]
            if out_rgb.size:
                print(
                    "solid_patch_mean_rgb_0_255: "
                    f"source={np.round(src_rgb.mean(axis=0), 2).tolist()} "
                    f"output={np.round(out_rgb.mean(axis=0), 2).tolist()}"
                )
            else:
                print("solid_patch_mean_rgb_0_255: unavailable (no output pixels with alpha > 0.9)")
    print(f"\nSaved diagnostic images to: {args.output_dir.resolve()}")


if __name__ == "__main__":
    main()
