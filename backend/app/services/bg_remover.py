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


def _get_memory_info_gb() -> tuple[float, float]:
    """Return (total_physical_gb, available_virtual_gb) without external dependencies."""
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
            return (info.get("MemTotal", 8.0), info.get("MemAvailable", 4.0))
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


def _cleanup_alpha_morphology(alpha_01: np.ndarray) -> np.ndarray:
    """Remove tiny disconnected foreground blobs and tiny interior pinholes."""
    from scipy.ndimage import label  # pyrefly: ignore[untyped-import]

    cleaned = alpha_01.copy()

    # 1) Remove tiny disconnected foreground islands
    fg_bin = cleaned > 0.10
    labeled_fg, num_fg = label(fg_bin)
    if num_fg > 1:
        sizes = np.bincount(labeled_fg.ravel())
        sizes[0] = 0
        min_island = max(30, min(180, int(cleaned.size * 0.0003)))
        largest_id = int(np.argmax(sizes))
        keep_fg = (sizes >= min_island) | (np.arange(len(sizes)) == largest_id)
        keep_fg[0] = False
        cleaned = np.where(keep_fg[labeled_fg], cleaned, 0.0)

    # 2) Fill tiny interior pinholes without filling real background cutouts (e.g. arm loops)
    bg_bin = cleaned <= 0.10
    labeled_holes, num_holes = label(bg_bin)
    if num_holes > 1:
        hole_sizes = np.bincount(labeled_holes.ravel())
        border_ids = set(
            np.concatenate(
                [
                    labeled_holes[0, :],
                    labeled_holes[-1, :],
                    labeled_holes[:, 0],
                    labeled_holes[:, -1],
                ]
            ).tolist()
        )
        max_hole = max(25, min(150, int(cleaned.size * 0.0002)))
        fill_ids = [
            idx
            for idx in range(1, len(hole_sizes))
            if idx not in border_ids and hole_sizes[idx] <= max_hole
        ]
        if fill_ids:
            fill_mask = np.isin(labeled_holes, fill_ids)
            cleaned[fill_mask] = 1.0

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

    out_rgb = orig[:, :, :3].copy()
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

    return out_rgb, alpha_01


