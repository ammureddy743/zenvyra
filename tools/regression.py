"""Offline visual & metrics regression harness for Zenvyra bg_engines.

Usage:
    python tools/regression.py
    BG_MOCK=1 python tools/regression.py --input test_images --out out
    python tools/regression.py --compare out/previous_report.csv
"""
from __future__ import annotations

import argparse
import csv
import html
from io import BytesIO
import os
from pathlib import Path
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageOps

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from bg_engines import Tier, models, process_background_removal  # noqa: E402

TIERS: tuple[Tier, ...] = ("quick", "balanced", "portrait", "pro", "ultra")
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def _install_ci_mock() -> None:
    """Fast deterministic mock segmentation when BG_MOCK=1 for CI."""
    from scipy import ndimage as ndi  # pyrefly: ignore[untyped-import]

    def mock_segment(img: Image.Image, model: str, max_side: int) -> np.ndarray:
        w, h = img.size
        yy, xx = np.mgrid[:h, :w]
        ell = ((xx - w * 0.5) / max(1.0, w * 0.28)) ** 2 + ((yy - h * 0.52) / max(1.0, h * 0.34)) ** 2 <= 1.0
        return np.clip(ndi.gaussian_filter(ell.astype(np.float32), 1.5), 0.0, 1.0)

    models.segment = mock_segment


def _composite_rgba(rgba_img: Image.Image, rgb_bg: tuple[int, int, int]) -> Image.Image:
    bg = Image.new("RGBA", rgba_img.size, (*rgb_bg, 255))
    return Image.alpha_composite(bg, rgba_img.convert("RGBA")).convert("RGB")


def _build_contact_sheet(
    panels: list[tuple[str, Image.Image, bool, int]],
    dest_path: Path,
    cell_h: int = 320,
) -> None:
    if not panels:
        return
    header_h = 28
    widths = [max(140, round(img.width * (cell_h / max(1, img.height)))) for _, img, _, _ in panels]
    total_w = sum(widths) + 12 * (len(panels) + 1)
    sheet = Image.new("RGB", (total_w, cell_h + header_h + 24), (24, 24, 27))
    draw = ImageDraw.Draw(sheet)

    x = 12
    for (tier, im, ok, ms), cw in zip(panels, widths):
        tile = im.resize((cw, cell_h), Image.Resampling.LANCZOS)
        sheet.paste(tile, (x, header_h + 12))
        tag = f"{tier} | {'OK' if ok else 'FAIL'} | {ms}ms"
        color = (74, 222, 128) if ok else (248, 113, 113)
        draw.text((x + 4, 8), tag, fill=color)
        x += cw + 12
    sheet.save(dest_path, format="PNG")


def _write_csv(rows: list[dict[str, object]], csv_path: Path) -> None:
    fieldnames = [
        "image",
        "tier",
        "tier_used",
        "model",
        "ms",
        "fragment_count",
        "area_ratio",
        "halo_score",
        "halo_black",
        "halo_white",
        "fringe_score",
        "ok",
        "quality_warning",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fieldnames})


def _write_html(rows: list[dict[str, object]], html_path: Path) -> None:
    sorted_rows = sorted(
        rows,
        key=lambda r: (bool(r["ok"]), str(r["image"]), str(r["tier"])),
    )
    lines = [
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Zenvyra Regression Report</title>",
        "<style>body{font-family:system-ui,sans-serif;background:#09090b;color:#f4f4f5;padding:24px}"
        "table{border-collapse:collapse;width:100%;font-size:13px}"
        "th,td{border:1px solid #27272a;padding:8px;text-align:left;vertical-align:middle}"
        "th{background:#18181b;position:sticky;top:0}"
        "tr.fail{background:#2d1216}tr.ok{background:#0f1f17}"
        "img{max-height:84px;max-width:120px;border-radius:4px;border:1px solid #3f3f46}"
        "</style></head><body><h1>Zenvyra BG Removal Regression Report</h1><table>",
        "<thead><tr><th>Preview (Gray)</th><th>Image</th><th>Tier</th><th>Used</th><th>Model</th>"
        "<th>ms</th><th>Frags</th><th>Area Ratio</th><th>Halo</th><th>Black halo</th><th>White halo</th><th>Fringe</th><th>OK</th><th>Warning</th></tr></thead><tbody>",
    ]
    for r in sorted_rows:
        cls = "ok" if r["ok"] else "fail"
        stem = Path(str(r["image"])).stem
        thumb = f"{html.escape(stem)}_{html.escape(str(r['tier']))}_gray.png"
        lines.append(
            f"<tr class='{cls}'>"
            f"<td><a href='{thumb}'><img src='{thumb}' alt='{thumb}'/></a></td>"
            f"<td>{html.escape(str(r['image']))}</td>"
            f"<td>{html.escape(str(r['tier']))}</td>"
            f"<td>{html.escape(str(r['tier_used']))}</td>"
            f"<td>{html.escape(str(r['model']))}</td>"
            f"<td>{r['ms']}</td>"
            f"<td>{r['fragment_count']}</td>"
            f"<td>{r['area_ratio']}</td>"
            f"<td>{r['halo_score']}</td>"
            f"<td>{r.get('halo_black', 0)}</td>"
            f"<td>{r.get('halo_white', 0)}</td>"
            f"<td>{r['fringe_score']}</td>"
            f"<td>{'PASS' if r['ok'] else 'FAIL'}</td>"
            f"<td>{html.escape(str(r['quality_warning'] or ''))}</td>"
            "</tr>"
        )
    lines.append("</tbody></table></body></html>")
    html_path.write_text("\n".join(lines), encoding="utf-8")


