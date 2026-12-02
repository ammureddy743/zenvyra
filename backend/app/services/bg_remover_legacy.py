from dataclasses import dataclass
import ctypes
import gc
from io import BytesIO
import logging
import os
from pathlib import Path
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Literal

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

import numpy as np
from PIL import Image, ImageFilter, ImageOps

logger = logging.getLogger("zenvyra.bg_remover")

if TYPE_CHECKING:
    from rembg.sessions.base import BaseSession

AllowedModel = Literal[
    "isnet-general-use",
    "u2net",
    "u2net_human_seg",
    "u2netp",
    "birefnet-general",
    "birefnet-portrait",
]
ExportFormat = Literal["png", "jpeg"]

SUPPORTED_MODELS: dict[str, str] = {
    "isnet-general-use": "IS-Net Pro 1024px (Recommended)",
    "u2net": "U2-Net Studio (Clean & Fast)",
    "u2net_human_seg": "U2-Net Portrait (People)",
    "u2netp": "U2-Net Fast (Low Memory)",
    "birefnet-general": "BiRefNet General (8 GB+ RAM)",
    "birefnet-portrait": "BiRefNet Portrait (8 GB+ RAM)",
}

_SESSION_CACHE: dict[str, "BaseSession"] = {}
_BG_REQUEST_SEMAPHORE = threading.Semaphore(1)
_BG_REQUEST_STATE = threading.local()


def _request_state() -> dict[str, Any] | None:
    return getattr(_BG_REQUEST_STATE, "value", None)


