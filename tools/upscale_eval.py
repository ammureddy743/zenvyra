"""Quality & faithfulness evaluation harness for Zenvyra Image Upscaler.

Usage:
    python tools/upscale_eval.py
    python tools/upscale_eval.py --input test_images --out out_upscale_eval
    python tools/upscale_eval.py --mock --input test_images --out out_upscale_eval
"""
from __future__ import annotations

import argparse
import csv
import html
from io import BytesIO
from pathlib import Path
import sys

import cv2
import numpy as np
from PIL import Image, ImageOps
from skimage.color import deltaE_ciede2000, rgb2lab
from skimage.metrics import peak_signal_noise_ratio, structural_similarity

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services.upscaler import process_upscale  # noqa: E402

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

PRESETS: list[dict[str, object]] = [
    {
        "name": "Original look",
        "slug": "original_look",
        "fidelity": 85.0,
        "sharpen": 0.3,
        "face_strength": 30.0,
        "keep_grain": True,
    },
    {
        "name": "Balanced",
        "slug": "balanced",
        "fidelity": 70.0,
        "sharpen": 0.6,
        "face_strength": 40.0,
        "keep_grain": True,
    },
    {
        "name": "Max detail",
        "slug": "max_detail",
        "fidelity": 40.0,
        "sharpen": 1.0,
        "face_strength": 60.0,
        "keep_grain": True,
    },
]


def _bicubic_stub(tile_f: np.ndarray) -> np.ndarray:
    h, w = tile_f.shape[:2]
    return np.clip(
        cv2.resize(tile_f, (w * 4, h * 4), interpolation=cv2.INTER_CUBIC),
        0.0,
        1.0,
    ).astype(np.float32)


def _try_lpips(orig_rgb: np.ndarray, out_rgb: np.ndarray) -> float | None:
    try:
        import lpips  # type: ignore[import-not-found]
        import torch  # type: ignore[import-not-found]
    except Exception:
        return None

    if not hasattr(_try_lpips, "_fn"):
        _try_lpips._fn = lpips.LPIPS(net="alex")  # type: ignore[attr-defined]
    fn = _try_lpips._fn  # type: ignore[attr-defined]
    t0 = torch.from_numpy(orig_rgb.transpose(2, 0, 1)).unsqueeze(0).float() / 127.5 - 1.0
    t1 = torch.from_numpy(out_rgb.transpose(2, 0, 1)).unsqueeze(0).float() / 127.5 - 1.0
    with torch.no_grad():
        val = fn(t0, t1).item()
    return float(val)


def _mean_delta_e(img_a_u8: np.ndarray, img_b_u8: np.ndarray) -> float:
    lab_a = rgb2lab(img_a_u8.astype(np.float32) / 255.0)
    lab_b = rgb2lab(img_b_u8.astype(np.float32) / 255.0)
    de = deltaE_ciede2000(lab_a, lab_b)
    return float(np.mean(de))


def _write_csv(rows: list[dict[str, object]], csv_path: Path) -> None:
    fields = [
        "image",
        "preset",
        "width",
        "height",
        "ms",
        "psnr",
        "ssim",
        "lpips",
        "mean_delta_e",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in fields})


def _write_html(rows: list[dict[str, object]], html_path: Path) -> None:
    grouped: dict[str, list[dict[str, object]]] = {}
    for row in rows:
        grouped.setdefault(str(row["image"]), []).append(row)

    parts = [
        "<!DOCTYPE html><html><head><meta charset='utf-8'>",
        "<title>Zenvyra Upscaler Quality Evaluation</title>",
        "<style>"
        "body{font-family:system-ui,sans-serif;background:#09090b;color:#f4f4f5;padding:24px}"
        ".card{border:1px solid #27272a;border-radius:12px;padding:16px;margin-bottom:20px;background:#111114}"
        ".grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin-top:12px}"
        ".cell{background:#18181b;border:1px solid #27272a;border-radius:8px;padding:8px;font-size:12px}"
        ".cell img{width:100%;height:220px;object-fit:contain;background:#000;border-radius:4px}"
        ".bad{color:#f87171;font-weight:600}.good{color:#4ade80;font-weight:600}"
        "</style></head><body><h1>Zenvyra Image Upscaler Contact Sheet</h1>",
    ]

    for img_name, items in grouped.items():
        parts.append(f"<div class='card'><h2>{html.escape(img_name)}</h2><div class='grid'>")
        first = items[0]
        parts.append(
            "<div class='cell'><div><strong>Original</strong></div>"
            f"<img src='{html.escape(str(first['orig_thumb']))}'/></div>"
        )
        parts.append(
            "<div class='cell'><div><strong>Lanczos 4x Baseline</strong></div>"
            f"<img src='{html.escape(str(first['lanczos_thumb']))}'/></div>"
        )
        for it in items:
            de = float(it["mean_delta_e"])
            de_cls = "good" if de < 2.0 else "bad"
            parts.append(
                "<div class='cell'>"
                f"<div><strong>{html.escape(str(it['preset']))}</strong></div>"
                f"<div>PSNR: {it['psnr']:.2f} dB | SSIM: {it['ssim']:.4f} | "
                f"LPIPS: {it['lpips']} | "
                f"<span class='{de_cls}'>Delta E: {de:.3f}</span></div>"
                f"<img src='{html.escape(str(it['out_thumb']))}'/>"
                "</div>"
            )
        parts.append("</div></div>")

    parts.append("</body></html>")
    html_path.write_text("\n".join(parts), encoding="utf-8")


