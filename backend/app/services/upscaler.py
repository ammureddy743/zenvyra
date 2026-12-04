from __future__ import annotations

from dataclasses import dataclass
import gc
from io import BytesIO
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Callable, Literal

import cv2
import httpx
import numpy as np
from PIL import Image, ImageCms, ImageOps

from app.config import get_settings
from bg_engines.common import available_ram_gb

if TYPE_CHECKING:
    import onnxruntime as ort

logger = logging.getLogger("zenvyra.upscaler")

ExportFormat = Literal["png", "jpeg"]

TILE_SIZE = 400
TILE_OVERLAP = 32
SR_SCALE = 4
LOW_NOISE_THRESHOLD = 0.008
MAX_GRAIN_AMPLITUDE = 0.015

_REALESRGAN_URL = (
    "https://huggingface.co/CoderViking/realesr-general-x4v3-onnx/resolve/main/"
    "realesr-general-x4v3.onnx"
)
_GFPGAN_URL = (
    "https://huggingface.co/Neus/GFPGANv1.4/resolve/main/GFPGANv1.4.onnx"
)
_YUNET_URL = (
    "https://github.com/opencv/opencv_zoo/raw/refs/heads/main/models/"
    "face_detection_yunet/face_detection_yunet_2023mar.onnx"
)

_UPSCALE_LOCK = threading.Lock()
_MODEL_CACHE: dict[str, ort.InferenceSession] = {}


class UpscaleLimitError(ValueError):
    """Raised when the requested output exceeds BG_UPSCALE_MAX_PIXELS."""


class UpscaleCancelled(RuntimeError):
    """Raised when an in-flight upscale job is cancelled."""


class UpscaleBusyError(RuntimeError):
    """Raised when another upscale job is holding the worker lock."""


@dataclass
class UpscaleResult:
    image_bytes: bytes
    content_type: str
    width: int
    height: int
    scale: int
    processing_ms: int
    denoise_hint: str | None = None
    estimated_noise: float = 0.0
    faces_detected: int = 0
    quality_warning: str | None = None


