from io import BytesIO
import json
import logging

from fastapi import APIRouter, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
import numpy as np
from PIL import Image, ImageOps
from scipy import ndimage as ndi  # pyrefly: ignore[untyped-import]

from app.routers.deps import read_and_validate_bg_image
from bg_engines import EngineBusyError, _LOCK
from bg_engines.click_edit import click_remove
from bg_engines.common import free_memory
from bg_engines.engines import ENGINES
from bg_engines.stages import STAGES
from bg_engines.runtime import estimate_seconds
from app.services.memory_guard import is_low_ram_container, low_ram_503_response
from app.services.bg_jobs import (
    BgJobQueueFull,
    BgJobRateLimited,
    cancel_job,
    get_job,
    submit_job,
)
from app.services.credit_enforcement import (
    CreditAuthError,
    CreditLimitReached,
    CreditServiceUnavailable,
    credit_enforcement_configured,
    refund_credit,
    reserve_credit,
)

logger = logging.getLogger("zenvyra.api.bg_studio")
router = APIRouter(prefix="/api/bg", tags=["Background Studio"])


@router.get("/stages")
async def list_bg_stages():
    """Return photographer-facing stage metadata for Background Remover."""
    return STAGES


def _job_owner(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",", 1)[0].strip()
    return forwarded or (request.client.host if request.client else "unknown")


@router.post("/process")
async def create_bg_job(
    request: Request,
    authorization: str | None = Header(default=None),
    file: UploadFile = File(...),
    tier: str = Form("pro"),
    bg_color: str = Form("#ffffff"),
    feather: float = Form(0.0),
    smooth: float = Form(0.0),
    shift_edge: int = Form(0),
    hair_detail: int = Form(100),
    drop_shadow: bool = Form(False),
    shadow_opacity: int = Form(25),
    shadow_blur: int = Form(30),
    shadow_offset_y: int = Form(12),
    ecommerce: bool = Form(False),
    ecommerce_size: int = Form(2000),
    ecommerce_padding: int = Form(8),
    ecommerce_bg: str | None = Form(None),
    keep_icc: bool = Form(True),
):
    if tier not in {s["id"] for s in STAGES}:
        raise HTTPException(status_code=422, detail="Unsupported background-removal stage.")
    if tier in {"pro", "ultra"} and is_low_ram_container():
        return low_ram_503_response()
    raw = await read_and_validate_bg_image(file)
    try:
        with Image.open(BytesIO(raw)) as source:
            oriented = ImageOps.exif_transpose(source)
            width, height = oriented.size
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid image file.") from exc
    params = {
        "bg_color": bg_color,
        "feather": max(0.0, min(feather, 20.0)),
        "smooth": max(0.0, min(smooth, 10.0)),
        "shift_edge": max(-10, min(shift_edge, 10)),
        "hair_detail": max(0, min(hair_detail, 100)),
        "drop_shadow": drop_shadow,
        "shadow_opacity": max(0, min(shadow_opacity, 60)),
        "shadow_blur": max(10, min(shadow_blur, 60)),
        "shadow_offset_y": max(0, min(shadow_offset_y, 40)),
        "ecommerce": ecommerce,
        "ecommerce_size": max(1000, min(ecommerce_size, 4000)),
        "ecommerce_padding": max(0, min(ecommerce_padding, 20)),
        "ecommerce_bg": ecommerce_bg,
        "keep_icc": keep_icc,
        "export_format": "png",
    }
    credit_user_id: str | None = None
    remaining_credits: int | None = None
    if credit_enforcement_configured():
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise HTTPException(status_code=401, detail="Sign in to use background removal.")
        try:
            credit_user_id, remaining_credits = await run_in_threadpool(reserve_credit, token.strip())
        except CreditAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except CreditLimitReached as exc:
            raise HTTPException(status_code=402, detail=str(exc)) from exc
        except CreditServiceUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    try:
        job = submit_job(raw, tier, params, _job_owner(request), width, height, credit_user_id=credit_user_id)
    except BgJobRateLimited as exc:
        if credit_user_id:
            await run_in_threadpool(refund_credit, credit_user_id)
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except BgJobQueueFull as exc:
        if credit_user_id:
            await run_in_threadpool(refund_credit, credit_user_id)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception:
        if credit_user_id:
            await run_in_threadpool(refund_credit, credit_user_id)
        raise
    estimate, measured = estimate_seconds(tier, width * height)
    return {
        "job_id": job.id,
        "status": "queued",
        "estimated_seconds": round(estimate),
        "estimate_measured": measured,
        "credits_remaining": remaining_credits,
    }


