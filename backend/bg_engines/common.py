"""Shared building blocks. Every function is photo-agnostic and works on float32 [0, 1] arrays."""
from __future__ import annotations

import gc
import os
import sys
from pathlib import Path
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


_RAM_FALLBACK_GB = 2.0


def _windows_available_gb() -> float | None:
    """Available memory on Windows via GlobalMemoryStatusEx (no extra dependency).

    Reports the smaller of free physical memory and remaining commit charge.
    Commit charge alone is not enough: Windows will happily back a 900 MB model
    load with the page file and then thrash for minutes. Staying inside
    physical RAM keeps the chosen stage fast as well as loadable.
    """
    try:
        import ctypes

        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
        return min(status.ullAvailPhys, status.ullAvailPageFile) / float(1024 ** 3)
    except Exception:
        return None


def available_ram_gb() -> float:
    """Best-effort available RAM, respecting container (cgroup) limits.

    Linux/cgroup is the production path. Windows and macOS have no /proc, so
    without the branches below this returned an optimistic constant and every
    RAM guard built on it silently became a no-op on a developer machine.

    Set ZENVYRA_AVAILABLE_RAM_GB to pin the value - used by the tests so engine
    selection is deterministic, and useful on a host where detection is wrong.
    """
    override = os.getenv("ZENVYRA_AVAILABLE_RAM_GB")
    if override is not None:
        try:
            return max(0.0, float(override.strip()))
        except ValueError:
            pass

    avail: float | None = None
    try:
        if os.path.exists("/proc/meminfo"):
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        avail = float(line.split()[1]) / 1024 ** 2
                        break
        if avail is None and sys.platform == "win32":
            avail = _windows_available_gb()
        if avail is None:
            try:
                import psutil  # optional; absent in the production image

                avail = float(psutil.virtual_memory().available) / 1024 ** 3
            except Exception:
                avail = None
        if avail is None:
            # Unknown platform: assume a modest machine rather than a large one,
            # so guards degrade quality instead of attempting an OOM load.
            avail = _RAM_FALLBACK_GB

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
        if avail is None:
            avail = _RAM_FALLBACK_GB
    return max(0.0, avail)


_CGROUP_LIMIT_FILES = (
    "/sys/fs/cgroup/memory.max",
    "/sys/fs/cgroup/memory/memory.limit_in_bytes",
)


def memory_is_hard_limited() -> bool:
    """True when exceeding available memory kills the process instead of paging.

    The distinction decides how much a model may overshoot free RAM:

    * Under a cgroup limit (Render, Fly, any container) the limit is hard.
      There is no swap to fall back on, so a model whose working set exceeds
      what is left gets the process OOM-killed mid-request.
    * On a developer machine with a pagefile or swap, the same overshoot only
      pages. Measured: isnet-general-use has an 830 MB peak working set and
      still completed in 7.81 s with 610 MB nominally free.

    Treating both the same is what forced a 5.8 GB laptop down to the 4.4 MB
    u2netp model, so callers may grant headroom only when this is False.
    """
    if os.getenv("ZENVYRA_HARD_MEMORY_LIMIT") is not None:
        return os.environ["ZENVYRA_HARD_MEMORY_LIMIT"].strip().lower() not in {
            "0", "false", "no", ""
        }
    try:
        for lim in _CGROUP_LIMIT_FILES:
            if os.path.exists(lim):
                with open(lim) as f:
                    raw = f.read().strip()
                # "max" or a sentinel near 2^63 means "no limit set".
                if raw.isdigit() and int(raw) < (1 << 50):
                    return True
    except Exception:
        pass
    return False


# How far a pipeline or model may exceed free RAM where overshoot merely pages
# (a laptop with a pagefile) rather than being OOM-killed (a cgroup limit).
#
# An absolute allowance, not a multiplier: the cost of overshooting is the
# number of bytes paged, which has nothing to do with how much RAM is free. A
# multiplier would grant the most slack to the machine where overshoot is
# costliest, and almost none to the small machine that needs the help.
#
# 0.35 GB is inside measured-safe territory. On a 5.8 GB laptop with 0.53 GB
# free, measured on golden/saree_hair.jpg (1065x1600):
#
#     quick     1272 MB peak working set   16.5 s
#     portrait  1123 MB                    21.2 s
#     balanced  1397 MB                    24.0 s
#     pro        871 MB                    25.5 s
#
# Every tier completed. The same Pro run took 112 s and 1814 MB only when it
# was allowed to attempt birefnet-general, which cannot load here at all - that
# is a model-gate problem, not a pipeline one.
_SOFT_LIMIT_PAGING_GB = 0.35


def effective_ram_gb(ram_gb: float | None = None) -> float:
    """Free RAM a guard should compare against, including any paging allowance.

    Separate from available_ram_gb() on purpose: this is the number to GATE on,
    while available_ram_gb() stays the number to REPORT. Telling a user they had
    0.88 GB free when the machine said 0.53 GB would be a lie in service of a
    threshold.
    """
    ram = available_ram_gb() if ram_gb is None else ram_gb
    return ram if memory_is_hard_limited() else ram + _SOFT_LIMIT_PAGING_GB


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


