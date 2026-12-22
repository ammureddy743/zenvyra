"""
bg_engines: five independent background-removal engines behind one entry point.

    from bg_engines import process_background_removal
    result = process_background_removal(raw_bytes, tier="pro")

Tiers: quick | balanced | portrait | pro | ultra
"""
from __future__ import annotations

import os
import hashlib
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from io import BytesIO
from typing import Any, Literal

import numpy as np
from PIL import Image, ImageCms, ImageOps

from . import models
from .common import (
    analyze,
    antialias_alpha_edges,
    decontaminate,
    defringe_light_bg,
    available_ram_gb,
    effective_ram_gb,
    blend_hair_detail,
    compute_drop_shadow_alpha,
    finalize_edges,
    frame_ecommerce_square,
    free_memory,
    refine_alpha_guided_strips,
    remove_background_text,
    remove_foreign_fringe,
    resize_f32,
    safe_step,
    score_result,
    upsample_rgb_strip,
)
from .engines import ENGINES, Engine, EngineOutput, EngineUnavailable
from .models import is_allocation_failure
from .stages import STAGE_BY_ID, STAGES, normalize_format
from .runtime import check_cancelled, checkpoint, has_cancel_check, timed, timed_request

Tier = Literal["quick", "balanced", "portrait", "pro", "ultra"]
ExportFormat = Literal["png", "png_flat", "jpg", "jpeg", "webp", "tiff", "mask"]

STRIP_ROWS = 1024
TIER_WORK_SIDE: dict[str, int] = {
    "quick": 1600,
    "balanced": 1280,
    "portrait": 1024,
    "pro": 1280,
    "ultra": 2048,
}
# A photo with no foreground subject (landscape, texture, aerial) produces a
# near-empty mask. Measured on a 10-image corpus: scenery kept 0.0-0.7% of the
# frame, while the smallest real subject (a honey jar) kept 13.8%. 2% sits in
# that gap with wide margin on both sides.
_MIN_SUBJECT_COVERAGE = 0.02
# Real subjects scored 1-2 connected pieces; scenery scored 15-57. score_result
# already flags >3 (>8 for groups) as not-ok, so 10 only catches true shredding.
_MAX_SUBJECT_FRAGMENTS = 10

NO_SUBJECT_WARNING = (
    "No clear subject was detected in this image. Background removal works best on photos "
    "with a distinct person, product, or object in the foreground."
)


def subject_quality_warning(coverage: float, fragment_count: int) -> str | None:
    """Warn when the cutout is empty or shredded, so a bad result explains itself."""
    if coverage < _MIN_SUBJECT_COVERAGE:
        return NO_SUBJECT_WARNING
    if fragment_count > _MAX_SUBJECT_FRAGMENTS:
        return (
            f"The subject came out in {fragment_count} separate pieces. This usually means the "
            "background is busy or low in contrast. A photo with clearer separation between "
            "subject and background will cut out better."
        )
    return None


_NEXT_TIER: dict[str, Tier] = {
    "quick": "balanced",
    "balanced": "pro",
    "portrait": "pro",
    "pro": "ultra",
}
# Downward ladder used when an engine cannot run here. Stepping down one stage
# keeps far more quality than dropping straight to the lightest model.
_PREV_TIER: dict[str, Tier] = {
    "ultra": "pro",
    "pro": "portrait",
    "portrait": "balanced",
    "balanced": "quick",
}
_LOCK = threading.Semaphore(1)       # one request at a time on small servers
_CACHE_TTL_S = 600.0
_CACHE_MAX_BYTES = 256 * 1024 * 1024
_CUTOUT_CACHE: OrderedDict[str, tuple[float, tuple[Any, ...], int]] = OrderedDict()
_CACHE_BYTES = 0
_CACHE_LOCK = threading.Lock()


def _cache_key(raw_bytes: bytes, tier: str, hair_detail: int, ram_bucket: int, max_out: int) -> str:
    digest = hashlib.sha256(raw_bytes)
    diag_flags = (
        os.getenv("BG_CLEANUP_DIAGNOSTICS", "0"),
        os.getenv("BG_DIAG_SKIP_DEFRINGE", "0"),
        os.getenv("BG_DIAG_SKIP_DECONTAMINATE", "0"),
        os.getenv("BG_DIAG_PATCH_NORM", ""),
    )
    digest.update(f"|{tier}|{hair_detail}|ram={ram_bucket}|max={max_out}|diag={diag_flags}".encode())
    return digest.hexdigest()


