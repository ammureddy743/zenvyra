from __future__ import annotations

from pathlib import Path
import sys
import time

import numpy as np
from PIL import Image, ImageOps
import pytest
from scipy import ndimage as ndi  # pyrefly: ignore[untyped-import]

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from bg_engines import ENGINES, models
from bg_engines.common import (
    _log_cleanup_delta,
    clean_hair_wall_pockets,
    decontaminate,
    defringe_light_bg,
    keep_main_subject,
    refine_with_matting,
    remove_specks,
    score_result,
)

GOLDEN_SAREE_HAIR = Path(__file__).resolve().parents[2] / "golden" / "saree_hair.jpg"


def test_cleanup_diagnostic_reports_rgb_and_alpha_counts_by_band(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BG_CLEANUP_DIAGNOSTICS", "1")
    monkeypatch.setenv("BG_DIAG_PATCH_NORM", "0,0,1,1")
    alpha = np.array([[0.2, 0.5, 0.95], [0.1, 0.8, 0.91]], dtype=np.float32)
    alpha_after = alpha.copy()
    alpha_after[0, 0] -= 0.1
    alpha_after[0, 1] -= 0.1
    alpha_after[1, 2] -= 0.1
    rgb = np.zeros((*alpha.shape, 3), dtype=np.float32)
    rgb_after = rgb.copy()
    rgb_after[0, 0, 0] = 4.0 / 255.0
    rgb_after[0, 2, 2] = 5.0 / 255.0
    rgb_after[1, 1, 0] = 4.0 / 255.0

    log: list[str] = []
    _log_cleanup_delta("synthetic", rgb, alpha, rgb_after, alpha_after, log)

    assert log[0] == (
        "cleanup_diag:synthetic alpha<0.3:rgb_gt3=1,alpha_lowered=1 "
        "alpha0.3-0.9:rgb_gt3=1,alpha_lowered=1 "
        "alpha>0.9:rgb_gt3=1,alpha_lowered=1"
    )
    assert "solid_patch_rgb_mean_before=[0.0, 0.0, 0.0] after=[0.0, 0.0, 2.5]" in log[1]


def test_cleanup_skip_flags_only_apply_in_diagnostic_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    rgb, alpha, _, _ = _make_disc_with_halo((0.10, 0.10, 0.12), (0.90, 0.90, 0.90))
    monkeypatch.delenv("BG_CLEANUP_DIAGNOSTICS", raising=False)
    monkeypatch.delenv("BG_DIAG_SKIP_DECONTAMINATE", raising=False)
    baseline = decontaminate(rgb, alpha)
    monkeypatch.setenv("BG_DIAG_SKIP_DECONTAMINATE", "1")
    normal = decontaminate(rgb, alpha)
    assert np.array_equal(normal, baseline)

    monkeypatch.setenv("BG_CLEANUP_DIAGNOSTICS", "1")
    skipped = decontaminate(rgb, alpha)
    assert np.array_equal(skipped, rgb)


def _make_disc_with_halo(
    fg_rgb: tuple[float, float, float],
    bg_rgb: tuple[float, float, float],
    halo_alpha: float = 0.55,
    h: int = 240,
    w: int = 240,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    yy, xx = np.mgrid[:h, :w]
    dist = np.sqrt((xx - w * 0.5) ** 2 + (yy - h * 0.5) ** 2)
    core = dist <= 60.0
    halo = (dist > 60.0) & (dist <= 64.0)

    rgb = np.full((h, w, 3), bg_rgb, dtype=np.float32)
    rgb[core] = fg_rgb
    # Halo is wall-contaminated edge pixel colour close to background
    halo_rgb = tuple(0.95 * b + 0.05 * f for f, b in zip(fg_rgb, bg_rgb))
    rgb[halo] = halo_rgb

    alpha = np.zeros((h, w), dtype=np.float32)
    alpha[core] = 1.0
    alpha[halo] = halo_alpha
    inner = dist <= 55.0
    return rgb, alpha, halo, inner


# 11a. dark hair disc, soft light halo, light wall -> halo alpha < 0.1, core unchanged
def test_11a_dark_hair_disc_light_halo_light_wall() -> None:
    rgb, alpha, halo, inner = _make_disc_with_halo((0.10, 0.10, 0.11), (0.90, 0.90, 0.90))
    log: list[str] = []
    rgb_out, alpha_out = defringe_light_bg(rgb, alpha, None, log)

    assert rgb_out.dtype == np.float32
    assert alpha_out.dtype == np.float32
    np.testing.assert_array_equal(alpha_out[inner], alpha[inner])
    np.testing.assert_array_equal(rgb_out[inner], rgb[inner])
    assert float(alpha_out[halo].mean()) < 0.10
    assert any("eligible=" in line and "wall_before=" in line for line in log)


# 11b. light hair disc, soft dark halo, dark wall -> halo alpha < 0.1, core unchanged
def test_11b_light_hair_disc_dark_halo_dark_wall() -> None:
    rgb, alpha, halo, inner = _make_disc_with_halo((0.92, 0.89, 0.82), (0.08, 0.08, 0.10))
    log: list[str] = []
    rgb_out, alpha_out = defringe_light_bg(rgb, alpha, None, log)

    assert rgb_out.dtype == np.float32
    assert alpha_out.dtype == np.float32
    np.testing.assert_array_equal(alpha_out[inner], alpha[inner])
    np.testing.assert_array_equal(rgb_out[inner], rgb[inner])
    assert float(alpha_out[halo].mean()) < 0.10


# 11c. bright orange / blue / green wall with dark subject -> halo alpha < 0.1
@pytest.mark.parametrize(
    "wall_rgb",
    [
        (0.95, 0.45, 0.08),  # bright orange
        (0.08, 0.30, 0.92),  # bright blue
        (0.10, 0.85, 0.20),  # bright green
    ],
)
def test_11c_coloured_walls_dark_subject(wall_rgb: tuple[float, float, float]) -> None:
    rgb, alpha, halo, inner = _make_disc_with_halo((0.10, 0.10, 0.12), wall_rgb)
    log: list[str] = []
    _, alpha_out = defringe_light_bg(rgb, alpha, None, log)

    np.testing.assert_array_equal(alpha_out[inner], alpha[inner])
    assert float(alpha_out[halo].mean()) < 0.10


# 11d. subject colour within 0.2 of wall -> skipped (logged) and alpha unchanged
def test_11d_low_contrast_subject_near_wall_is_skipped() -> None:
    h, w = 220, 220
    yy, xx = np.mgrid[:h, :w]
    dist = np.sqrt((xx - 110) ** 2 + (yy - 110) ** 2)
    core = dist <= 55.0
    soft_ring = (dist > 55.0) & (dist <= 58.0)

    rgb = np.full((h, w, 3), 0.78, dtype=np.float32)
    rgb[core] = (0.85, 0.85, 0.84)  # Euclidean distance ~ 0.114 < 0.20
    rgb[soft_ring] = (0.81, 0.81, 0.81)

    alpha = np.zeros((h, w), dtype=np.float32)
    alpha[core] = 1.0
    alpha[soft_ring] = 0.50

    log: list[str] = []
    rgb_out, alpha_out = defringe_light_bg(rgb, alpha, None, log)

    np.testing.assert_array_equal(alpha_out, alpha)
    np.testing.assert_array_equal(rgb_out, rgb)
    assert any("eligible=0 px" in line and "skipped_d_fg=" in line for line in log)
    # Confirm skipped_d_fg is non-zero
    skipped_val = int(next(l for l in log if "skipped_d_fg=" in l).split("skipped_d_fg=")[1].split()[0])
    assert skipped_val > 0


# 11e. white hat on light wall + red bangles + gold ring inside core -> all unchanged
def test_11e_protects_white_hat_red_bangles_and_gold_ring() -> None:
    h, w = 260, 260
    yy, xx = np.mgrid[:h, :w]
    body = ((xx - 130) ** 2 / 60 ** 2 + (yy - 155) ** 2 / 70 ** 2) <= 1.0
    hat = ((xx - 130) ** 2 / 44 ** 2 + (yy - 72) ** 2 / 24 ** 2) <= 1.0
    bangles = (xx >= 80) & (xx <= 98) & (yy >= 145) & (yy <= 170)
    gold_ring = ((xx - 175) ** 2 + (yy - 160) ** 2) <= 7 ** 2

    subj = body | hat | bangles | gold_ring
    rgb = np.full((h, w, 3), 0.90, dtype=np.float32)
    rgb[body] = (0.72, 0.52, 0.40)
    rgb[hat] = (0.96, 0.96, 0.95)
    rgb[bangles] = (0.90, 0.12, 0.15)
    rgb[gold_ring] = (0.94, 0.78, 0.18)

    alpha = np.clip(ndi.gaussian_filter(subj.astype(np.float32), 1.0), 0.0, 1.0).astype(np.float32)
    alpha[subj] = 1.0

    log: list[str] = []
    rgb_out, alpha_out = defringe_light_bg(rgb, alpha, None, log, union_mask=alpha)

    np.testing.assert_array_equal(alpha_out[hat], alpha[hat])
    np.testing.assert_array_equal(alpha_out[bangles], alpha[bangles])
    np.testing.assert_array_equal(rgb_out[bangles], rgb[bangles])
    np.testing.assert_array_equal(alpha_out[gold_ring], alpha[gold_ring])
    np.testing.assert_array_equal(rgb_out[gold_ring], rgb[gold_ring])


# 11f. clean product image with no soft band -> identical output, ~0.00 s overhead
def test_11f_clean_product_no_soft_band_is_noop() -> None:
    h, w = 400, 400
    yy, xx = np.mgrid[:h, :w]
    box = (xx >= 100) & (xx <= 300) & (yy >= 80) & (yy <= 320)
    rgb = np.full((h, w, 3), 0.95, dtype=np.float32)
    rgb[box] = (0.20, 0.35, 0.65)
    alpha = box.astype(np.float32)

    log: list[str] = []
    t0 = time.perf_counter()
    rgb_out, alpha_out = defringe_light_bg(rgb, alpha, None, log, union_mask=alpha)
    dt = time.perf_counter() - t0

    assert rgb_out is rgb
    assert alpha_out is alpha
    assert dt < 0.05
    assert any("eligible=0 px" in line and "(0.0" in line for line in log)


def test_score_result_flags_halo_and_wall_share() -> None:
    rgb, alpha, _, _ = _make_disc_with_halo((0.10, 0.10, 0.12), (0.90, 0.90, 0.90), halo_alpha=0.55)
    before = score_result(rgb, alpha, alpha)
    assert before["wall_share"] > 0.50
    assert before["natural_ok"] is False

    rgb_clean, alpha_clean = defringe_light_bg(rgb, alpha, None, [])
    rgb_clean = decontaminate(rgb_clean, alpha_clean)
    after = score_result(rgb_clean, alpha_clean, alpha)
    assert after["halo_black"] < 0.10
    assert after["halo_white"] < 0.10
    assert after["wall_share"] < 0.05
    assert after["natural_ok"] is True


def test_bg_debug_writes_expected_images(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rgb, alpha, _, _ = _make_disc_with_halo((0.10, 0.10, 0.12), (0.90, 0.90, 0.90))
    monkeypatch.setenv("BG_DEBUG", "1")
    log: list[str] = []
    _, _ = defringe_light_bg(rgb, alpha, None, log)
    dbg_line = next((line for line in log if line.startswith("debug_dir:")), None)
    assert dbg_line is not None
    dbg_dir = Path(dbg_line.split("debug_dir:", 1)[1].strip())
    for fname in (
        "soft_band.png",
        "eligible_mask.png",
        "B_map.png",
        "F_map.png",
        "alpha_before.png",
        "alpha_after.png",
        "cutout_black_head.png",
        "cutout_white_head.png",
    ):
        assert (dbg_dir / fname).exists(), f"Missing debug PNG: {fname}"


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
    monkeypatch.setattr("bg_engines.engines.portrait.available_ram_gb", lambda: 8.0)

    out = ENGINES[tier].run(Image.fromarray(rgb, mode="RGB"))
    assert any(line.startswith("defringe_light_bg:") for line in out.log)


@pytest.mark.parametrize(
    ("wall_rgb", "hair_rgb"),
    [
        ((0.88, 0.88, 0.88), (0.12, 0.12, 0.13)),  # light wall + dark hair
        ((0.12, 0.82, 0.25), (0.12, 0.12, 0.13)),  # green wall + dark hair
        ((0.08, 0.08, 0.10), (0.92, 0.88, 0.78)),  # dark wall + light blonde hair
    ],
)
def test_clean_hair_wall_pockets_universal_walls_and_group_positions(
    wall_rgb: tuple[float, float, float],
    hair_rgb: tuple[float, float, float],
) -> None:
    h, w = 360, 360
    yy, xx = np.mgrid[:h, :w]
    # Place two separate subjects (tall left + shorter right) so upper-head fallback covers multi-subject photos
    d1 = np.sqrt((xx - 95) ** 2 + (yy - 125) ** 2)
    d2 = np.sqrt((xx - 260) ** 2 + (yy - 220) ** 2)
    rgb = np.full((h, w, 3), wall_rgb, dtype=np.float32)
    rgb[(d1 <= 65) | (d2 <= 65)] = hair_rgb
    # Outer opaque halo pockets behind upper hair of both subjects (<5% of total subject area)
    pockets = ((d1 > 65) & (d1 <= 71) & (yy < 120)) | ((d2 > 65) & (d2 <= 71) & (yy < 215))
    curl_strands = pockets & ((xx % 4) == 0)
    rgb[curl_strands] = hair_rgb
    alpha = ((d1 <= 65) | (d2 <= 65) | pockets).astype(np.float32)

    out_alpha = clean_hair_wall_pockets(rgb, alpha, [])
    assert out_alpha.dtype == np.float32
    np.testing.assert_array_equal(out_alpha[(d1 <= 58) | (d2 <= 58)], alpha[(d1 <= 58) | (d2 <= 58)])
    assert float(out_alpha[pockets & (~curl_strands)].mean()) < 0.20


def test_clean_hair_wall_pockets_preserves_white_hat_and_warm_flowers() -> None:
    h, w = 240, 240
    yy, xx = np.mgrid[:h, :w]
    hat = ((xx - 120) ** 2 / 42 ** 2 + (yy - 70) ** 2 / 24 ** 2) <= 1.0
    hair = ((xx - 120) ** 2 / 36 ** 2 + (yy - 100) ** 2 / 22 ** 2) <= 1.0
    flowers = ((xx - 120) ** 2 + (yy - 125) ** 2) <= 10 ** 2
    rgb = np.full((h, w, 3), 0.72, dtype=np.float32)
    rgb[hair] = (0.12, 0.12, 0.13)
    rgb[hat] = (0.95, 0.95, 0.94)
    rgb[flowers] = (0.92, 0.88, 0.65)
    alpha = (hat | hair | flowers).astype(np.float32)

    out_alpha = clean_hair_wall_pockets(rgb, alpha, [])
    np.testing.assert_array_equal(out_alpha[hat], alpha[hat])
    np.testing.assert_array_equal(out_alpha[flowers], alpha[flowers])


def test_defringe_prevents_chromatic_flower_bleed_into_neutral_hair() -> None:
    h, w = 240, 240
    yy, xx = np.mgrid[:h, :w]
    hair = ((xx - 120) ** 2 + (yy - 120) ** 2) <= 55 ** 2
    flowers = ((xx - 82) ** 2 + (yy - 115) ** 2) <= 12 ** 2
    halo = (np.sqrt((xx - 120) ** 2 + (yy - 120) ** 2) > 55.0) & (
        np.sqrt((xx - 120) ** 2 + (yy - 120) ** 2) <= 60.0
    ) & (xx < 95)

    rgb = np.full((h, w, 3), (0.82, 0.82, 0.82), dtype=np.float32)
    rgb[hair] = (0.14, 0.14, 0.14)
    rgb[flowers] = (0.94, 0.82, 0.12)
    rgb[halo] = (0.64, 0.64, 0.64)

    alpha = np.zeros((h, w), dtype=np.float32)
    alpha[hair | flowers] = 1.0
    alpha[halo] = 0.55

    rgb_out, alpha_out = defringe_light_bg(rgb, alpha, None, [], passes=2)
    rgb_out = decontaminate(rgb_out, alpha_out)

    np.testing.assert_array_equal(rgb_out[flowers], rgb[flowers])
    assert float(alpha_out[halo].mean()) < 0.35
    assert float((rgb_out[halo].max(axis=-1) - rgb_out[halo].min(axis=-1)).mean()) < 0.08


# 12. Golden saree portrait: halo_black < 0.10, halo_white < 0.10, area change < 1.5%
def test_12_golden_saree_hair_halo_and_area(monkeypatch: pytest.MonkeyPatch) -> None:
    assert GOLDEN_SAREE_HAIR.exists(), f"Missing golden test asset: {GOLDEN_SAREE_HAIR}"
    monkeypatch.setenv("BG_DEBUG", "1")
    im = ImageOps.exif_transpose(Image.open(GOLDEN_SAREE_HAIR)).convert("RGB")
    work = im.copy()
    work.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
    rgb = np.asarray(work, dtype=np.float32) / np.float32(255.0)

    mask = models.segment(work, "isnet-general-use", 1024)
    alpha_before = refine_with_matting(rgb, mask, work_side=512, tier="pro")
    alpha_before = remove_specks(alpha_before, 0.02)
    alpha_before = keep_main_subject(alpha_before, rgb, 0.05)

    log: list[str] = []
    alpha_clean = clean_hair_wall_pockets(rgb, alpha_before, log)
    rgb_after, alpha_after = defringe_light_bg(rgb, alpha_clean, None, log, union_mask=mask)
    rgb_after = decontaminate(rgb_after, alpha_after)

    ys, _ = np.where(alpha_before > 0.5)
    y_head_end = int(ys.min() + 0.40 * (ys.max() - ys.min()))
    soft_head = (alpha_before > 0.03) & (alpha_before < 0.97)
    soft_head[y_head_end:, :] = False
    assert float(alpha_after[soft_head].mean()) < float(alpha_before[soft_head].mean())

    area_before = float((alpha_before > 0.5).sum())
    area_after = float((alpha_after > 0.5).sum())
    assert abs(area_after - area_before) / max(area_before, 1.0) < 0.015

    metrics = score_result(rgb_after, alpha_after, mask)
    assert metrics["halo_black"] < 0.10
    assert metrics["halo_white"] < 0.10
    assert rgb_after.dtype == np.float32
    assert alpha_after.dtype == np.float32