def union_near_base_mask(base: np.ndarray, detail: np.ndarray) -> np.ndarray:
    """Add local detail and small anchored components without broad scene regions."""
    if base.shape != detail.shape:
        detail = resize_f32(detail, (base.shape[1], base.shape[0]))
    # A small absolute floor bridges tiny mask gaps in lower-resolution work
    # images (for example, white fabric separated from the body by soft alpha).
    radius = max(8, round(0.01 * min(base.shape)))
    base_region = base > np.float32(0.3)
    near_base = ndi.binary_dilation(base_region, iterations=radius)
    detail_core = detail > np.float32(0.5)
    labels, count = ndi.label(detail_core)
    anchored_ids = np.unique(labels[near_base & detail_core]) if count else np.array([], dtype=np.int32)
    anchored_ids = anchored_ids[anchored_ids > 0]
    # Preserve a small model-only component (such as a white hat) when it is
    # anchored near the general mask. Large connected additions can contain
    # scene props/background, so those are limited to the local support band.
    base_area = max(int((base > np.float32(0.5)).sum()), 1)
    counts = np.bincount(labels.ravel()) if count else np.zeros(1, dtype=np.int64)
    small_anchored = anchored_ids[counts[anchored_ids] <= 0.35 * base_area]
    anchored_detail = np.isin(labels, small_anchored) if small_anchored.size else np.zeros_like(base_region)
    support = near_base | anchored_detail
    return np.where(support, np.maximum(base, detail), base).astype(np.float32)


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
    return {"balanced": 3.0, "portrait": 5.0, "pro": 7.0, "ultra": 10.0}.get(tier, 3.5)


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
    # Preserve enough source detail for fine hair and fur at the higher stages.
    # Trimap matting is crop-based and remains bounded by the per-tier time budget.
    max_cap = {"ultra": 960, "pro": 640, "portrait": 640}.get(tier, 448)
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
        # A SOLID region the model is only moderately confident about - a white
        # hat or white dress against a bright wall - must not be re-decided by
        # colour matting, which would read it as background. Seed its interior
        # as known foreground so matting refines only the boundary. Thin strands
        # (hair, fur) vanish under this erosion, so edge matting is unaffected.
        # 0.45, not 0.5: the crop is resampled before matting, which softens a
        # region sitting exactly on 0.5 to just under it.
        #
        # The erosion depth separates the two cases. A solid object (hat, dress)
        # keeps a core at any depth; broad but soft fabric - saree, loose hair -
        # does not survive 12 steps, so it stays with matting where it belongs.
        # Measured on golden/saree_hair.jpg: 6x -> 1.77% area swing (over the
        # 1.5% budget), 10x -> 1.42%, 12x -> 1.25%, with hat retention 0.992
        # unchanged throughout.
        fg_core = ndi.binary_erosion(m >= 0.45, iterations=max(2, round(12 * scale)))
        if fg_core.any():
            fg = fg | fg_core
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
        # Matting REFINES the model's mask; it must not overrule it. Colour
        # matting reads a thin but opaque part sitting against a similar
        # coloured background - a finger on a bright wall, a glasses arm, a
        # chain - as background and deletes it outright. Hold a floor
        # proportional to the model's own confidence, fading to nothing by
        # 0.55 so genuinely uncertain regions (soft saree fabric, loose hair)
        # remain matting's decision and keep their soft edge.
        confident = np.clip(
            (crop_mask - np.float32(0.55)) / np.float32(0.35), 0.0, 1.0
        ).astype(np.float32)
        alpha_crop = np.maximum(alpha_crop, confident * crop_mask)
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