@router.get("/jobs/{job_id}")
async def read_bg_job(job_id: str, request: Request):
    job, queue_position = get_job(job_id, _job_owner(request))
    if job is None:
        raise HTTPException(status_code=404, detail="Background-removal job not found.")
    return job.status_dict(queue_position)


@router.post("/jobs/{job_id}/cancel")
async def stop_bg_job(job_id: str, request: Request):
    job = cancel_job(job_id, _job_owner(request))
    if job is None:
        raise HTTPException(status_code=404, detail="Background-removal job not found.")
    job.cancel_event.set()
    return {"job_id": job_id, "cancel_requested": True}


@router.get("/jobs/{job_id}/result")
async def bg_job_result(
    job_id: str,
    request: Request,
    variant: str = Query("final", pattern="^(preview|final)$"),
):
    job, _ = get_job(job_id, _job_owner(request))
    if job is None:
        raise HTTPException(status_code=404, detail="Background-removal job not found.")
    result = job.preview if variant == "preview" else job.result
    if result is None:
        raise HTTPException(status_code=425, detail="Requested result is not ready.")
    headers = {
        "X-Timing": result.timing_header,
        "X-Tier-Used": result.tier_used,
        "X-Model-Used": result.model_used,
        "X-Original-Width": str(result.width),
        "X-Original-Height": str(result.height),
        "X-Processing-Ms": str(result.processing_ms),
        "Cache-Control": "no-store",
    }
    if result.quality_warning:
        headers["X-Quality-Warning"] = result.quality_warning
    if result.debug_path:
        headers["X-Debug-Path"] = result.debug_path
    return Response(result.image_bytes, media_type=result.content_type, headers=headers)


@router.get("/estimate")
async def estimate_bg_time(
    width: int = Query(..., ge=1),
    height: int = Query(..., ge=1),
    tier: str = Query("pro"),
):
    if tier not in {s["id"] for s in STAGES}:
        raise HTTPException(status_code=422, detail="Unsupported background-removal stage.")
    estimate, measured = estimate_seconds(tier, width * height)
    return {"estimated_seconds": round(estimate), "measured": measured}


def _suggest_stage_sync(raw_bytes: bytes) -> dict[str, str]:
    """Analyze a 512px thumbnail with the quick engine to recommend the best stage."""
    try:
        thumb = ImageOps.exif_transpose(Image.open(BytesIO(raw_bytes))).convert("RGB")
        thumb.thumbnail((512, 512), Image.Resampling.LANCZOS)

        if not _LOCK.acquire(timeout=0.5):
            return {"suggested_tier": "pro", "reason": "default studio quality"}
        try:
            out = ENGINES["quick"].run(thumb)
        finally:
            free_memory()
            _LOCK.release()

        alpha = out.alpha
        subj = alpha > 0.5
        subj_count = int(subj.sum())
        if subj_count > 0:
            ys, _ = np.where(subj)
            mid_y = (int(ys.min()) + int(ys.max())) * 0.5
            yy = np.arange(alpha.shape[0])[:, None]
            upper_subj = subj & (yy <= mid_y)

            ycbcr = np.asarray(thumb.convert("YCbCr"))
            cb = ycbcr[:, :, 1]
            cr = ycbcr[:, :, 2]
            skin = (cb >= 77) & (cb <= 127) & (cr >= 133) & (cr <= 173)
            if int((upper_subj & skin).sum()) > 0.03 * subj_count:
                return {"suggested_tier": "portrait", "reason": "face detected"}

            border = ndi.binary_dilation(subj, iterations=3) & ~ndi.binary_erosion(subj, iterations=3)
            border_count = int(border.sum())
            if border_count > 0:
                semi = (alpha >= 0.1) & (alpha <= 0.9)
                if int((semi & border).sum()) / float(border_count) > 0.08:
                    return {
                        "suggested_tier": "pro",
                        "reason": "fine edges: hair, fur, or glass",
                    }

        # Keep the recommended Studio tier as the default for clean silhouettes too.
        # Standard uses a lighter segmentation model and often loses fine boundaries.
        return {"suggested_tier": "pro", "reason": "recommended Studio quality"}
    except Exception as exc:
        logger.warning("Stage suggestion fallback to pro: %s", exc)
        return {"suggested_tier": "pro", "reason": "default studio quality"}


