from __future__ import annotations

from pathlib import Path
import sys

import numpy as np
from PIL import Image, ImageOps
import pytest
from scipy import ndimage as ndi  # pyrefly: ignore[untyped-import]

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from bg_engines import ENGINES, models
from bg_engines.common import (
    defringe_light_bg,
    keep_main_subject,
    refine_with_matting,
    remove_specks,
)

GOLDEN_SAREE_HAIR = Path(__file__).resolve().parents[2] / "golden" / "saree_hair.jpg"


def test_defringe_drops_soft_light_halo_around_dark_hair_and_keeps_core() -> None:
    h, w = 240, 240
    yy, xx = np.mgrid[:h, :w]
    dist = np.sqrt((xx - 120) ** 2 + (yy - 120) ** 2)
    hair_core = dist <= 65.0
    halo = (dist > 65.0) & (dist <= 67.0)

    rgb = np.full((h, w, 3), 0.90, dtype=np.float32)
    rgb[hair_core] = (0.12, 0.12, 0.13)
    rgb[halo] = (0.86, 0.86, 0.87)

    alpha = np.zeros((h, w), dtype=np.float32)
    alpha[hair_core] = 1.0
    alpha[halo] = 0.55

    log: list[str] = []
    rgb_out, alpha_out = defringe_light_bg(rgb, alpha, None, log)

    assert rgb_out.dtype == np.float32
    assert alpha_out.dtype == np.float32
    inner = dist <= 60.0  # well inside 3px erosion core
    np.testing.assert_array_equal(alpha_out[inner], alpha[inner])
    np.testing.assert_array_equal(rgb_out[inner], rgb[inner])
    assert float(alpha_out[halo].mean()) < 0.10
    assert any("eligible=" in line and "soft px" in line for line in log)


def test_defringe_leaves_white_hat_on_light_wall_unchanged() -> None:
    h, w = 200, 200
    yy, xx = np.mgrid[:h, :w]
    dist = np.sqrt((xx - 100) ** 2 + (yy - 100) ** 2)
    hat = dist <= 40.0
    soft_edge = (dist > 40.0) & (dist <= 43.0)

    rgb = np.full((h, w, 3), 0.88, dtype=np.float32)
    rgb[hat] = (0.96, 0.96, 0.95)
    rgb[soft_edge] = (0.92, 0.92, 0.92)

    alpha = np.zeros((h, w), dtype=np.float32)
    alpha[hat] = 1.0
    alpha[soft_edge] = 0.50

    log: list[str] = []
    rgb_out, alpha_out = defringe_light_bg(rgb, alpha, None, log)

    np.testing.assert_array_equal(alpha_out, alpha)
    np.testing.assert_array_equal(rgb_out, rgb)
    assert any("eligible=0 px" in line for line in log)


def test_defringe_leaves_red_bangles_and_gold_ring_inside_core_unchanged() -> None:
    h, w = 240, 240
    yy, xx = np.mgrid[:h, :w]
    body = ((xx - 120) ** 2 + (yy - 120) ** 2) <= 55 ** 2
    bangles = (xx >= 70) & (xx <= 90) & (yy >= 105) & (yy <= 135)
    gold_ring = ((xx - 155) ** 2 + (yy - 120) ** 2) <= 8 ** 2

    rgb = np.full((h, w, 3), 0.90, dtype=np.float32)
    rgb[body] = (0.74, 0.54, 0.42)  # warm skin core
    rgb[bangles] = (0.90, 0.12, 0.15)
    rgb[gold_ring] = (0.92, 0.76, 0.18)

    alpha = np.clip(ndi.gaussian_filter(body.astype(np.float32), 1.2), 0.0, 1.0).astype(np.float32)
    alpha[body] = 1.0

    log: list[str] = []
    rgb_out, alpha_out = defringe_light_bg(rgb, alpha, None, log)

    np.testing.assert_array_equal(alpha_out[bangles], alpha[bangles])
    np.testing.assert_array_equal(rgb_out[bangles], rgb[bangles])
    np.testing.assert_array_equal(alpha_out[gold_ring], alpha[gold_ring])
    np.testing.assert_array_equal(rgb_out[gold_ring], rgb[gold_ring])
    np.testing.assert_array_equal(alpha_out, alpha)