def _cache_get(key: str):
    global _CACHE_BYTES
    now = time.monotonic()
    with _CACHE_LOCK:
        for stale in [k for k, (expires, _, _) in _CUTOUT_CACHE.items() if expires <= now]:
            _, _, size = _CUTOUT_CACHE.pop(stale)
            _CACHE_BYTES -= size
        entry = _CUTOUT_CACHE.get(key)
        if entry is None:
            return None
        _CUTOUT_CACHE.move_to_end(key)
        return entry[1]


def _cache_put(key: str, state: tuple[Any, ...]) -> None:
    global _CACHE_BYTES
    size = 0
    for item in state:
        if isinstance(item, np.ndarray):
            size += item.nbytes
        elif isinstance(item, EngineOutput):
            size += item.rgb.nbytes + item.alpha.nbytes
    if size <= 0 or size > _CACHE_MAX_BYTES:
        return
    with _CACHE_LOCK:
        previous = _CUTOUT_CACHE.pop(key, None)
        if previous:
            _CACHE_BYTES -= previous[2]
        while _CUTOUT_CACHE and _CACHE_BYTES + size > _CACHE_MAX_BYTES:
            _, (_, _, evicted_size) = _CUTOUT_CACHE.popitem(last=False)
            _CACHE_BYTES -= evicted_size
        _CUTOUT_CACHE[key] = (time.monotonic() + _CACHE_TTL_S, state, size)
        _CACHE_BYTES += size


def _score_rank(s: dict[str, Any]) -> tuple[int, int, float, float, float, float]:
    return (
        1 if s["ok"] else 0,
        1 if s.get("natural_ok", True) else 0,
        -float(s.get("wall_share", 0.0)) - float(s.get("halo_black", 0.0)) - float(s.get("halo_white", 0.0)),
        -float(s["fragment_count"]),
        -float(s["fringe_score"]) - float(s["halo_score"]),
        -abs(1.0 - float(s["area_ratio"])),
    )

# Map your existing UI option labels / old model ids to tiers
UI_TO_TIER: dict[str, Tier] = {
    "Quick Draft (Fastest)": "quick",
    "Balanced Studio": "balanced",
    "Portrait & People": "portrait",
    "Pro Quality (Recommended)": "pro",
    "Ultra HD (8 GB+ RAM)": "ultra",
}


class EngineBusyError(RuntimeError):
    """Raised when another background removal job is holding the worker lock."""


def _acquire_worker_lock(timeout: float) -> None:
    """Acquire `_LOCK`, waiting cleanly and honouring cancellation checks for async jobs."""
    if not has_cancel_check():
        if not _LOCK.acquire(timeout=timeout):
            raise EngineBusyError(
                "Background removal service is busy with another image. Please retry in a few seconds."
            )
        return

    check_cancelled()
    if _LOCK.acquire(timeout=0.0):
        return

    checkpoint("Waiting for active cutout to finish")
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        check_cancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise EngineBusyError(
                "Background removal service is busy with another image. Please retry in a few seconds."
            )
        step = min(0.5, remaining)
        started_wait = time.monotonic()
        if _LOCK.acquire(timeout=step):
            return
        elapsed = time.monotonic() - started_wait
        if elapsed < step * 0.5:
            # Handle mocked locks returning False immediately without sleeping.
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))


@dataclass
class BgRemovalResult:
    image_bytes: bytes
    content_type: str
    width: int
    height: int
    model_used: str
    tier_requested: str
    tier_used: str
    quality_warning: str | None
    processing_ms: int
    log: list[str]
    score: dict[str, Any] | None = None
    timings: dict[str, float] | None = None
    device: str = "CPU"
    working_size: tuple[int, int] = (0, 0)
    debug_path: str | None = None

    @property
    def timing_header(self) -> str:
        return json.dumps(
            {
                "tier": f"{self.tier_requested}->{self.tier_used}",
                "device": self.device,
                "image": [self.width, self.height],
                "working": list(self.working_size),
                "stages": self.timings or {},
            },
            separators=(",", ":"),
        )