@router.post("/suggest")
async def suggest_bg_stage(file: UploadFile = File(...)):
    """Recommend Quick/Balanced/Portrait/Pro stage from a fast 512px preview analysis."""
    raw_bytes = await read_and_validate_bg_image(file)
    return await run_in_threadpool(_suggest_stage_sync, raw_bytes)


def _parse_click_target(
    raw_json: str | None,
) -> tuple[tuple[int, int] | None, tuple[int, int, int, int] | None]:
    if not raw_json:
        raise HTTPException(status_code=400, detail="Missing click-remove JSON coordinates.")
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON coordinates: {exc}") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Coordinates payload must be a JSON object.")

    if "rect" in data and data["rect"] is not None:
        rect = data["rect"]
        if not isinstance(rect, list) or len(rect) != 4:
            raise HTTPException(status_code=400, detail="rect must be [x0, y0, x1, y1].")
        try:
            x0, y0, x1, y1 = (round(float(v)) for v in rect)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="rect values must be numbers.") from exc
        return None, (x0, y0, x1, y1)

    if "x" in data and "y" in data:
        try:
            px = round(float(data["x"]))
            py = round(float(data["y"]))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="x and y must be numbers.") from exc
        return (px, py), None

    raise HTTPException(status_code=400, detail="Provide {x, y} or {rect: [x0, y0, x1, y1]}.")


def _click_remove_sync(
    orig_bytes: bytes,
    alpha_bytes: bytes,
    point: tuple[int, int] | None,
    rect: tuple[int, int, int, int] | None,
) -> tuple[bytes, bool, str | None]:
    orig = ImageOps.exif_transpose(Image.open(BytesIO(orig_bytes))).convert("RGB")
    orig_u8 = np.asarray(orig, dtype=np.uint8)

    alpha_pil = Image.open(BytesIO(alpha_bytes))
    if alpha_pil.mode == "L":
        alpha_l = alpha_pil
    elif "A" in alpha_pil.getbands():
        a_chan = alpha_pil.getchannel("A")
        alpha_l = a_chan if int(np.asarray(a_chan).min()) < 255 else alpha_pil.convert("L")
    else:
        alpha_l = alpha_pil.convert("L")

    if alpha_l.size != orig.size:
        alpha_l = alpha_l.resize(orig.size, Image.Resampling.BILINEAR)
    alpha_f32 = np.asarray(alpha_l, dtype=np.float32) / 255.0

    log: list[str] = []
    if not _LOCK.acquire(timeout=20.0):
        raise EngineBusyError(
            "Background removal service is busy with another image. Please retry in a few seconds."
        )
    try:
        new_alpha = click_remove(orig_u8, alpha_f32, point=point, rect=rect, log=log)
    finally:
        free_memory()
        _LOCK.release()

    rejected_msg = next((m for m in log if m.startswith("rejected:")), None)
    out_l = Image.fromarray(np.clip(np.rint(new_alpha * 255.0), 0, 255).astype(np.uint8), mode="L")
    buf = BytesIO()
    out_l.save(buf, format="PNG", compress_level=1)
    return buf.getvalue(), rejected_msg is not None, rejected_msg


@router.post("/click-remove")
async def click_remove_endpoint(
    file: UploadFile = File(...),
    alpha: UploadFile = File(...),
    selection: str | None = Form(None),
    payload: str | None = Form(None),
    target: str | None = Form(None),
    coords: str | None = Form(None),
):
    """Remove an attached unwanted object via GrabCut inside a local ROI and return updated 8-bit PNG alpha."""
    raw_json = next((v for v in (selection, payload, target, coords) if v is not None), None)
    point, rect = _parse_click_target(raw_json)
    orig_bytes = await read_and_validate_bg_image(file)
    alpha_bytes = await read_and_validate_bg_image(alpha)

    try:
        png_bytes, rejected, reason = await run_in_threadpool(
            _click_remove_sync, orig_bytes, alpha_bytes, point, rect
        )
    except EngineBusyError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Click remove failed: %s", exc)
        raise HTTPException(status_code=400, detail="Could not process click-remove request.") from exc

    headers = {
        "X-Click-Remove-Rejected": "true" if rejected else "false",
        "Cache-Control": "no-store",
    }
    if reason:
        headers["X-Click-Remove-Reason"] = reason[:200]
    return Response(content=png_bytes, media_type="image/png", headers=headers)