def run_eval(input_dir: Path, out_dir: Path, use_mock: bool = False) -> int:
    if not input_dir.exists():
        print(f"Input directory {input_dir} does not exist. Add test images and retry.")
        return 1

    images = sorted(
        p for p in input_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS
    )
    if not images:
        print(f"No images found in {input_dir}.")
        return 1

    out_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir = out_dir / "thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, object]] = []
    original_look_failed = False

    for img_path in images:
        pil_orig = ImageOps.exif_transpose(Image.open(img_path)).convert("RGB")
        # Crop to exact multiple of 4 so 4x downscale -> 4x upscale matches shape cleanly.
        w4 = (pil_orig.width // 4) * 4
        h4 = (pil_orig.height // 4) * 4
        if w4 < 16 or h4 < 16:
            print(f"Skipping {img_path.name} (too small: {pil_orig.size})")
            continue
        if (w4, h4) != pil_orig.size:
            pil_orig = pil_orig.crop((0, 0, w4, h4))

        orig_np = np.asarray(pil_orig)
        down_pil = pil_orig.resize((w4 // 4, h4 // 4), Image.Resampling.LANCZOS)
        down_buf = BytesIO()
        down_pil.save(down_buf, format="PNG")
        down_bytes = down_buf.getvalue()

        lanczos_up = down_pil.resize((w4, h4), Image.Resampling.LANCZOS)
        lanczos_np = np.asarray(lanczos_up)

        orig_thumb_rel = f"thumbs/{img_path.stem}_orig.png"
        lanczos_thumb_rel = f"thumbs/{img_path.stem}_lanczos.png"
        pil_orig.save(out_dir / orig_thumb_rel, format="PNG")
        lanczos_up.save(out_dir / lanczos_thumb_rel, format="PNG")

        for preset in PRESETS:
            res = process_upscale(
                raw_bytes=down_bytes,
                scale=4,
                sharpen=float(preset["sharpen"]),  # type: ignore[arg-type]
                denoise=0.0,
                fidelity=float(preset["fidelity"]),  # type: ignore[arg-type]
                face_enhance=True,
                face_strength=float(preset["face_strength"]),  # type: ignore[arg-type]
                keep_grain=bool(preset["keep_grain"]),
                export_format="png",
                sr_tile_fn=_bicubic_stub if use_mock else None,
                face_detect_fn=(lambda _im: []) if use_mock else None,
            )
            out_pil = Image.open(BytesIO(res.image_bytes)).convert("RGB")
            out_np = np.asarray(out_pil)

            psnr_val = float(peak_signal_noise_ratio(orig_np, out_np, data_range=255))
            ssim_val = float(
                structural_similarity(orig_np, out_np, channel_axis=-1, data_range=255)
            )
            lpips_val = _try_lpips(orig_np, out_np)
            delta_e = _mean_delta_e(out_np, lanczos_np)

            out_thumb_rel = f"thumbs/{img_path.stem}_{preset['slug']}.png"
            out_pil.save(out_dir / out_thumb_rel, format="PNG")

            if preset["slug"] == "original_look" and delta_e >= 2.0:
                original_look_failed = True

            rows.append(
                {
                    "image": img_path.name,
                    "preset": preset["name"],
                    "width": res.width,
                    "height": res.height,
                    "ms": res.processing_ms,
                    "psnr": round(psnr_val, 3),
                    "ssim": round(ssim_val, 5),
                    "lpips": f"{lpips_val:.4f}" if lpips_val is not None else "N/A",
                    "mean_delta_e": round(delta_e, 4),
                    "orig_thumb": orig_thumb_rel,
                    "lanczos_thumb": lanczos_thumb_rel,
                    "out_thumb": out_thumb_rel,
                }
            )
            print(
                f"{img_path.name} | {preset['name']:13s} | "
                f"PSNR={psnr_val:.2f} | SSIM={ssim_val:.4f} | DeltaE={delta_e:.3f}"
            )

    csv_path = out_dir / "upscale_eval.csv"
    html_path = out_dir / "upscale_eval.html"
    _write_csv(rows, csv_path)
    _write_html(rows, html_path)
    print(f"\nWrote CSV: {csv_path}")
    print(f"Wrote HTML contact sheet: {html_path}")

    if original_look_failed:
        print("ERROR: 'Original look' exceeded mean Delta E >= 2.0 on at least one image.")
        return 2
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate Zenvyra Image Upscaler quality.")
    parser.add_argument("--input", type=Path, default=REPO_ROOT / "test_images")
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "out_upscale_eval")
    parser.add_argument("--mock", action="store_true", help="Use bicubic stub instead of ONNX download.")
    args = parser.parse_args()
    raise SystemExit(run_eval(args.input, args.out, use_mock=args.mock))


if __name__ == "__main__":
    main()
