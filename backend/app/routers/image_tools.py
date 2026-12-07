import logging
from io import BytesIO
import re
from typing import Literal, cast

from fastapi import APIRouter, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from PIL import Image, ImageOps, UnidentifiedImageError

from bg_engines import EngineBusyError, ExportFormat, Tier, UI_TO_TIER, process_background_removal
from bg_engines.stages import (
    STAGE_BY_ID,
    lowest_stage_for_feature,
    lowest_stage_for_format,
    normalize_format,
)
from app.config import get_settings
from app.routers.deps import (
    image_response_headers,
    read_and_validate_bg_image,
    read_and_validate_image,
)
from app.services.memory_guard import (
    is_low_ram_container,
    log_heavy_end,
    log_heavy_start,
    low_ram_503_response,
)
from app.services.credit_enforcement import (
    CreditAuthError,
    CreditLimitReached,
    CreditServiceUnavailable,
    credit_enforcement_configured,
    refund_credit,
    reserve_credit,
)
from app.services.object_remover import process_object_removal
from app.services.passport_maker import PassportPreset, process_passport_photo
from app.services.photo_restorer import process_photo_restoration
from app.services.upscale_jobs import (
    UpscaleJobQueueFull,
    UpscaleJobRateLimited,
    cancel_upscale_job,
    get_upscale_job,
    submit_upscale_job,
)
from app.services.upscaler import UpscaleBusyError, UpscaleLimitError, process_upscale

logger = logging.getLogger("zenvyra.api.image_tools")
settings = get_settings()
router = APIRouter(prefix=settings.api_v1_prefix, tags=["Image Editing Tools"])

LEGACY_MODEL_TO_TIER: dict[str, Tier] = {
    "isnet-general-use": "pro",
    "u2net": "balanced",
    "u2net_human_seg": "portrait",
    "u2netp": "quick",
    "birefnet-general": "ultra",
    "birefnet-portrait": "ultra",
}

_TIER_LOOKUP: dict[str, Tier] = {
    "quick": "quick",
    "balanced": "balanced",
    "portrait": "portrait",
    "pro": "pro",
    "ultra": "ultra",
    **UI_TO_TIER,
    **LEGACY_MODEL_TO_TIER,
}


_BG_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_VALID_FORMATS = {"png", "png_flat", "jpg", "webp", "tiff", "mask"}


def _resolve_tier(tier: str | None, model: str | None) -> Tier:
    raw = (tier if tier is not None and tier.strip() else model)
    if raw is None or not raw.strip():
        default_key = settings.default_bg_model.strip()
        return _TIER_LOOKUP.get(default_key, "pro")
    resolved = _TIER_LOOKUP.get(raw.strip())
    if resolved is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Unsupported tier or model {raw!r}. "
                "Use quick, balanced, portrait, pro, or ultra."
            ),
        )
    return resolved