def _decontaminate_edges(
    orig_rgba: Image.Image,
    rembg_rgba: Image.Image | None = None,
) -> Image.Image:
    """Run trimap + PyMatting closed-form alpha matting, ML foreground recovery, alpha levels, and cleanup."""
    from scipy.ndimage import binary_dilation, binary_erosion  # pyrefly: ignore[untyped-import]

    if rembg_rgba is None:
        rembg_rgba = orig_rgba

    orig_rgb_01 = np.array(orig_rgba.convert("RGB"), dtype=np.float64) / 255.0
    mask_arr = np.array(rembg_rgba, dtype=np.float64)
    init_alpha = mask_arr[:, :, 3] / 255.0

    # Tight bounding-box crop around subject (+24px margin) keeps PyMatting fast & low-RAM
    nz_y, nz_x = np.where(init_alpha > 0.02)
    out_rgb_01 = orig_rgb_01.copy()
    refined_alpha = init_alpha.copy()

    if len(nz_y) > 0 and len(nz_x) > 0:
        h, w = init_alpha.shape
        y0 = max(0, int(nz_y.min()) - 24)
        y1 = min(h, int(nz_y.max()) + 25)
        x0 = max(0, int(nz_x.min()) - 24)
        x1 = min(w, int(nz_x.max()) + 25)

        crop_rgb = orig_rgb_01[y0:y1, x0:x1]
        crop_mask = init_alpha[y0:y1, x0:x1]

        # Step 2: Build trimap (erode for sure-foreground, dilate for sure-background)
        dim = max(crop_mask.shape)
        erode_iters = max(4, min(10, dim // 160))
        dilate_iters = max(6, min(14, dim // 110))
        sure_fg = binary_erosion(crop_mask >= 0.90, iterations=erode_iters)
        sure_bg = ~binary_dilation(crop_mask > 0.05, iterations=dilate_iters)

        trimap = np.full(crop_mask.shape, 0.5, dtype=np.float64)
        trimap[sure_bg] = 0.0
        trimap[sure_fg] = 1.0
        unknown_frac = float(np.mean(trimap == 0.5))

        solved = False
        if np.any(sure_fg) and np.any(sure_bg) and 0.0 < unknown_frac <= 0.45:
            try:
                import pymatting  # pyrefly: ignore[untyped-import]

                try:
                    alpha_cf = pymatting.estimate_alpha_cf(
                        crop_rgb,
                        trimap,
                        preconditioner=lambda mat: pymatting.ichol(mat, max_nnz=15_000_000),
                        cg_kwargs={"maxiter": 2000, "rtol": 1e-4},
                    )
                except Exception:
                    alpha_cf = pymatting.estimate_alpha_cf(
                        crop_rgb,
                        trimap,
                        preconditioner=pymatting.jacobi,
                        cg_kwargs={"maxiter": 3500, "rtol": 5e-4},
                    )

                # Step 3: Remove background color spill via ML foreground estimation
                fg_ml = pymatting.estimate_foreground_ml(crop_rgb, alpha_cf)
                out_rgb_01[y0:y1, x0:x1] = np.where(
                    alpha_cf[:, :, None] >= 0.96, crop_rgb, fg_ml
                )
                refined_alpha[y0:y1, x0:x1] = alpha_cf
                solved = True
            except Exception:
                solved = False

        if not solved:
            fb_rgb, fb_alpha = _fallback_edge_cleanup(crop_rgb, crop_mask)
            out_rgb_01[y0:y1, x0:x1] = fb_rgb
            refined_alpha[y0:y1, x0:x1] = fb_alpha

    # Step 4: Clean haze via levels curve (<=0.08 -> 0, >=0.92 -> 1, keep soft hair strands)
    refined_alpha = np.clip((refined_alpha - 0.08) / (0.92 - 0.08), 0.0, 1.0)

    # Step 5: Remove tiny disconnected blobs and tiny interior pinholes
    refined_alpha = _cleanup_alpha_morphology(refined_alpha)

    alpha_u8 = np.clip(np.rint(refined_alpha * 255.0), 0, 255).astype(np.uint8)
    rgb_u8 = np.clip(np.rint(out_rgb_01 * 255.0), 0, 255).astype(np.uint8)
    rgb_u8[alpha_u8 == 0] = 0
    result = np.dstack([rgb_u8, alpha_u8])
    return Image.fromarray(result, mode="RGBA")


def _refine_alpha_channel(
    rgba_image: Image.Image,
    feather: float = 0.0,
    smooth: float = 0.0,
    shift_edge: int = 0,
) -> Image.Image:
    """Apply non-destructive edge refinement to the alpha matte only."""
    if feather == 0 and smooth == 0 and shift_edge == 0:
        return rgba_image

    from scipy.ndimage import (  # pyrefly: ignore[untyped-import]
        binary_dilation,
        binary_erosion,
        gaussian_filter,
    )

    arr = np.array(rgba_image, dtype=np.uint8)
    alpha = arr[:, :, 3].astype(np.float32) / 255.0

    # Shift edge: positive expands foreground, negative contracts foreground
    if shift_edge != 0:
        iterations = min(abs(shift_edge), 15)
        mask = alpha > 0.5
        if shift_edge > 0:
            dilated = binary_dilation(mask, iterations=iterations)
            alpha = np.where(dilated & (alpha < 1.0), np.maximum(alpha, 0.85), alpha)
        else:
            eroded = binary_erosion(mask, iterations=iterations)
            alpha = np.where(~eroded, np.minimum(alpha, 0.0), alpha)

    # Smooth: softens jagged mask transitions before feathering
    if smooth > 0:
        sigma = min(float(smooth), 10.0) * 0.6
        alpha = gaussian_filter(alpha, sigma=sigma)

    arr[:, :, 3] = np.clip(alpha * 255.0, 0, 255).astype(np.uint8)
    refined = Image.fromarray(arr, mode="RGBA")

    # Feather: soft outer falloff
    if feather > 0:
        r, g, b, a = refined.split()
        a = a.filter(ImageFilter.GaussianBlur(radius=min(float(feather), 20.0) * 0.5))
        refined = Image.merge("RGBA", (r, g, b, a))

    return refined


def _guided_filter_alpha_strips(
    guide_gray_u8: np.ndarray,
    alpha_u8: np.ndarray,
    radius: int = 5,
    eps: float = 1.5e-4,
    strip_rows: int = 1024,
) -> np.ndarray:
    """Snap upscaled alpha transition onto full-res RGB edges in memory-safe strips."""
    from scipy.ndimage import uniform_filter  # pyrefly: ignore[untyped-import]

    height, _ = alpha_u8.shape
    pad = 2 * radius + 2
    k = 2 * radius + 1
    refined_u8 = alpha_u8.copy()

    for y0 in range(0, height, strip_rows):
        y1 = min(height, y0 + strip_rows)
        sy0 = max(0, y0 - pad)
        sy1 = min(height, y1 + pad)

        p_strip = alpha_u8[sy0:sy1].astype(np.float32) / 255.0
        # Skip completely solid or completely empty strips for speed
        if not np.any((p_strip > 0.02) & (p_strip < 0.98)):
            continue

        guide_strip = guide_gray_u8[sy0:sy1].astype(np.float32) / 255.0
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
        # Only snap transition band; preserve solid interior (>=0.97) and clear bg (<=0.02)
        edge_band = (p_core > 0.02) & (p_core < 0.97)
        blended = np.where(edge_band, 0.65 * q_core + 0.35 * p_core, p_core)
        refined_u8[y0:y1] = np.clip(np.rint(blended * 255.0), 0, 255).astype(np.uint8)

    return refined_u8


def _apply_matte_full_res(
    original_img: Image.Image,
    working_img: Image.Image,
    working_cutout: Image.Image,
) -> Image.Image:
    """Apply guided full-res alpha matte onto original pixels without altering the subject."""
    if original_img.size == working_cutout.size:
        return working_cutout

    orig_rgba = original_img.convert("RGBA") if original_img.mode != "RGBA" else original_img
    full_alpha = working_cutout.split()[3].resize(
        orig_rgba.size, Image.Resampling.BICUBIC
    )
    upscaled_cutout_rgb = working_cutout.convert("RGB").resize(
        orig_rgba.size, Image.Resampling.BICUBIC
    )

    # Track pixels whose RGB was actively decontaminated (e.g. hair shadow/edge spill removal)
    w_orig = np.array(working_img.convert("RGB"), dtype=np.int16)
    w_clean = np.array(working_cutout.convert("RGB"), dtype=np.int16)
    w_alpha = np.array(working_cutout.split()[3], dtype=np.uint8)
    decontam = ((w_alpha > 0) & (np.max(np.abs(w_orig - w_clean), axis=2) > 10)).astype(
        np.uint8
    ) * 255
    full_decontam = (
        np.array(
            Image.fromarray(decontam, mode="L").resize(
                orig_rgba.size, Image.Resampling.BILINEAR
            ),
            dtype=np.uint8,
        )
        > 64
    )

    orig_arr = np.array(orig_rgba, dtype=np.uint8)
    edge_rgb = np.array(upscaled_cutout_rgb, dtype=np.uint8)
    alpha_arr = np.array(full_alpha, dtype=np.uint8)

    # Snap upscaled alpha boundary onto native-resolution luminance edges
    guide_gray = np.array(orig_rgba.convert("L"), dtype=np.uint8)
    radius = max(3, min(8, max(orig_rgba.size) // 600))
    alpha_arr = _guided_filter_alpha_strips(guide_gray, alpha_arr, radius=radius)

    # Keep bit-exact full-res original RGB for untouched solid subject, cleaned RGB for edges
    solid_fg = (alpha_arr >= 252) | ((alpha_arr >= 235) & (~full_decontam))
    out_rgb = np.where(solid_fg[:, :, None], orig_arr[:, :, :3], edge_rgb)
    out_rgb[alpha_arr == 0] = 0

    return Image.fromarray(np.dstack([out_rgb, alpha_arr]), mode="RGBA")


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

    # Load original image without re-compressing it; respect EXIF orientation
    original = Image.open(BytesIO(raw_bytes))
    original = ImageOps.exif_transpose(original)
    width, height = original.size
    quality_warning = _assess_input_quality(width, height, len(raw_bytes))

    if original.mode != "RGBA":
        working_img = original.convert("RGBA")
    else:
        working_img = original.copy()

    max_side = 2048 if model_name.startswith("birefnet") else 1600
    if max(working_img.width, working_img.height) > max_side:
        working_img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)

    total_ram_gb, avail_vm_gb = _get_memory_info_gb()
    effective_start = model_name
    if model_name.startswith("birefnet") and (total_ram_gb < 7.5 or avail_vm_gb < 2.5):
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
            if candidate != model_name and not quality_warning:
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

    cutout = _decontaminate_edges(working_img, cutout)
    cutout = _apply_matte_full_res(original, working_img, cutout)
    cutout = _refine_alpha_channel(
        cutout,
        feather=feather,
        smooth=smooth,
        shift_edge=shift_edge,
    )

    out_buffer = BytesIO()
    if export_format == "jpeg":
        rgb_bg = Image.new("RGB", cutout.size, _parse_hex_color(bg_color))
        rgb_bg.paste(cutout, mask=cutout.split()[3])
        rgb_bg.save(out_buffer, format="JPEG", quality=96, subsampling=0, optimize=True)
        content_type = "image/jpeg"
    else:
        # Store white hidden RGB [255, 255, 255, 0] on fully transparent pixels
        # so Explorer thumbnails & non-alpha viewers show white instead of black
        final_arr = np.array(cutout, dtype=np.uint8)
        final_arr[final_arr[:, :, 3] == 0, :3] = 255
        Image.fromarray(final_arr, mode="RGBA").save(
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