def _compare_reports(rows: list[dict[str, object]], prev_csv: Path) -> None:
    if not prev_csv.exists():
        print(f"Compare skipped: {prev_csv} not found.")
        return

    prev: dict[tuple[str, str], dict[str, str]] = {}
    with prev_csv.open("r", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            prev[(row["image"], row["tier"])] = row

    better = 0
    worse = 0
    print(f"\n=== Comparison vs {prev_csv} ===")
    for r in rows:
        key = (str(r["image"]), str(r["tier"]))
        old = prev.get(key)
        if not old:
            print(f"NEW   {key[0]} [{key[1]}]: ok={r['ok']}")
            continue
        old_ok = old["ok"].strip().lower() == "true"
        new_ok = bool(r["ok"])
        old_err = float(old.get("fringe_score", 0.0)) + float(old.get("halo_score", 0.0))
        new_err = float(r["fringe_score"]) + float(r["halo_score"])  # type: ignore[arg-type]
        delta = new_err - old_err
        if new_ok and not old_ok:
            better += 1
            print(f"BETTER {key[0]} [{key[1]}]: ok False -> True (fringe+halo {old_err:.3f} -> {new_err:.3f})")
        elif old_ok and not new_ok:
            worse += 1
            print(f"WORSE  {key[0]} [{key[1]}]: ok True -> False (fringe+halo {old_err:.3f} -> {new_err:.3f})")
        elif abs(delta) > 0.005:
            tag = "BETTER" if delta < 0 else "WORSE "
            if delta < 0:
                better += 1
            else:
                worse += 1
            print(f"{tag} {key[0]} [{key[1]}]: fringe+halo {old_err:.3f} -> {new_err:.3f} (delta {delta:+.3f})")
    print(f"Summary: {better} improved, {worse} regressed.\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run local background-removal regression suite.")
    parser.add_argument("--input", type=Path, default=REPO_ROOT / "test_images")
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "out")
    parser.add_argument("--compare", type=Path, default=None, help="Path to previous report.csv")
    args = parser.parse_args()

    if os.getenv("BG_MOCK") == "1":
        _install_ci_mock()

    in_dir: Path = args.input
    out_dir: Path = args.out
    out_dir.mkdir(parents=True, exist_ok=True)

    images = sorted(
        [p for p in in_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
    ) if in_dir.exists() else []

    if not images:
        print(f"No images found in {in_dir}. Place jpg/png/webp files in test_images/ and re-run.")
        _write_csv([], out_dir / "report.csv")
        _write_html([], out_dir / "report.html")
        return 0

    rows: list[dict[str, object]] = []
    for img_path in images:
        raw_bytes = img_path.read_bytes()
        stem = img_path.stem
        contact_panels: list[tuple[str, Image.Image, bool, int]] = []

        for tier in TIERS:
            res = process_background_removal(raw_bytes, tier=tier, export_format="png")
            cutout = ImageOps.exif_transpose(Image.open(BytesIO(res.image_bytes))).convert("RGBA")

            black_im = _composite_rgba(cutout, (0, 0, 0))
            white_im = _composite_rgba(cutout, (255, 255, 255))
            gray_im = _composite_rgba(cutout, (128, 128, 128))

            black_im.save(out_dir / f"{stem}_{tier}_black.png", format="PNG")
            white_im.save(out_dir / f"{stem}_{tier}_white.png", format="PNG")
            gray_im.save(out_dir / f"{stem}_{tier}_gray.png", format="PNG")

            sc = res.score or {}
            ok = bool(sc.get("ok", False))
            rows.append(
                {
                    "image": img_path.name,
                    "tier": tier,
                    "tier_used": res.tier_used,
                    "model": res.model_used,
                    "ms": res.processing_ms,
                    "fragment_count": sc.get("fragment_count", 0),
                    "area_ratio": sc.get("area_ratio", 0.0),
                    "halo_score": sc.get("halo_score", 0.0),
                    "halo_black": sc.get("halo_black", 0.0),
                    "halo_white": sc.get("halo_white", 0.0),
                    "fringe_score": sc.get("fringe_score", 0.0),
                    "ok": ok,
                    "quality_warning": res.quality_warning or "",
                }
            )
            contact_panels.append((tier, gray_im, ok, res.processing_ms))
            print(f"{img_path.name:24s} [{tier:8s}] used={res.tier_used:8s} ok={ok} ms={res.processing_ms}")

        _build_contact_sheet(contact_panels, out_dir / f"{stem}.png")

    report_csv = out_dir / "report.csv"
    report_html = out_dir / "report.html"
    rows.sort(key=lambda r: (bool(r["ok"]), str(r["image"]), str(r["tier"])))
    _write_csv(rows, report_csv)
    _write_html(rows, report_html)

    if args.compare:
        _compare_reports(rows, args.compare)

    pro_failed = any(r["tier"] == "pro" and not r["ok"] for r in rows)
    return 1 if pro_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