@router.post("/remove-background")
async def remove_background(
    authorization: str | None = Header(default=None),
    file: UploadFile = File(...),
    tier: str | None = Form(None),
    model: str | None = Form(None),
    export_format: str = Form("png"),
    bg_color: str = Form("#ffffff"),
    composite_bg: bool | None = Form(None),
    feather: float = Form(0.0),
    smooth: float = Form(0.0),
    shift_edge: int = Form(0),
    hair_detail: int | None = Form(None),
    drop_shadow: bool = Form(False),
    shadow_opacity: int = Form(25),
    shadow_blur: int = Form(30),
    shadow_offset_y: int = Form(12),
    ecommerce: bool = Form(False),
    ecommerce_size: int = Form(2000),
    ecommerce_padding: int = Form(8),
    ecommerce_bg: str | None = Form(None),
    keep_icc: bool = Form(True),
    batch_size: int = Form(1),
):
    resolved_tier = _resolve_tier(tier, model)
    stage = STAGE_BY_ID[resolved_tier]
    features = stage["features"]
    norm_fmt = normalize_format(export_format)

    if not _BG_HEX_RE.match(bg_color):
        raise HTTPException(
            status_code=400,
            detail="Invalid bg_color. Expected a 6-digit hex color like #ffffff.",
        )

    if norm_fmt not in _VALID_FORMATS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported export_format {export_format!r}. Use png, png_flat, jpeg, webp, tiff, or mask.",
        )

    if norm_fmt == "mask":
        if not features["mask_export"]:
            need = lowest_stage_for_feature("mask_export", resolved_tier)
            raise HTTPException(status_code=400, detail=f"Feature Mask export needs {need}.")
    elif norm_fmt == "png_flat":
        if not features["solid_bg"] or "png" not in features["formats"]:
            need = lowest_stage_for_feature("solid_bg", resolved_tier)
            raise HTTPException(status_code=400, detail=f"Feature Solid background PNG needs {need}.")
    elif norm_fmt not in features["formats"]:
        need = lowest_stage_for_format(norm_fmt, resolved_tier)
        raise HTTPException(
            status_code=400,
            detail=f"Feature {norm_fmt.upper()} export needs {need}.",
        )

    if not features["edge_sliders"]:
        feather = 0.0
        smooth = 0.0
        shift_edge = 0
    if hair_detail is not None and not features["hair_detail"]:
        need = lowest_stage_for_feature("hair_detail", resolved_tier)
        raise HTTPException(status_code=400, detail=f"Feature Hair detail needs {need}.")
    if drop_shadow and not features["drop_shadow"]:
        need = lowest_stage_for_feature("drop_shadow", resolved_tier)
        raise HTTPException(status_code=400, detail=f"Feature Drop shadow needs {need}.")
    if ecommerce and not features["ecommerce_preset"]:
        need = lowest_stage_for_feature("ecommerce_preset", resolved_tier)
        raise HTTPException(status_code=400, detail=f"Feature E-commerce preset needs {need}.")
    if batch_size > int(features["batch_max"]):
        raise HTTPException(
            status_code=400,
            detail=f"Batch size {batch_size} exceeds limit ({features['batch_max']}) for {stage['name']}.",
        )

    raw_bytes = await read_and_validate_bg_image(file)
    if resolved_tier in {"pro", "ultra"} and is_low_ram_container():
        return low_ram_503_response()
    engine_fmt = cast(ExportFormat, norm_fmt)
    log_heavy_start("remove-background", f"{len(raw_bytes)}B", resolved_tier)

    credit_user_id: str | None = None
    if credit_enforcement_configured():
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise HTTPException(status_code=401, detail="Sign in to use background removal.")
        try:
            credit_user_id, _ = await run_in_threadpool(reserve_credit, token.strip())
        except CreditAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except CreditLimitReached as exc:
            raise HTTPException(status_code=402, detail=str(exc)) from exc
        except CreditServiceUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    try:
        result = await run_in_threadpool(
            process_background_removal,
            raw_bytes=raw_bytes,
            tier=resolved_tier,
            export_format=engine_fmt,
            bg_color=bg_color,
            feather=max(0.0, min(feather, 20.0)),
            smooth=max(0.0, min(smooth, 10.0)),
            shift_edge=max(-10, min(shift_edge, 10)),
            hair_detail=100 if hair_detail is None else max(0, min(hair_detail, 100)),
            drop_shadow=drop_shadow,
            shadow_opacity=max(0, min(shadow_opacity, 60)),
            shadow_blur=max(10, min(shadow_blur, 60)),
            shadow_offset_y=max(0, min(shadow_offset_y, 40)),
            ecommerce=ecommerce,
            ecommerce_size=max(1000, min(ecommerce_size, 4000)),
            ecommerce_padding=max(0, min(ecommerce_padding, 20)),
            ecommerce_bg=ecommerce_bg,
            keep_icc=keep_icc,
            composite_bg=composite_bg,
        )
    except EngineBusyError as exc:
        if credit_user_id:
            await run_in_threadpool(refund_credit, credit_user_id)
        raise HTTPException(status_code=503, detail=str(exc))
    except UnidentifiedImageError:
        if credit_user_id:
            await run_in_threadpool(refund_credit, credit_user_id)
        raise HTTPException(
            status_code=400,
            detail="Could not read image. Please upload a valid JPG, PNG, or WebP file.",
        )
    except Exception as exc:
        if credit_user_id:
            await run_in_threadpool(refund_credit, credit_user_id)
        logger.exception("Background removal failed: %s", exc)
        raise HTTPException(
            status_code=500,
            detail="AI processing failed. Please try again or switch models.",
        )

    extra = {
        "X-Model-Used": result.model_used,
        "X-Tier-Used": result.tier_used,
        "X-Timing": result.timing_header,
    }
    if result.quality_warning:
        extra["X-Quality-Warning"] = result.quality_warning
    if result.debug_path:
        extra["X-Debug-Path"] = result.debug_path
    log_heavy_end("remove-background", 200, result.processing_ms)

    return Response(
        content=result.image_bytes,
        media_type=result.content_type,
        headers=image_response_headers(
            result.width, result.height, result.processing_ms, extra
        ),
    )