def _eroded_bg_map(
    rgb: np.ndarray,
    bg_raw: np.ndarray,
    fallback_border: bool = False,
    global_dist: float | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Estimate smooth local background RGB from eroded sure-background pixels."""
    if not bg_raw.any():
        if not fallback_border:
            raise ValueError("bg_raw cannot be empty without fallback_border")
        bg = np.zeros(bg_raw.shape, dtype=bool)
        bg[0, :] = True
        bg[-1, :] = True
        bg[:, 0] = True
        bg[:, -1] = True
    else:
        bg_er = ndi.binary_erosion(bg_raw, iterations=3)
        bg = bg_er if bg_er.any() else bg_raw
    dist_bg, bg_idx = cast(
        tuple[np.ndarray, np.ndarray],
        ndi.distance_transform_edt(~bg, return_distances=True, return_indices=True),
    )
    b_raw = rgb[bg_idx[0], bg_idx[1]].astype(np.float32)
    if global_dist is not None and (dist_bg > global_dist).any() and (bg_vals := rgb[bg]).size > 0:
        global_b = np.median(bg_vals, axis=0).astype(np.float32)
        b_raw = np.where((dist_bg > global_dist)[..., None], global_b[None, None, :], b_raw).astype(np.float32)
    B = np.stack([ndi.gaussian_filter(b_raw[..., c], sigma=8.0) for c in range(3)], axis=-1).astype(np.float32)
    return B, dist_bg


def _nearest_region_rgb(rgb: np.ndarray, region: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return normalized-blurred nearest RGB inside `region` and Euclidean distance from it."""
    reg_f = region.astype(np.float32)
    reg_w = ndi.gaussian_filter(reg_f, sigma=2.0)
    rgb_blur = np.stack(
        [
            ndi.gaussian_filter(rgb[..., c] * reg_f, sigma=2.0) / np.maximum(reg_w, np.float32(1e-6))
            for c in range(3)
        ],
        axis=-1,
    ).astype(np.float32)
    dist_reg, reg_idx = cast(
        tuple[np.ndarray, np.ndarray],
        ndi.distance_transform_edt(~region, return_distances=True, return_indices=True),
    )
    return np.clip(rgb_blur[reg_idx[0], reg_idx[1]], np.float32(0.0), np.float32(1.0)).astype(np.float32), dist_reg


# ----------------------------------------------------------------------------- colour cleanup
def _cleanup_diagnostic_enabled() -> bool:
    return os.getenv("BG_CLEANUP_DIAGNOSTICS") == "1"


def _log_cleanup_delta(
    name: str,
    rgb_before: np.ndarray,
    alpha_before: np.ndarray,
    rgb_after: np.ndarray,
    alpha_after: np.ndarray,
    log: list[str] | None,
) -> None:
    if not _cleanup_diagnostic_enabled() or log is None:
        return
    changed = np.max(np.abs(rgb_after - rgb_before), axis=-1) > np.float32(3.0 / 255.0)
    lowered = alpha_after < alpha_before - np.float32(1e-6)
    bands = (
        ("alpha<0.3", alpha_before < np.float32(0.3)),
        ("alpha0.3-0.9", (alpha_before >= np.float32(0.3)) & (alpha_before <= np.float32(0.9))),
        ("alpha>0.9", alpha_before > np.float32(0.9)),
    )
    counts = " ".join(
        f"{label}:rgb_gt3={int((changed & mask).sum())},alpha_lowered={int((lowered & mask).sum())}"
        for label, mask in bands
    )
    log.append(f"cleanup_diag:{name} {counts}")
    patch_raw = os.getenv("BG_DIAG_PATCH_NORM")
    if patch_raw:
        try:
            x, y, width, height = (float(value) for value in patch_raw.split(","))
            h, w = alpha_before.shape
            x0, y0 = max(0, int(round(x * w))), max(0, int(round(y * h)))
            x1 = min(w, int(round((x + width) * w)))
            y1 = min(h, int(round((y + height) * h)))
            patch_alpha = alpha_before[y0:y1, x0:x1]
            solid = patch_alpha > np.float32(0.9)
            before_patch = rgb_before[y0:y1, x0:x1][solid]
            after_patch = rgb_after[y0:y1, x0:x1][solid]
            if before_patch.size:
                before_mean = np.mean(before_patch, axis=0) * 255.0
                after_mean = np.mean(after_patch, axis=0) * 255.0
                log.append(
                    f"cleanup_diag:{name} solid_patch_rgb_mean_before="
                    f"{np.round(before_mean, 2).tolist()} after={np.round(after_mean, 2).tolist()}"
                )
            else:
                log.append(f"cleanup_diag:{name} solid_patch_rgb_mean=unavailable(no alpha>0.9 pixels)")
        except (ValueError, TypeError):
            log.append("cleanup_diag:invalid BG_DIAG_PATCH_NORM; expected normalized x,y,width,height")


@timed_stage("decontaminate")
def decontaminate(
    rgb: np.ndarray, alpha: np.ndarray, strength: float = 0.6, log: list[str] | None = None
) -> np.ndarray:
    """Estimate uncontaminated foreground colour for every soft edge pixel."""
    rgb_f = np.asarray(rgb, dtype=np.float32)
    a = np.asarray(alpha, dtype=np.float32)
    if _cleanup_diagnostic_enabled() and os.getenv("BG_DIAG_SKIP_DECONTAMINATE") == "1":
        if log is not None:
            log.append("cleanup_diag:decontaminate skipped")
        _log_cleanup_delta("decontaminate", rgb_f, a, rgb_f, a, log)
        return rgb_f
    bg_raw = a < np.float32(0.02)
    core = ndi.binary_erosion(a >= np.float32(0.97), iterations=3)
    if not bg_raw.any() or not core.any():
        _log_cleanup_delta("decontaminate", rgb_f, a, rgb_f, a, log)
        return rgb_f
    bg_rgb, _ = _eroded_bg_map(rgb_f, bg_raw)
    core_idx = cast(np.ndarray, ndi.distance_transform_edt(~core, return_distances=False, return_indices=True))
    nearest = rgb_f[core_idx[0], core_idx[1]]
    ch_rgb = chroma(rgb_f)
    ch_near = chroma(nearest)
    if (ch_rgb < np.float32(0.12)).any() and (ch_near > np.float32(0.20)).any():
        core_neut = core & (ch_rgb < np.float32(0.16))
        dark_neut = core_neut & (luma(rgb_f) < np.float32(0.28))
        neut_src = dark_neut if (int(dark_neut.sum()) >= 25 and float(luma(bg_rgb).mean()) > 0.50) else core_neut
        if int(neut_src.sum()) >= 25:
            n_idx = cast(np.ndarray, ndi.distance_transform_edt(~neut_src, return_distances=False, return_indices=True))
            nearest_neut = rgb_f[n_idx[0], n_idx[1]]
            use_neut = (ch_rgb < np.float32(0.12)) & (ch_near > np.float32(0.20))
            nearest = np.where(use_neut[..., None], nearest_neut, nearest)
    soft = (a > np.float32(0.01)) & (a < np.float32(0.97))
    fg = np.clip((rgb_f - (np.float32(1.0) - a[..., None]) * bg_rgb) / np.maximum(a[..., None], np.float32(0.05)), 0.0, 1.0)
    # Honor the caller's strength while keeping the default gentle so edge
    # cleanup does not wash out real hair, fabric, or other foreground color.
    w_base = (np.float32(np.clip(strength, 0.0, 1.0)) * (np.float32(1.0) - a)).astype(np.float32)
    # If fg remains wall-coloured, closer to bg than core, or carries light-wall luma spill, pull toward nearest core colour
    d_fg_bg = np.linalg.norm(fg - bg_rgb, axis=-1)
    d_near_bg = np.linalg.norm(nearest - bg_rgb, axis=-1)
    wall_like = d_fg_bg < np.float32(0.15)
    closer_to_bg = d_fg_bg < d_near_bg * np.float32(0.85)
    lum_fg = luma(fg)
    lum_near = luma(nearest)
    lum_bg = luma(bg_rgb)
    bright_spill = (lum_bg > lum_near + np.float32(0.05)) & (lum_fg > lum_near + np.float32(0.02))
    strong_fix = wall_like | ((closer_to_bg | bright_spill) & (a < np.float32(0.65)))
    w = np.where(strong_fix, np.maximum(w_base, np.float32(0.95)), w_base).astype(np.float32)
    corrected = (np.float32(1.0) - w[..., None]) * fg + w[..., None] * nearest
    out = np.where(soft[..., None], corrected, rgb_f).astype(np.float32)
    _log_cleanup_delta("decontaminate", rgb_f, a, out, a, log)
    return out


def _save_defringe_debug(
    rgb_w: np.ndarray,
    alpha_before: np.ndarray,
    alpha_after: np.ndarray,
    rgb_after: np.ndarray,
    soft_mask: np.ndarray,
    eligible_mask: np.ndarray,
    bg_map: np.ndarray,
    fg_map: np.ndarray,
) -> Path:
    """Save BG_DEBUG=1 diagnostic PNGs to debug/ and return folder path."""
    debug_dir = Path(__file__).resolve().parents[2] / "debug"
    debug_dir.mkdir(parents=True, exist_ok=True)

    def save_u8(arr: np.ndarray, name: str, mode: str) -> None:
        u8 = np.clip(np.rint(arr * 255.0), 0, 255).astype(np.uint8)
        Image.fromarray(u8, mode=mode).save(debug_dir / name, format="PNG")

    save_u8(soft_mask.astype(np.float32), "soft_band.png", "L")
    save_u8(eligible_mask.astype(np.float32), "eligible_mask.png", "L")
    save_u8(bg_map, "B_map.png", "RGB")
    save_u8(fg_map, "F_map.png", "RGB")
    save_u8(alpha_before, "alpha_before.png", "L")
    save_u8(alpha_after, "alpha_after.png", "L")

    # Head crop (top half of subject bounding box) on pure black and pure white
    ys, xs = np.where(alpha_after > 0.05)
    h, w = alpha_after.shape
    if len(ys) > 0:
        y0 = max(0, int(ys.min()) - 24)
        y1 = min(h, int(ys.min() + 0.45 * (ys.max() - ys.min())) + 24)
        x0 = max(0, int(xs.min()) - 24)
        x1 = min(w, int(xs.max()) + 24)
    else:
        y0, y1, x0, x1 = 0, h, 0, w

    crop_rgb = rgb_after[y0:y1, x0:x1]
    crop_a = alpha_after[y0:y1, x0:x1, None]
    on_black = np.clip(crop_rgb * crop_a, 0.0, 1.0)
    on_white = np.clip(crop_rgb * crop_a + (1.0 - crop_a), 0.0, 1.0)
    save_u8(on_black, "cutout_black_head.png", "RGB")
    save_u8(on_white, "cutout_white_head.png", "RGB")
    return debug_dir


@timed_stage("defringe")
def defringe_light_bg(
    rgb: np.ndarray,
    alpha: np.ndarray,
    stats: dict | None = None,
    log: list[str] | None = None,
    union_mask: np.ndarray | None = None,
    passes: int = 1,
) -> tuple[np.ndarray, np.ndarray]:
    """Colour-difference matting for haze around hair/edges on ANY background colour."""
    started = time.perf_counter()
    rgb_f = np.asarray(rgb, dtype=np.float32)
    alpha_f = np.asarray(alpha, dtype=np.float32)
    if _cleanup_diagnostic_enabled() and os.getenv("BG_DIAG_SKIP_DEFRINGE") == "1":
        msg = "cleanup_diag:defringe skipped"
        print(msg)
        if log is not None:
            log.append(msg)
        _log_cleanup_delta("defringe", rgb_f, alpha_f, rgb_f, alpha_f, log)
        return rgb_f, alpha_f
    h_full, w_full = alpha_f.shape

    # 1. Work on <= 1600 long side copy, then upsample multiplier smoothly if larger
    scale, size_w = small_side((h_full, w_full), target=1600)
    w_s, h_s = size_w
    need_resize = (h_s, w_s) != (h_full, w_full)
    rgb_w = resize_f32(rgb_f, size_w) if need_resize else rgb_f
    alpha_w = resize_f32(alpha_f, size_w) if need_resize else alpha_f
    u_src = (
        resize_f32(np.asarray(union_mask, dtype=np.float32), size_w)
        if union_mask is not None
        else alpha_w
    )

    # 2. soft & core
    soft = (alpha_w > np.float32(0.03)) & (alpha_w < np.float32(0.97))
    core = ndi.binary_erosion(alpha_w > np.float32(0.97), iterations=3)
    if not core.any() or not soft.any():
        dt = time.perf_counter() - started
        msg = (
            f"defringe_light_bg: eligible=0 px skipped_d_fg=0 "
            f"wall_before=0.0% wall_after=0.0% ({dt:.3f}s)"
        )
        print(msg)
        if log is not None:
            log.append(msg)
        _log_cleanup_delta("defringe", rgb_f, alpha_f, rgb_f, alpha_f, log)
        return rgb_f, alpha_f

    # 3. B: local background colour (eroded away from hair/edge shadows, fallback to border)
    B, _ = _eroded_bg_map(
        rgb_w,
        alpha_w < np.float32(0.02),
        fallback_border=True,
        global_dist=48.0,
    )

    # 4. F: nearest core colour, blurred sigma 2 inside core (normalized convolution prevents wall bleed)
    F, dist_core = _nearest_region_rgb(rgb_w, core)

    # Prevent chromatic core accents (e.g. hair flowers/jewelry) from bleeding onto neutral hair haze
    ch = chroma(rgb_w).astype(np.float32)
    lum_w = luma(rgb_w).astype(np.float32)
    lum_B = luma(B).astype(np.float32)
    core_neut = core & (ch < np.float32(0.16))
    dark_core_neut = core_neut & (lum_w < np.float32(0.28))
    cn_src = (
        np.where(lum_B > np.float32(0.50), dark_core_neut, core_neut)
        if int(dark_core_neut.sum()) >= 25
        else core_neut
    )
    if int(cn_src.sum()) >= 25:
        F_neut, _ = _nearest_region_rgb(rgb_w, cn_src)
        ch_F = chroma(F).astype(np.float32)
        d_fn_b = np.linalg.norm(F_neut - B, axis=-1).astype(np.float32)
        use_neut = (
            (ch < np.float32(0.12))
            & ((ch_F > np.float32(0.18)) | ((lum_B > np.float32(0.50)) & (luma(F) > lum_w + np.float32(0.02))))
            & (d_fn_b >= np.float32(0.20))
        )
        F = np.where(use_neut[..., None], F_neut, F).astype(np.float32)

    # 6. Protections: thick_union, face_ellipse, colourful foreground details near F
    r_thick = max(2, round(0.015 * min(h_s, w_s)))
    u_fg = u_src > np.float32(0.8)
    dist_in = cast(np.ndarray, ndi.distance_transform_edt(u_fg))
    thick_union = (
        cast(np.ndarray, ndi.distance_transform_edt(np.logical_not(dist_in >= np.float32(r_thick))))
        <= np.float32(r_thick)
    ) & u_fg & (alpha_w >= np.float32(0.75))
    face_ellipse = _detect_face_ellipse(rgb_w, alpha_w)
    hair_zone_df, face_prot_df = _detect_hair_zones(rgb_w, alpha_w > np.float32(0.5))
    # Do not let thick_union shield semi-opaque (<0.96) neutral grey hair-haze pockets
    thick_union = thick_union & ~(
        hair_zone_df & (~face_prot_df) & (alpha_w < np.float32(0.96)) & (ch < np.float32(0.12)) & (lum_w < np.float32(0.72))
    )
    d_IF = np.linalg.norm(rgb_w - F, axis=-1).astype(np.float32)
    protected = thick_union | face_ellipse | ((ch > np.float32(0.25)) & (d_IF < np.float32(0.12)))

    # 5. Colour-difference matting within 40 px of core
    band40_soft = soft & (dist_core <= np.float32(40.0))
    band40 = band40_soft & (~protected)
    d_pix = np.linalg.norm(rgb_w - B, axis=-1).astype(np.float32)
    d_fg = np.linalg.norm(F - B, axis=-1).astype(np.float32)

    wall_before = float((d_pix[band40_soft] < np.float32(0.10)).mean()) if band40_soft.any() else 0.0
    skipped_d_fg = int((band40 & (d_fg < np.float32(0.20))).sum())
    eligible = band40 & (d_fg >= np.float32(0.20))
    eligible_count = int(eligible.sum())

    if eligible_count == 0:
        dt = time.perf_counter() - started
        msg = (
            f"defringe_light_bg: eligible=0 px skipped_d_fg={skipped_d_fg} "
            f"wall_before={wall_before:.1%} wall_after={wall_before:.1%} ({dt:.3f}s)"
        )
        print(msg)
        if log is not None:
            log.append(msg)
        _log_cleanup_delta("defringe", rgb_f, alpha_f, rgb_f, alpha_f, log)
        return rgb_f, alpha_f

    def _run_pass(cur_alpha: np.ndarray, cur_rgb: np.ndarray, elig_mask: np.ndarray, offset: float) -> tuple[np.ndarray, np.ndarray]:
        denom = np.maximum(d_fg - np.float32(offset), np.float32(1e-6))
        a_cd = np.clip((d_pix - np.float32(offset)) / denom, np.float32(0.0), np.float32(1.0)).astype(np.float32)
        cand_alpha = np.minimum(cur_alpha, a_cd).astype(np.float32)
        w_sm = np.clip(ndi.gaussian_filter(elig_mask.astype(np.float32), sigma=1.0), np.float32(0.0), np.float32(1.0)).astype(np.float32)
        w = np.where(
            core | (cur_alpha >= np.float32(0.97)) | (cur_alpha <= np.float32(0.03)) | protected,
            np.float32(0.0),
            np.where(elig_mask, np.float32(1.0), w_sm),
        ).astype(np.float32)
        next_alpha = np.where(
            cur_alpha >= np.float32(0.97),
            cur_alpha,
            np.minimum(cur_alpha, (np.float32(1.0) - w) * cur_alpha + w * cand_alpha),
        ).astype(np.float32)
        rgb_mask = (cur_alpha < np.float32(0.97)) & (next_alpha < np.float32(0.98)) & (w > np.float32(0.0))
        next_rgb = np.where(
            rgb_mask[..., None],
            (np.float32(1.0) - w[..., None]) * cur_rgb + w[..., None] * F,
            cur_rgb,
        ).astype(np.float32)
        return next_rgb, next_alpha

    rgb_w1, alpha_w1 = _run_pass(alpha_w, rgb_w, eligible, 0.0)

    # 7. Two-pass cleanup if remaining wall-like soft pixels > 8% (or passes >= 2)
    soft_1 = (alpha_w1 > np.float32(0.03)) & (alpha_w1 < np.float32(0.97)) & (dist_core <= np.float32(40.0))
    d_pix1 = np.linalg.norm(rgb_w1 - B, axis=-1).astype(np.float32)
    wall_mid = float((d_pix1[soft_1] < np.float32(0.10)).mean()) if soft_1.any() else 0.0
    if (passes >= 2 or wall_mid > 0.08) and soft_1.any():
        elig_2 = eligible & soft_1
        if elig_2.any():
            rgb_w_out, alpha_w_out = _run_pass(alpha_w1, rgb_w1, elig_2, 0.04)
        else:
            rgb_w_out, alpha_w_out = rgb_w1, alpha_w1
    else:
        rgb_w_out, alpha_w_out = rgb_w1, alpha_w1

    soft_after = (alpha_w_out > np.float32(0.03)) & (alpha_w_out < np.float32(0.97)) & (dist_core <= np.float32(40.0))
    d_pix_after = np.linalg.norm(rgb_w_out - B, axis=-1).astype(np.float32)
    wall_after = float((d_pix_after[soft_after] < np.float32(0.10)).mean()) if soft_after.any() else 0.0

    # Upsample smooth multiplier back to full resolution if image exceeded 1600 px
    if need_resize:
        mult_w = np.where(alpha_w > np.float32(1e-6), np.clip(alpha_w_out / np.maximum(alpha_w, np.float32(1e-6)), np.float32(0.0), np.float32(1.0)), np.float32(1.0)).astype(np.float32)
        mult_full = resize_f32(mult_w, (w_full, h_full)).astype(np.float32)
        soft_full = (alpha_f > np.float32(0.03)) & (alpha_f < np.float32(0.97))
        cand_full_alpha = np.where(soft_full, np.minimum(alpha_f, alpha_f * mult_full), alpha_f).astype(np.float32)
        f_full = resize_f32(F, (w_full, h_full)).astype(np.float32)
        w_ratio = np.clip(np.float32(1.0) - mult_full, np.float32(0.0), np.float32(1.0))
        rgb_change = soft_full & (cand_full_alpha < np.float32(0.98)) & (w_ratio > np.float32(0.01))
        cand_full_rgb = np.where(
            rgb_change[..., None],
            (np.float32(1.0) - w_ratio[..., None]) * rgb_f + w_ratio[..., None] * f_full,
            rgb_f,
        ).astype(np.float32)
    else:
        cand_full_alpha = alpha_w_out
        cand_full_rgb = rgb_w_out

    dt = time.perf_counter() - started
    msg = (
        f"defringe_light_bg: eligible={eligible_count} px skipped_d_fg={skipped_d_fg} "
        f"wall_before={wall_before:.1%} wall_after={wall_after:.1%} ({dt:.3f}s)"
    )
    print(msg)
    if log is not None:
        log.append(msg)

    step_log = log if log is not None else []
    checked_alpha = safe_step("defringe_light_bg", alpha_f, lambda _a: cand_full_alpha, 0.08, step_log)
    if checked_alpha is alpha_f:
        return rgb_f, alpha_f

    if os.getenv("BG_DEBUG") == "1":
        dbg_dir = _save_defringe_debug(rgb_w, alpha_w, alpha_w_out, rgb_w_out, soft, eligible, B, F)
        if log is not None:
            log.append(f"debug_dir: {dbg_dir}")
    result_alpha = checked_alpha.astype(np.float32)
    _log_cleanup_delta("defringe", rgb_f, alpha_f, cand_full_rgb, result_alpha, log)
    return cand_full_rgb, result_alpha


def _detect_hair_zones(rgb_w: np.ndarray, subj: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Locate head/hair bounding zones and face exclusion ovals across all subjects in a photo."""
    h, w = subj.shape
    hair_zone = np.zeros((h, w), dtype=bool)
    face_prot = _detect_face_ellipse(rgb_w, subj.astype(np.float32))

    faces: list[tuple[float, float, float, float]] = []
    try:
        import cv2

        sc = min(1.0, 640.0 / float(max(h, w)))
        gw, gh = max(1, round(w * sc)), max(1, round(h * sc))
        u8 = np.clip(np.rint(resize_f32(rgb_w, (gw, gh)) * 255.0), 0, 255).astype(np.uint8)
        gray = cv2.cvtColor(u8, cv2.COLOR_RGB2GRAY)
        cpath = getattr(getattr(cv2, "data", None), "haarcascades", "")
        if cpath:
            cascade_classifier = getattr(cv2, "CascadeClassifier")
            det = cascade_classifier(cpath + "haarcascade_frontalface_default.xml")
            ycbcr = np.asarray(Image.fromarray(u8, mode="RGB").convert("YCbCr"))
            skin_s = (ycbcr[:, :, 1] >= 77) & (ycbcr[:, :, 1] <= 127) & (ycbcr[:, :, 2] >= 133) & (ycbcr[:, :, 2] <= 173)
            min_sz = max(24, round(0.04 * min(gh, gw)))
            for fx, fy, fw, fh in det.detectMultiScale(gray, 1.12, 6, minSize=(min_sz, min_sz)):
                # Verify detected box actually contains skin so clothes/hands never match
                if float(skin_s[fy : fy + fh, fx : fx + fw].mean()) >= 0.15:
                    faces.append((fx / sc, fy / sc, fw / sc, fh / sc))
    except Exception:
        pass

    if faces:
        yy, xx = np.mgrid[:h, :w]
        for fx, fy, fw, fh in faces:
            y0 = max(0, int(fy - 0.9 * fh))
            y1 = min(h, int(fy + 0.80 * fh))
            x0 = max(0, int(fx - 0.9 * fw))
            x1 = min(w, int(fx + 1.9 * fw))
            hair_zone[y0:y1, x0:x1] = True
            cx, cy = fx + 0.5 * fw, fy + 0.52 * fh
            rx, ry = max(4.0, 0.52 * fw), max(4.0, 0.62 * fh)
            face_prot |= (((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2) <= 1.0
    else:
        # Fallback for pets, backs of heads, or silhouettes without frontal faces
        lab, n = ndi.label(subj)
        sizes = np.bincount(lab.ravel())
        sizes[0] = 0
        max_sz = float(sizes.max()) if sizes.size > 1 else 0.0
        for i in range(1, n + 1):
            if max_sz <= 0.0 or sizes[i] < 0.05 * max_sz:
                continue
            ys, xs = np.where(lab == i)
            y_end = int(ys.min() + 0.42 * (ys.max() - ys.min()))
            hair_zone[
                max(0, int(ys.min()) - 10) : y_end,
                max(0, int(xs.min()) - 10) : min(w, int(xs.max()) + 10),
            ] = True
    return hair_zone, face_prot


@timed_stage("clean_hair_wall_pockets")
def clean_hair_wall_pockets(
    rgb: np.ndarray,
    alpha: np.ndarray,
    log: list[str] | None = None,
) -> np.ndarray:
    """Clear trapped background pockets inside hair/fur across any subject height or wall colour."""
    rgb_f = np.asarray(rgb, dtype=np.float32)
    alpha_f = np.asarray(alpha, dtype=np.float32)
    h_full, w_full = alpha_f.shape

    _, size_w = small_side((h_full, w_full), target=1600)
    w_s, h_s = size_w
    need_resize = (h_s, w_s) != (h_full, w_full)
    rgb_w = resize_f32(rgb_f, size_w) if need_resize else rgb_f
    alpha_w = resize_f32(alpha_f, size_w) if need_resize else alpha_f

    subj = alpha_w > np.float32(0.5)
    bg = alpha_w < np.float32(0.02)
    core = ndi.binary_erosion(alpha_w > np.float32(0.97), iterations=3)
    if not subj.any() or not bg.any() or not core.any():
        return alpha_f

    hair_zone, face_prot = _detect_hair_zones(rgb_w, subj)
    if not hair_zone.any():
        return alpha_f

    B, dist_bg = _eroded_bg_map(rgb_w, bg)
    d_pix = np.linalg.norm(rgb_w - B, axis=-1).astype(np.float32)

    lum_rgb = luma(rgb_w).astype(np.float32)
    ch_rgb = chroma(rgb_w).astype(np.float32)
    hair_core = core & hair_zone & (ch_rgb < np.float32(0.25)) & (d_pix >= np.float32(0.35))
    if not hair_core.any():
        return alpha_f
    F_hc, dist_hair = _nearest_region_rgb(rgb_w, hair_core)
    d_hair_bg = np.linalg.norm(F_hc - B, axis=-1).astype(np.float32)

    r_wh = max(4, round(0.015 * min(h_s, w_s)))
    wh_bin = (alpha_w > np.float32(0.78)) & (lum_rgb > np.float32(0.75)) & (ch_rgb < np.float32(0.18))
    dist_wh = cast(np.ndarray, ndi.distance_transform_edt(wh_bin))
    thick_white = (
        cast(np.ndarray, ndi.distance_transform_edt(np.logical_not(dist_wh >= np.float32(r_wh))))
        <= np.float32(r_wh)
    ) & wh_bin

    rgb_c = rgb_w - rgb_w.mean(axis=-1, keepdims=True)
    B_c = B - B.mean(axis=-1, keepdims=True)
    hue_diff = np.linalg.norm(rgb_c - B_c, axis=-1).astype(np.float32)

    wall_lim = np.maximum(np.float32(0.48), np.minimum(np.float32(0.66), np.float32(0.58) * d_hair_bg))
    sure_lim = np.maximum(np.float32(0.26), np.minimum(np.float32(0.42), np.float32(0.38) * d_hair_bg))
    wall_zone = (
        hair_zone
        & (alpha_w > np.float32(0.03))
        & (dist_hair <= np.float32(40.0))
        & (dist_bg <= np.float32(48.0))
        & (~face_prot)
        & (~thick_white)
        & (d_pix < wall_lim)
        & (hue_diff < np.float32(0.18))
    )
    sure_wall = wall_zone & (d_pix < sure_lim)
    if int(wall_zone.sum()) < 25 or not sure_wall.any():
        return alpha_f

    try:
        import pymatting
    except Exception:
        return alpha_f

    a_w_out = alpha_w.copy()
    lab, n = ndi.label(ndi.binary_dilation(wall_zone, iterations=8))
    for i in range(1, n + 1):
        comp = lab == i
        if int((comp & wall_zone).sum()) < 20:
            continue
        ys, xs = np.where(comp)
        y0, y1 = max(0, int(ys.min()) - 48), min(h_s, int(ys.max()) + 48)
        x0, x1 = max(0, int(xs.min()) - 48), min(w_s, int(xs.max()) + 48)
        cm = alpha_w[y0:y1, x0:x1]
        cr = rgb_w[y0:y1, x0:x1]
        cz = wall_zone[y0:y1, x0:x1]
        csw = sure_wall[y0:y1, x0:x1]
        if not csw.any():
            continue
        ch, cw = cm.shape
        sc = min(1.0, 512.0 / float(max(ch, cw)))
        mw, mh = max(1, round(cw * sc)), max(1, round(ch * sc))
        m = resize_f32(cm, (mw, mh))
        wz_s = resize_f32(cz.astype(np.float32), (mw, mh)) > 0.3
        sw_s = resize_f32(csw.astype(np.float32), (mw, mh)) > 0.3
        image = resize_f32(cr, (mw, mh)).astype(np.float64)
        fg = (m >= 0.85) & (~wz_s)
        bg_m = (m < 0.03) | sw_s
        if not fg.any() or not bg_m.any():
            continue
        tri = np.full(m.shape, 0.5, dtype=np.float64)
        tri[bg_m] = 0.0
        tri[fg] = 1.0
        try:
            alpha_lkm = pymatting.estimate_alpha_lkm(image, tri, cg_kwargs={"maxiter": 80, "rtol": 4e-3})
        except Exception:
            continue
        ac = resize_f32(np.clip(np.asarray(alpha_lkm, dtype=np.float32), 0.0, 1.0), (cw, ch))
        band_w = ndi.binary_dilation(cz, iterations=6) & (~thick_white[y0:y1, x0:x1]) & (~face_prot[y0:y1, x0:x1])
        sub_min = np.minimum(cm[band_w], ac[band_w])
        a_w_out[y0:y1, x0:x1][band_w] = np.where(sub_min < np.float32(0.04), np.float32(0.0), sub_min)

    if need_resize:
        mult_w = np.where(
            alpha_w > np.float32(1e-6),
            np.clip(a_w_out / np.maximum(alpha_w, np.float32(1e-6)), np.float32(0.0), np.float32(1.0)),
            np.float32(1.0),
        ).astype(np.float32)
        mult_full = resize_f32(mult_w, (w_full, h_full)).astype(np.float32)
        cand_alpha = np.minimum(alpha_f, alpha_f * mult_full).astype(np.float32)
    else:
        cand_alpha = a_w_out

    step_log = log if log is not None else []
    checked = safe_step("clean_hair_wall_pockets", alpha_f, lambda _a: cand_alpha, 0.08, step_log)
    if log is not None and checked is not alpha_f:
        log.append(f"clean_hair_wall_pockets: zone={int(wall_zone.sum())} px sure_wall={int(sure_wall.sum())} px")
    return checked.astype(np.float32)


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
    face = _detect_face_ellipse(img, a)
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
    if face.any():
        # Keep detected facial pixels even if the segmentation mask split them
        # into a component smaller than the main body.
        face_guard = ndi.binary_dilation(face, iterations=max(3, round(0.01 * min(a.shape))))
        safe_zone |= face_guard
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
        # Skin can resemble a light wall, especially on small profile faces.
        # Seed the face and a narrow safety margin as foreground before the
        # background-text cleanup's wall-colour and connectivity checks.
        face = _detect_face_ellipse(rgb_s, a)
        if face.any():
            face_guard = ndi.binary_dilation(face, iterations=max(2, round(0.006 * min(a.shape))))
            main_cores |= face_guard
            attach_mask |= face_guard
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
    # >= 0.7, not > 0.8: a model is often only ~0.75 sure about a white hat on a
    # white wall, which is precisely the case this guard exists for. The
    # component still has to be >=1% of the subject and touch a confident part.
    thick = ndi.binary_opening(m >= 0.7, structure=np.ones((2 * r + 1, 2 * r + 1)))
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


def consensus_safe_mask(
    alpha_pre: np.ndarray,
    alpha_post: np.ndarray,
    union_mask: np.ndarray,
    mask_a: np.ndarray,
    mask_b: np.ndarray | None,
) -> np.ndarray:
    """Build the mask restore_thick_regions may restore from.

    restore_thick_regions exists to undo CLEANUP damage - matting, defringing
    or speck removal eating a white hat or a white dress. apply_consensus is
    not cleanup: it is a two-model verdict that a region is background, which
    is how an attached shelf, a wall sign or a studio prop that only the
    general model claimed gets dropped.

    The two must not fight. Where the current alpha is empty and the person
    model never saw the region, mask A is the only remaining evidence that a
    thick object is there, so it is the right fallback for a hat that matting
    ate. But mask A is also exactly where a hallucinated prop lives, so any
    pixel consensus deliberately emptied is excluded - otherwise a solid
    shelf at 0.96 in mask A is handed straight back the moment consensus
    removes it.
    """
    detail_mask = mask_b if mask_b is not None else union_mask
    safe = np.where((alpha_post > 0.35) | (detail_mask > 0.5), union_mask, mask_a)
    # Solid before consensus, empty after: a verdict, not cleanup damage.
    rejected = (alpha_pre > 0.5) & (alpha_post < 0.2)
    return np.where(rejected, np.float32(0.0), safe).astype(np.float32)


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
    face_blob = lab == best
    fy, fx = np.where(face_blob)
    cy = 0.5 * (float(fy.min()) + float(fy.max()))
    cx = 0.5 * (float(fx.min()) + float(fx.max()))
    ry = max(4.0, 0.65 * (float(fy.max() - fy.min()) + 1.0))
    rx = max(4.0, 0.65 * (float(fx.max() - fx.min()) + 1.0))
    ellipse = (((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2) <= 1.0
    # Clamp ellipse to filled skin region so merged/outer halo pixels never get protected
    return ellipse & ndi.binary_fill_holes(face_blob)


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
    rgb: np.ndarray | None = None,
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
    # > 0.65, not > 0.70: this only decides which regions are CONSIDERED as
    # clothing; the portrait_envelope test below is the actual discriminator.
    # The margin matters because the general model is not confident about
    # fabric - on the sample photo it reads the baby's tulle dress at 0.794 and
    # a white fleece hat at 0.317, where the person model reads them 0.996 and
    # 0.709.
    #
    # Not lower: a retail shelf in the same photo reads 0.602, and dropping to
    # 0.50 admitted it as a clothing candidate, where it passed the envelope
    # test and became unremovable (shelf alpha 0.567 instead of 0.069). Garments
    # the person model does see are already protected by thick_person, so this
    # threshold does not need to reach down to them.
    thick_a = ndi.binary_opening(a_m > 0.65, structure=np.ones((2 * r_thick + 1, 2 * r_thick + 1)))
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

    face_protected = np.zeros_like(thick_person)
    if rgb is not None:
        rgb_m = resize_f32(rgb, (w, h)) if rgb.shape[:2] != (h, w) else rgb
        face = _detect_face_ellipse(rgb_m, u_m)
        if face.any():
            face_protected = ndi.binary_dilation(face, iterations=max(2, round(0.008 * min(h, w))))
    protected = thick_person | clothing_from_a | face_protected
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

    halo_black = halo_white = 0.0
    if nearest_idx is not None:
        outer_band = ndi.binary_dilation(a_s > 0.5, iterations=3) & ~(a_s > 0.5)
        if outer_band.any():
            pre_s = resize_f32(np.asarray(rgb, dtype=np.float32) * np.asarray(alpha, dtype=np.float32)[..., None], size)
            rgb_fg_s = np.where(
                a_s[..., None] > np.float32(1e-4),
                np.clip(pre_s / np.maximum(a_s[..., None], np.float32(1e-4)), np.float32(0.0), np.float32(1.0)),
                rgb_s,
            )
            lum = luma(rgb_fg_s)
            core_lum = luma(rgb_fg_s[nearest_idx[0], nearest_idx[1]])
            black_actual = a_s * lum
            black_expected = a_s * core_lum
            white_actual = black_actual + (1.0 - a_s)
            white_expected = black_expected + (1.0 - a_s)
            halo_black = float(np.mean(np.maximum(black_actual[outer_band] - black_expected[outer_band], 0.0)))
            halo_white = float(np.mean(np.maximum(white_expected[outer_band] - white_actual[outer_band], 0.0)))

    wall_share = 0.0
    soft_ws = (a_s > np.float32(0.03)) & (a_s < np.float32(0.97))
    if soft_ws.any():
        bg_ws = a_s < np.float32(0.02)
        if not bg_ws.any():
            bg_ws = np.zeros_like(soft_ws)
            bg_ws[0, :] = True
            bg_ws[-1, :] = True
            bg_ws[:, 0] = True
            bg_ws[:, -1] = True
        b_idx = cast(np.ndarray, ndi.distance_transform_edt(~bg_ws, return_distances=False, return_indices=True))
        b_map = np.stack(
            [ndi.gaussian_filter(rgb_s[b_idx[0], b_idx[1]][..., c], sigma=8.0) for c in range(3)],
            axis=-1,
        ).astype(np.float32)
        d_wall = np.linalg.norm(rgb_s - b_map, axis=-1)
        wall_share = float((d_wall[soft_ws] < np.float32(0.10)).mean())

    natural_ok = halo_black < 0.10 and halo_white < 0.10 and wall_share < 0.05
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
        "halo_black": round(halo_black, 4),
        "halo_white": round(halo_white, 4),
        "wall_share": round(wall_share, 4),
        "natural_ok": natural_ok,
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


def antialias_alpha_edges(alpha: np.ndarray) -> np.ndarray:
    """Lightly soften only the semi-transparent boundary of a full-res mask."""
    edge_band = (alpha > np.float32(0.02)) & (alpha < np.float32(0.98))
    if not edge_band.any():
        return alpha
    softened = ndi.gaussian_filter(alpha, sigma=0.45)
    return np.where(edge_band, softened, alpha).astype(np.float32)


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