def test_defringe_dark_background_has_zero_eligible_and_identical_output() -> None:
    h, w = 200, 200
    yy, xx = np.mgrid[:h, :w]
    dist = np.sqrt((xx - 100) ** 2 + (yy - 100) ** 2)
    core = dist <= 38.0
    halo = (dist > 38.0) & (dist <= 42.0)

    rgb = np.full((h, w, 3), 0.12, dtype=np.float32)
    rgb[core] = (0.14, 0.14, 0.15)
    rgb[halo] = (0.42, 0.42, 0.43)

    alpha = np.zeros((h, w), dtype=np.float32)
    alpha[core] = 1.0
    alpha[halo] = 0.50

    log: list[str] = []
    rgb_out, alpha_out = defringe_light_bg(rgb, alpha, None, log)

    np.testing.assert_array_equal(alpha_out, alpha)
    np.testing.assert_array_equal(rgb_out, rgb)
    assert any("eligible=0 px" in line for line in log)


@pytest.mark.parametrize("tier", ["balanced", "portrait", "pro", "ultra"])
def test_defringe_runs_in_non_quick_engines(
    monkeypatch: pytest.MonkeyPatch,
    tier: str,
) -> None:
    h, w = 160, 160
    yy, xx = np.mgrid[:h, :w]
    disc = (((xx - 80) ** 2 + (yy - 80) ** 2) <= 35 ** 2).astype(np.float32)
    soft = np.clip(ndi.gaussian_filter(disc, 1.5), 0.0, 1.0).astype(np.float32)
    rgb = np.full((h, w, 3), 230, dtype=np.uint8)
    rgb[disc > 0.5] = (30, 30, 32)

    monkeypatch.setattr(models, "segment", lambda im, _m, _s: np.asarray(
        Image.fromarray(soft, mode="F").resize(im.size, Image.Resampling.BILINEAR),
        dtype=np.float32,
    ))
    monkeypatch.setattr("bg_engines.engines.pro.available_ram_gb", lambda: 8.0)
    monkeypatch.setattr("bg_engines.engines.pro._preview_has_face", lambda *_a: False)
    monkeypatch.setattr("bg_engines.engines.portrait.available_ram_gb", lambda: 8.0)

    out = ENGINES[tier].run(Image.fromarray(rgb, mode="RGB"))
    assert any(line.startswith("defringe_light_bg:") for line in out.log)


def test_defringe_golden_saree_hair_reduces_head_halo_and_preserves_area() -> None:
    assert GOLDEN_SAREE_HAIR.exists(), f"Missing golden test asset: {GOLDEN_SAREE_HAIR}"
    im = ImageOps.exif_transpose(Image.open(GOLDEN_SAREE_HAIR)).convert("RGB")
    work = im.copy()
    work.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
    rgb = np.asarray(work, dtype=np.float32) / np.float32(255.0)

    mask = models.segment(work, "isnet-general-use", 1024)
    alpha_before = refine_with_matting(rgb, mask, work_side=512, tier="portrait")
    alpha_before = remove_specks(alpha_before, 0.02)
    alpha_before = keep_main_subject(alpha_before, rgb, 0.05)

    log: list[str] = []
    rgb_after, alpha_after = defringe_light_bg(rgb, alpha_before, None, log)

    ys, _ = np.where(alpha_before > 0.5)
    y_head_end = int(ys.min() + 0.40 * (ys.max() - ys.min()))
    soft_head = (alpha_before > 0.03) & (alpha_before < 0.97)
    soft_head[y_head_end:, :] = False

    assert float(alpha_after[soft_head].mean()) < float(alpha_before[soft_head].mean())

    area_before = float((alpha_before > 0.5).sum())
    area_after = float((alpha_after > 0.5).sum())
    assert abs(area_after - area_before) / max(area_before, 1.0) <= 0.015
    assert rgb_after.dtype == np.float32
    assert alpha_after.dtype == np.float32