@router.post("/upscale")
async def upscale_image(
    file: UploadFile = File(...),
    scale: int = Form(2),
    sharpen: float = Form(0.3),
    denoise: float = Form(0.0),
    fidelity: float = Form(85.0),
    face_enhance: bool = Form(True),
    face_strength: float = Form(30.0),
    keep_grain: bool = Form(True),
    export_format: Literal["png", "jpeg"] = Form("png"),
):
    raw_bytes = await read_and_validate_image(file)
    safe_scale: Literal[2, 4] = 4 if scale == 4 else 2
    if is_low_ram_container():
        return low_ram_503_response()
    log_heavy_start("upscale", f"{len(raw_bytes)}B", f"{safe_scale}x")

    try:
        result = await run_in_threadpool(
            process_upscale,
            raw_bytes=raw_bytes,
            scale=safe_scale,
            sharpen=max(0.0, min(sharpen, 2.0)),
            denoise=max(0.0, min(denoise, 2.0)),
            fidelity=max(0.0, min(fidelity, 100.0)),
            face_enhance=face_enhance,
            face_strength=max(0.0, min(face_strength, 100.0)),
            keep_grain=keep_grain,
            export_format=export_format,
        )
    except UpscaleLimitError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except UpscaleBusyError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except UnidentifiedImageError:
        raise HTTPException(status_code=400, detail="Invalid image file.")
    except Exception as exc:
        logger.exception("Upscale failed: %s", exc)
        raise HTTPException(status_code=500, detail="Upscaling failed.")

    extra: dict[str, str] = {
        "X-Estimated-Noise": f"{result.estimated_noise:.5f}",
        "X-Faces-Detected": str(result.faces_detected),
    }
    if result.denoise_hint:
        extra["X-Denoise-Hint"] = result.denoise_hint
    if result.quality_warning:
        extra["X-Quality-Warning"] = result.quality_warning
    log_heavy_end("upscale", 200, result.processing_ms)

    return Response(
        content=result.image_bytes,
        media_type=result.content_type,
        headers=image_response_headers(
            result.width, result.height, result.processing_ms, extra
        ),
    )


def _upscale_job_owner(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",", 1)[0].strip()
    return forwarded or (request.client.host if request.client else "unknown")


@router.post("/upscale/process")
async def create_upscale_job(
    request: Request,
    file: UploadFile = File(...),
    scale: int = Form(2),
    sharpen: float = Form(0.3),
    denoise: float = Form(0.0),
    fidelity: float = Form(85.0),
    face_enhance: bool = Form(True),
    face_strength: float = Form(30.0),
    keep_grain: bool = Form(True),
    export_format: Literal["png", "jpeg"] = Form("png"),
):
    raw_bytes = await read_and_validate_image(file)
    safe_scale: Literal[2, 4] = 4 if scale == 4 else 2
    if is_low_ram_container():
        return low_ram_503_response()
    try:
        with Image.open(BytesIO(raw_bytes)) as src:
            oriented = ImageOps.exif_transpose(src)
            in_w, in_h = oriented.size
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid image file.") from exc

    target_w = in_w * safe_scale
    target_h = in_h * safe_scale
    requested_pixels = target_w * target_h
    max_pixels = get_settings().bg_upscale_max_pixels
    if requested_pixels > max_pixels:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Output size ({target_w}×{target_h}, {requested_pixels / 1_000_000:.1f} MP) "
                f"exceeds the {max_pixels / 1_000_000:.0f} MP limit. "
                "Please choose 2× scale or upload a smaller photo."
            ),
        )

    params = {
        "scale": safe_scale,
        "sharpen": max(0.0, min(sharpen, 2.0)),
        "denoise": max(0.0, min(denoise, 2.0)),
        "fidelity": max(0.0, min(fidelity, 100.0)),
        "face_enhance": face_enhance,
        "face_strength": max(0.0, min(face_strength, 100.0)),
        "keep_grain": keep_grain,
        "export_format": export_format,
    }
    try:
        job = submit_upscale_job(raw_bytes, params, _upscale_job_owner(request), in_w, in_h)
    except UpscaleJobRateLimited as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except UpscaleJobQueueFull as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"job_id": job.id, "status": "queued"}


@router.get("/upscale/jobs/{job_id}")
async def read_upscale_job(job_id: str, request: Request):
    job, queue_position = get_upscale_job(job_id, _upscale_job_owner(request))
    if job is None:
        raise HTTPException(status_code=404, detail="Upscale job not found.")
    return job.status_dict(queue_position)