def _model_cache_dir() -> Path:
    base = os.environ.get("ZENVYRA_MODEL_DIR")
    path = Path(base) if base else Path(tempfile.gettempdir()) / "zenvyra_models"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _ensure_model_file(filename: str, url: str) -> Path:
    dest = _model_cache_dir() / filename
    if dest.exists() and dest.stat().st_size > 0:
        return dest

    tmp = dest.with_suffix(dest.suffix + ".part")
    logger.info("Downloading upscaler model %s...", filename)
    try:
        with httpx.stream("GET", url, follow_redirects=True, timeout=180.0) as resp:
            resp.raise_for_status()
            with tmp.open("wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                    if chunk:
                        fh.write(chunk)
        tmp.replace(dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def free_upscale_models() -> None:
    """Release cached ONNX / detector sessions from memory."""
    _MODEL_CACHE.clear()
    gc.collect()


def _ort_session(key: str, filename: str, url: str) -> ort.InferenceSession:
    if key not in _MODEL_CACHE:
        free_upscale_models()
        import onnxruntime as ort

        model_path = _ensure_model_file(filename, url)
        low_ram = available_ram_gb() < 1.5
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2 if low_ram else 0
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        opts.enable_cpu_mem_arena = not low_ram
        opts.enable_mem_pattern = not low_ram
        _MODEL_CACHE[key] = ort.InferenceSession(
            str(model_path),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
    return _MODEL_CACHE[key]


def _run_sr_tile(tile_rgb: np.ndarray) -> np.ndarray:
    """Run Real-ESRGAN (realesr-general-x4v3) 4x on a float32 RGB [0, 1] tile."""
    session = _ort_session("sr", "realesr-general-x4v3.onnx", _REALESRGAN_URL)
    inp_name = session.get_inputs()[0].name
    out_name = session.get_outputs()[0].name

    nchw = np.ascontiguousarray(tile_rgb.transpose(2, 0, 1)[None, ...], dtype=np.float32)
    out = np.asarray(session.run([out_name], {inp_name: nchw})[0])
    hwc = np.clip(out[0].transpose(1, 2, 0), 0.0, 1.0).astype(np.float32)
    return hwc


def _detect_faces(rgb_f: np.ndarray) -> list[tuple[int, int, int, int]]:
    """Detect face bounding boxes (x, y, w, h) using OpenCV YuNet."""
    h, w = rgb_f.shape[:2]
    max_det_side = 1600
    scale_back = 1.0
    det_rgb = rgb_f
    if max(h, w) > max_det_side:
        scale_back = max(h, w) / float(max_det_side)
        dw = max(1, round(w / scale_back))
        dh = max(1, round(h / scale_back))
        det_rgb = cv2.resize(rgb_f, (dw, dh), interpolation=cv2.INTER_AREA)
    else:
        dw, dh = w, h

    model_path = _ensure_model_file("face_detection_yunet_2023mar.onnx", _YUNET_URL)
    detector = cv2.FaceDetectorYN.create(
        str(model_path),
        "",
        (dw, dh),
        score_threshold=0.65,
        nms_threshold=0.3,
        top_k=20,
    )
    det_bgr_u8 = np.clip(np.rint(det_rgb[:, :, ::-1] * 255.0), 0, 255).astype(np.uint8)
    _, raw_faces = detector.detect(det_bgr_u8)
    if raw_faces is None or len(raw_faces) == 0:
        return []

    boxes: list[tuple[int, int, int, int]] = []
    for row in raw_faces:
        fx = round(float(row[0]) * scale_back)
        fy = round(float(row[1]) * scale_back)
        fw = round(float(row[2]) * scale_back)
        fh = round(float(row[3]) * scale_back)
        if fw >= 16 and fh >= 16:
            boxes.append((max(0, fx), max(0, fy), fw, fh))
    return boxes


def _run_gfpgan_crop(crop_512_rgb: np.ndarray) -> np.ndarray:
    """Run GFPGAN v1.4 ONNX on a 512x512 float32 RGB [0, 1] face crop."""
    session = _ort_session("gfpgan", "GFPGANv1.4.onnx", _GFPGAN_URL)
    inputs = session.get_inputs()
    out_name = session.get_outputs()[0].name

    norm = (crop_512_rgb.astype(np.float32) - 0.5) / 0.5
    nchw = np.ascontiguousarray(norm.transpose(2, 0, 1)[None, ...], dtype=np.float32)

    feed: dict[str, np.ndarray] = {inputs[0].name: nchw}
    if len(inputs) > 1:
        feed[inputs[1].name] = np.array([0.5], dtype=np.float32)

    out = np.asarray(session.run([out_name], feed)[0])
    hwc = out[0].transpose(1, 2, 0) * 0.5 + 0.5
    return np.clip(hwc, 0.0, 1.0).astype(np.float32)


def _tile_starts(length: int, tile: int, overlap: int) -> list[int]:
    if length <= tile:
        return [0]
    step = max(1, tile - overlap)
    starts = list(range(0, length - tile + 1, step))
    if starts[-1] != length - tile:
        starts.append(length - tile)
    return starts


def _feather_1d(length: int, fade: int, fade_start: bool, fade_end: bool) -> np.ndarray:
    w = np.ones(length, dtype=np.float32)
    if fade <= 0:
        return w
    if fade_start:
        f = min(fade, length // 2)
        if f > 0:
            t = np.arange(1, f + 1, dtype=np.float32) / float(f + 1)
            w[:f] *= 0.5 - 0.5 * np.cos(np.pi * t)
    if fade_end:
        f = min(fade, length // 2)
        if f > 0:
            t = np.arange(1, f + 1, dtype=np.float32) / float(f + 1)
            w[-f:] *= (0.5 - 0.5 * np.cos(np.pi * t))[::-1]
    return w


def upscale_4x_tiled(
    img_f: np.ndarray,
    tile_size: int = TILE_SIZE,
    overlap: int = TILE_OVERLAP,
    tile_fn: Callable[[np.ndarray], np.ndarray] | None = None,
    target_scale: Literal[2, 4] = 4,
    progress_callback: Callable[[str, int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> np.ndarray:
    """Run 4x super-resolution in overlapping float32 tiles with feathered blending."""
    fn = tile_fn or _run_sr_tile
    h, w = img_f.shape[:2]

    def _check_cancel() -> None:
        if cancel_check is not None and cancel_check():
            raise UpscaleCancelled("Image upscaling was cancelled.")

    if h <= tile_size and w <= tile_size:
        _check_cancel()
        if progress_callback is not None:
            progress_callback("Upscaling tile 1/1", 20)
        tile_out = np.clip(fn(img_f), 0.0, 1.0).astype(np.float32)
        if target_scale == 2:
            tile_out = np.clip(
                cv2.resize(tile_out, (w * 2, h * 2), interpolation=cv2.INTER_LANCZOS4),
                0.0,
                1.0,
            ).astype(np.float32)
        if progress_callback is not None:
            progress_callback("Upscaling tile 1/1", 65)
        return tile_out

    out_scale = 2 if target_scale == 2 else SR_SCALE
    out_h, out_w = h * out_scale, w * out_scale
    acc = np.zeros((out_h, out_w, 3), dtype=np.float32)
    weight_acc = np.zeros((out_h, out_w, 1), dtype=np.float32)

    y_starts = _tile_starts(h, tile_size, overlap)
    x_starts = _tile_starts(w, tile_size, overlap)
    total_tiles = len(y_starts) * len(x_starts)
    tile_idx = 0
    out_fade = overlap * out_scale

    for y0 in y_starts:
        y1 = min(h, y0 + tile_size)
        oy0, oy1 = y0 * out_scale, y1 * out_scale
        wy = _feather_1d(oy1 - oy0, out_fade, fade_start=(y0 > 0), fade_end=(y1 < h))

        for x0 in x_starts:
            _check_cancel()
            tile_idx += 1
            if progress_callback is not None:
                pct = 12 + int((tile_idx - 1) / max(1, total_tiles) * 53)
                progress_callback(f"Upscaling tile {tile_idx}/{total_tiles}", pct)

            x1 = min(w, x0 + tile_size)
            ox0, ox1 = x0 * out_scale, x1 * out_scale
            wx = _feather_1d(ox1 - ox0, out_fade, fade_start=(x0 > 0), fade_end=(x1 < w))

            tile_out = fn(img_f[y0:y1, x0:x1])
            if tile_out.dtype != np.float32:
                tile_out = tile_out.astype(np.float32)
            else:
                tile_out = tile_out.copy()
            np.clip(tile_out, 0.0, 1.0, out=tile_out)
            if target_scale == 2:
                tile_out = np.clip(
                    cv2.resize(
                        tile_out,
                        ((x1 - x0) * 2, (y1 - y0) * 2),
                        interpolation=cv2.INTER_LANCZOS4,
                    ),
                    0.0,
                    1.0,
                ).astype(np.float32)

            w2d = (wy[:, None] * wx[None, :])[:, :, None]
            tile_out *= w2d

            acc[oy0:oy1, ox0:ox1] += tile_out
            weight_acc[oy0:oy1, ox0:ox1] += w2d
            del tile_out, w2d

    acc /= np.maximum(weight_acc, 1e-6)
    del weight_acc
    np.clip(acc, 0.0, 1.0, out=acc)
    return acc


def _estimate_noise(img_f: np.ndarray) -> float:
    """Estimate luminance noise std in [0, 1] via MAD of Immerkaer's 3x3 Laplacian."""
    lum = 0.2126 * img_f[:, :, 0] + 0.7152 * img_f[:, :, 1] + 0.0722 * img_f[:, :, 2]
    if lum.shape[0] < 3 or lum.shape[1] < 3:
        return 0.0
    kernel = np.array([[1.0, -2.0, 1.0], [-2.0, 4.0, -2.0], [1.0, -2.0, 1.0]], dtype=np.float32)
    resp = cv2.filter2D(lum, cv2.CV_32F, kernel, borderType=cv2.BORDER_REFLECT_101)
    # Trim 1px border and use robust MAD (std(M * n) = 6 * sigma for unit white noise).
    inner = np.abs(resp[1:-1, 1:-1])
    sigma = float(np.median(inner) / (0.6745 * 6.0))
    return max(0.0, sigma) if np.isfinite(sigma) else 0.0


def _apply_nlm_denoise(img_f: np.ndarray, strength: float) -> np.ndarray:
    """Apply gentle Non-Local Means denoising while keeping float32 fidelity."""
    u8 = np.clip(np.rint(img_f * 255.0), 0, 255).astype(np.uint8)
    h_val = 1.2 + strength * 3.0
    h_color = 1.0 + strength * 2.2
    dn_u8 = cv2.fastNlMeansDenoisingColored(
        u8,
        None,
        h=h_val,
        hColor=h_color,
        templateWindowSize=7,
        searchWindowSize=21,
    )
    dn_f = dn_u8.astype(np.float32) / 255.0
    blend = min(1.0, strength / 0.4)
    return np.clip(img_f * (1.0 - blend) + dn_f * blend, 0.0, 1.0).astype(np.float32)


def _enhance_faces(
    ai_f: np.ndarray,
    face_strength: float,
    detect_fn: Callable[[np.ndarray], list[tuple[int, int, int, int]]] | None = None,
    gfpgan_fn: Callable[[np.ndarray], np.ndarray] | None = None,
) -> tuple[np.ndarray, int]:
    """Detect faces and blend GFPGAN v1.4 restoration (weight 0.5) with feathered masks."""
    detector = detect_fn or _detect_faces
    restorer = gfpgan_fn or _run_gfpgan_crop

    boxes = detector(ai_f)
    if not boxes:
        return ai_f, 0

    h, w = ai_f.shape[:2]
    user_alpha = min(max(float(face_strength), 0.0), 100.0) / 100.0
    if user_alpha <= 0.0:
        return ai_f, len(boxes)

    out = ai_f.copy()
    for fx, fy, fw, fh in boxes:
        side = round(max(fw, fh) * 1.45)
        cx = fx + fw / 2.0
        cy = fy + fh / 2.0
        x0 = max(0, round(cx - side / 2.0))
        y0 = max(0, round(cy - side / 2.0))
        x1 = min(w, x0 + side)
        y1 = min(h, y0 + side)
        cw, ch = x1 - x0, y1 - y0
        if cw < 16 or ch < 16:
            continue

        crop_f = out[y0:y1, x0:x1]
        crop_512 = cv2.resize(crop_f, (512, 512), interpolation=cv2.INTER_CUBIC)
        restored_512 = np.clip(restorer(crop_512), 0.0, 1.0).astype(np.float32)
        restored_crop = np.clip(
            cv2.resize(restored_512, (cw, ch), interpolation=cv2.INTER_LANCZOS4),
            0.0,
            1.0,
        ).astype(np.float32)

        # Lock low-frequency skin tone and lighting to the source face crop.
        sigma_c = max(6.0, min(cw, ch) * 0.08)
        low_orig = cv2.GaussianBlur(crop_f, (0, 0), sigma_c)
        low_rest = cv2.GaussianBlur(restored_crop, (0, 0), sigma_c)
        tone_matched = np.clip(restored_crop + (low_orig - low_rest), 0.0, 1.0)

        # GFPGAN weight 0.5 blended with user strength so pores/identity remain intact.
        w05 = 0.5 * tone_matched + 0.5 * crop_f

        yy, xx = np.mgrid[:ch, :cw]
        nx = (xx - (cw - 1) / 2.0) / max(1.0, cw * 0.42)
        ny = (yy - (ch - 1) / 2.0) / max(1.0, ch * 0.45)
        ellipse = (nx * nx + ny * ny <= 1.0).astype(np.float32)
        feather_sigma = max(4.0, min(cw, ch) * 0.08)
        mask = cv2.GaussianBlur(ellipse, (0, 0), feather_sigma)
        mask = np.clip(mask, 0.0, 1.0)[:, :, None] * user_alpha

        out[y0:y1, x0:x1] = np.clip(crop_f * (1.0 - mask) + w05 * mask, 0.0, 1.0)

    return out, len(boxes)


def apply_fidelity_blend(
    src_f: np.ndarray,
    ai_f: np.ndarray,
    fidelity: float,
) -> np.ndarray:
    """Keep low-frequency color/tones from Lanczos and mix high-frequency detail."""
    target_h, target_w = ai_f.shape[:2]
    ref_lanczos = cv2.resize(src_f, (target_w, target_h), interpolation=cv2.INTER_LANCZOS4)
    np.clip(ref_lanczos, 0.0, 1.0, out=ref_lanczos)
    low_ref = cv2.GaussianBlur(ref_lanczos, (0, 0), 1.5)
    del ref_lanczos

    ref_bicubic = cv2.resize(src_f, (target_w, target_h), interpolation=cv2.INTER_CUBIC)
    np.clip(ref_bicubic, 0.0, 1.0, out=ref_bicubic)
    low_bic = cv2.GaussianBlur(ref_bicubic, (0, 0), 1.5)
    cv2.subtract(ref_bicubic, low_bic, dst=ref_bicubic)
    del low_bic

    w = min(max(float(fidelity), 0.0), 100.0) / 100.0
    if w >= 1.0:
        cv2.add(low_ref, ref_bicubic, dst=ref_bicubic)
        del low_ref
        np.clip(ref_bicubic, 0.0, 1.0, out=ref_bicubic)
        return ref_bicubic

    low_ai = cv2.GaussianBlur(ai_f, (0, 0), 1.5)
    high_ai = cv2.subtract(ai_f, low_ai)
    del low_ai

    cv2.addWeighted(ref_bicubic, w, high_ai, 1.0 - w, 0.0, dst=high_ai)
    del ref_bicubic
    cv2.add(low_ref, high_ai, dst=high_ai)
    del low_ref
    np.clip(high_ai, 0.0, 1.0, out=high_ai)
    return high_ai


def apply_edge_masked_sharpen(img_f: np.ndarray, sharpen: float) -> np.ndarray:
    """Apply gentle edge-masked unsharp (radius 0.8, threshold 3) with 3% halo clamp."""
    strength = min(max(float(sharpen), 0.0), 2.0)
    if strength <= 0.0:
        return img_f

    lum = cv2.cvtColor(img_f, cv2.COLOR_RGB2GRAY)
    gx = cv2.Sobel(lum, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(lum, cv2.CV_32F, 0, 1, ksize=3)
    grad = cv2.magnitude(gx, gy)
    del gx, gy

    np.subtract(grad, 0.04, out=grad)
    np.multiply(grad, 1.0 / 0.16, out=grad)
    np.clip(grad, 0.0, 1.0, out=grad)
    edge_mask = cv2.GaussianBlur(grad, (0, 0), 1.0)
    del grad
    edge_mask[edge_mask < 0.02] = 0.0

    lum_blur = cv2.GaussianBlur(lum, (0, 0), 0.8)
    cv2.absdiff(lum, lum_blur, dst=lum)
    del lum_blur
    edge_mask *= lum > (3.0 / 255.0)
    del lum

    blurred = cv2.GaussianBlur(img_f, (0, 0), 0.8)
    cv2.subtract(img_f, blurred, dst=blurred)
    blurred *= edge_mask[:, :, None]
    del edge_mask

    cv2.addWeighted(img_f, 1.0, blurred, strength * 0.75, 0.0, dst=blurred)

    kernel = np.ones((3, 3), dtype=np.uint8)
    local_min = cv2.erode(img_f, kernel)
    local_max = cv2.dilate(img_f, kernel)
    overshoot = cv2.subtract(local_max, local_min)
    overshoot *= 0.03
    local_min -= overshoot
    local_max += overshoot
    del overshoot

    cv2.max(blurred, local_min, dst=blurred)
    cv2.min(blurred, local_max, dst=blurred)
    del local_min, local_max
    np.clip(blurred, 0.0, 1.0, out=blurred)
    return blurred


def _apply_natural_grain(img_f: np.ndarray, est_noise: float) -> np.ndarray:
    """Add luminance-only natural film grain capped at 1.5% amplitude."""
    if est_noise < LOW_NOISE_THRESHOLD:
        return img_f
    amp = min(est_noise * 0.5, MAX_GRAIN_AMPLITUDE)
    if amp <= 0.0:
        return img_f
    grain = np.empty((img_f.shape[0], img_f.shape[1]), dtype=np.float32)
    cv2.randn(
        grain,
        np.array([[0.0]], dtype=np.float32),
        np.array([[amp]], dtype=np.float32),
    )
    grain_rgb = cv2.merge([grain, grain, grain])
    del grain
    out = cv2.add(img_f, grain_rgb)
    del grain_rgb
    np.clip(out, 0.0, 1.0, out=out)
    return out


def _convert_icc_to_srgb_at_end(
    img: Image.Image,
    input_icc: bytes | None,
) -> tuple[Image.Image, bytes]:
    """Keep colors untouched during processing; convert wide-gamut ICC to sRGB at end."""
    srgb_prof = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
    srgb_bytes = srgb_prof.tobytes()

    if not input_icc:
        return img, srgb_bytes

    try:
        in_prof = ImageCms.ImageCmsProfile(BytesIO(input_icc))
        desc = (ImageCms.getProfileDescription(in_prof) or "").lower()
        if "srgb" in desc:
            return img, input_icc

        if img.mode == "RGBA":
            r, g, b, a = img.split()
            rgb = Image.merge("RGB", (r, g, b))
            converted_rgb = ImageCms.profileToProfile(
                rgb,
                in_prof,
                srgb_prof,
                renderingIntent=ImageCms.Intent.RELATIVE_COLORIMETRIC,
                outputMode="RGB",
            )
            rgb.close()
            if converted_rgb is None:
                return img, input_icc
            r2, g2, b2 = converted_rgb.split()
            converted_rgb.close()
            out_img = Image.merge("RGBA", (r2, g2, b2, a))
            img.close()
            return out_img, srgb_bytes

        converted = ImageCms.profileToProfile(
            img,
            in_prof,
            srgb_prof,
            renderingIntent=ImageCms.Intent.RELATIVE_COLORIMETRIC,
            outputMode="RGB",
        )
        if converted is None:
            return img, input_icc
        img.close()
        return converted, srgb_bytes
    except Exception as exc:
        logger.warning("ICC conversion skipped (%s); preserving input ICC.", exc)
        return img, input_icc


def process_upscale(
    raw_bytes: bytes,
    scale: Literal[2, 4] = 2,
    sharpen: float = 0.3,
    denoise: float = 0.0,
    export_format: ExportFormat = "png",
    fidelity: float = 85.0,
    face_enhance: bool = True,
    face_strength: float = 30.0,
    keep_grain: bool = True,
    sr_tile_fn: Callable[[np.ndarray], np.ndarray] | None = None,
    face_detect_fn: Callable[[np.ndarray], list[tuple[int, int, int, int]]] | None = None,
    face_restore_fn: Callable[[np.ndarray], np.ndarray] | None = None,
    progress_callback: Callable[[str, int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> UpscaleResult:
    """Faithful image upscaler using tiled Real-ESRGAN, frequency fidelity blend, and GFPGAN."""
    started = time.perf_counter()
    max_pixels = get_settings().bg_upscale_max_pixels

    def _report(stage: str, pct: int) -> None:
        if cancel_check is not None and cancel_check():
            raise UpscaleCancelled("Image upscaling was cancelled.")
        if progress_callback is not None:
            progress_callback(stage, pct)

    if not _UPSCALE_LOCK.acquire(timeout=20.0):
        raise UpscaleBusyError(
            "Upscaler service is busy with another image. Please retry in a few seconds."
        )
    try:
        try:
            _report("Decoding image", 4)
            opened = Image.open(BytesIO(raw_bytes))
            input_icc = opened.info.get("icc_profile")
            input_exif = opened.getexif()
            original = ImageOps.exif_transpose(opened)
            # Pixel data is physically rotated below, so keep EXIF metadata with
            # a neutral orientation tag to prevent viewers rotating it twice.
            if 274 in input_exif:
                input_exif[274] = 1
            output_exif = input_exif.tobytes() if input_exif else None
            if original is not opened:
                opened.close()
            del opened

            has_alpha = original.mode in ("RGBA", "LA") or (
                original.mode == "P" and "transparency" in original.info
            )
            target_mode = "RGBA" if has_alpha else "RGB"
            working = (
                original if original.mode == target_mode else original.convert(target_mode)
            )
            if working is not original:
                original.close()
            del original

            in_w, in_h = working.size
            target_w = in_w * scale
            target_h = in_h * scale
            requested_pixels = target_w * target_h
            if requested_pixels > max_pixels:
                working.close()
                del working
                raise UpscaleLimitError(
                    f"Output size ({target_w}×{target_h}, {requested_pixels / 1_000_000:.1f} MP) "
                    f"exceeds the {max_pixels / 1_000_000:.0f} MP limit. "
                    "Please choose 2× scale or upload a smaller photo."
                )

            arr_u8 = np.asarray(working)
            working.close()
            del working

            alpha_f: np.ndarray | None = None
            if has_alpha:
                alpha_f = arr_u8[:, :, 3].astype(np.float32) / 255.0
                src_f = arr_u8[:, :, :3].astype(np.float32) / 255.0
            else:
                src_f = arr_u8.astype(np.float32) / 255.0
            del arr_u8

            est_noise = _estimate_noise(src_f)
            denoise_hint: str | None = None
            quality_warning: str | None = None
            working_f = src_f

            if denoise > 0:
                _report("Applying pre-denoise", 8)
                if est_noise < LOW_NOISE_THRESHOLD:
                    effective_denoise = min(float(denoise), 0.3)
                    denoise_hint = "Photo is clean, denoise not needed"
                else:
                    effective_denoise = min(float(denoise), 2.0)
                if effective_denoise > 0:
                    working_f = _apply_nlm_denoise(working_f, effective_denoise)

            # Run 4x Real-ESRGAN in tiles (downscaling each tile for 2x to keep RAM low).
            if fidelity >= 100.0 and not (face_enhance and face_strength > 0):
                _report("Resizing reference", 45)
                ai_f = np.clip(
                    cv2.resize(working_f, (target_w, target_h), interpolation=cv2.INTER_CUBIC),
                    0.0,
                    1.0,
                ).astype(np.float32)
            else:
                ai_f = upscale_4x_tiled(
                    working_f,
                    tile_fn=sr_tile_fn,
                    target_scale=scale,
                    progress_callback=progress_callback,
                    cancel_check=cancel_check,
                )

            # Free SR session before loading face detector / GFPGAN.
            if sr_tile_fn is None:
                free_upscale_models()

            faces_detected = 0
            if face_enhance and face_strength > 0:
                _report("Checking faces", 70)
                if face_restore_fn is None and available_ram_gb() < 0.9:
                    quality_warning = (
                        "Face restoration was skipped because the server has under 0.9 GB free RAM."
                    )
                else:
                    ai_f, faces_detected = _enhance_faces(
                        ai_f,
                        face_strength=face_strength,
                        detect_fn=face_detect_fn,
                        gfpgan_fn=face_restore_fn,
                    )
                    if face_restore_fn is None:
                        free_upscale_models()

            _report("Blending source fidelity", 80)
            # Keep source tones from the untouched original; denoise only informs
            # the AI pass and must not replace the low-frequency reference.
            blended_f = apply_fidelity_blend(src_f, ai_f, fidelity=fidelity)
            del ai_f
            if working_f is not src_f:
                del working_f
            del src_f

            _report("Applying edge-masked sharpen", 88)
            sharpened_f = apply_edge_masked_sharpen(blended_f, sharpen=sharpen)
            del blended_f

            if keep_grain:
                _report("Matching natural grain", 92)
                final_f = _apply_natural_grain(sharpened_f, est_noise)
                del sharpened_f
            else:
                final_f = sharpened_f

            _report("Encoding output", 96)

            # Single final 8-bit quantization right before saving.
            rgb_u8 = np.clip(np.rint(final_f * 255.0), 0, 255).astype(np.uint8)
            del final_f

            if alpha_f is not None:
                alpha_up = np.clip(
                    cv2.resize(alpha_f, (target_w, target_h), interpolation=cv2.INTER_LANCZOS4),
                    0.0,
                    1.0,
                )
                del alpha_f
                alpha_u8 = np.clip(np.rint(alpha_up * 255.0), 0, 255).astype(np.uint8)
                del alpha_up
                rgba_u8 = np.dstack([rgb_u8, alpha_u8])
                del rgb_u8, alpha_u8
                out_img = Image.fromarray(rgba_u8, mode="RGBA")
                del rgba_u8
            else:
                out_img = Image.fromarray(rgb_u8, mode="RGB")
                del rgb_u8

            out_img, out_icc = _convert_icc_to_srgb_at_end(out_img, input_icc)

            out_buffer = BytesIO()
            if export_format == "jpeg":
                if out_img.mode != "RGB":
                    rgb_out = out_img.convert("RGB")
                    out_img.close()
                    out_img = rgb_out
                out_img.save(
                    out_buffer,
                    format="JPEG",
                    quality=98,
                    subsampling=0,
                    progressive=False,
                    icc_profile=out_icc,
                    exif=output_exif or b"",
                )
                content_type = "image/jpeg"
            else:
                out_img.save(
                    out_buffer,
                    format="PNG",
                    compress_level=3,
                    icc_profile=out_icc,
                    exif=output_exif or b"",
                )
                content_type = "image/png"

            out_w, out_h = out_img.size
            out_img.close()
            del out_img

            elapsed_ms = int((time.perf_counter() - started) * 1000)
            return UpscaleResult(
                image_bytes=out_buffer.getvalue(),
                content_type=content_type,
                width=out_w,
                height=out_h,
                scale=scale,
                processing_ms=elapsed_ms,
                denoise_hint=denoise_hint,
                estimated_noise=est_noise,
                faces_detected=faces_detected,
                quality_warning=quality_warning,
            )
        finally:
            free_upscale_models()
            gc.collect()
    finally:
        _UPSCALE_LOCK.release()