def _parse_hex(c: str) -> tuple[int, int, int]:
    c = c.strip().lstrip("#")
    try:
        return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    except Exception:
        return 255, 255, 255


def _max_output_side(ram_gb: float, stage_max_px: int = 6000) -> int:
    raw_env = os.getenv("BG_MAX_OUTPUT_SIDE")
    if raw_env is not None:
        try:
            cap = min(stage_max_px, max(64, int(raw_env)))
        except ValueError:
            cap = stage_max_px
    else:
        cap = stage_max_px
    return min(cap, 3600) if ram_gb < 3.0 else cap


def _run_with_captured_mask(engine: Engine, work_img: Image.Image) -> tuple[EngineOutput, np.ndarray | None]:
    """Run engine while capturing raw model mask(s) without altering engine module logic."""
    orig_segment = models.segment
    captured: list[np.ndarray] = []

    def tracking_segment(img: Image.Image, model: str, max_side: int) -> np.ndarray:
        mask = orig_segment(img, model, max_side)
        # Preview inference chooses whether to run the full person pass; only
        # engine-resolution masks participate in union and edge cleanup.
        if mask.shape == (work_img.height, work_img.width):
            captured.append(mask)
        return mask

    models.segment = tracking_segment
    try:
        out = engine.run(work_img)
    finally:
        models.segment = orig_segment

    if not captured:
        return out, None
    if len(captured) == 1:
        return out, captured[0]
    a, b = captured[0], captured[1]
    area_a, area_b = float((a > 0.5).mean()), float((b > 0.5).mean())
    if area_a > 0 and 0.3 * area_a <= area_b <= 3.0 * area_a:
        return out, np.maximum(a, b)
    return out, a


def _composite_strips_u8(
    img_u8: np.ndarray,
    alpha: np.ndarray,
    clean_rgb: np.ndarray,
    composite_bg: bool,
    bg_color: str,
    shadow_alpha: np.ndarray | None = None,
) -> np.ndarray:
    """Build final uint8 image in 1024-row strips using exact original RGB inside subject."""
    height, width, _ = img_u8.shape
    channels = 3 if composite_bg else 4
    out_u8 = np.empty((height, width, channels), dtype=np.uint8)
    bg = np.array(_parse_hex(bg_color), dtype=np.float32) / 255.0 if composite_bg else None

    for y0 in range(0, height, STRIP_ROWS):
        y1 = min(height, y0 + STRIP_ROWS)
        strip_orig_u8 = img_u8[y0:y1]
        fg_a = alpha[y0:y1]
        sh_a = shadow_alpha[y0:y1] if shadow_alpha is not None else None
        out_a = np.clip(fg_a + sh_a * (1.0 - fg_a), 0.0, 1.0) if sh_a is not None else fg_a
        edge = (fg_a > 0.01) & (fg_a < 0.97)

        if edge.any():
            clean_strip = upsample_rgb_strip(clean_rgb, width, height, y0, y1)
            orig_f32 = strip_orig_u8.astype(np.float32) / 255.0
            if composite_bg:
                # Flat solid-colour compositing: use colour-cleaned RGB across the full edge band (0.01 < alpha < 0.97)
                strip_rgb_f32: np.ndarray | None = np.where(edge[..., None], clean_strip, orig_f32)
            else:
                w_clean = np.where(edge, np.clip((0.97 - fg_a) / 0.15, 0.0, 1.0), 0.0).astype(np.float32)
                strip_rgb_f32 = (1.0 - w_clean[..., None]) * orig_f32 + w_clean[..., None] * clean_strip
        elif bg is not None or sh_a is not None:
            strip_rgb_f32 = strip_orig_u8.astype(np.float32) / 255.0
        else:
            strip_rgb_f32 = None

        if bg is not None and strip_rgb_f32 is not None:
            comp = strip_rgb_f32 * fg_a[..., None] + bg[None, None, :] * (1.0 - out_a[..., None])
            out_u8[y0:y1] = np.clip(np.rint(comp * 255.0), 0, 255).astype(np.uint8)
        else:
            if sh_a is not None and strip_rgb_f32 is not None:
                unprem = np.where(
                    out_a[..., None] > 1e-6,
                    strip_rgb_f32 * (fg_a / np.maximum(out_a, 1e-6))[..., None],
                    1.0,
                )
                rgb_u8 = np.clip(np.rint(unprem * 255.0), 0, 255).astype(np.uint8)
            elif strip_rgb_f32 is not None:
                rgb_u8 = np.clip(np.rint(strip_rgb_f32 * 255.0), 0, 255).astype(np.uint8)
            else:
                rgb_u8 = strip_orig_u8.copy()
            a8 = np.clip(np.rint(out_a * 255.0), 0, 255).astype(np.uint8)
            # Never fill transparent pixels with white (255), which causes white edge bleed on browser/canvas scalers.
            # Extend adjacent foreground edge RGB 3 px outward into alpha==0 and zero distant pixels.
            valid = a8 > 0
            for _ in range(3):
                if valid.all() or not valid.any():
                    break
                fill_val = valid.copy()
                fill_rgb = rgb_u8.copy()
                for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                    src_y = slice(max(0, -dy), rgb_u8.shape[0] - max(0, dy))
                    dst_y = slice(max(0, dy), rgb_u8.shape[0] - max(0, -dy))
                    src_x = slice(max(0, -dx), rgb_u8.shape[1] - max(0, dx))
                    dst_x = slice(max(0, dx), rgb_u8.shape[1] - max(0, -dx))
                    take = (~fill_val[dst_y, dst_x]) & valid[src_y, src_x]
                    if take.any():
                        sub = fill_rgb[dst_y, dst_x]
                        sub[take] = rgb_u8[src_y, src_x][take]
                        fill_val[dst_y, dst_x] |= take
                rgb_u8 = fill_rgb
                valid = fill_val
            rgb_u8[~valid] = 0
            out_u8[y0:y1, :, :3] = rgb_u8
            out_u8[y0:y1, :, 3] = a8

    return out_u8