@router.post("/upscale/jobs/{job_id}/cancel")
async def stop_upscale_job(job_id: str, request: Request):
    job = cancel_upscale_job(job_id, _upscale_job_owner(request))
    if job is None:
        raise HTTPException(status_code=404, detail="Upscale job not found.")
    return {"job_id": job_id, "cancel_requested": True}


@router.get("/upscale/jobs/{job_id}/result")
async def upscale_job_result(job_id: str, request: Request):
    job, _ = get_upscale_job(job_id, _upscale_job_owner(request))
    if job is None:
        raise HTTPException(status_code=404, detail="Upscale job not found.")
    result = job.result
    if result is None:
        raise HTTPException(status_code=425, detail="Requested upscale result is not ready.")

    extra: dict[str, str] = {
        "X-Estimated-Noise": f"{result.estimated_noise:.5f}",
        "X-Faces-Detected": str(result.faces_detected),
    }
    if result.denoise_hint:
        extra["X-Denoise-Hint"] = result.denoise_hint
    if result.quality_warning:
        extra["X-Quality-Warning"] = result.quality_warning

    return Response(
        content=result.image_bytes,
        media_type=result.content_type,
        headers=image_response_headers(
            result.width, result.height, result.processing_ms, extra
        ),
    )


@router.post("/remove-object")
async def remove_object(
    file: UploadFile = File(...),
    mask: UploadFile = File(...),
    export_format: Literal["png", "jpeg"] = Form("png"),
):
    raw_bytes = await read_and_validate_image(file)
    mask_bytes = await mask.read()
    if not mask_bytes:
        raise HTTPException(status_code=400, detail="Mask image is required.")
    log_heavy_start("remove-object", f"{len(raw_bytes)}B", export_format)

    try:
        result = await run_in_threadpool(
            process_object_removal,
            raw_bytes=raw_bytes,
            mask_bytes=mask_bytes,
            export_format=export_format,
        )
    except UnidentifiedImageError:
        raise HTTPException(status_code=400, detail="Invalid image or mask file.")
    except Exception as exc:
        logger.exception("Object removal failed: %s", exc)
        raise HTTPException(status_code=500, detail="Object removal failed.")

    log_heavy_end("remove-object", 200, result.processing_ms)
    return Response(
        content=result.image_bytes,
        media_type=result.content_type,
        headers=image_response_headers(result.width, result.height, result.processing_ms),
    )


@router.post("/restore-photo")
async def restore_photo(
    file: UploadFile = File(...),
    enhance_details: bool = Form(True),
    colorize: bool = Form(False),
    denoise_strength: float = Form(1.0),
    export_format: Literal["png", "jpeg"] = Form("png"),
):
    raw_bytes = await read_and_validate_image(file)
    log_heavy_start("restore-photo", f"{len(raw_bytes)}B", f"colorize={colorize}")

    try:
        result = await run_in_threadpool(
            process_photo_restoration,
            raw_bytes=raw_bytes,
            enhance_details=enhance_details,
            colorize=colorize,
            denoise_strength=max(0.0, min(denoise_strength, 2.0)),
            export_format=export_format,
        )
    except UnidentifiedImageError:
        raise HTTPException(status_code=400, detail="Invalid image file.")
    except Exception as exc:
        logger.exception("Photo restoration failed: %s", exc)
        raise HTTPException(status_code=500, detail="Photo restoration failed.")

    log_heavy_end("restore-photo", 200, result.processing_ms)
    return Response(
        content=result.image_bytes,
        media_type=result.content_type,
        headers=image_response_headers(result.width, result.height, result.processing_ms),
    )


@router.post("/passport-photo")
async def passport_photo(
    file: UploadFile = File(...),
    preset: PassportPreset = Form("us-2x2"),
    bg_color: str = Form("#ffffff"),
    printable_sheet: bool = Form(False),
    export_format: Literal["png", "jpeg"] = Form("png"),
):
    raw_bytes = await read_and_validate_image(file)
    log_heavy_start("passport-photo", f"{len(raw_bytes)}B", preset)

    try:
        result = await run_in_threadpool(
            process_passport_photo,
            raw_bytes=raw_bytes,
            preset=preset,
            bg_color=bg_color,
            printable_sheet=printable_sheet,
            export_format=export_format,
        )
    except UnidentifiedImageError:
        raise HTTPException(status_code=400, detail="Invalid image file.")
    except Exception as exc:
        logger.exception("Passport photo failed: %s", exc)
        raise HTTPException(status_code=500, detail="Passport photo creation failed.")

    log_heavy_end("passport-photo", 200, result.processing_ms)
    return Response(
        content=result.image_bytes,
        media_type=result.content_type,
        headers=image_response_headers(result.width, result.height, result.processing_ms),
    )
