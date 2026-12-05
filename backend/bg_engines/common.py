"""Shared building blocks. Every function is photo-agnostic and works on float32 [0, 1] arrays."""
from __future__ import annotations

import gc
import os
import time
from typing import Any, Callable, cast

import numpy as np
from PIL import Image
from scipy import ndimage as ndi  # pyrefly: ignore[untyped-import]

from .runtime import checkpoint, timed_stage


# ----------------------------------------------------------------------------- basics
def resize_f32(arr: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """Resize a float32 [0,1] array (2D or HxWx3) to (w, h) without uint8 quantization."""
    if arr.shape[1] == size[0] and arr.shape[0] == size[1]:
        return arr
    if arr.ndim == 2:
        out = Image.fromarray(arr.astype(np.float32), mode="F").resize(size, Image.Resampling.BICUBIC)
        return np.clip(np.asarray(out, dtype=np.float32), 0.0, 1.0)
    chans = [resize_f32(arr[:, :, c], size) for c in range(arr.shape[2])]
    return np.stack(chans, axis=2)


def luma(rgb: np.ndarray) -> np.ndarray:
    return 0.299 * rgb[..., 0] + 0.587 * rgb[..., 1] + 0.114 * rgb[..., 2]


def chroma(rgb: np.ndarray) -> np.ndarray:
    return rgb.max(axis=-1) - rgb.min(axis=-1)


def small_side(shape: tuple[int, int], target: int = 800) -> tuple[float, tuple[int, int]]:
    """Scale factor + (w, h) for a cheap working copy."""
    s = min(1.0, target / float(max(shape)))
    return s, (max(1, round(shape[1] * s)), max(1, round(shape[0] * s)))


def available_ram_gb() -> float:
    """Best-effort available RAM, respecting container (cgroup) limits."""
    avail = 8.0
    try:
        if os.path.exists("/proc/meminfo"):
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        avail = float(line.split()[1]) / 1024 ** 2
        for lim, use in (
            ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
            ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes"),
        ):
            if os.path.exists(lim) and os.path.exists(use):
                with open(lim) as f_lim, open(use) as f_use:
                    raw = f_lim.read().strip()
                    used_raw = f_use.read().strip()
                if raw.isdigit() and used_raw.isdigit() and int(raw) < (1 << 50):
                    avail = min(avail, (int(raw) - int(used_raw)) / 1024 ** 3)
                    break
    except Exception:
        pass
    return avail


def free_memory() -> None:
    gc.collect()


# ----------------------------------------------------------------------------- safety guard
def safe_step(
    name: str,
    alpha: np.ndarray,
    fn: Callable[[np.ndarray], np.ndarray],
    max_removed: float,
    log: list[str],
) -> np.ndarray:
    """Run a destructive cleanup step; revert it if it removes too much of the subject."""
    try:
        after = fn(alpha)
    except Exception as exc:  # never let a cleanup step kill the request
        log.append(f"{name}: FAILED ({exc!r}) -> skipped")
        return alpha
    removed = float(np.clip(alpha - after, 0, None).sum()) / max(float(alpha.sum()), 1e-6)
    if removed > max_removed:
        log.append(f"{name}: reverted (would remove {removed:.0%} > {max_removed:.0%})")
        return alpha
    log.append(f"{name}: ok (removed {removed:.1%})")
    return after


# ----------------------------------------------------------------------------- analysis
@timed_stage("analysis")
def analyze(rgb: np.ndarray, mask: np.ndarray) -> dict:
    """Cheap facts about the photo that drive adaptive steps."""
    lum = luma(rgb)
    bg = mask < 0.02
    if bg.sum() < 200:
        bg = mask <= np.percentile(mask, 10)
    core = mask > 0.97
    edge = core & ~ndi.binary_erosion(core, iterations=max(3, round(0.01 * min(mask.shape))))
    return {
        "bg_luma": float(np.median(lum[bg])) if bg.any() else 0.5,
        "edge_luma": float(np.median(lum[edge])) if edge.any() else 0.5,
        "area_frac": float((mask > 0.5).mean()),
    }


# ----------------------------------------------------------------------------- matting
def _uncertain_boxes(band: np.ndarray, merge_gap: int = 64, max_boxes: int = 12) -> list[tuple[int, int, int, int]]:
    labels, count = ndi.label(band)
    boxes: list[list[int]] = []
    for sl in ndi.find_objects(labels, max_label=count):
        if sl is not None:
            boxes.append([sl[1].start, sl[0].start, sl[1].stop, sl[0].stop])

    def gap(a: list[int], b: list[int]) -> float:
        dx = max(0, a[0] - b[2], b[0] - a[2])
        dy = max(0, a[1] - b[3], b[1] - a[3])
        return float((dx * dx + dy * dy) ** 0.5)

    while len(boxes) > 1:
        best: tuple[float, int, int] | None = None
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                d = gap(boxes[i], boxes[j])
                if d < merge_gap and (best is None or d < best[0]):
                    best = (d, i, j)
        if best is None:
            break
        _, i, j = best
        boxes[i] = [
            min(boxes[i][0], boxes[j][0]), min(boxes[i][1], boxes[j][1]),
            max(boxes[i][2], boxes[j][2]), max(boxes[i][3], boxes[j][3]),
        ]
        boxes.pop(j)

    while len(boxes) > max_boxes:
        closest = min(
            ((gap(boxes[i], boxes[j]), i, j) for i in range(len(boxes)) for j in range(i + 1, len(boxes))),
            key=lambda x: x[0],
        )
        _, i, j = closest
        boxes[i] = [min(boxes[i][0], boxes[j][0]), min(boxes[i][1], boxes[j][1]),
                    max(boxes[i][2], boxes[j][2]), max(boxes[i][3], boxes[j][3])]
        boxes.pop(j)
    return [(box[0], box[1], box[2], box[3]) for box in boxes]


def _matting_budget(tier: str) -> float:
    raw = os.getenv("BG_MATTING_BUDGET_S")
    if raw is not None:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return {"balanced": 3.0, "portrait": 3.5, "pro": 5.0, "ultra": 8.0}.get(tier, 3.5)


@timed_stage("matting")
def refine_with_matting(
    rgb: np.ndarray,
    mask: np.ndarray,
    work_side: int = 900,
    tier: str = "pro",
    log: list[str] | None = None,
    clock: Callable[[], float] = time.perf_counter,
) -> np.ndarray:
    """Refine only disconnected uncertain edge crops, preserving the model mask elsewhere."""
    started = clock()
    h, w = mask.shape
    max_cap = 800 if tier == "ultra" else 448
    side_cap = min(max_cap, max(64, work_side))
    uncertain = (mask > 0.08) & (mask < 0.85)
    band = ndi.binary_dilation(uncertain, iterations=2)
    if float(band.mean()) < 0.004:
        return mask
    boxes = _uncertain_boxes(band)
    if not boxes:
        return mask
    try:
        import pymatting
    except Exception:
        return mask

    budget = _matting_budget(tier)
    refined = mask.copy()
    budget_hit = False
    for x0, y0, x1, y1 in boxes:
        checkpoint("matting crop")
        if clock() - started >= budget:
            budget_hit = True
            break
        x0, y0 = max(0, x0 - 32), max(0, y0 - 32)
        x1, y1 = min(w, x1 + 32), min(h, y1 + 32)
        crop_mask = mask[y0:y1, x0:x1]
        crop_band = band[y0:y1, x0:x1]
        crop_rgb = rgb[y0:y1, x0:x1]
        ch, cw = crop_mask.shape
        scale = min(1.0, side_cap / float(max(ch, cw)))
        mw, mh = max(1, round(cw * scale)), max(1, round(ch * scale))
        m = resize_f32(crop_mask, (mw, mh))
        image = resize_f32(crop_rgb, (mw, mh)).astype(np.float64)
        fg = ndi.binary_erosion(m >= 0.88, iterations=max(1, round(2 * scale)))
        bg = ~ndi.binary_dilation(m > 0.06, iterations=max(1, round(3 * scale)))
        tri = np.full(m.shape, 0.5, dtype=np.float64)
        tri[bg] = 0.0
        tri[fg] = 1.0
        if not fg.any() or not bg.any():
            continue
        alpha = None
        try:
            checkpoint("matting lkm")
            alpha = pymatting.estimate_alpha_lkm(
                image, tri, cg_kwargs={"maxiter": 80, "rtol": 4e-3}
            )
        except Exception:
            alpha = None
        if clock() - started >= budget:
            budget_hit = True
            break
        if alpha is None and max(m.shape) < 400:
            try:
                checkpoint("matting cf")
                preconditioner = pymatting.ichol if max(m.shape) < 256 else pymatting.jacobi
                alpha = pymatting.estimate_alpha_cf(
                    image,
                    tri,
                    preconditioner=preconditioner,
                    cg_kwargs={"maxiter": 80, "rtol": 4e-3},
                )
            except Exception:
                alpha = None
        if clock() - started >= budget:
            budget_hit = True
            break
        if alpha is None:
            continue
        alpha = np.clip(np.asarray(alpha, dtype=np.float32), 0.0, 1.0)
        alpha_crop = resize_f32(alpha, (cw, ch)) if alpha.shape != (ch, cw) else alpha
        view = refined[y0:y1, x0:x1]
        view[crop_band] = alpha_crop[crop_band]
        del image, m, alpha_crop, alpha

    if budget_hit and log is not None:
        log.append("matting budget hit")
    return refined


def _local_bg_map(rgb: np.ndarray, alpha: np.ndarray, fallback_luma: float) -> tuple[np.ndarray, np.ndarray]:
    """Estimate smooth local background RGB and luminance from sure-background pixels."""
    bg = alpha < 0.04
    if int(bg.sum()) < 100:
        bg = alpha <= np.percentile(alpha, 10)
    if not bg.any():
        bg_rgb = np.full_like(rgb, fallback_luma, dtype=np.float32)
        return bg_rgb, np.full(alpha.shape, fallback_luma, dtype=np.float32)
    s, size = small_side(alpha.shape, target=400)
    rgb_s = resize_f32(rgb, size)
    bg_s = resize_f32(bg.astype(np.float32), size) > 0.5
    if not bg_s.any():
        bg_s = resize_f32(alpha, size) <= np.percentile(alpha, 10)
    idx = cast(np.ndarray, ndi.distance_transform_edt(~bg_s, return_distances=False, return_indices=True))
    filled_s = rgb_s[idx[0], idx[1]]
    sigma = max(4.0, 0.03 * min(size))
    for c in range(3):
        filled_s[:, :, c] = ndi.gaussian_filter(filled_s[:, :, c], sigma)
    bg_rgb = resize_f32(filled_s, (alpha.shape[1], alpha.shape[0]))
    return bg_rgb, luma(bg_rgb)


# ----------------------------------------------------------------------------- colour cleanup
@timed_stage("decontaminate")
def decontaminate(rgb: np.ndarray, alpha: np.ndarray, strength: float = 0.85) -> np.ndarray:
    """Edge pixels unmix background spill and blend toward nearest solid subject colour."""
    solid = alpha > 0.96
    eroded = ndi.binary_erosion(solid, iterations=1)
    if eroded.any():
        solid = eroded
    if not solid.any():
        return rgb
    idx = cast(np.ndarray, ndi.distance_transform_edt(~solid, return_distances=False, return_indices=True))
    nearest = rgb[idx[0], idx[1]]
    band = ((alpha > 0.01) & (alpha < 0.96) & (luma(rgb) >= 0.25)).astype(np.float32)
    w = np.clip(1.0 - np.clip((alpha - 0.55) / 0.41, 0.0, 1.0) * 0.35, 0.0, 1.0) * band
    return ((1.0 - w[..., None]) * rgb + w[..., None] * nearest).astype(np.float32)


@timed_stage("defringe")
def defringe_light_bg(rgb: np.ndarray, alpha: np.ndarray, stats: dict, log: list[str]):
    """Dark hair/edges over a LIGHT wall: local background unmix + difference matting. Skips itself otherwise."""
    if not (stats["bg_luma"] > 0.50 and stats["edge_luma"] < 0.55):
        log.append("defringe_light_bg: skipped (not dark-edge-on-light-bg)")
        return rgb, alpha
    lum = luma(rgb)
    ch = chroma(rgb)
    core = ndi.binary_erosion(alpha > 0.96, iterations=max(2, round(0.005 * min(alpha.shape)))) & (lum < 0.32) & (ch < 0.22)
    if core.sum() < 120:
        log.append("defringe_light_bg: skipped (no dark core)")
        return rgb, alpha

    dist, idx = cast(
        tuple[np.ndarray, np.ndarray],
        ndi.distance_transform_edt(~core, return_distances=True, return_indices=True),
    )
    hair_rgb = rgb[idx[0], idx[1]].copy()
    # Keep target hair color genuinely dark (true hair interior, not lit scalp/border)
    h_lum = luma(hair_rgb)
    scale_dark = np.where(h_lum > 0.18, 0.18 / np.maximum(h_lum, 1e-4), 1.0).astype(np.float32)
    hair_rgb = np.clip(hair_rgb * scale_dark[..., None], 0.0, 1.0)
    hair_lum = np.clip(luma(hair_rgb), 0.02, 0.22)

    bg_rgb, bg_lum = _local_bg_map(rgb, alpha, float(stats["bg_luma"]))
    max_dist = max(8.0, 0.025 * min(alpha.shape))
    bright_fg = ndi.binary_dilation(
        (alpha > 0.88) & (lum > 0.45),
        iterations=max(6, round(0.015 * min(alpha.shape))),
    )
    band = (alpha > 0.02) & (alpha < 0.72) & (dist <= max_dist) & (~bright_fg)
    warm = rgb[..., 0] - rgb[..., 2]
    # Keep skin/gold/yellow/light clothing untouched; target only outer neutral wall haze near dark hair.
    eligible = band & (ch < 0.16) & (warm < 0.075) & (lum > 0.25)
    if not eligible.any():
        log.append("defringe_light_bg: skipped (no hazy pixels near dark hair)")
        return rgb, alpha

    a_diff = np.clip((bg_lum - lum) / np.maximum(bg_lum - hair_lum, 0.22), 0.0, 1.0)
    # Conservatively attenuate only outer pixels closely matching the local bright wall.
    dist_bg = np.linalg.norm(rgb - bg_rgb, axis=-1)
    wallness = 1.0 - np.clip((dist_bg - 0.06) / 0.24, 0.0, 1.0)
    wallness = wallness * wallness * (3.0 - 2.0 * wallness)
    bright_gate = np.clip((lum - 0.42) / 0.18, 0.0, 1.0)
    a_clean = np.minimum(alpha, a_diff) * (1.0 - 0.85 * wallness * bright_gate)

    w_a = np.clip(ndi.gaussian_filter(eligible.astype(np.float32), 1.0) * 1.4, 0.0, 1.0)
    new_alpha = (1.0 - w_a) * alpha + w_a * a_clean
    w_rgb = np.maximum(eligible.astype(np.float32), w_a)
    new_rgb = (1.0 - w_rgb[..., None]) * rgb + w_rgb[..., None] * hair_rgb
    log.append(f"defringe_light_bg: ran on {int(eligible.sum())} px")
    return new_rgb.astype(np.float32), new_alpha.astype(np.float32)


# ----------------------------------------------------------------------------- object cleanup
@timed_stage("remove_specks")
def remove_specks(alpha: np.ndarray, rel: float = 0.02) -> np.ndarray:
    """Drop small detached fragments (<rel of the largest piece)."""
    _, size = small_side(alpha.shape, target=640)
    preview = resize_f32(alpha, size)
    lab, n = ndi.label(preview > 0.05)
    if n <= 1:
        return alpha
    sizes = np.bincount(lab.ravel())
    sizes[0] = 0
    keep = sizes >= rel * sizes.max()
    keep[0] = False
    keep_small = keep[lab].astype(np.uint8) * 255
    keep_full = np.asarray(
        Image.fromarray(keep_small, mode="L").resize(
            (alpha.shape[1], alpha.shape[0]), Image.Resampling.NEAREST
        ),
        dtype=np.uint8,
    ) > 0
    return alpha * keep_full


@timed_stage("keep_main_subject")
def keep_main_subject(alpha: np.ndarray, rgb: np.ndarray, min_rel_area: float = 0.10, log: list[str] | None = None):
    """Keep the main subject(s); drop signs, text, shelves and other leftovers. Group photos keep everyone."""
    s, size = small_side(alpha.shape, target=640)
    a = resize_f32(alpha, size)
    img = resize_f32(rgb, size)
    core = a > 0.5
    if not core.any():
        return alpha
    r = max(2, round(0.015 * min(a.shape)))
    opened = ndi.binary_opening(core, structure=np.ones((2 * r + 1, 2 * r + 1)))
    if not opened.any():
        opened = core
    lab, n = ndi.label(opened)
    sizes = np.bincount(lab.ravel())
    sizes[0] = 0
    keep_ids = np.where(sizes >= min_rel_area * sizes.max())[0]
    keep_core = np.isin(lab, keep_ids[keep_ids > 0])
    # Propagate through connected subject limbs/arms/clothing first, then recover soft outer edge detail
    attached = ndi.binary_dilation(keep_core, iterations=-1, mask=(a > 0.25)) | keep_core
    n_it = max(3, round(0.012 * min(a.shape)))
    keep = ndi.binary_dilation(attached, iterations=n_it, mask=(a > 0.03)) | attached
    # Guard margin ensures smoothing at the mask edge never dims or blurs clean clothing/skin borders.
    safe_zone = ndi.binary_dilation(keep, iterations=3)
    full = resize_f32(ndi.gaussian_filter(safe_zone.astype(np.float32), 1.0), (alpha.shape[1], alpha.shape[0]))
    dropped = 1.0 - float(keep.sum()) / max(float(core.sum()), 1.0)
    if log is not None:
        log.append(f"keep_main_subject: kept {int((keep_ids > 0).sum())} piece(s), dropped ~{max(dropped, 0):.1%} of subject area")
    return alpha * full


def remove_background_text(
    alpha: np.ndarray,
    log: list[str] | None = None,
    min_rel_core: float = 0.10,
    rgb: np.ndarray | None = None,
) -> np.ndarray:
    """Drop detached background text, letters, and signs while preserving subjects and attached limbs/hair."""
    _, size = small_side(alpha.shape, target=1000)
    a = resize_f32(alpha, size)
    solid = a > 0.45
    if not solid.any():
        return alpha

    r_open = max(2, round(0.012 * min(a.shape)))
    opened = ndi.binary_opening(solid, structure=np.ones((2 * r_open + 1, 2 * r_open + 1)))
    if not opened.any():
        # Pure text/wire graphic with no thick subject core — leave untouched.
        return alpha

    lab, n = ndi.label(opened)
    if n == 0:
        return alpha
    sizes = np.bincount(lab.ravel())
    sizes[0] = 0
    keep_ids = np.where(sizes >= min_rel_core * sizes.max())[0]
    keep_ids = keep_ids[keep_ids > 0]
    if keep_ids.size == 0:
        return alpha
    main_cores = np.isin(lab, keep_ids)

    attach_mask = a > 0.45
    if rgb is not None:
        rgb_s = resize_f32(rgb, size)
        bg_rgb_s, _ = _local_bg_map(rgb_s, a, 0.5)
        wall_gap = np.linalg.norm(rgb_s - bg_rgb_s, axis=-1) < 0.11
        attach_mask = attach_mask & ((~wall_gap) | main_cores)

    # Full geodesic propagation inside confident non-wall subject pixels keeps limbs intact,
    # while never jumping across background-colored gaps into nearby wall letters or logos.
    attached = ndi.binary_dilation(main_cores, iterations=-1, mask=attach_mask) | main_cores
    # Recover soft edge hair/feather connected to the subject, plus a 1px guard margin.
    n_hair = max(2, round(0.004 * min(a.shape)))
    soft_attached = ndi.binary_dilation(attached, iterations=n_hair, mask=(a > 0.03)) | attached
    fg_any = a > 0.03
    if not (fg_any & ~soft_attached).any():
        return alpha

    safe_zone = ndi.binary_dilation(soft_attached, iterations=1)
    keep_full = resize_f32(
        ndi.gaussian_filter(safe_zone.astype(np.float32), 1.0),
        (alpha.shape[1], alpha.shape[0]),
    )
    removed_px = int(((a > 0.08) & ~safe_zone).sum())
    if log is not None and removed_px > 0:
        log.append(f"remove_bg_text: dropped {removed_px} detached background/text px")
    return np.clip(alpha * keep_full, 0.0, 1.0).astype(np.float32)


@timed_stage("restore_thick_regions")
def restore_thick_regions(alpha: np.ndarray, union_mask: np.ndarray, log: list[str]) -> np.ndarray:
    """Cleanup steps must never delete thick parts (white hat, white dress). Restore them from the mask."""
    s, size = small_side(alpha.shape, target=640)
    a = resize_f32(alpha, size)
    m = resize_f32(union_mask, size)
    r = max(3, round(0.015 * min(m.shape)))
    thick = ndi.binary_opening(m > 0.8, structure=np.ones((2 * r + 1, 2 * r + 1)))
    removed = thick & (a < 0.3)
    lab, n = ndi.label(removed)
    if n == 0:
        return alpha
    subject_area = float((m > 0.5).sum())
    touching = ndi.binary_dilation(a > 0.8, iterations=3)
    restore = np.zeros_like(removed)
    count = 0
    for i in range(1, n + 1):
        comp = lab == i
        if comp.sum() >= 0.01 * subject_area and (comp & touching).any():
            restore |= comp
            count += 1
    if not count:
        return alpha
    soft = ndi.gaussian_filter(restore.astype(np.float32), 1.5)
    soft = resize_f32(soft, (alpha.shape[1], alpha.shape[0]))
    log.append(f"restore_thick_regions: restored {count} region(s)")
    return np.maximum(alpha, soft * union_mask)


def _detect_face_ellipse(rgb_s: np.ndarray, alpha_s: np.ndarray) -> np.ndarray:
    """Detect skin-colored upper subject region and return an exclusion ellipse mask."""
    h, w = alpha_s.shape
    subj = alpha_s > 0.5
    if not subj.any():
        return np.zeros((h, w), dtype=bool)
    ys_s, _ = np.where(subj)
    mid_y = (int(ys_s.min()) + int(ys_s.max())) * 0.5
    yy, xx = np.mgrid[:h, :w]

    rgb_u8 = np.clip(np.rint(rgb_s * 255.0), 0, 255).astype(np.uint8)
    ycbcr = np.asarray(Image.fromarray(rgb_u8, "RGB").convert("YCbCr"))
    cb = ycbcr[:, :, 1]
    cr = ycbcr[:, :, 2]
    skin = subj & (yy <= mid_y) & (cb >= 77) & (cb <= 127) & (cr >= 133) & (cr <= 173)
    if int(skin.sum()) < 25:
        return np.zeros((h, w), dtype=bool)

    lab, n = ndi.label(skin)
    if n == 0:
        return np.zeros((h, w), dtype=bool)
    sizes = np.bincount(lab.ravel())
    sizes[0] = 0
    best = int(np.argmax(sizes))
    if best == 0 or sizes[best] < 25:
        return np.zeros((h, w), dtype=bool)
    fy, fx = np.where(lab == best)
    cy = 0.5 * (float(fy.min()) + float(fy.max()))
    cx = 0.5 * (float(fx.min()) + float(fx.max()))
    ry = max(4.0, 0.65 * (float(fy.max() - fy.min()) + 1.0))
    rx = max(4.0, 0.65 * (float(fx.max() - fx.min()) + 1.0))
    return (((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2) <= 1.0


@timed_stage("remove_foreign_fringe")
def remove_foreign_fringe(
    rgb: np.ndarray,
    alpha: np.ndarray,
    first_mask: np.ndarray | None = None,
    log: list[str] | None = None,
) -> np.ndarray:
    """Remove small (<4% of subject) soft foreign-colour blobs regardless of hue, protecting core, face, and thick regions."""
    _, size = small_side(alpha.shape, target=800)
    rgb_s = resize_f32(rgb, size)
    alpha_s = resize_f32(alpha, size)
    mask_s = resize_f32(first_mask, size) if first_mask is not None else alpha_s

    subj = alpha_s > 0.5
    subj_area = float(subj.sum())
    if subj_area < 20:
        return alpha

    r_erode = max(2, round(0.005 * min(alpha_s.shape)))
    core = ndi.binary_erosion(alpha_s > 0.95, iterations=r_erode)
    if not core.any():
        core = alpha_s > 0.92
    if not core.any():
        return alpha

    dist_to_core, idx = cast(
        tuple[np.ndarray, np.ndarray],
        ndi.distance_transform_edt(~core, return_distances=True, return_indices=True),
    )
    nearest_rgb = rgb_s[idx[0], idx[1]]
    colour_dist = np.linalg.norm(rgb_s - nearest_rgb, axis=-1)

    zone = (alpha_s > 0.03) & (dist_to_core >= 3) & ~core
    foreign = zone & (colour_dist > 0.30) & (alpha_s < 0.75)
    if not foreign.any():
        return alpha

    # Protect face ellipse and thick regions (e.g. white hat / thick accessories)
    face_ellipse = _detect_face_ellipse(rgb_s, alpha_s)
    r_thick = max(3, round(0.015 * min(mask_s.shape)))
    thick_prot = ndi.binary_opening(mask_s > 0.8, structure=np.ones((2 * r_thick + 1, 2 * r_thick + 1)))
    if thick_prot.any():
        thick_prot = ndi.binary_dilation(thick_prot, iterations=2)
    foreign &= ~face_ellipse & ~thick_prot
    if not foreign.any():
        return alpha

    lab, n = ndi.label(foreign)
    if n == 0:
        return alpha
    sizes = np.bincount(lab.ravel())
    sizes[0] = 0
    small_ids = np.where((sizes > 0) & (sizes < 0.04 * subj_area))[0]
    if small_ids.size == 0:
        return alpha

    kill_mask = np.isin(lab, small_ids)
    kill_soft_s = np.clip(ndi.gaussian_filter(kill_mask.astype(np.float32), 1.0), 0.0, 1.0)
    kill_full = resize_f32(kill_soft_s, (alpha.shape[1], alpha.shape[0]))
    out = np.clip(alpha * (1.0 - kill_full), 0.0, 1.0).astype(np.float32)
    if log is not None:
        log.append(f"remove_foreign_fringe: targeted {int(kill_mask.sum())} small-scale px")
    return out


def apply_consensus(
    alpha: np.ndarray,
    mask_a: np.ndarray,
    mask_b: np.ndarray | None,
    union_alpha: np.ndarray,
    log: list[str] | None = None,
) -> np.ndarray:
    """Attenuate uncertain pixels where primary (A) and person (B) models disagree, protecting core and thick regions."""
    if mask_b is None:
        if log is not None:
            log.append("consensus: skipped (single model / low RAM)")
        return alpha

    h, w = alpha.shape
    a_m = resize_f32(mask_a, (w, h)) if mask_a.shape != alpha.shape else mask_a
    b_m = resize_f32(mask_b, (w, h)) if mask_b.shape != alpha.shape else mask_b
    u_m = resize_f32(union_alpha, (w, h)) if union_alpha.shape != alpha.shape else union_alpha

    r_erode = max(2, round(0.005 * min(h, w)))
    agreed_core = ndi.binary_erosion((a_m > 0.85) & (b_m > 0.5), iterations=r_erode)
    b_core = ndi.binary_erosion(b_m > 0.8, iterations=max(1, r_erode // 2))
    core = agreed_core if agreed_core.any() else (b_core if b_core.any() else alpha > 0.92)
    dist_to_core = (
        cast(np.ndarray, ndi.distance_transform_edt(~core, return_distances=True, return_indices=False))
        if core.any()
        else np.full((h, w), 100.0, dtype=np.float32)
    )
    b_solid = b_m > 0.5
    dist_to_b = (
        cast(np.ndarray, ndi.distance_transform_edt(~b_solid, return_distances=True, return_indices=False))
        if b_solid.any()
        else np.full((h, w), 100.0, dtype=np.float32)
    )

    r_thick = max(3, round(0.015 * min(u_m.shape)))
    # Protect thick person regions confirmed by B, plus thick clothing (white dress/skirt)
    # caught by A inside the portrait envelope (below a torso core or between people).
    thick_person = ndi.binary_opening(b_m > 0.75, structure=np.ones((2 * r_thick + 1, 2 * r_thick + 1)))
    thick_a = ndi.binary_opening(a_m > 0.70, structure=np.ones((2 * r_thick + 1, 2 * r_thick + 1)))
    b_solid_eroded = ndi.binary_erosion(b_m > 0.75, iterations=max(2, round(0.015 * min(h, w))))
    above_b = np.maximum.accumulate(b_solid_eroded, axis=0) if b_solid_eroded.any() else np.zeros((h, w), dtype=bool)
    has_left = np.maximum.accumulate(b_solid, axis=1)
    has_right = np.maximum.accumulate(b_solid[:, ::-1], axis=1)[:, ::-1]
    portrait_envelope = above_b | (has_left & has_right)

    clothing_from_a = np.zeros((h, w), dtype=bool)
    cand_cloth = thick_a & (b_m < 0.45)
    if cand_cloth.any():
        c_lab, c_n = ndi.label(cand_cloth)
        for i in range(1, c_n + 1):
            comp = c_lab == i
            if float((comp & portrait_envelope).sum()) >= 0.60 * float(comp.sum()):
                clothing_from_a |= comp

    protected = thick_person | clothing_from_a
    only_a_zone = (
        (a_m > 0.35)
        & (b_m < 0.45)
        & ((a_m - b_m) > 0.30)
        & (~protected)
        & (dist_to_core >= 3.0)
    )
    far_seed = only_a_zone & (dist_to_b >= max(6.0, 0.012 * min(h, w)))
    attached_prop_a = (
        ndi.binary_dilation(far_seed, iterations=-1, mask=only_a_zone) | far_seed
        if far_seed.any()
        else np.zeros((h, w), dtype=bool)
    )

    # 1. Classic soft disagreements from either model outside solid agreed cores
    disagree_soft = (
        (np.abs(a_m - b_m) > 0.4)
        & (u_m > 0.03)
        & (u_m < 0.9)
        & (dist_to_core >= 3)
        & (~protected)
    )
    # 2. High-confidence wall letters, signs, or studio props grabbed only by general model A
    extra_bg_from_a = only_a_zone & (((u_m < 0.92) & (dist_to_b >= 2.0)) | attached_prop_a)
    disagree = disagree_soft | extra_bg_from_a
    if not disagree.any():
        return alpha

    soft_disagree = np.clip(ndi.gaussian_filter(disagree.astype(np.float32), sigma=1.2), 0.0, 1.0)
    keep_factor = np.where(soft_disagree > 0.85, 0.0, 1.0 - soft_disagree)
    return np.clip(alpha * keep_factor, 0.0, 1.0).astype(np.float32)


def score_result(
    rgb: np.ndarray,
    alpha: np.ndarray,
    first_mask: np.ndarray | None,
    stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute cutout quality metrics (fragment_count, area_ratio, halo_score, fringe_score, ok)."""
    _, size = small_side(alpha.shape, target=800)
    rgb_s = resize_f32(rgb, size)
    a_s = resize_f32(alpha, size)
    m_s = resize_f32(first_mask, size) if first_mask is not None else a_s

    if stats is None:
        stats = analyze(rgb_s, m_s)

    # 1. fragment_count: connected components with alpha > 0.05 and area > 0.5% of the largest
    lab, n = ndi.label(a_s > 0.05)
    if n == 0:
        fragment_count = 0
    else:
        sizes = np.bincount(lab.ravel())
        sizes[0] = 0
        max_frag = float(sizes.max())
        fragment_count = int((sizes > 0.005 * max_frag).sum()) if max_frag > 0 else 0

    # Detect group photos from thick cores (> 10% of largest thick core)
    is_group = bool(stats.get("is_group", False))
    if not is_group and (a_s > 0.5).any():
        r_open = max(2, round(0.015 * min(a_s.shape)))
        opened = ndi.binary_opening(a_s > 0.5, structure=np.ones((2 * r_open + 1, 2 * r_open + 1)))
        c_lab, c_n = ndi.label(opened)
        if c_n > 1:
            c_sizes = np.bincount(c_lab.ravel())
            c_sizes[0] = 0
            if int((c_sizes >= 0.10 * float(c_sizes.max())).sum()) >= 2:
                is_group = True

    # 2. area_ratio: final alpha area / first mask area
    final_area = float((a_s > 0.5).sum())
    first_area = float((m_s > 0.5).sum())
    if first_area <= 0.0:
        area_ratio = 1.0 if final_area == 0.0 else 0.0
    else:
        area_ratio = final_area / first_area

    # Soft band & solid core
    soft = (a_s >= 0.05) & (a_s <= 0.9)
    solid = a_s >= 0.9
    if not solid.any():
        solid = a_s > 0.5

    nearest_idx = (
        cast(np.ndarray, ndi.distance_transform_edt(~solid, return_distances=False, return_indices=True))
        if solid.any()
        else None
    )

    # 3. halo_score: mean luma of soft within 6px of subject minus mean luma of nearest solid (only if bg_luma > 0.55)
    bg_luma = float(stats.get("bg_luma", 0.5))
    halo_score = 0.0
    if bg_luma > 0.55 and nearest_idx is not None:
        near_subj = ndi.binary_dilation(a_s > 0.5, iterations=6)
        soft_near = soft & near_subj
        if soft_near.any():
            lum = luma(rgb_s)
            near_solid_lum = lum[nearest_idx[0], nearest_idx[1]]
            halo_score = float(lum[soft_near].mean() - near_solid_lum[soft_near].mean())

    # 4. fringe_score: share of soft pixels (0.05-0.9) whose colour_dist to nearest core > 0.30
    fringe_score = 0.0
    if soft.any() and nearest_idx is not None:
        nearest_rgb = rgb_s[nearest_idx[0], nearest_idx[1]]
        cdist = np.linalg.norm(rgb_s - nearest_rgb, axis=-1)
        fringe_score = float((cdist[soft] > 0.30).mean())

    frag_limit = 8 if is_group else 3
    ok = (
        fragment_count <= frag_limit
        and 0.55 <= area_ratio <= 1.25
        and halo_score <= 0.25
        and fringe_score <= 0.40
    )
    return {
        "fragment_count": fragment_count,
        "area_ratio": round(area_ratio, 4),
        "halo_score": round(halo_score, 4),
        "fringe_score": round(fringe_score, 4),
        "ok": ok,
    }


@timed_stage("finalize_edges")
def finalize_edges(alpha: np.ndarray, feather: float, smooth: float, shift_edge: int) -> np.ndarray:
    """UI sliders (Feather / Smooth / Shift Edge)."""
    out = alpha
    if shift_edge:
        it = min(abs(shift_edge), 15)
        solid = out > 0.5
        if shift_edge > 0:
            grown = ndi.binary_dilation(solid, iterations=it)
            out = np.where(grown & (out < 1.0), np.maximum(out, 0.85), out)
        else:
            out = np.where(~ndi.binary_erosion(solid, iterations=it), 0.0, out)
    if smooth > 0:
        out = ndi.gaussian_filter(out, min(float(smooth), 10.0) * 0.6)
    if feather > 0:
        out = ndi.gaussian_filter(out, min(float(feather), 20.0) * 0.5)
    return np.clip(out, 0, 1).astype(np.float32)


def _guided_filter_gray(guide: np.ndarray, src: np.ndarray, radius: int, eps: float) -> np.ndarray:
    """Fast box-filter guided filter on float32 2D arrays."""
    k = 2 * radius + 1
    mean_i = ndi.uniform_filter(guide, size=k, mode="nearest")
    mean_p = ndi.uniform_filter(src, size=k, mode="nearest")
    corr_ii = ndi.uniform_filter(guide * guide, size=k, mode="nearest")
    corr_ip = ndi.uniform_filter(guide * src, size=k, mode="nearest")
    var_i = np.maximum(corr_ii - mean_i * mean_i, 0.0)
    cov_ip = corr_ip - mean_i * mean_p
    a = cov_ip / (var_i + eps)
    b = mean_p - a * mean_i
    mean_a = ndi.uniform_filter(a, size=k, mode="nearest")
    mean_b = ndi.uniform_filter(b, size=k, mode="nearest")
    return mean_a * guide + mean_b


def refine_alpha_guided_strips(
    orig_u8: np.ndarray,
    alpha_full: np.ndarray,
    radius: int = 4,
    eps: float = 1.5e-4,
    strip_rows: int = 1024,
) -> np.ndarray:
    """Refine upsampled float32 alpha in horizontal strips using full-res luminance as guide."""
    height, _ = alpha_full.shape
    r = max(2, min(6, radius))
    pad = r * 2
    out = alpha_full.copy()
    for y0 in range(0, height, strip_rows):
        y1 = min(height, y0 + strip_rows)
        sy0 = max(0, y0 - pad)
        sy1 = min(height, y1 + pad)
        strip_u8 = orig_u8[sy0:sy1]
        guide = (
            0.299 * strip_u8[:, :, 0].astype(np.float32)
            + 0.587 * strip_u8[:, :, 1].astype(np.float32)
            + 0.114 * strip_u8[:, :, 2].astype(np.float32)
        ) / 255.0
        q = _guided_filter_gray(guide, alpha_full[sy0:sy1], radius=r, eps=eps)
        off = y0 - sy0
        q_inner = q[off : off + (y1 - y0)]
        a_inner = alpha_full[y0:y1]
        edge = (a_inner > 0.02) & (a_inner < 0.97)
        out[y0:y1] = np.where(edge, np.clip(q_inner, 0.0, 1.0), a_inner)
    return out


def upsample_rgb_strip(clean_rgb: np.ndarray, out_width: int, out_height: int, y0: int, y1: int) -> np.ndarray:
    """Bicubic-upsample working-res float32 RGB for rows [y0:y1] without full-res float32 allocation."""
    h_w, w_w, _ = clean_rgb.shape
    sh = y1 - y0
    if h_w == out_height and w_w == out_width:
        return clean_rgb[y0:y1]
    wy0 = y0 * h_w / float(out_height)
    wy1 = y1 * h_w / float(out_height)
    chans = [
        np.clip(
            np.asarray(
                Image.fromarray(clean_rgb[:, :, c].astype(np.float32), mode="F").resize(
                    (out_width, sh), Image.Resampling.BICUBIC, box=(0.0, wy0, float(w_w), wy1)
                ),
                dtype=np.float32,
            ),
            0.0,
            1.0,
        )
        for c in range(3)
    ]
    return np.stack(chans, axis=2)


def blend_hair_detail(raw_mask: np.ndarray, refined: np.ndarray, hair_detail: int) -> np.ndarray:
    """Blend between raw model mask (0) and full matting+defringe alpha (100) inside 0.03-0.97 edge band."""
    t = max(0.0, min(1.0, float(hair_detail) / 100.0))
    if abs(t - 1.0) < 1e-6:
        return refined
    if raw_mask.shape != refined.shape:
        raw_mask = resize_f32(raw_mask, (refined.shape[1], refined.shape[0]))
    band = ((refined > 0.03) & (refined < 0.97)) | (
        (raw_mask > 0.03) & (raw_mask < 0.97) & (refined > 0.02)
    )
    blended = raw_mask * (1.0 - t) + refined * t
    return np.where(band, np.clip(blended, 0.0, 1.0), refined).astype(np.float32)


def compute_drop_shadow_alpha(
    alpha: np.ndarray,
    opacity: int = 25,
    blur: int = 30,
    offset_y: int = 12,
) -> np.ndarray:
    """Build a soft float32 drop-shadow mask from the subject alpha."""
    op = max(0, min(60, opacity)) / 100.0
    bl = max(10, min(60, blur))
    oy = max(0, min(40, offset_y))
    h, w = alpha.shape
    if op <= 0.0:
        return np.zeros_like(alpha, dtype=np.float32)

    if max(h, w) > 2400:
        scale = 2400.0 / float(max(h, w))
        sw, sh = max(1, round(w * scale)), max(1, round(h * scale))
        work = resize_f32(alpha, (sw, sh))
        blurred = resize_f32(ndi.gaussian_filter(work, sigma=max(1.0, bl * 0.5 * scale)), (w, h))
    else:
        blurred = ndi.gaussian_filter(alpha, sigma=bl * 0.5)

    if oy > 0 and oy < h:
        shifted = np.zeros_like(blurred, dtype=np.float32)
        shifted[oy:, :] = blurred[:-oy, :]
    else:
        shifted = blurred
    return np.clip(shifted * op, 0.0, 1.0).astype(np.float32)


def frame_ecommerce_square(
    img_u8: np.ndarray,
    alpha: np.ndarray,
    clean_rgb: np.ndarray,
    size: int = 2000,
    padding_percent: int = 8,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Crop cutout to its alpha bounding box, scale to fit inside padded square, and center."""
    target = max(1000, min(4000, size))
    pad_pct = max(0, min(20, padding_percent))
    ys, xs = np.where(alpha > 0.02)
    h, w = alpha.shape
    if len(xs) > 0 and len(ys) > 0:
        x0, x1 = int(xs.min()), int(xs.max()) + 1
        y0, y1 = int(ys.min()), int(ys.max()) + 1
    else:
        x0, y0, x1, y1 = 0, 0, w, h

    crop_img_u8 = img_u8[y0:y1, x0:x1]
    crop_alpha = alpha[y0:y1, x0:x1]
    ch_w, cw_w, _ = clean_rgb.shape
    if ch_w == h and cw_w == w:
        crop_clean = clean_rgb[y0:y1, x0:x1]
    else:
        wx0 = x0 * cw_w / float(w)
        wy0 = y0 * ch_w / float(h)
        wx1 = x1 * cw_w / float(w)
        wy1 = y1 * ch_w / float(h)
        crop_h_px, crop_w_px = crop_alpha.shape
        chans = [
            np.clip(
                np.asarray(
                    Image.fromarray(clean_rgb[:, :, c].astype(np.float32), mode="F").resize(
                        (crop_w_px, crop_h_px), Image.Resampling.BICUBIC, box=(wx0, wy0, wx1, wy1)
                    ),
                    dtype=np.float32,
                ),
                0.0,
                1.0,
            )
            for c in range(3)
        ]
        crop_clean = np.stack(chans, axis=2)

    crop_h, crop_w = crop_alpha.shape
    pad_px = round(target * pad_pct / 100.0)
    inner = max(1, target - 2 * pad_px)
    scale = inner / float(max(1, max(crop_w, crop_h)))
    new_w = max(1, round(crop_w * scale))
    new_h = max(1, round(crop_h * scale))

    resized_u8 = np.asarray(
        Image.fromarray(crop_img_u8, "RGB").resize((new_w, new_h), Image.Resampling.LANCZOS),
        dtype=np.uint8,
    )
    resized_alpha = resize_f32(crop_alpha, (new_w, new_h))
    resized_clean = resize_f32(crop_clean, (new_w, new_h))

    out_u8 = np.full((target, target, 3), 255, dtype=np.uint8)
    out_alpha = np.zeros((target, target), dtype=np.float32)
    out_clean = np.full((target, target, 3), 1.0, dtype=np.float32)
    ox = (target - new_w) // 2
    oy = (target - new_h) // 2
    out_u8[oy : oy + new_h, ox : ox + new_w] = resized_u8
    out_alpha[oy : oy + new_h, ox : ox + new_w] = resized_alpha
    out_clean[oy : oy + new_h, ox : ox + new_w] = resized_clean
    return out_u8, out_alpha, out_clean