def _env_flag(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class BgRemovalResult:
    image_bytes: bytes
    content_type: str
    width: int
    height: int
    model_used: str
    quality_warning: str | None
    processing_ms: int


def _read_cgroup_memory_gb() -> tuple[float, float] | None:
    """Read Linux cgroup v2 or v1 container memory (limit_gb, available_gb) when bounded."""
    cg_pairs = (
        ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
        ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes"),
    )
    gb = 1024.0 ** 3
    for limit_path, usage_path in cg_pairs:
        try:
            if not os.path.exists(limit_path):
                continue
            with open(limit_path, encoding="utf-8") as f:
                raw_limit = f.read().strip()
            if not raw_limit.isdigit():
                continue
            limit_bytes = int(raw_limit)
            # Ignore kernel sentinel values (>= 1 PB) representing unlimited cgroup
            if limit_bytes <= 0 or limit_bytes >= (1 << 50):
                continue
            limit_gb = limit_bytes / gb
            avail_gb = limit_gb * 0.5
            if os.path.exists(usage_path):
                with open(usage_path, encoding="utf-8") as uf:
                    raw_used = uf.read().strip()
                if raw_used.isdigit():
                    avail_gb = max(0.05, (limit_bytes - int(raw_used)) / gb)
            return (limit_gb, avail_gb)
        except Exception:
            continue
    return None


def _get_memory_info_gb() -> tuple[float, float]:
    """Return (total_physical_gb, available_virtual_gb), respecting container cgroup limits."""
    try:
        if sys.platform == "win32":
            class MEMORYSTATUSEX(ctypes.Structure):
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

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                gb = 1024.0 ** 3
                return (stat.ullTotalPhys / gb, stat.ullAvailPageFile / gb)
        elif os.path.exists("/proc/meminfo"):
            info: dict[str, float] = {}
            with open("/proc/meminfo", encoding="utf-8") as f:
                for line in f:
                    parts = line.split(":")
                    if len(parts) == 2:
                        val = parts[1].strip().split()[0]
                        info[parts[0]] = float(val) / (1024.0 ** 2)
            host_total = info.get("MemTotal", 8.0)
            host_avail = info.get("MemAvailable", 4.0)
            cg = _read_cgroup_memory_gb()
            if cg is not None:
                return (min(host_total, cg[0]), min(host_avail, cg[1]))
            return (host_total, host_avail)
    except Exception:
        pass
    return (8.0, 4.0)


def get_rembg_session(model_name: AllowedModel) -> "BaseSession":
    """Lazily initialize and cache one low-memory ONNX session at a time."""
    if model_name not in _SESSION_CACHE:
        # Evict previously loaded model(s) so 6GB/low-RAM machines don't OOM when switching models
        if _SESSION_CACHE:
            _SESSION_CACHE.clear()
            gc.collect()

        import onnxruntime as ort  # pyrefly: ignore[untyped-import]
        from rembg import new_session

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        _SESSION_CACHE[model_name] = new_session(model_name, sess_options=opts)
    return _SESSION_CACHE[model_name]


def _assess_input_quality(width: int, height: int, file_bytes: int) -> str | None:
    min_dim = min(width, height)
    if min_dim < 400:
        return (
            f"Low resolution input ({width}x{height}px). "
            "For best edge accuracy, use an image at least 600px on its shortest side."
        )
    if file_bytes < 25_000 and min_dim < 800:
        return (
            f"Heavily compressed or small input ({width}x{height}px, {file_bytes // 1024} KB). "
            "Fine details like hair may appear soft."
        )
    return None


def _resize_f32(arr: np.ndarray, target_size: tuple[int, int]) -> np.ndarray:
    """Resize 2D or 3D float32 array [0, 1] using PIL float32 bicubic without uint8 quantization."""
    if arr.ndim == 2:
        resized = Image.fromarray(arr.astype(np.float32), mode="F").resize(
            target_size, Image.Resampling.BICUBIC
        )
        return np.clip(np.array(resized, dtype=np.float32), 0.0, 1.0)

    channels = [
        np.array(
            Image.fromarray(arr[:, :, c].astype(np.float32), mode="F").resize(
                target_size, Image.Resampling.BICUBIC
            ),
            dtype=np.float32,
        )
        for c in range(arr.shape[2])
    ]
    return np.clip(np.stack(channels, axis=2), 0.0, 1.0)


def _blend_fg_with_original(
    fg_ml_f32: np.ndarray,
    orig_rgb_f32: np.ndarray,
    alpha_f32: np.ndarray,
    *,
    inplace: bool = False,
) -> np.ndarray:
    """Use estimate_foreground_ml on edges and smoothly blend to exact original RGB for alpha > 0.95."""
    out = fg_ml_f32 if inplace else fg_ml_f32.astype(np.float32, copy=True)
    solid = alpha_f32 >= 1.0
    if np.any(solid):
        out[solid] = orig_rgb_f32[solid]
    ramp = (alpha_f32 > 0.95) & (~solid)
    if np.any(ramp):
        w = np.clip((alpha_f32[ramp] - 0.95) / 0.05, 0.0, 1.0)[:, None]
        out[ramp] = (1.0 - w) * out[ramp] + w * orig_rgb_f32[ramp]
    return out


def _remove_post_matting_specks(
    alpha_f32: np.ndarray,
    orig_rgb: np.ndarray,
    head_box: tuple[int, int, int, int] | None = None,
    flower_protected_full: np.ndarray | None = None,
) -> np.ndarray:
    """Remove disconnected low-alpha smudges below ears and tiny specks while protecting flowers & jewelry."""
    from scipy.ndimage import (  # pyrefly: ignore[untyped-import]
        binary_dilation,
        binary_fill_holes,
        label,
    )

    cleaned = alpha_f32.copy()

    # Fill internal holes inside solid fabric/body regions (never inside head curls so hair loops stay open)
    solid_mask = cleaned >= 0.45
    filled_mask = binary_fill_holes(solid_mask)
    if head_box is not None and np.any(filled_mask):
        hx0, hy0, hx1, hy1 = head_box
        filled_mask[hy0:hy1, hx0:hx1] = False
    if np.any(filled_mask):
        cleaned = np.where(filled_mask & (~solid_mask), 1.0, cleaned)

    # Connected components on alpha > 0.05: keep main subject, drop disconnected smudges & specks
    fg_bin = cleaned > 0.05
    labeled_fg, num_fg = label(fg_bin)
    if num_fg > 1:
        sizes = np.bincount(labeled_fg.ravel())
        sizes[0] = 0
        largest_id = int(np.argmax(sizes))
        scale_sq = (max(cleaned.shape) / 1600.0) ** 2
        max_speck = max(25, min(150, round(25.0 * max(1.0, scale_sq))))
        max_smudge = max(400, min(8000, round(400.0 * max(1.0, scale_sq))))

        # Protect zari, gold embroidery, jewelry, and first-pass flower/jasmine regions
        rgb_f32 = (
            orig_rgb.astype(np.float32) / 255.0
            if orig_rgb.dtype == np.uint8
            else orig_rgb
        )
        chroma = rgb_f32.max(axis=2) - rgb_f32.min(axis=2)
        luma = (
            0.299 * rgb_f32[:, :, 0]
            + 0.587 * rgb_f32[:, :, 1]
            + 0.114 * rgb_f32[:, :, 2]
        )
        zari_jewelry = (
            (chroma > 0.16)
            | (rgb_f32[:, :, 0] > rgb_f32[:, :, 2] + 0.08)
            | ((luma > 0.60) & (chroma > 0.10))
        )
        zari_protected = binary_dilation(zari_jewelry, iterations=3)
        zari_ids = set(np.unique(labeled_fg[zari_protected]).tolist())
        flower_ids = (
            set(np.unique(labeled_fg[flower_protected_full]).tolist())
            if flower_protected_full is not None and np.any(flower_protected_full)
            else set()
        )
        # Main sure-foreground component anchor
        sure_fg_ids = set(np.unique(labeled_fg[cleaned >= 0.85]).tolist())

        sum_alpha = np.bincount(labeled_fg.ravel(), weights=cleaned.ravel())
        drop_ids: list[int] = []
        for idx in range(1, len(sizes)):
            if idx == largest_id or sizes[idx] == 0:
                continue
            if idx in flower_ids:
                continue
            mean_alpha = float(sum_alpha[idx]) / float(sizes[idx])
            touches_sure_fg = idx in sure_fg_ids
            # Keep only components touching the main sure-foreground subject (or solid zari jewelry)
            if not touches_sure_fg and (
                (mean_alpha < 0.60 and idx not in zari_ids)
                or sizes[idx] <= max_speck
                or (sizes[idx] < max_smudge and idx not in zari_ids)
            ):
                drop_ids.append(idx)

        if drop_ids:
            drop_mask = np.isin(labeled_fg, drop_ids)
            cleaned[drop_mask] = 0.0
            logger.info("Removed %d disconnected smudge/speck components", len(drop_ids))
            state = _request_state()
            if state is not None:
                state["dropped_components"] = int(state.get("dropped_components", 0)) + len(drop_ids)

    return cleaned


def _keep_main_subject_only(
    alpha_f32: np.ndarray,
    flower_protected_full: np.ndarray | None = None,
    min_rel_area: float = 0.10,
) -> np.ndarray:
    """Keep significant opened foreground components and nearby soft subject detail."""
    from scipy.ndimage import (  # pyrefly: ignore[untyped-import]
        binary_dilation,
        binary_opening,
        gaussian_filter,
        label,
    )

    alpha_work = alpha_f32.astype(np.float32, copy=False)
    if alpha_work.max(initial=0.0) < 0.1:
        return alpha_work

    height, width = alpha_work.shape
    scale = min(1.0, 800.0 / max(alpha_work.shape))
    new_w = max(1, round(width * scale))
    new_h = max(1, round(height * scale))
    alpha_s = _resize_f32(alpha_work, (new_w, new_h)).astype(np.float32, copy=False)

    core = alpha_s > 0.5
    radius = max(2, round(0.012 * min(alpha_s.shape)))
    yy, xx = np.ogrid[-radius : radius + 1, -radius : radius + 1]
    structure = (xx * xx + yy * yy) <= radius * radius
    opened = binary_opening(core, structure=structure)
    labels, component_count = label(opened)
    areas = np.bincount(labels.ravel())
    if areas.size:
        areas[0] = 0
    largest = int(areas.max(initial=0))
    if largest == 0:
        print(
            f"Main-subject cleanup: components={component_count}, dropped=0, "
            "area_dropped=0.0% of image; alpha unchanged"
        )
        return alpha_work

    keep_ids = np.flatnonzero((areas >= min_rel_area * largest) & (np.arange(len(areas)) > 0))
    if keep_ids.size == 0:
        print(
            f"Main-subject cleanup: components={component_count}, dropped={component_count}, "
            "area_dropped=0.0% of image; alpha unchanged"
        )
        return alpha_work

    keep_core = np.isin(labels, keep_ids)
    allowed = alpha_s > 0.03
    iterations = max(3, round(0.03 * min(alpha_s.shape)))
    keep = binary_dilation(keep_core, iterations=iterations, mask=allowed)

    if flower_protected_full is not None and np.any(flower_protected_full):
        flowers_s = _resize_f32(
            flower_protected_full.astype(np.float32, copy=False), (new_w, new_h)
        ) > 0.5
        near_keep = binary_dilation(keep, iterations=iterations)
        keep |= flowers_s & near_keep

    keep_small_f32 = keep.astype(np.float32)
    keep_mask_full = _resize_f32(keep_small_f32, (width, height))
    keep_inside_full = keep_mask_full > 0.5
    keep_mask_full = gaussian_filter(keep_mask_full, sigma=2.0).astype(np.float32)
    keep_mask_full[keep_inside_full] = 1.0
    result = (alpha_work * keep_mask_full).astype(np.float32)

    kept_area = int(np.count_nonzero(keep_core))
    dropped_area = max(0, int(areas.sum()) - kept_area)
    dropped_pct = 100.0 * dropped_area / max(1, labels.size)
    dropped_count = max(0, component_count - keep_ids.size)
    state = _request_state()
    if state is not None:
        state["dropped_components"] = int(state.get("dropped_components", 0)) + dropped_count
    print(
        f"Main-subject cleanup: components={component_count}, dropped={dropped_count}, "
        f"area_dropped={dropped_pct:.1f}% of image"
    )
    return result


def _thick_union_mask(raw_mask_f32: np.ndarray) -> np.ndarray:
    """Return a conservative, full-resolution mask of thick model-selected regions."""
    from scipy.ndimage import binary_opening  # pyrefly: ignore[untyped-import]

    h, w = raw_mask_f32.shape
    scale = min(1.0, 800.0 / max(raw_mask_f32.shape))
    sw, sh = max(1, round(w * scale)), max(1, round(h * scale))
    mask_s = _resize_f32(raw_mask_f32.astype(np.float32, copy=False), (sw, sh))
    radius = max(3, round(0.015 * min(mask_s.shape)))
    yy, xx = np.ogrid[-radius : radius + 1, -radius : radius + 1]
    disk = (xx * xx + yy * yy) <= radius * radius
    thick_s = binary_opening(mask_s > 0.8, structure=disk)
    if (sh, sw) == (h, w):
        return thick_s
    return _resize_f32(thick_s.astype(np.float32), (w, h)) > 0.5


def _restore_thick_white_details(
    alpha_f32: np.ndarray,
    raw_mask_union_f32: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, int, float]:
    """Restore substantial opened model regions removed by edge cleanup."""
    from scipy.ndimage import (  # pyrefly: ignore[untyped-import]
        binary_dilation,
        gaussian_filter,
        label,
    )

    alpha = alpha_f32.astype(np.float32, copy=False)
    h, w = alpha.shape
    scale = min(1.0, 800.0 / max(alpha.shape))
    sw, sh = max(1, round(w * scale)), max(1, round(h * scale))
    alpha_s = _resize_f32(alpha, (sw, sh))
    raw_s = _resize_f32(raw_mask_union_f32.astype(np.float32, copy=False), (sw, sh))
    thick = _thick_union_mask(raw_s)
    subject_area = int(np.count_nonzero(raw_s > 0.5))
    removed = thick & (alpha_s < 0.3)
    labels, count = label(removed)
    areas = np.bincount(labels.ravel())
    if areas.size:
        areas[0] = 0
    touches_subject = binary_dilation(alpha_s > 0.8, iterations=3)
    restore_s = np.zeros((sh, sw), dtype=bool)
    restored_count = 0
    restored_area = 0
    min_area = 0.01 * subject_area
    for component_id in range(1, count + 1):
        if areas[component_id] < min_area:
            continue
        component = labels == component_id
        if not np.any(component & touches_subject):
            continue
        restore_s |= component
        restored_count += 1
        restored_area += int(areas[component_id])

    restore_mask = _resize_f32(restore_s.astype(np.float32), (w, h))
    restore_mask = gaussian_filter(restore_mask, sigma=2.0).astype(np.float32)
    raw_smooth = gaussian_filter(
        raw_mask_union_f32.astype(np.float32, copy=False), sigma=2.0
    ).astype(np.float32)
    restored_alpha = np.maximum(alpha, raw_smooth * restore_mask).astype(np.float32)
    area_pct = 100.0 * restored_area / max(1, labels.size)
    print(
        f"[bg_remover] thick-white guard: restored_components={restored_count} "
        f"restored_area={area_pct:.2f}% of image"
    )
    state = _request_state()
    if state is not None:
        state["restored_components"] = int(state.get("restored_components", 0)) + restored_count
        state["restored_area_pct"] = float(state.get("restored_area_pct", 0.0)) + area_pct
    return restored_alpha, restore_mask, restored_count, area_pct


def _fallback_edge_cleanup(
    orig: np.ndarray,
    alpha_01: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Fast local-projection spill cleanup fallback if PyMatting solver is skipped."""
    from scipy.ndimage import (  # pyrefly: ignore[untyped-import]
        binary_erosion,
        distance_transform_edt,
    )

    out_rgb = orig[:, :, :3].astype(np.float32, copy=True)
    pure_bg = alpha_01 < 0.05
    pure_fg_raw = alpha_01 >= 0.94
    eroded_fg = binary_erosion(pure_fg_raw, iterations=2 if max(alpha_01.shape) >= 600 else 1)
    pure_fg = eroded_fg if np.any(eroded_fg) else pure_fg_raw

    if np.any(pure_bg) and np.any(pure_fg):
        bg_edt = distance_transform_edt(~pure_bg, return_distances=False, return_indices=True)
        fg_res = distance_transform_edt(~pure_fg, return_distances=True, return_indices=True)
        if isinstance(bg_edt, np.ndarray) and isinstance(fg_res, tuple) and len(fg_res) == 2:
            _, fg_edt = fg_res
            local_bg = orig[bg_edt[0], bg_edt[1], :3]
            local_fg = orig[fg_edt[0], fg_edt[1], :3]
            band = (alpha_01 > 0.0) & (alpha_01 < 0.94)
            if np.any(band):
                a_k = np.clip(alpha_01[band][:, None], 0.35, 1.0)
                unmixed = np.clip((out_rgb[band] - (1.0 - a_k) * local_bg[band]) / a_k, 0.0, 1.0)
                fg_mix = np.clip((0.75 - alpha_01[band][:, None]) / 0.65, 0.0, 0.85)
                out_rgb[band] = (1.0 - fg_mix) * unmixed + fg_mix * local_fg[band]

    return out_rgb.astype(np.float32), alpha_01.astype(np.float32)


def _solve_pymatting_cf_and_ml(
    crop_rgb_f64: np.ndarray,
    trimap: np.ndarray,
    fallback_mask: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Solve closed-form alpha matting and ML foreground on a crop without uint8 quantization."""
    import pymatting  # pyrefly: ignore[untyped-import]

    try:
        alpha_cf = pymatting.estimate_alpha_cf(
            crop_rgb_f64,
            trimap,
            preconditioner=lambda mat: pymatting.ichol(
                mat,
                discard_threshold=1e-3,
                shifts=[1e-2, 1e-1, 1.0, 10.0],
                max_nnz=20_000_000,
            ),
            cg_kwargs={"maxiter": 2000, "rtol": 2e-4},
        )
    except Exception:
        alpha_cf = pymatting.estimate_alpha_cf(
            crop_rgb_f64,
            trimap,
            preconditioner=pymatting.jacobi,
            cg_kwargs={"maxiter": 3500, "rtol": 5e-4},
        )

    alpha_cf = np.clip(alpha_cf, 0.0, 1.0)
    fg_ml = np.clip(pymatting.estimate_foreground_ml(crop_rgb_f64, alpha_cf), 0.0, 1.0)
    return alpha_cf.astype(np.float32), fg_ml.astype(np.float32)


def _run_body_matting_f32(
    working_rgb_f32: np.ndarray,
    raw_mask_f32: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Pass 1: wide-trimap PyMatting on body preserving sheer/semi-transparent fabric without open/close."""
    from scipy.ndimage import (  # pyrefly: ignore[untyped-import]
        binary_dilation,
        binary_erosion,
        binary_fill_holes,
    )

    out_rgb_f32 = working_rgb_f32.copy()
    out_alpha_f32 = raw_mask_f32.copy()

    nz_y, nz_x = np.where(raw_mask_f32 > 0.02)
    if len(nz_y) == 0 or len(nz_x) == 0:
        return out_rgb_f32, out_alpha_f32

    h, w = raw_mask_f32.shape
    y0 = max(0, int(nz_y.min()) - 28)
    y1 = min(h, int(nz_y.max()) + 29)
    x0 = max(0, int(nz_x.min()) - 28)
    x1 = min(w, int(nz_x.max()) + 29)

    crop_rgb = working_rgb_f32[y0:y1, x0:x1]
    crop_mask = raw_mask_f32[y0:y1, x0:x1]

    # Fill internal holes in the mask before building sure_fg so fabric patterns stay solid
    filled_solid = binary_fill_holes(crop_mask >= 0.45)
    mask_filled = np.where(filled_solid, np.maximum(crop_mask, 0.95), crop_mask)

    # Wide unknown band at body edges + keep all semi-transparent organza/net/pallu as UNKNOWN (0.5)
    dim = max(crop_mask.shape)
    erode_iters = max(8, min(18, dim // 100))
    dilate_iters = max(12, min(24, dim // 70))
    sure_fg = binary_erosion(mask_filled >= 0.94, iterations=erode_iters)
    sure_bg = ~binary_dilation(mask_filled > 0.02, iterations=dilate_iters)
    semi_transparent = (crop_mask > 0.02) & (crop_mask < 0.94)

    trimap = np.full(crop_mask.shape, 0.5, dtype=np.float64)
    trimap[sure_bg & (~semi_transparent)] = 0.0
    trimap[sure_fg & (~semi_transparent)] = 1.0
    unknown_frac = float(np.mean(trimap == 0.5))

    solved = False
    if np.any(sure_fg) and np.any(sure_bg) and 0.0 < unknown_frac <= 0.55:
        try:
            alpha_cf, fg_ml = _solve_pymatting_cf_and_ml(
                crop_rgb.astype(np.float64), trimap, crop_mask
            )
            out_rgb_f32[y0:y1, x0:x1] = _blend_fg_with_original(fg_ml, crop_rgb, alpha_cf)
            out_alpha_f32[y0:y1, x0:x1] = alpha_cf
            solved = True
        except Exception:
            solved = False

    if not solved:
        fb_rgb, fb_alpha = _fallback_edge_cleanup(crop_rgb, mask_filled)
        fb_alpha[fb_alpha < 0.03] = 0.0
        out_rgb_f32[y0:y1, x0:x1] = _blend_fg_with_original(fb_rgb, crop_rgb, fb_alpha)
        out_alpha_f32[y0:y1, x0:x1] = fb_alpha

    return out_rgb_f32, out_alpha_f32


def _refine_alpha_f32(
    alpha_f32: np.ndarray,
    feather: float = 0.0,
    smooth: float = 0.0,
    shift_edge: int = 0,
) -> np.ndarray:
    """Apply non-destructive edge refinement to the float32 [0, 1] alpha matte only."""
    if feather == 0 and smooth == 0 and shift_edge == 0:
        return alpha_f32

    from scipy.ndimage import (  # pyrefly: ignore[untyped-import]
        binary_dilation,
        binary_erosion,
        gaussian_filter,
    )

    alpha = alpha_f32.astype(np.float32, copy=True)

    if shift_edge != 0:
        iterations = min(abs(shift_edge), 15)
        mask = alpha > 0.5
        if shift_edge > 0:
            dilated = binary_dilation(mask, iterations=iterations)
            alpha = np.where(dilated & (alpha < 1.0), np.maximum(alpha, 0.85), alpha)
        else:
            eroded = binary_erosion(mask, iterations=iterations)
            alpha = np.where(~eroded, np.minimum(alpha, 0.0), alpha)

    if smooth > 0:
        sigma = min(float(smooth), 10.0) * 0.6
        alpha = gaussian_filter(alpha, sigma=sigma)

    if feather > 0:
        feather_sigma = min(float(feather), 20.0) * 0.5
        alpha = gaussian_filter(alpha, sigma=feather_sigma)

    return np.clip(alpha, 0.0, 1.0).astype(np.float32)


def _guided_filter_alpha_strips(
    orig_rgb: np.ndarray,
    alpha_f32: np.ndarray,
    radius: int = 5,
    eps: float = 1.5e-4,
    strip_rows: int = 1024,
) -> np.ndarray:
    """Snap upscaled float32 alpha transition onto full-res luminance edges in memory-safe strips."""
    from scipy.ndimage import uniform_filter  # pyrefly: ignore[untyped-import]

    height, _ = alpha_f32.shape
    pad = 2 * radius + 2
    k = 2 * radius + 1
    refined = alpha_f32.astype(np.float32, copy=True)
    is_u8 = orig_rgb.dtype == np.uint8

    for y0 in range(0, height, strip_rows):
        y1 = min(height, y0 + strip_rows)
        sy0 = max(0, y0 - pad)
        sy1 = min(height, y1 + pad)

        p_strip = alpha_f32[sy0:sy1]
        if not np.any((p_strip > 0.02) & (p_strip < 0.98)):
            continue

        rgb_strip = (
            orig_rgb[sy0:sy1].astype(np.float32) / 255.0
            if is_u8
            else orig_rgb[sy0:sy1]
        )
        guide_strip = (
            0.299 * rgb_strip[:, :, 0]
            + 0.587 * rgb_strip[:, :, 1]
            + 0.114 * rgb_strip[:, :, 2]
        ).astype(np.float32)
        m_i = uniform_filter(guide_strip, size=k, mode="nearest")
        m_p = uniform_filter(p_strip, size=k, mode="nearest")
        m_ip = uniform_filter(guide_strip * p_strip, size=k, mode="nearest")
        m_ii = uniform_filter(guide_strip * guide_strip, size=k, mode="nearest")

        var_i = np.maximum(m_ii - m_i * m_i, 0.0)
        cov_ip = m_ip - m_i * m_p
        a = cov_ip / (var_i + eps)
        b = m_p - a * m_i

        mean_a = uniform_filter(a, size=k, mode="nearest")
        mean_b = uniform_filter(b, size=k, mode="nearest")
        q_strip = np.clip(mean_a * guide_strip + mean_b, 0.0, 1.0)

        top = y0 - sy0
        bot = top + (y1 - y0)
        p_core = p_strip[top:bot]
        q_core = q_strip[top:bot]
        edge_band = (p_core > 0.02) & (p_core < 0.97)
        refined[y0:y1] = np.where(edge_band, 0.65 * q_core + 0.35 * p_core, p_core)

    return np.clip(refined, 0.0, 1.0).astype(np.float32)


def _detect_head_region(
    working_rgb_f32: np.ndarray,
    raw_mask_f32: np.ndarray,
    full_size: tuple[int, int],
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
    """Detect tight face box and expand ~1.6x to cover hair & crown flowers in full-res coords."""
    from scipy.ndimage import label  # pyrefly: ignore[untyped-import]

    ys, xs = np.where(raw_mask_f32 > 0.5)
    if len(ys) == 0:
        return None

    top = int(ys.min())
    bot = int(ys.max())
    fg_h = bot - top
    fg_w = int(xs.max()) - int(xs.min())
    if fg_h < 20 or fg_w < 20:
        return None

    r = working_rgb_f32[:, :, 0] * 255.0
    g = working_rgb_f32[:, :, 1] * 255.0
    b = working_rgb_f32[:, :, 2] * 255.0
    y_luma = 0.299 * r + 0.587 * g + 0.114 * b
    cb = 128.0 - 0.168736 * r - 0.331264 * g + 0.5 * b
    cr = 128.0 + 0.5 * r - 0.418688 * g - 0.081312 * b

    skin = (
        (raw_mask_f32 > 0.5)
        & (y_luma > 55.0)
        & (cb >= 77.0)
        & (cb <= 127.0)
        & (cr >= 133.0)
        & (cr <= 173.0)
    )
    skin[top + int(fg_h * 0.48) :, :] = False

    labeled, num = label(skin)
    if num == 0:
        return None

    sizes = np.bincount(labeled.ravel())
    sizes[0] = 0
    best_id = int(np.argmax(sizes))
    if sizes[best_id] < max(100, int(fg_h * fg_w * 0.015)):
        return None

    fy_all, _ = np.where(labeled == best_id)
    face_top = int(fy_all.min())
    max_probe_h = max(40, round(fg_w * 0.45))
    probe_bot = min(bot + 1, face_top + max_probe_h)
    probe_widths = (labeled[face_top:probe_bot, :] == best_id).sum(axis=1)
    valid_widths = probe_widths[probe_widths > 0]
    est_face_w = (
        float(np.percentile(valid_widths, 90)) if len(valid_widths) > 0 else float(fg_w * 0.30)
    )
    est_face_w = max(20.0, est_face_w)

    # Clip skin below chin/neck narrowing so arms/collarbone don't inflate the face box
    max_face_bot = min(bot + 1, face_top + round(est_face_w * 1.38))
    sub_counts = (labeled[face_top:max_face_bot, :] == best_id).sum(axis=1)
    if len(sub_counts) >= 16:
        peak_rel = int(np.argmax(sub_counts[: max(1, (len(sub_counts) * 3) // 4)]))
        min_chin_rel = max(peak_rel + 4, round(est_face_w * 0.85))
        if min_chin_rel < len(sub_counts) - 4:
            chin_rel = min_chin_rel + int(np.argmin(sub_counts[min_chin_rel:]))
            max_face_bot = min(
                max_face_bot, face_top + chin_rel + max(4, round(est_face_w * 0.08))
            )

    face_region = (labeled == best_id)
    face_region[:face_top, :] = False
    face_region[max_face_bot:, :] = False
    fy, fx = np.where(face_region)
    if len(fy) == 0 or len(fx) == 0:
        return None

    full_w, full_h = full_size
    w_h, w_w = raw_mask_f32.shape
    sx = full_w / float(w_w)
    sy = full_h / float(w_h)

    fx0, fx1 = float(fx.min()) * sx, float(fx.max()) * sx
    fy0, fy1 = float(fy.min()) * sy, float(fy.max()) * sy
    fw = fx1 - fx0
    fh = fy1 - fy0
    cx = 0.5 * (fx0 + fx1)
    cy = 0.5 * (fy0 + fy1)

    hx0 = max(0, round(cx - 1.05 * fw))
    hx1 = min(full_w, round(cx + 1.05 * fw))
    hy0 = max(0, round(cy - 0.90 * fh))
    hy1 = min(full_h, round(cy + 0.65 * fh))
    if hx1 - hx0 < 64 or hy1 - hy0 < 64:
        return None
    face_box = (max(0, round(fx0)), max(0, round(fy0)), min(full_w, round(fx1)), min(full_h, round(fy1)))
    return (hx0, hy0, hx1, hy1), face_box


def _make_feathered_ellipse_mask(
    height: int,
    width: int,
    falloff_px: int = 40,
) -> np.ndarray:
    """Create a smooth Gaussian-blurred elliptical blend mask (~40px falloff) reaching 0 at borders."""
    from scipy.ndimage import gaussian_filter  # pyrefly: ignore[untyped-import]

    pad = min(max(12, falloff_px), max(12, min(height, width) // 5))
    yy, xx = np.ogrid[:height, :width]
    cx = 0.5 * (width - 1)
    cy = 0.5 * (height - 1)
    rx = max(1.0, 0.5 * width - pad)
    ry = max(1.0, 0.5 * height - pad)
    ellipse = ((((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2) <= 1.0).astype(
        np.float32
    )
    blurred = gaussian_filter(ellipse, sigma=max(4.0, pad * 0.45))

    edge_y = np.minimum(np.arange(height), height - 1 - np.arange(height)).astype(
        np.float32
    )
    edge_x = np.minimum(np.arange(width), width - 1 - np.arange(width)).astype(
        np.float32
    )
    taper_px = float(max(8, pad // 2))
    edge_taper = np.minimum(
        np.clip(edge_y[:, None] / taper_px, 0.0, 1.0),
        np.clip(edge_x[None, :] / taper_px, 0.0, 1.0),
    )
    return np.clip(blurred * edge_taper, 0.0, 1.0).astype(np.float32)


def _build_face_and_flower_masks(
    orig_rgb: np.ndarray,
    first_pass_mask: np.ndarray,
    face_box_crop: tuple[float, float, float, float],
    scale_band: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Build inscribed face ellipse exclusion mask and dilated (~10px) jasmine/flower mask."""
    from scipy.ndimage import binary_dilation  # pyrefly: ignore[untyped-import]

    h, w = first_pass_mask.shape
    fx0, fy0, fx1, fy1 = face_box_crop
    yy, xx = np.ogrid[:h, :w]
    cx = 0.5 * (fx0 + fx1)
    cy = 0.5 * (fy0 + fy1)
    rx = max(1.0, 0.48 * (fx1 - fx0))
    ry = max(1.0, 0.48 * (fy1 - fy0))
    face_mask = (((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2) <= 1.0

    val = orig_rgb.max(axis=2)
    min_rgb = orig_rgb.min(axis=2)
    sat = np.where(val > 1e-6, (val - min_rgb) / np.maximum(val, 1e-6), 0.0)

    protect_px = max(3, round(4.0 * scale_band))
    first_pass_flower = (
        (first_pass_mask > 0.90)
        & (val > 0.80)
        & (sat < 0.20)
        & ((orig_rgb[:, :, 0] - orig_rgb[:, :, 2]) > 0.02)
    )
    flower_protected = (
        binary_dilation(first_pass_flower, iterations=protect_px)
        if np.any(first_pass_flower)
        else np.zeros((h, w), dtype=bool)
    )
    return face_mask, flower_protected


def _apply_head_bg_defringe(
    fg_rgb_crop: np.ndarray,
    alpha_crop: np.ndarray,
    orig_crop: np.ndarray,
    first_pass_crop: np.ndarray,
    face_box_crop: tuple[float, float, float, float],
    *,
    debug_dir: Path | None = None,
) -> tuple[np.ndarray, np.ndarray, int, int]:
    """Solve F=(I-(1-a)B)/max(a,0.05) inside feathered head mask and attenuate bright gray haze."""
    from scipy.ndimage import (  # pyrefly: ignore[untyped-import]
        binary_dilation,
        binary_erosion,
        distance_transform_edt,
        gaussian_filter,
    )

    crop_h, crop_w = alpha_crop.shape
    scale_band = max(1.0, min(1.3, max(crop_h, crop_w) / 1400.0))
    head_mask = _make_feathered_ellipse_mask(crop_h, crop_w, falloff_px=40)
    face_mask, flower_protected = _build_face_and_flower_masks(
        orig_crop, first_pass_crop, face_box_crop, scale_band
    )

    # 1. Estimate smooth background color map B from alpha < 0.02 via nearest-neighbor + Gaussian blur
    bg_seed = alpha_crop < 0.02
    if not np.any(bg_seed):
        thresh = float(np.percentile(alpha_crop, 10))
        bg_seed = alpha_crop <= thresh

    bg_idx = distance_transform_edt(
        ~bg_seed, return_distances=False, return_indices=True
    )
    if isinstance(bg_idx, np.ndarray):
        b_nn = orig_crop[bg_idx[0], bg_idx[1]]
    else:
        b_nn = orig_crop
    b_map = np.stack(
        [gaussian_filter(b_nn[:, :, c], sigma=15.0) for c in range(3)], axis=2
    ).astype(np.float32)

    # 2. Solve compositing equation F = (I - (1 - alpha) * B) / max(alpha, 0.05) inside head mask
    band = (
        (alpha_crop > 0.03)
        & (alpha_crop < 0.97)
        & (head_mask > 0.01)
        & (~flower_protected)
        & (~face_mask)
    )
    step2_count = int(np.sum(band))
    denom = np.maximum(alpha_crop, 0.05)[:, :, None]
    f_solved = np.clip(
        (orig_crop - (1.0 - alpha_crop[:, :, None]) * b_map) / denom, 0.0, 1.0
    ).astype(np.float32)

    fg_out = np.where(
        band[:, :, None],
        (1.0 - head_mask[:, :, None]) * fg_rgb_crop
        + head_mask[:, :, None] * f_solved,
        fg_rgb_crop,
    ).astype(np.float32)

    # 3-4. If solved F is bright & low-sat (V>0.6, S<0.25), remove haze (alpha *= 0.2); keep V<0.4 dark hair
    f_val = f_solved.max(axis=2)
    f_min = f_solved.min(axis=2)
    f_sat = np.where(f_val > 1e-6, (f_val - f_min) / np.maximum(f_val, 1e-6), 0.0)
    bright_haze = band & (f_val >= 0.40) & (f_val > 0.60) & (f_sat < 0.25)
    step3_count = int(np.sum(bright_haze))

    attenuated_alpha = (1.0 - head_mask) * alpha_crop + head_mask * (alpha_crop * 0.20)
    alpha_out = np.where(bright_haze, attenuated_alpha, alpha_crop).astype(np.float32)

    def _smoothstep(edge0: float, edge1: float, x: np.ndarray) -> np.ndarray:
        t = np.clip((x - edge0) / max(edge1 - edge0, 1e-6), 0.0, 1.0)
        return (t * t * (3.0 - 2.0 * t)).astype(np.float32)

    dist_bg = np.linalg.norm(orig_crop - b_map, axis=2)
    wallness = 1.0 - _smoothstep(0.05, 0.18, dist_bg)
    lum_i = 0.299 * orig_crop[:, :, 0] + 0.587 * orig_crop[:, :, 1] + 0.114 * orig_crop[:, :, 2]
    chroma_i = orig_crop.max(axis=2) - orig_crop.min(axis=2)
    thick_union = _thick_union_mask(first_pass_crop)
    face_boundary = face_mask ^ binary_erosion(face_mask, iterations=1)
    near_face_boundary = binary_dilation(face_boundary, iterations=12)
    protect_thick_white = (
        thick_union & (lum_i > 0.6) & (chroma_i < 0.18) & (~near_face_boundary)
    )
    eligible = (~face_mask) & (~flower_protected) & (orig_crop.max(axis=2) > 0.45)
    eligible &= ~protect_thick_white
    wall_kill = wallness * head_mask * eligible
    alpha_out = (alpha_out * (1.0 - 0.95 * wall_kill)).astype(np.float32)
    print(f"[bg_remover] Head wall_kill>0.5 pixels: {int(np.sum(wall_kill > 0.5))}")

    lum_b = 0.299*b_map[:,:,0] + 0.587*b_map[:,:,1] + 0.114*b_map[:,:,2]
    warm = orig_crop[:,:,0] - orig_crop[:,:,2]
    interior = binary_erosion(alpha_crop >= 0.97, iterations=4) & (lum_i < 0.50)
    hair_core = interior & (~face_mask) & (lum_i < 0.30) & (chroma_i < 0.20)
    diff_count = 0
    if np.any(hair_core):
        hc_idx = distance_transform_edt(~hair_core, return_distances=False, return_indices=True)
        if isinstance(hc_idx, np.ndarray):
            hair_rgb = orig_crop[hc_idx[0], hc_idx[1]]
            hair_lum = np.clip(0.299*hair_rgb[:,:,0] + 0.587*hair_rgb[:,:,1] + 0.114*hair_rgb[:,:,2], 0.02, 0.30)
            a_diff = np.clip((lum_b - lum_i) / np.maximum(lum_b - hair_lum, 0.25), 0.0, 1.0)
            eligible_d = (~face_mask) & (~flower_protected) & (~interior) & (lum_b > 0.55) & (warm < 0.02) & (chroma_i < 0.18) & (~protect_thick_white)
            w_d = head_mask * eligible_d.astype(np.float32)
            a_new = np.minimum(alpha_out, a_diff)
            alpha_out = ((1.0 - w_d) * alpha_out + w_d * a_new).astype(np.float32)
            fg_out = ((1.0 - w_d[:,:,None]) * fg_out + w_d[:,:,None] * hair_rgb).astype(np.float32)
            diff_count = int(np.sum(w_d > 0.5))
    print(f"[bg_remover] Head diff-matting pixels (>0.5): {diff_count}")

    print(
        f"Head bg-defringe: step2_rgb={step2_count} pixels, step3_alpha={step3_count} pixels in {crop_w}x{crop_h} head mask"
    )

    if debug_dir is not None:
        debug_dir.mkdir(parents=True, exist_ok=True)
        Image.fromarray(
            np.clip(np.rint(head_mask * 255.0), 0, 255).astype(np.uint8), mode="L"
        ).save(debug_dir / "debug_head_mask.png")
        Image.fromarray(
            np.clip(np.rint(b_map * 255.0), 0, 255).astype(np.uint8), mode="RGB"
        ).save(debug_dir / "debug_b_map.png")
        head_black = np.clip(
            np.rint(fg_out * alpha_out[:, :, None] * 255.0), 0, 255
        ).astype(np.uint8)
        Image.fromarray(head_black, mode="RGB").save(debug_dir / "debug_head_black.png")

    return fg_out, alpha_out, step2_count, step3_count


def _apply_head_matting_pass_f32(
    orig_rgb_full_f32: np.ndarray,
    working_rgb_f32: np.ndarray,
    raw_mask_f32: np.ndarray,
    body_rgb_f32: np.ndarray,
    body_alpha_f32: np.ndarray,
) -> tuple[
    np.ndarray,
    np.ndarray,
    tuple[int, int, int, int] | None,
    tuple[int, int, int, int] | None,
]:
    """Run wide-trimap head PyMatting pass with jasmine boost and feathered ellipse merge."""
    from scipy.ndimage import (  # pyrefly: ignore[untyped-import]
        binary_dilation,
        binary_erosion,
        gaussian_filter,
    )

    full_h, full_w = orig_rgb_full_f32.shape[:2]
    regions = _detect_head_region(working_rgb_f32, raw_mask_f32, (full_w, full_h))
    if regions is None:
        print("[bg_remover] _apply_head_matting_pass_f32: regions is None")
        return body_rgb_f32, body_alpha_f32, None, None

    head_box, face_box = regions
    hx0, hy0, hx1, hy1 = head_box
    fx0, fy0, fx1, fy1 = face_box

    head_orig_f32 = orig_rgb_full_f32[hy0:hy1, hx0:hx1]
    full_init_mask = _resize_f32(raw_mask_f32, (full_w, full_h))
    head_mask_f32 = full_init_mask[hy0:hy1, hx0:hx1]
    del full_init_mask

    orig_crop_h, orig_crop_w = head_orig_f32.shape[:2]
    solve_rgb = head_orig_f32
    solve_mask = head_mask_f32
    if max(orig_crop_h, orig_crop_w) > 2200:
        scale = 2200.0 / float(max(orig_crop_h, orig_crop_w))
        sw = max(1, round(orig_crop_w * scale))
        sh = max(1, round(orig_crop_h * scale))
        solve_rgb = _resize_f32(head_orig_f32, (sw, sh))
        solve_mask = _resize_f32(head_mask_f32, (sw, sh))

    s_h, s_w = solve_mask.shape
    sx_c = s_w / float(max(1, orig_crop_w))
    sy_c = s_h / float(max(1, orig_crop_h))
    face_box_crop = (
        (fx0 - hx0) * sx_c,
        (fy0 - hy0) * sy_c,
        (fx1 - hx0) * sx_c,
        (fy1 - hy0) * sy_c,
    )

    # Wide trimap unknown band (30-40px at full resolution)
    scale_band = max(1.0, min(1.3, max(solve_mask.shape) / 1400.0))
    erode_px = round(16 * scale_band)
    dilate_px = round(18 * scale_band)
    sure_fg = binary_erosion(solve_mask >= 0.90, iterations=erode_px)
    sure_bg = ~binary_dilation(solve_mask > 0.05, iterations=dilate_px)
    if not np.any(sure_fg) or not np.any(sure_bg):
        return body_rgb_f32, body_alpha_f32, head_box, face_box

    trimap = np.full(solve_mask.shape, 0.5, dtype=np.float64)
    trimap[sure_bg] = 0.0
    trimap[sure_fg] = 1.0
    unknown_frac = float(np.mean(trimap == 0.5))
    if unknown_frac <= 0.0 or unknown_frac > 0.65:
        print(f"[bg_remover] _apply_head_matting_pass_f32: unknown_frac={unknown_frac:.4f} out of range")
        return body_rgb_f32, body_alpha_f32, head_box, face_box

    try:
        import pymatting  # pyrefly: ignore[untyped-import]

        solve_rgb_f64 = solve_rgb.astype(np.float64)
        try:
            head_alpha_f64 = pymatting.estimate_alpha_cf(
                solve_rgb_f64,
                trimap,
                preconditioner=lambda mat: pymatting.ichol(
                    mat,
                    discard_threshold=1e-3,
                    shifts=[1e-2, 1e-1, 1.0, 10.0],
                    max_nnz=20_000_000,
                ),
                cg_kwargs={"maxiter": 2000, "rtol": 2e-4},
            )
        except Exception:
            head_alpha_f64 = pymatting.estimate_alpha_cf(
                solve_rgb_f64,
                trimap,
                preconditioner=pymatting.jacobi,
                cg_kwargs={"maxiter": 3500, "rtol": 5e-4},
            )

        head_alpha_raw = np.clip(head_alpha_f64, 0.0, 1.0).astype(np.float32)
        body_alpha_sub_full = body_alpha_f32[hy0:hy1, hx0:hx1]
        body_alpha_solve = (
            _resize_f32(body_alpha_sub_full, (s_w, s_h))
            if body_alpha_sub_full.shape != (s_h, s_w)
            else body_alpha_sub_full
        )

        # In solid/flower regions keep max(body, head); in outer hair/edge band trust higher-res head alpha
        face_mask_solve, flower_prot_solve = _build_face_and_flower_masks(
            solve_rgb, solve_mask, face_box_crop, scale_band
        )
        prot_w = gaussian_filter(
            (sure_fg | face_mask_solve | flower_prot_solve).astype(np.float32),
            sigma=max(4.0, 6.0 * scale_band),
        )
        merged_solve = np.maximum(body_alpha_solve, head_alpha_raw)
        head_alpha = np.clip(
            (1.0 - prot_w) * head_alpha_raw + prot_w * merged_solve, 0.0, 1.0
        ).astype(np.float64)

        # Boost jasmine/flower zone slightly (min(1, alpha * 1.25)) so garland is never ghostly
        orig_val_crop = solve_rgb.max(axis=2)
        jasmine_zone = flower_prot_solve & (~face_mask_solve) & (orig_val_crop > 0.55)
        head_alpha = np.where(jasmine_zone, np.minimum(1.0, head_alpha * 1.25), head_alpha)

        fg_core = binary_erosion(head_alpha >= 0.97, iterations=3)
        alpha_for_ml = (
            np.where(fg_core, 1.0, np.minimum(head_alpha, 0.72))
            if np.any(fg_core)
            else head_alpha
        )
        head_fg = np.clip(
            pymatting.estimate_foreground_ml(solve_rgb_f64, alpha_for_ml), 0.0, 1.0
        ).astype(np.float32)
        head_alpha_f32 = head_alpha.astype(np.float32)
    except Exception as exc:
        print(f"[bg_remover] _apply_head_matting_pass_f32 exception: {exc!r}")
        return body_rgb_f32, body_alpha_f32, head_box, face_box

    if head_alpha_f32.shape != (orig_crop_h, orig_crop_w):
        head_alpha_f32 = _resize_f32(head_alpha_f32, (orig_crop_w, orig_crop_h))
        head_fg = _resize_f32(head_fg, (orig_crop_w, orig_crop_h))

    # Blend head pass seamlessly into full-image pass using ~40px Gaussian-blurred ellipse
    blend_w = _make_feathered_ellipse_mask(orig_crop_h, orig_crop_w, falloff_px=40)
    body_alpha_sub = body_alpha_f32[hy0:hy1, hx0:hx1]
    body_rgb_sub = body_rgb_f32[hy0:hy1, hx0:hx1]
    final_head_rgb = _blend_fg_with_original(head_fg, head_orig_f32, head_alpha_f32)

    body_alpha_f32[hy0:hy1, hx0:hx1] = (
        (1.0 - blend_w) * body_alpha_sub + blend_w * head_alpha_f32
    )
    body_rgb_f32[hy0:hy1, hx0:hx1] = (
        (1.0 - blend_w[:, :, None]) * body_rgb_sub
        + blend_w[:, :, None] * final_head_rgb
    )
    return body_rgb_f32, body_alpha_f32, head_box, face_box


def _apply_matte_full_res_f32(
    orig_rgb_full_f32: np.ndarray,
    working_rgb_f32: np.ndarray,
    working_alpha_f32: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Upscale working float32 matte and foreground onto full-res original without uint8 quantization."""
    full_h, full_w = orig_rgb_full_f32.shape[:2]
    work_h, work_w = working_alpha_f32.shape
    if (full_h, full_w) == (work_h, work_w):
        blended = _blend_fg_with_original(working_rgb_f32, orig_rgb_full_f32, working_alpha_f32)
        return blended, working_alpha_f32

    full_alpha_f32 = _resize_f32(working_alpha_f32, (full_w, full_h))
    edge_fg_f32 = _resize_f32(working_rgb_f32, (full_w, full_h))

    # Snap upscaled alpha boundary onto native-resolution luminance edges in float32
    radius = max(3, min(8, max(full_w, full_h) // 600))
    full_alpha_f32 = _guided_filter_alpha_strips(
        orig_rgb_full_f32, full_alpha_f32, radius=radius
    )

    # Blend estimate_foreground_ml with original pixels where alpha > 0.95
    out_rgb_f32 = _blend_fg_with_original(
        edge_fg_f32, orig_rgb_full_f32, full_alpha_f32, inplace=True
    )
    return out_rgb_f32, full_alpha_f32


def _build_flower_protected_full(
    working_rgb_f32: np.ndarray,
    raw_mask_f32: np.ndarray,
    width: int,
    height: int,
) -> np.ndarray:
    """Detect real jasmine/flower zones (first-pass > 0.90) dilated ~10 px at full resolution."""
    from scipy.ndimage import binary_dilation  # pyrefly: ignore[untyped-import]

    protect_full_px = max(
        8, round(10.0 * max(1.0, min(1.3, max(width, height) / 1400.0)))
    )
    work_val = working_rgb_f32.max(axis=2)
    work_sat = np.where(
        work_val > 1e-6,
        (work_val - working_rgb_f32.min(axis=2)) / np.maximum(work_val, 1e-6),
        0.0,
    )
    work_flower_seed = (raw_mask_f32 > 0.90) & (
        (work_val > 0.68) | ((work_val > 0.45) & (work_sat > 0.14))
    )
    iters = max(
        3,
        round(protect_full_px * max(raw_mask_f32.shape) / float(max(1, max(width, height)))),
    )
    work_prot = (
        binary_dilation(work_flower_seed, iterations=iters)
        if np.any(work_flower_seed)
        else np.zeros_like(raw_mask_f32, dtype=bool)
    )
    return _resize_f32(work_prot.astype(np.float32), (width, height)) > 0.5


def _render_low_ram_full_res(
    orig_rgb_u8: np.ndarray,
    working_rgb_f32: np.ndarray,
    raw_mask_f32: np.ndarray,
    export_format: ExportFormat,
    bg_color: str,
    feather: float,
    smooth: float,
    shift_edge: int,
    keep_main_only: bool = True,
    debug_dir: Path | None = None,
) -> bytes:
    """Process full output resolution in low-RAM containers without allocating full float32 RGB frames."""
    full_h, full_w = orig_rgb_u8.shape[:2]
    body_rgb_work, body_alpha_work = _fallback_edge_cleanup(working_rgb_f32, raw_mask_f32)

    full_alpha_f32 = _resize_f32(body_alpha_work, (full_w, full_h))
    radius = max(3, min(8, max(full_w, full_h) // 600))
    full_alpha_f32 = _guided_filter_alpha_strips(
        orig_rgb_u8, full_alpha_f32, radius=radius
    )

    regions = _detect_head_region(working_rgb_f32, raw_mask_f32, (full_w, full_h))
    head_box: tuple[int, int, int, int] | None = None
    head_fg_crop: np.ndarray | None = None
    head_blend_w: np.ndarray | None = None

    if regions is not None:
        head_box, face_box = regions
        hx0, hy0, hx1, hy1 = head_box
        fx0, fy0, fx1, fy1 = face_box

        head_orig_f32 = orig_rgb_u8[hy0:hy1, hx0:hx1].astype(np.float32) / 255.0
        head_alpha_sub = full_alpha_f32[hy0:hy1, hx0:hx1].copy()
        head_first_pass = _resize_f32(raw_mask_f32, (full_w, full_h))[hy0:hy1, hx0:hx1]
        crop_h, crop_w = head_alpha_sub.shape
        scale_band = max(1.0, min(1.3, max(crop_h, crop_w) / 1400.0))
        face_box_crop = (
            float(fx0 - hx0),
            float(fy0 - hy0),
            float(fx1 - hx0),
            float(fy1 - hy0),
        )
        face_mask, flower_protected = _build_face_and_flower_masks(
            head_orig_f32, head_first_pass, face_box_crop, scale_band
        )

        orig_val_crop = head_orig_f32.max(axis=2)
        jasmine_zone = flower_protected & (~face_mask) & (orig_val_crop > 0.55)
        boosted_head_alpha = np.where(
            jasmine_zone, np.minimum(1.0, head_alpha_sub * 1.25), head_alpha_sub
        ).astype(np.float32)

        head_blend_w = _make_feathered_ellipse_mask(crop_h, crop_w, falloff_px=40)
        head_fg_crop, _ = _fallback_edge_cleanup(head_orig_f32, boosted_head_alpha)
        head_fg_crop = _blend_fg_with_original(
            head_fg_crop, head_orig_f32, boosted_head_alpha, inplace=True
        )
        if _env_flag("BG_DISABLE_HEAD_DEFRINGE"):
            final_head_alpha = boosted_head_alpha
        else:
            try:
                head_fg_crop, final_head_alpha, _, _ = _apply_head_bg_defringe(
                    head_fg_crop,
                    boosted_head_alpha,
                    head_orig_f32,
                    head_first_pass,
                    face_box_crop,
                    debug_dir=debug_dir,
                )
            except Exception:
                logger.exception("Low-RAM head defringe failed; keeping pre-defringe matte")
                final_head_alpha = boosted_head_alpha
        full_alpha_f32[hy0:hy1, hx0:hx1] = (
            (1.0 - head_blend_w) * head_alpha_sub + head_blend_w * final_head_alpha
        )
        del head_orig_f32, head_first_pass

    try:
        full_alpha_f32, restore_mask_full, _, _ = _restore_thick_white_details(
            full_alpha_f32, raw_mask_f32
        )
    except Exception:
        logger.exception("Low-RAM thick-white guard failed; keeping existing matte")
        restore_mask_full = np.zeros_like(full_alpha_f32, dtype=np.float32)
    flower_protected_full = _build_flower_protected_full(
        working_rgb_f32, raw_mask_f32, full_w, full_h
    )
    try:
        full_alpha_f32 = _remove_post_matting_specks(
            full_alpha_f32,
            orig_rgb_u8,
            head_box=head_box,
            flower_protected_full=flower_protected_full,
        )
    except Exception:
        logger.exception("Low-RAM speck cleanup failed; keeping existing matte")
    if keep_main_only:
        try:
            full_alpha_f32 = _keep_main_subject_only(
                full_alpha_f32, flower_protected_full=flower_protected_full
            )
        except Exception:
            logger.exception("Low-RAM main-subject cleanup failed; keeping existing matte")
    del flower_protected_full
    full_alpha_f32 = _refine_alpha_f32(
        full_alpha_f32, feather=feather, smooth=smooth, shift_edge=shift_edge
    )
    if debug_dir is not None:
        debug_dir.mkdir(parents=True, exist_ok=True)
        Image.fromarray(
            np.clip(np.rint(full_alpha_f32 * 255.0), 0, 255).astype(np.uint8), mode="L"
        ).save(debug_dir / "debug_alpha.png")

    edge_rgb_full = _resize_f32(body_rgb_work, (full_w, full_h))
    del body_rgb_work, body_alpha_work
    out_rgb_u8 = orig_rgb_u8.copy()
    strip_rows = 1024
    for y0 in range(0, full_h, strip_rows):
        y1 = min(full_h, y0 + strip_rows)
        a_strip = full_alpha_f32[y0:y1]
        orig_strip = out_rgb_u8[y0:y1].astype(np.float32) / 255.0
        edge_strip = edge_rgb_full[y0:y1]

        if (
            head_box is not None
            and head_fg_crop is not None
            and head_blend_w is not None
        ):
            hx0, hy0, hx1, hy1 = head_box
            iy0, iy1 = max(y0, hy0), min(y1, hy1)
            if iy0 < iy1:
                bw = head_blend_w[iy0 - hy0 : iy1 - hy0][:, :, None]
                hfg = head_fg_crop[iy0 - hy0 : iy1 - hy0]
                es = edge_strip[iy0 - y0 : iy1 - y0, hx0:hx1]
                edge_strip[iy0 - y0 : iy1 - y0, hx0:hx1] = (1.0 - bw) * es + bw * hfg

        restore_strip = restore_mask_full[y0:y1, :, None]
        if np.any(restore_strip > 0.001):
            edge_strip[:] = (
                (1.0 - restore_strip) * edge_strip
                + restore_strip * orig_strip
            )

        blended_strip = _blend_fg_with_original(
            edge_strip, orig_strip, a_strip, inplace=True
        )
        out_rgb_u8[y0:y1] = np.clip(np.rint(blended_strip * 255.0), 0, 255).astype(
            np.uint8
        )

    del edge_rgb_full, head_fg_crop, head_blend_w
    out_buffer = BytesIO()
    if export_format == "jpeg":
        bg_rgb = np.array(_parse_hex_color(bg_color), dtype=np.float32) / 255.0
        for y0 in range(0, full_h, strip_rows):
            y1 = min(full_h, y0 + strip_rows)
            a_s = full_alpha_f32[y0:y1, :, None]
            fg_s = out_rgb_u8[y0:y1].astype(np.float32) / 255.0
            comp_s = fg_s * a_s + bg_rgb[None, None, :] * (1.0 - a_s)
            out_rgb_u8[y0:y1] = np.clip(np.rint(comp_s * 255.0), 0, 255).astype(
                np.uint8
            )
        Image.fromarray(out_rgb_u8, mode="RGB").save(
            out_buffer, format="JPEG", quality=96, subsampling=0, optimize=True
        )
    else:
        alpha_u8 = np.clip(np.rint(full_alpha_f32 * 255.0), 0, 255).astype(np.uint8)
        out_rgb_u8[alpha_u8 == 0] = 255
        img_out = Image.fromarray(out_rgb_u8, mode="RGB")
        img_out.putalpha(Image.fromarray(alpha_u8, mode="L"))
        img_out.save(out_buffer, format="PNG", compress_level=1)

    return out_buffer.getvalue()


def _parse_hex_color(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) != 6:
        return (255, 255, 255)
    try:
        return (
            int(cleaned[0:2], 16),
            int(cleaned[2:4], 16),
            int(cleaned[4:6], 16),
        )
    except ValueError:
        return (255, 255, 255)


def _run_rembg_cutout(working_img: Image.Image, model_name: AllowedModel) -> Image.Image:
    """Run rembg segmentation preserving raw soft alpha edges for local color unmixing."""
    from rembg import remove

    session = get_rembg_session(model_name)
    raw_cutout = remove(working_img, session=session, post_process_mask=False)

    if isinstance(raw_cutout, Image.Image):
        return raw_cutout.convert("RGBA")
    if isinstance(raw_cutout, np.ndarray):
        return Image.fromarray(raw_cutout).convert("RGBA")
    return Image.open(BytesIO(raw_cutout)).convert("RGBA")


def _process_background_removal_once(
    raw_bytes: bytes,
    model_name: AllowedModel = "isnet-general-use",
    export_format: ExportFormat = "png",
    bg_color: str = "#ffffff",
    feather: float = 0.0,
    smooth: float = 0.0,
    shift_edge: int = 0,
    debug_dir: Path | str | None = None,
    keep_main_only: bool = True,
) -> BgRemovalResult:
    """Remove background at full resolution without modifying or compressing the original."""
    started = time.perf_counter()
    debug_path = Path(debug_dir) if debug_dir is not None else None
    keep_main_only = keep_main_only and os.getenv("BG_KEEP_MAIN_ONLY", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }

    # Load original image without re-compressing or downscaling output; respect EXIF orientation
    original = Image.open(BytesIO(raw_bytes))
    original = ImageOps.exif_transpose(original)
    width, height = original.size
    quality_warning = _assess_input_quality(width, height, len(raw_bytes))

    total_ram_gb, avail_vm_gb = _get_memory_info_gb()
    low_ram_container = total_ram_gb < 1.8 or avail_vm_gb < 0.7

    if original.mode != "RGBA":
        working_img = original.convert("RGBA")
    else:
        working_img = original.copy()

    # Run model inference at <=1024px (native IS-Net/U2-Net grid; 2048px for BiRefNet)
    max_side = 960 if low_ram_container else (2048 if model_name.startswith("birefnet") else 1024)
    if max(working_img.width, working_img.height) > max_side:
        working_img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)

    effective_start = model_name
    if low_ram_container:
        effective_start = "u2netp"
        if model_name.startswith("birefnet") and not quality_warning:
            quality_warning = (
                f"{model_name} needs 8 GB+ RAM (server has {total_ram_gb:.1f} GB); "
                "automatically used Fast Mode instead."
            )
    elif model_name.startswith("birefnet") and (total_ram_gb < 7.5 or avail_vm_gb < 2.5):
        effective_start = "isnet-general-use"
        if not quality_warning:
            quality_warning = (
                f"{model_name} needs 8 GB+ RAM (system has {total_ram_gb:.1f} GB); "
                "used IS-Net Pro 1024px instead for fast, sharp results."
            )

    fallback_chain: list[AllowedModel] = [effective_start]
    if effective_start.startswith("birefnet"):
        fallback_chain.extend(["isnet-general-use", "u2net", "u2netp"])
    elif effective_start == "isnet-general-use":
        fallback_chain.extend(["u2net", "u2netp"])
    elif effective_start in ("u2net", "u2net_human_seg"):
        fallback_chain.append("u2netp")

    actual_model: AllowedModel = effective_start
    cutout: Image.Image | None = None
    last_exc: Exception | None = None

    for candidate in fallback_chain:
        try:
            if candidate == "u2netp" and candidate != model_name and max(working_img.width, working_img.height) > 1200:
                working_img.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
            elif not candidate.startswith("birefnet") and max(working_img.width, working_img.height) > 1600:
                working_img.thumbnail((1600, 1600), Image.Resampling.LANCZOS)

            cutout = _run_rembg_cutout(working_img, candidate)
            actual_model = candidate
            if candidate != model_name and not quality_warning and not low_ram_container:
                quality_warning = (
                    f"Not enough free RAM for {model_name}; automatically used {candidate} instead."
                )
            break
        except Exception as exc:
            last_exc = exc
            _SESSION_CACHE.clear()
            gc.collect()

    if cutout is None:
        assert last_exc is not None
        raise last_exc

    print(
        f"[bg_remover] model={actual_model} low_ram_container={low_ram_container} "
        f"total_ram_gb={total_ram_gb:.2f} avail_vm_gb={avail_vm_gb:.2f}"
    )

    # Keep alpha and RGB in float32 [0, 1] end-to-end; never convert to uint8 until final save
    raw_mask_a = np.array(cutout.split()[3], dtype=np.float32) / 255.0
    raw_mask_f32 = raw_mask_a.astype(np.float32, copy=False)
    models_used = [str(actual_model)]
    area_a = float(np.mean(raw_mask_a > 0.5)) * 100.0
    area_b: float | None = None
    union_area = area_a
    use_human_union = (
        not low_ram_container
        and model_name
        in ("isnet-general-use", "birefnet-general", "birefnet-portrait")
    )
    if use_human_union:
        del cutout
        cutout = None
        _SESSION_CACHE.clear()
        gc.collect()
        cutout_b: Image.Image | None = None
        try:
            cutout_b = _run_rembg_cutout(working_img, "u2net_human_seg")
            raw_mask_b = np.array(cutout_b.split()[3], dtype=np.float32) / 255.0
            area_b = float(np.mean(raw_mask_b > 0.5)) * 100.0
            area_a_abs = float(np.count_nonzero(raw_mask_a > 0.5))
            area_b_abs = float(np.count_nonzero(raw_mask_b > 0.5))
            plausible = (
                area_b_abs <= 3.0 * area_a_abs
                and area_b_abs >= 0.3 * area_a_abs
            )
            if plausible:
                raw_mask_f32 = np.maximum(raw_mask_a, raw_mask_b).astype(np.float32)
                union_area = float(np.mean(raw_mask_f32 > 0.5)) * 100.0
                models_used.append("u2net_human_seg")
            else:
                print(
                    "[bg_remover] WARNING: ignored human-seg mask with implausible area "
                    f"(A={area_a:.2f}%, B={area_b:.2f}%)"
                )
            del raw_mask_b
        except Exception as exc:
            logger.warning("Human-seg union model failed; using primary mask: %s", exc)
        finally:
            if cutout_b is not None:
                del cutout_b
            _SESSION_CACHE.clear()
            gc.collect()
    state = _request_state()
    if state is not None:
        state["models_used"] = models_used
        state["union_areas"] = (area_a, area_b, union_area)
    del raw_mask_a
    working_rgb_f32 = (
        np.array(working_img.convert("RGB"), dtype=np.float32) / 255.0
    )
    del cutout, working_img

    if low_ram_container:
        orig_rgb_u8 = np.array(original.convert("RGB"), dtype=np.uint8)
        del original
        out_bytes = _render_low_ram_full_res(
            orig_rgb_u8=orig_rgb_u8,
            working_rgb_f32=working_rgb_f32,
            raw_mask_f32=raw_mask_f32,
            export_format=export_format,
            bg_color=bg_color,
            feather=feather,
            smooth=smooth,
            shift_edge=shift_edge,
            keep_main_only=keep_main_only,
            debug_dir=debug_path,
        )
        content_type = "image/jpeg" if export_format == "jpeg" else "image/png"
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return BgRemovalResult(
            image_bytes=out_bytes,
            content_type=content_type,
            width=width,
            height=height,
            model_used=actual_model,
            quality_warning=quality_warning,
            processing_ms=elapsed_ms,
        )

    orig_rgb_full_f32 = (
        np.array(original.convert("RGB"), dtype=np.float32) / 255.0
    )
    del original

    body_rgb_f32, body_alpha_f32 = _run_body_matting_f32(working_rgb_f32, raw_mask_f32)
    full_rgb_f32, full_alpha_f32 = _apply_matte_full_res_f32(
        orig_rgb_full_f32, body_rgb_f32, body_alpha_f32
    )
    del body_rgb_f32, body_alpha_f32
    full_rgb_f32, full_alpha_f32, head_box, face_box = _apply_head_matting_pass_f32(
        orig_rgb_full_f32,
        working_rgb_f32,
        raw_mask_f32,
        full_rgb_f32,
        full_alpha_f32,
    )
    flower_protected_full = _build_flower_protected_full(
        working_rgb_f32, raw_mask_f32, width, height
    )
    first_pass_head_crop = (
        _resize_f32(raw_mask_f32, (width, height))[
            head_box[1] : head_box[3], head_box[0] : head_box[2]
        ]
        if head_box is not None
        else None
    )
    raw_mask_union_for_guard = raw_mask_f32
    del working_rgb_f32, raw_mask_f32
    if (
        not _env_flag("BG_DISABLE_HEAD_DEFRINGE")
        and head_box is not None
        and face_box is not None
        and first_pass_head_crop is not None
    ):
        hx0, hy0, hx1, hy1 = head_box
        fx0, fy0, fx1, fy1 = face_box
        try:
            defringed_fg, defringed_alpha, _, _ = _apply_head_bg_defringe(
                full_rgb_f32[hy0:hy1, hx0:hx1],
                full_alpha_f32[hy0:hy1, hx0:hx1],
                orig_rgb_full_f32[hy0:hy1, hx0:hx1],
                first_pass_head_crop,
                (float(fx0 - hx0), float(fy0 - hy0), float(fx1 - hx0), float(fy1 - hy0)),
                debug_dir=debug_path,
            )
            full_rgb_f32[hy0:hy1, hx0:hx1] = defringed_fg
            full_alpha_f32[hy0:hy1, hx0:hx1] = defringed_alpha
        except Exception:
            logger.exception("Head defringe failed; keeping pre-defringe matte")

    try:
        full_alpha_f32, restore_mask_full, _, _ = _restore_thick_white_details(
            full_alpha_f32, raw_mask_union_for_guard
        )
    except Exception:
        logger.exception("Thick-white guard failed; keeping existing matte")
        restore_mask_full = np.zeros_like(full_alpha_f32, dtype=np.float32)
    full_rgb_f32 = (
        (1.0 - restore_mask_full[:, :, None]) * full_rgb_f32
        + restore_mask_full[:, :, None] * orig_rgb_full_f32
    ).astype(np.float32)
    try:
        full_alpha_f32 = _remove_post_matting_specks(
            full_alpha_f32,
            orig_rgb_full_f32,
            head_box=head_box,
            flower_protected_full=flower_protected_full,
        )
    except Exception:
        logger.exception("Speck cleanup failed; keeping existing matte")
    if keep_main_only:
        try:
            full_alpha_f32 = _keep_main_subject_only(
                full_alpha_f32, flower_protected_full=flower_protected_full
            )
        except Exception:
            logger.exception("Main-subject cleanup failed; keeping existing matte")
    del flower_protected_full, first_pass_head_crop
    full_alpha_f32 = _refine_alpha_f32(
        full_alpha_f32,
        feather=feather,
        smooth=smooth,
        shift_edge=shift_edge,
    )

    if debug_path is not None:
        debug_path.mkdir(parents=True, exist_ok=True)
        Image.fromarray(
            np.clip(np.rint(full_alpha_f32 * 255.0), 0, 255).astype(np.uint8), mode="L"
        ).save(debug_path / "debug_alpha.png")

    out_buffer = BytesIO()
    if export_format == "jpeg":
        bg_rgb = np.array(_parse_hex_color(bg_color), dtype=np.float32) / 255.0
        comp_f32 = (
            full_rgb_f32 * full_alpha_f32[:, :, None]
            + bg_rgb[None, None, :] * (1.0 - full_alpha_f32[:, :, None])
        )
        comp_u8 = np.clip(np.rint(comp_f32 * 255.0), 0, 255).astype(np.uint8)
        Image.fromarray(comp_u8, mode="RGB").save(
            out_buffer, format="JPEG", quality=96, subsampling=0, optimize=True
        )
        content_type = "image/jpeg"
    else:
        alpha_u8 = np.clip(np.rint(full_alpha_f32 * 255.0), 0, 255).astype(np.uint8)
        rgb_u8 = np.clip(np.rint(full_rgb_f32 * 255.0), 0, 255).astype(np.uint8)
        # Store white hidden RGB [255, 255, 255, 0] on fully transparent pixels
        # so Explorer thumbnails & non-alpha viewers show white instead of black
        rgb_u8[alpha_u8 == 0] = 255
        Image.fromarray(np.dstack([rgb_u8, alpha_u8]), mode="RGBA").save(
            out_buffer, format="PNG", compress_level=1
        )
        content_type = "image/png"

    elapsed_ms = int((time.perf_counter() - started) * 1000)

    return BgRemovalResult(
        image_bytes=out_buffer.getvalue(),
        content_type=content_type,
        width=width,
        height=height,
        model_used=actual_model,
        quality_warning=quality_warning,
        processing_ms=elapsed_ms,
    )


def process_background_removal(
    raw_bytes: bytes,
    model_name: AllowedModel = "isnet-general-use",
    export_format: ExportFormat = "png",
    bg_color: str = "#ffffff",
    feather: float = 0.0,
    smooth: float = 0.0,
    shift_edge: int = 0,
    debug_dir: Path | str | None = None,
    keep_main_only: bool = True,
) -> BgRemovalResult:
    """Serialize inference so mask unions cannot keep two ONNX sessions in memory."""
    started = time.perf_counter()
    state: dict[str, Any] = {
        "models_used": [],
        "union_areas": (None, None, None),
        "restored_components": 0,
        "restored_area_pct": 0.0,
        "dropped_components": 0,
    }
    _BG_REQUEST_STATE.value = state
    result: BgRemovalResult | None = None
    try:
        with _BG_REQUEST_SEMAPHORE:
            try:
                result = _process_background_removal_once(
                    raw_bytes=raw_bytes,
                    model_name=model_name,
                    export_format=export_format,
                    bg_color=bg_color,
                    feather=feather,
                    smooth=smooth,
                    shift_edge=shift_edge,
                    debug_dir=debug_dir,
                    keep_main_only=keep_main_only,
                )
            except Exception as primary_error:
                if model_name == "u2netp":
                    raise
                logger.exception(
                    "%s-tier processing failed; retrying once with Quick Draft",
                    model_name,
                )
                _SESSION_CACHE.clear()
                gc.collect()
                state.update(
                    models_used=[],
                    union_areas=(None, None, None),
                    restored_components=0,
                    restored_area_pct=0.0,
                    dropped_components=0,
                )
                try:
                    result = _process_background_removal_once(
                        raw_bytes=raw_bytes,
                        model_name="u2netp",
                        export_format=export_format,
                        bg_color=bg_color,
                        feather=feather,
                        smooth=smooth,
                        shift_edge=shift_edge,
                        debug_dir=debug_dir,
                        keep_main_only=False,
                    )
                except Exception as fallback_error:
                    logger.exception("Quick Draft fallback also failed")
                    raise primary_error from fallback_error
                result.quality_warning = (
                    "The selected quality model could not process this photo; "
                    "Quick Draft completed the cutout instead."
                )
            return result
    finally:
        _SESSION_CACHE.pop("u2net_human_seg", None)
        gc.collect()
        area_a, area_b, area_union = state.get("union_areas", (None, None, None))
        models_value = state.get("models_used", [])
        used_models = (
            ",".join(str(model) for model in models_value)
            if isinstance(models_value, list)
            else "none"
        )
        used_model = result.model_used if result is not None else "failed"
        tier_name = {
            "u2netp": "quick",
            "u2net": "balanced",
            "u2net_human_seg": "portrait",
            "isnet-general-use": "pro",
            "birefnet-general": "ultra",
            "birefnet-portrait": "ultra",
        }.get(model_name, str(model_name))
        restored_area_pct = float(state.get("restored_area_pct", 0.0))
        dropped_components = int(state.get("dropped_components", 0))
        print(
            f"[bg_remover] request tier={tier_name} used_model={used_model} "
            f"models={used_models} union_area_pct="
            f"A:{area_a if area_a is not None else 'n/a'},"
            f"B:{area_b if area_b is not None else 'n/a'},"
            f"U:{area_union if area_union is not None else 'n/a'} "
            f"restored_components={state.get('restored_components', 0)} "
            f"restored_area_pct={restored_area_pct:.2f} "
            f"dropped_components={dropped_components} "
            f"processing_ms={int((time.perf_counter() - started) * 1000)}"
        )
        del _BG_REQUEST_STATE.value
