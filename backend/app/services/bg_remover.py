from dataclasses import dataclass
import ctypes
import gc
from io import BytesIO
import os
import sys
import time
from typing import TYPE_CHECKING, Literal

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

import numpy as np
from PIL import Image, ImageFilter, ImageOps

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
) -> np.ndarray:
    """Fill internal body holes via binary_fill_holes and remove <25px specks outside zari/jewelry."""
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

    # Remove isolated alpha specks smaller than ~25px (scaled to image res) outside zari/jewelry zones
    fg_bin = cleaned > 0.03
    labeled_fg, num_fg = label(fg_bin)
    if num_fg > 1:
        sizes = np.bincount(labeled_fg.ravel())
        sizes[0] = 0
        largest_id = int(np.argmax(sizes))
        scale_sq = (max(cleaned.shape) / 1600.0) ** 2
        max_speck = max(25, min(150, round(25.0 * max(1.0, scale_sq))))

        # Protect zari, gold embroidery, colorful sequins, and jewelry zones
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

        small_ids = [
            idx
            for idx in range(1, len(sizes))
            if idx != largest_id and sizes[idx] <= max_speck
        ]
        if small_ids:
            # Keep any small speck that overlaps a protected zari/jewelry zone
            protected_ids = set(np.unique(labeled_fg[zari_protected]).tolist())
            drop_ids = [idx for idx in small_ids if idx not in protected_ids]
            if drop_ids:
                drop_mask = np.isin(labeled_fg, drop_ids)
                cleaned[drop_mask] = 0.0

    return cleaned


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


def _smoothstep(edge0: float, edge1: float, x: np.ndarray) -> np.ndarray:
    """Cubic Hermite smoothstep interpolation mapped cleanly to [0, 1]."""
    denom = max(edge1 - edge0, 1e-6)
    t = np.clip((x - edge0) / denom, 0.0, 1.0)
    return (t * t * (3.0 - 2.0 * t)).astype(np.float32)