@timed_request
def process_background_removal(
    raw_bytes: bytes,
    tier: Tier = "pro",
    export_format: ExportFormat = "png",
    bg_color: str = "#ffffff",
    feather: float = 0.0,
    smooth: float = 0.0,
    shift_edge: int = 0,
    hair_detail: int = 100,
    drop_shadow: bool = False,
    shadow_opacity: int = 25,
    shadow_blur: int = 30,
    shadow_offset_y: int = 12,
    ecommerce: bool = False,
    ecommerce_size: int = 2000,
    ecommerce_padding: int = 8,
    ecommerce_bg: str | None = None,
    keep_icc: bool = True,
    composite_bg: bool | None = None,
    progress_callback=None,
    cancel_check=None,
    lock_timeout: float = 20.0,
) -> BgRemovalResult:
    started = time.perf_counter()
    tier = UI_TO_TIER.get(tier, tier)  # accept UI labels too
    if tier not in ENGINES:
        raise ValueError(f"unknown tier {tier!r}; use one of {list(ENGINES)}")

    norm_fmt = normalize_format(export_format)
    stage_features = STAGE_BY_ID[tier]["features"]
    stage_max_px = int(stage_features["max_output_px"])
    if not stage_features["edge_sliders"]:
        feather = 0.0
        smooth = 0.0
        shift_edge = 0
    if not stage_features["hair_detail"]:
        hair_detail = 100
    if not stage_features["drop_shadow"]:
        drop_shadow = False
    if not stage_features["ecommerce_preset"]:
        ecommerce = False

    orig_pil = timed("decode", Image.open, BytesIO(raw_bytes))
    keep_output_icc = keep_icc and stage_features["keep_icc"]
    srgb_profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
    srgb_profile_bytes = srgb_profile.tobytes()
    input_profile_converted = True

    def decode_srgb() -> Image.Image:
        nonlocal input_profile_converted
        # exif_transpose and profileToProfile both return None only when asked
        # to work in place, which we never do. Narrow them anyway so the decode
        # has a single, total definition of "the oriented sRGB image".
        transposed = ImageOps.exif_transpose(orig_pil)
        oriented = orig_pil if transposed is None else transposed
        input_icc = orig_pil.info.get("icc_profile")
        if input_icc:
            try:
                source_profile = ImageCms.ImageCmsProfile(BytesIO(input_icc))
                converted = ImageCms.profileToProfile(
                    oriented, source_profile, srgb_profile, outputMode="RGB"
                )
                if converted is not None:
                    return converted
                input_profile_converted = False
            except (ImageCms.PyCMSError, OSError, ValueError):
                # Some files carry malformed or unsupported profiles; retain the
                # prior Pillow RGB decode behavior for those files.
                input_profile_converted = False
        return oriented.convert("RGB")

    img = timed("decode", decode_srgb)
    # Once pixels are normalized to sRGB, embed the matching profile rather
    # than copying a possibly non-sRGB source profile onto transformed pixels.
    icc_profile = srgb_profile_bytes if keep_output_icc and input_profile_converted else None
    warning = None
    used = tier
    _acquire_worker_lock(lock_timeout)
    try:
        ram = available_ram_gb()
        # Gate on effective RAM, report the real figure. On a host with a
        # pagefile a pipeline may exceed free RAM and merely page: every tier
        # completed in 16-26 s on a laptop with 0.53 GB free, so refusing Pro
        # there and dropping to Proof cost quality for nothing. Under a cgroup
        # limit the two are identical, because there the overshoot is a kill.
        gate_ram = effective_ram_gb(ram)
        max_out = _max_output_side(ram, stage_max_px=stage_max_px)
        if max(img.size) > max_out:
            timed("resize", img.thumbnail, (max_out, max_out), Image.Resampling.LANCZOS)
        width, height = img.size

        work_cache: dict[int, Image.Image] = {}

        def get_work_img(t_id: str) -> Image.Image:
            target_side = min(max(width, height), TIER_WORK_SIDE[t_id])
            if target_side >= max(width, height):
                return img
            if target_side not in work_cache:
                w_copy = img.copy()
                timed("resize", w_copy.thumbnail, (target_side, target_side), Image.Resampling.LANCZOS)
                work_cache[target_side] = w_copy
            return work_cache[target_side]

        def postprocess_work(e_out: EngineOutput, r_mask: np.ndarray | None, t_id: str) -> np.ndarray:
            rw = e_out.alpha
            if STAGE_BY_ID[t_id]["features"]["hair_detail"] and r_mask is not None:
                rw = blend_hair_detail(r_mask, rw, hair_detail)
            rw = safe_step(
                "remove_bg_text",
                rw,
                lambda a: remove_background_text(a, e_out.log, rgb=e_out.rgb),
                0.45,
                e_out.log,
            )
            # Clear small, soft foreground-colored scraps that segmentation can
            # mistake for subject. The cleanup protects solid regions and faces,
            # so hair and clothing cores remain intact.
            return safe_step(
                "remove_foreign_fringe",
                rw,
                lambda a: remove_foreign_fringe(e_out.rgb, a, r_mask, e_out.log),
                0.20,
                e_out.log,
            )

        key = _cache_key(raw_bytes, tier, hair_detail, int(ram), max_out)
        cache_state = timed("mask_cache_lookup", _cache_get, key)
        work_img = img
        if cache_state is not None:
            out_cached, raw_mask, refined_work, score, used, warning, work_side_used = cache_state
            out = EngineOutput(out_cached.rgb, out_cached.alpha, out_cached.model_used, list(out_cached.log))
            work_img = get_work_img(used)
            out.log.append("mask_cache: hit")
        else:
            out = None
            raw_mask = None
            work_side_used = max(width, height)
            degraded_from: str | None = None
            degraded_ram_gate: bool = False
            while out is None:
                engine = ENGINES[used]
                try:
                    engine.check_resources(gate_ram)
                    work_img = get_work_img(used)
                    work_side_used = max(work_img.size)
                    out, raw_mask = timed(f"engine:{used}", _run_with_captured_mask, engine, work_img)
                except Exception as exc:
                    if not isinstance(exc, (EngineUnavailable, MemoryError)) and not is_allocation_failure(exc):
                        raise
                    step_down = engine.fallback or _PREV_TIER.get(used)
                    if step_down is None:
                        raise
                    models.free(keep_primary=False)
                    free_memory()
                    if degraded_from is None:
                        # Record only the FIRST step: the user asked for this
                        # stage, and quoting an intermediate stage's gate in the
                        # message reads as a contradiction.
                        degraded_from = used
                        degraded_ram_gate = isinstance(exc, EngineUnavailable)
                    used = step_down

            if degraded_from is not None:
                asked = str(STAGE_BY_ID[degraded_from]["name"])
                got = str(STAGE_BY_ID[used]["name"])
                if degraded_ram_gate:
                    need = ENGINES[degraded_from].min_ram_gb
                    warning = (
                        f"{asked} needs about {need:.2f} GB of free memory but only "
                        f"{ram:.2f} GB was available, so {got} was used for this image. "
                        f"Close other apps and retry for {asked} quality."
                    )
                else:
                    warning = (
                        f"{asked} ran out of memory on this image, so {got} was used "
                        f"instead. Close other apps and retry for {asked} quality."
                    )

            refined_work = postprocess_work(out, raw_mask, used)
            out_rgb_work = resize_f32(out.rgb, work_img.size[::-1]) if out.rgb.shape[:2] != (work_img.height, work_img.width) else out.rgb
            first_mask = raw_mask if raw_mask is not None else out.alpha
            score = score_result(out_rgb_work, refined_work, first_mask, analyze(out_rgb_work, first_mask))
            if used in {"pro", "ultra"} and not score.get("natural_ok", True):
                retry_log: list[str] = []
                retry_rgb, retry_alpha = defringe_light_bg(
                    out_rgb_work, refined_work, analyze(out_rgb_work, first_mask), retry_log,
                    union_mask=first_mask, passes=2,
                )
                retry_rgb = decontaminate(retry_rgb, retry_alpha, log=retry_log)
                retry_score = score_result(retry_rgb, retry_alpha, first_mask, analyze(retry_rgb, first_mask))
                if _score_rank(retry_score) >= _score_rank(score):
                    out.rgb = retry_rgb
                    out.alpha = retry_alpha
                    out_rgb_work, refined_work, score = retry_rgb, retry_alpha, retry_score
                    out.log.extend(retry_log)
                    out.log.append("natural_retry: kept stronger edge cleanup")
                else:
                    out.log.append("natural_retry: kept original edge cleanup")
            out.log.append(f"score: {score}")

            if not score["ok"] and used in _NEXT_TIER:
                next_tier = _NEXT_TIER[used]
                next_engine = ENGINES[next_tier]
                try:
                    next_engine.check_resources(gate_ram)
                    retry_img = get_work_img(next_tier)
                    retry_out, retry_mask = timed(
                        f"engine:{next_tier}", _run_with_captured_mask, next_engine, retry_img
                    )
                    retry_refined = postprocess_work(retry_out, retry_mask, next_tier)
                    retry_rgb = (
                        resize_f32(retry_out.rgb, retry_img.size[::-1])
                        if retry_out.rgb.shape[:2] != (retry_img.height, retry_img.width)
                        else retry_out.rgb
                    )
                    retry_first = retry_mask if retry_mask is not None else retry_out.alpha
                    retry_score = score_result(
                        retry_rgb, retry_refined, retry_first, analyze(retry_rgb, retry_first)
                    )
                    retry_out.log.append(f"score: {retry_score}")
                    if _score_rank(retry_score) >= _score_rank(score):
                        prev_used = used
                        used = next_tier
                        out = retry_out
                        raw_mask = retry_mask
                        refined_work = retry_refined
                        work_side_used = max(retry_img.size)
                        out.log.append(f"retry: {prev_used}->{next_tier} kept {next_tier} ({score} -> {retry_score})")
                        score = retry_score
                    else:
                        out.log.append(f"retry: {used}->{next_tier} kept {used} ({score} >= {retry_score})")
                except Exception as exc:
                    if not isinstance(exc, (EngineUnavailable, MemoryError)) and not is_allocation_failure(exc):
                        raise
                    out.log.append(f"retry: {used}->{next_tier} skipped ({exc})")

            if not score["ok"]:
                out.log.append(
                    f"score_note: used={used} fragments={score['fragment_count']} "
                    f"fringe={score['fringe_score']:.2f} halo={score['halo_score']:.2f}"
                )

            coverage = float((refined_work > 0.5).mean())
            subject_warning = subject_quality_warning(coverage, int(score["fragment_count"]))
            if subject_warning is not None:
                out.log.append(f"subject_note: coverage={coverage:.4f} -> {subject_warning[:40]}...")
                # An absent subject explains the whole result, so it outranks a tier
                # downgrade note. Shredding only fills an otherwise empty slot.
                if subject_warning is NO_SUBJECT_WARNING or not warning:
                    warning = subject_warning

            _cache_put(key, (out, raw_mask, refined_work, score, used, warning, work_side_used))

        work_cache.clear()

        img_u8 = np.asarray(img, dtype=np.uint8)
        alpha_full = timed("full_resolution_upsample", resize_f32, refined_work, (width, height))
        scale_ratio = max(width, height) / float(max(1, work_side_used))
        gf_radius = max(2, min(5, round(2.5 * scale_ratio)))
        alpha_refined = timed(
            "guided_filter",
            refine_alpha_guided_strips,
            img_u8,
            alpha_full,
            radius=gf_radius,
            eps=5e-5,
            strip_rows=STRIP_ROWS,
        )
        # Reduce sub-pixel stair steps while preserving the solid subject and background.
        alpha_refined = antialias_alpha_edges(alpha_refined)
        alpha = finalize_edges(alpha_refined, feather, smooth, shift_edge)
        clean_rgb = out.rgb

        if ecommerce:
            img_u8, alpha, clean_rgb = frame_ecommerce_square(
                img_u8,
                alpha,
                clean_rgb,
                size=ecommerce_size,
                padding_percent=ecommerce_padding,
            )
            height, width = alpha.shape

        shadow_alpha = (
            compute_drop_shadow_alpha(
                alpha,
                opacity=shadow_opacity,
                blur=shadow_blur,
                offset_y=shadow_offset_y,
            )
            if drop_shadow
            else None
        )

        eff_bg_color = ecommerce_bg if (ecommerce and ecommerce_bg) else bg_color
        if norm_fmt == "mask":
            out_u8 = np.clip(np.rint(alpha * 255.0), 0, 255).astype(np.uint8)
            do_composite = False
        else:
            if norm_fmt == "png_flat":
                do_composite = True
            elif composite_bg is not None:
                do_composite = composite_bg
            elif norm_fmt == "jpg":
                do_composite = True
            elif ecommerce and eff_bg_color.lower() != "transparent":
                do_composite = True
            else:
                do_composite = False
            out_u8 = timed(
                "compositing",
                _composite_strips_u8,
                img_u8,
                alpha,
                clean_rgb,
                composite_bg=do_composite,
                bg_color=eff_bg_color,
                shadow_alpha=shadow_alpha,
            )
    finally:
        free_memory()
        _LOCK.release()

    buf = BytesIO()
    icc_kwargs = {"icc_profile": icc_profile} if icc_profile else {}
    encode_started = time.perf_counter()
    if norm_fmt == "mask":
        Image.fromarray(out_u8, "L").save(buf, "PNG", compress_level=1)
        ctype = "image/png"
    elif norm_fmt == "jpg":
        Image.fromarray(out_u8, "RGB").save(buf, "JPEG", quality=96, subsampling=0, optimize=True, **icc_kwargs)
        ctype = "image/jpeg"
    elif norm_fmt == "webp":
        mode = "RGB" if out_u8.shape[2] == 3 else "RGBA"
        Image.fromarray(out_u8, mode).save(buf, "WEBP", quality=95, **icc_kwargs)
        ctype = "image/webp"
    elif norm_fmt == "tiff":
        mode = "RGB" if out_u8.shape[2] == 3 else "RGBA"
        Image.fromarray(out_u8, mode).save(buf, "TIFF", compression="tiff_deflate", **icc_kwargs)
        ctype = "image/tiff"
    else:
        mode = "RGB" if out_u8.shape[2] == 3 else "RGBA"
        Image.fromarray(out_u8, mode).save(buf, "PNG", compress_level=1, **icc_kwargs)
        ctype = "image/png"

    ms = int((time.perf_counter() - started) * 1000)
    log = out.log
    debug_path = next(
        (entry.split("debug_dir:", 1)[1].strip() for entry in reversed(log) if entry.startswith("debug_dir:")),
        None,
    )
    from .runtime import add_timing
    add_timing("encode", time.perf_counter() - encode_started)
    return BgRemovalResult(
        buf.getvalue(), ctype, width, height, out.model_used, tier, used,
        warning, ms, log, score=score, working_size=work_img.size,
        debug_path=debug_path,
    )