def _estimate_bg_colors(
    working_rgb_f32: np.ndarray,
    raw_mask_f32: np.ndarray,
    head_box_work: tuple[int, int, int, int] | None = None,
) -> np.ndarray:
    """Estimate background color(s) from sure-background pixels via median or 3-cluster k-means."""
    from scipy.ndimage import binary_dilation  # pyrefly: ignore[untyped-import]

    dim = max(raw_mask_f32.shape)
    dilate_iters = max(12, min(28, dim // 60))
    sure_bg_global = ~binary_dilation(raw_mask_f32 > 0.02, iterations=dilate_iters)

    samples = np.empty((0, 3), dtype=np.float32)
    if head_box_work is not None:
        wx0, wy0, wx1, wy1 = head_box_work
        sure_bg_head = sure_bg_global[wy0:wy1, wx0:wx1]
        if int(np.sum(sure_bg_head)) >= 300:
            samples = working_rgb_f32[wy0:wy1, wx0:wx1][sure_bg_head]

    if len(samples) < 300 and np.any(sure_bg_global):
        samples = working_rgb_f32[sure_bg_global]

    if len(samples) == 0:
        # Fallback border ring pixels if subject fills frame
        border = np.zeros_like(raw_mask_f32, dtype=bool)
        border[:4, :] = True
        border[-4:, :] = True
        border[:, :4] = True
        border[:, -4:] = True
        samples = working_rgb_f32[border]

    if len(samples) == 0:
        return np.array([[1.0, 1.0, 1.0]], dtype=np.float32)

    if len(samples) > 6000:
        step = max(1, len(samples) // 6000)
        samples = samples[::step]

    if float(np.max(np.std(samples, axis=0))) <= 0.06:
        return np.median(samples, axis=0, keepdims=True).astype(np.float32)

    # Non-uniform background: deterministic 3-cluster k-means seeded by luminance quantiles
    luma = 0.299 * samples[:, 0] + 0.587 * samples[:, 1] + 0.114 * samples[:, 2]
    order = np.argsort(luma)
    q_indices = [
        int(0.15 * (len(order) - 1)),
        int(0.50 * (len(order) - 1)),
        int(0.85 * (len(order) - 1)),
    ]
    centers = samples[order[q_indices]].astype(np.float32, copy=True)
    for _ in range(12):
        dists = np.linalg.norm(samples[:, None, :] - centers[None, :, :], axis=2)
        nearest = np.argmin(dists, axis=1)
        updated = [
            samples[nearest == idx].mean(axis=0)
            for idx in range(len(centers))
            if np.any(nearest == idx)
        ]
        if not updated:
            break
        centers = np.stack(updated, axis=0).astype(np.float32)
    return centers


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

    hx0 = max(0, round(cx - 0.80 * fw))
    hx1 = min(full_w, round(cx + 0.80 * fw))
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


def _compute_head_haze_scale(
    solve_rgb: np.ndarray,
    solve_mask: np.ndarray,
    sure_fg: np.ndarray,
    face_box_crop: tuple[float, float, float, float],
    scale_band: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Softly fade only bright low-saturation haze while preserving dark hair (V<0.45), face, and flowers."""
    from scipy.ndimage import binary_dilation  # pyrefly: ignore[untyped-import]

    h, w = solve_mask.shape
    fx0, fy0, fx1, fy1 = face_box_crop
    yy, xx = np.ogrid[:h, :w]
    cx = 0.5 * (fx0 + fx1)
    cy = 0.5 * (fy0 + fy1)
    rx = max(1.0, 0.48 * (fx1 - fx0))
    ry = max(1.0, 0.48 * (fy1 - fy0))
    face_mask = (((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2) <= 1.0

    val = solve_rgb.max(axis=2)
    min_rgb = solve_rgb.min(axis=2)
    sat = np.where(val > 1e-6, (val - min_rgb) / np.maximum(val, 1e-6), 0.0)

    # Protect real white/chromatic flowers (jasmine garland & crown flowers)
    protect_px = max(8, round(10.0 * scale_band))
    real_flower_obj = (solve_mask > 0.90) & (
        (val > 0.70) | ((val > 0.45) & (sat > 0.14))
    )
    flower_protected = (
        binary_dilation(real_flower_obj, iterations=protect_px)
        if np.any(real_flower_obj)
        else np.zeros((h, w), dtype=bool)
    )

    # Soft haze attenuation: only bright low-saturation pixels fade gently; dark hair (V < 0.45) untouched
    haze_reduction = (
        0.60 * _smoothstep(0.55, 0.85, val) * (1.0 - _smoothstep(0.15, 0.35, sat))
    )
    soft_scale = (1.0 - haze_reduction).astype(np.float32)

    protected = (val < 0.45) | sure_fg | face_mask | flower_protected
    haze_scale = np.where(protected, 1.0, soft_scale).astype(np.float32)
    return haze_scale, face_mask, flower_protected


def _darken_hair_edges(
    head_fg: np.ndarray,
    head_alpha: np.ndarray,
    sure_fg: np.ndarray,
    face_mask: np.ndarray,
    flower_protected: np.ndarray,
) -> np.ndarray:
    """Blend partial hair-edge RGB (alpha < 0.8) 40% toward nearest sure-foreground interior hair."""
    from scipy.ndimage import distance_transform_edt  # pyrefly: ignore[untyped-import]

    fg_luma = (
        0.299 * head_fg[:, :, 0]
        + 0.587 * head_fg[:, :, 1]
        + 0.114 * head_fg[:, :, 2]
    )
    hair_core = (
        sure_fg
        & (head_alpha >= 0.85)
        & (~face_mask)
        & (~flower_protected)
        & (fg_luma < 0.42)
    )
    if not np.any(hair_core):
        hair_core = (
            (head_alpha >= 0.92)
            & (~face_mask)
            & (~flower_protected)
            & (fg_luma < 0.40)
        )
    if not np.any(hair_core):
        return head_fg

    dh_res = distance_transform_edt(
        ~hair_core, return_distances=True, return_indices=True
    )
    if not (isinstance(dh_res, tuple) and len(dh_res) == 2):
        return head_fg

    dh_dist, dh_idx = dh_res
    reach = max(20.0, min(56.0, max(head_alpha.shape) / 26.0))
    nearest_rgb = head_fg[dh_idx[0], dh_idx[1]]
    nearest_luma = fg_luma[dh_idx[0], dh_idx[1]]
    fg_chroma = head_fg.max(axis=2) - head_fg.min(axis=2)

    hair_edge = (
        (head_alpha > 0.0)
        & (head_alpha < 0.85)
        & (~face_mask)
        & (~flower_protected)
        & (dh_dist > 0.0)
        & (dh_dist <= reach)
        & (fg_luma > nearest_luma)
    )
    strong_glow = (
        (head_alpha > 0.0)
        & (head_alpha < 0.92)
        & (~face_mask)
        & (~flower_protected)
        & (dh_dist > 0.0)
        & (dh_dist <= reach)
        & (fg_luma > 0.32)
        & (fg_luma > nearest_luma)
        & (fg_chroma < 0.10)
    )
    target_mask = hair_edge | strong_glow
    if not np.any(target_mask):
        return head_fg

    weight = np.where(strong_glow, 0.70, 0.40)[:, :, None]
    blended = (1.0 - weight) * head_fg + weight * nearest_rgb
    return np.where(target_mask[:, :, None], blended, head_fg).astype(np.float32)


def _apply_head_matting_pass_f32(
    orig_rgb_full_f32: np.ndarray,
    working_rgb_f32: np.ndarray,
    raw_mask_f32: np.ndarray,
    body_rgb_f32: np.ndarray,
    body_alpha_f32: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, tuple[int, int, int, int] | None]:
    """Run wide-trimap head PyMatting pass with soft haze cleanup and feathered ellipse blend."""
    from scipy.ndimage import binary_dilation, binary_erosion  # pyrefly: ignore[untyped-import]

    full_h, full_w = orig_rgb_full_f32.shape[:2]
    regions = _detect_head_region(working_rgb_f32, raw_mask_f32, (full_w, full_h))
    if regions is None:
        return body_rgb_f32, body_alpha_f32, None

    head_box, face_box = regions
    hx0, hy0, hx1, hy1 = head_box
    fx0, fy0, fx1, fy1 = face_box

    w_h, w_w = raw_mask_f32.shape
    head_box_work = (
        max(0, round(hx0 * w_w / float(full_w))),
        max(0, round(hy0 * w_h / float(full_h))),
        min(w_w, round(hx1 * w_w / float(full_w))),
        min(w_h, round(hy1 * w_h / float(full_h))),
    )
    bg_colors = _estimate_bg_colors(working_rgb_f32, raw_mask_f32, head_box_work)
    has_light_bg = bool(np.any(np.max(bg_colors, axis=1) >= 0.45))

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
        return body_rgb_f32, body_alpha_f32, head_box

    trimap = np.full(solve_mask.shape, 0.5, dtype=np.float64)
    trimap[sure_bg] = 0.0
    trimap[sure_fg] = 1.0
    unknown_frac = float(np.mean(trimap == 0.5))
    if unknown_frac <= 0.0 or unknown_frac > 0.65:
        return body_rgb_f32, body_alpha_f32, head_box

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

        haze_scale, face_mask, flower_protected = _compute_head_haze_scale(
            solve_rgb, solve_mask, sure_fg, face_box_crop, scale_band
        )
        if not has_light_bg:
            haze_scale = np.ones_like(haze_scale)

        # Keep head_alpha smooth float32 (no hard cutoff / thresholding on hair alpha)
        head_alpha = np.clip(head_alpha_f64, 0.0, 1.0) * haze_scale.astype(np.float64)

        # Estimate foreground colors AFTER soft haze removal so edge pixels take hair color
        fg_core = binary_erosion(head_alpha >= 0.97, iterations=3)
        alpha_for_ml = (
            np.where(fg_core, 1.0, np.minimum(head_alpha, 0.72))
            if np.any(fg_core)
            else head_alpha
        )
        head_fg = np.clip(
            pymatting.estimate_foreground_ml(solve_rgb_f64, alpha_for_ml), 0.0, 1.0
        ).astype(np.float32)

        head_fg = _darken_hair_edges(
            head_fg, head_alpha, sure_fg, face_mask, flower_protected
        )
        head_alpha_f32 = head_alpha.astype(np.float32)
    except Exception:
        return body_rgb_f32, body_alpha_f32, head_box

    if head_alpha_f32.shape != (orig_crop_h, orig_crop_w):
        head_alpha_f32 = _resize_f32(head_alpha_f32, (orig_crop_w, orig_crop_h))
        head_fg = _resize_f32(head_fg, (orig_crop_w, orig_crop_h))
        haze_scale = _resize_f32(haze_scale, (orig_crop_w, orig_crop_h))

    # Merge via max() inside crop, then blend seamlessly into full image with ~40px feathered ellipse
    blend_w = _make_feathered_ellipse_mask(orig_crop_h, orig_crop_w, falloff_px=40)
    body_alpha_sub = body_alpha_f32[hy0:hy1, hx0:hx1]
    body_rgb_sub = body_rgb_f32[hy0:hy1, hx0:hx1]

    merged_head_alpha = np.maximum(body_alpha_sub, head_alpha_f32) * haze_scale
    head_blended_rgb = _blend_fg_with_original(head_fg, head_orig_f32, merged_head_alpha)
    keep_body = (body_alpha_sub > head_alpha_f32) & (haze_scale > 0.85)
    final_head_rgb = np.where(
        keep_body[:, :, None],
        body_rgb_sub,
        head_blended_rgb,
    )

    body_alpha_f32[hy0:hy1, hx0:hx1] = (
        (1.0 - blend_w) * body_alpha_sub + blend_w * merged_head_alpha
    )
    body_rgb_f32[hy0:hy1, hx0:hx1] = (
        (1.0 - blend_w[:, :, None]) * body_rgb_sub
        + blend_w[:, :, None] * final_head_rgb
    )
    return body_rgb_f32, body_alpha_f32, head_box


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


def _render_low_ram_full_res(
    orig_rgb_u8: np.ndarray,
    working_rgb_f32: np.ndarray,
    raw_mask_f32: np.ndarray,
    export_format: ExportFormat,
    bg_color: str,
    feather: float,
    smooth: float,
    shift_edge: int,
) -> bytes:
    """Process full output resolution in low-RAM containers without allocating full float32 RGB frames."""
    from scipy.ndimage import binary_erosion  # pyrefly: ignore[untyped-import]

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

        w_h, w_w = raw_mask_f32.shape
        head_box_work = (
            max(0, round(hx0 * w_w / float(full_w))),
            max(0, round(hy0 * w_h / float(full_h))),
            min(w_w, round(hx1 * w_w / float(full_w))),
            min(w_h, round(hy1 * w_h / float(full_h))),
        )
        bg_colors = _estimate_bg_colors(working_rgb_f32, raw_mask_f32, head_box_work)
        has_light_bg = bool(np.any(np.max(bg_colors, axis=1) >= 0.45))

        head_orig_f32 = orig_rgb_u8[hy0:hy1, hx0:hx1].astype(np.float32) / 255.0
        head_alpha_sub = full_alpha_f32[hy0:hy1, hx0:hx1].copy()
        crop_h, crop_w = head_alpha_sub.shape
        scale_band = max(1.0, min(1.3, max(crop_h, crop_w) / 1400.0))
        sure_fg = binary_erosion(head_alpha_sub >= 0.90, iterations=round(16 * scale_band))

        haze_scale, face_mask, flower_protected = _compute_head_haze_scale(
            head_orig_f32,
            head_alpha_sub,
            sure_fg,
            (float(fx0 - hx0), float(fy0 - hy0), float(fx1 - hx0), float(fy1 - hy0)),
            scale_band,
        )
        if not has_light_bg:
            haze_scale = np.ones_like(haze_scale)

        soft_head_alpha = np.clip(head_alpha_sub * haze_scale, 0.0, 1.0).astype(
            np.float32
        )
        head_fg_crop, _ = _fallback_edge_cleanup(head_orig_f32, soft_head_alpha)
        head_fg_crop = _darken_hair_edges(
            head_fg_crop, soft_head_alpha, sure_fg, face_mask, flower_protected
        )
        head_fg_crop = _blend_fg_with_original(
            head_fg_crop, head_orig_f32, soft_head_alpha, inplace=True
        )
        head_blend_w = _make_feathered_ellipse_mask(crop_h, crop_w, falloff_px=40)
        full_alpha_f32[hy0:hy1, hx0:hx1] = (
            (1.0 - head_blend_w) * head_alpha_sub + head_blend_w * soft_head_alpha
        )
        del head_orig_f32

    full_alpha_f32 = _remove_post_matting_specks(
        full_alpha_f32, orig_rgb_u8, head_box=head_box
    )
    full_alpha_f32 = _refine_alpha_f32(
        full_alpha_f32, feather=feather, smooth=smooth, shift_edge=shift_edge
    )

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


def process_background_removal(
    raw_bytes: bytes,
    model_name: AllowedModel = "isnet-general-use",
    export_format: ExportFormat = "png",
    bg_color: str = "#ffffff",
    feather: float = 0.0,
    smooth: float = 0.0,
    shift_edge: int = 0,
) -> BgRemovalResult:
    """Remove background at full resolution without modifying or compressing the original."""
    started = time.perf_counter()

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

    # Keep alpha and RGB in float32 [0, 1] end-to-end; never convert to uint8 until final save
    raw_mask_f32 = (
        np.array(cutout.split()[3], dtype=np.float32) / 255.0
    )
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
    full_rgb_f32, full_alpha_f32, head_box = _apply_head_matting_pass_f32(
        orig_rgb_full_f32,
        working_rgb_f32,
        raw_mask_f32,
        full_rgb_f32,
        full_alpha_f32,
    )
    del working_rgb_f32, raw_mask_f32
    full_alpha_f32 = _remove_post_matting_specks(
        full_alpha_f32, orig_rgb_full_f32, head_box=head_box
    )
    full_alpha_f32 = _refine_alpha_f32(
        full_alpha_f32,
        feather=feather,
        smooth=smooth,
        shift_edge=shift_edge,
    )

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
