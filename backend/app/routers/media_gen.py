import logging

from fastapi import APIRouter, Form, Header, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool

from app.config import get_settings
from app.routers.deps import image_response_headers
from app.services.image_generator import (
    UpstreamImageServiceError,
    generate_image_from_prompt,
)
from app.services.background_generation_jobs import (
    BackgroundGenerationRateLimited,
    BackgroundGenerationQueueFull,
    get_background_job,
    submit_background_job,
)
from app.services.credit_enforcement import (
    CreditAuthError,
    CreditLimitReached,
    CreditServiceUnavailable,
    credit_enforcement_configured,
    refund_credit,
    reserve_credit,
)
from app.services.video_generator import MotionType, generate_video_from_prompt

logger = logging.getLogger("zenvyra.api.media_gen")
settings = get_settings()
router = APIRouter(prefix=settings.api_v1_prefix, tags=["Generative AI Media"])


def _background_job_owner(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",", 1)[0].strip()
    return forwarded or (request.client.host if request.client else "unknown")


@router.post("/generate-background", status_code=202)
async def create_background_generation_job(
    request: Request,
    authorization: str | None = Header(default=None),
    prompt: str = Form(...),
    style: str = Form("photorealistic"),
    width: int = Form(1024),
    height: int = Form(1024),
):
    clean = prompt.strip()
    if len(clean) < 2:
        raise HTTPException(status_code=400, detail="Please enter a prompt for the new background.")
    if len(clean) > 1000:
        raise HTTPException(status_code=400, detail="Prompt must be under 1000 characters.")
    if not (1 <= width <= 4096 and 1 <= height <= 4096):
        raise HTTPException(status_code=400, detail="Image dimensions must be between 1 and 4096 pixels.")

    credit_user_id: str | None = None
    remaining_credits: int | None = None
    if credit_enforcement_configured():
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise HTTPException(status_code=401, detail="Sign in to use background generation.")
        try:
            credit_user_id, remaining_credits = await run_in_threadpool(reserve_credit, token.strip())
        except CreditAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except CreditLimitReached as exc:
            raise HTTPException(status_code=402, detail=str(exc)) from exc
        except CreditServiceUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    try:
        job = submit_background_job(
            clean,
            style,
            width,
            height,
            _background_job_owner(request),
            credit_user_id=credit_user_id,
        )
    except BackgroundGenerationRateLimited as exc:
        if credit_user_id:
            await run_in_threadpool(refund_credit, credit_user_id)
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except BackgroundGenerationQueueFull as exc:
        if credit_user_id:
            await run_in_threadpool(refund_credit, credit_user_id)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception:
        if credit_user_id:
            await run_in_threadpool(refund_credit, credit_user_id)
        raise
    return {"job_id": job.id, "status": job.status, "credits_remaining": remaining_credits}


@router.get("/generate-background/jobs/{job_id}")
async def read_background_generation_job(job_id: str, request: Request):
    job, queue_position = get_background_job(job_id, _background_job_owner(request))
    if job is None:
        raise HTTPException(status_code=404, detail="Background generation job not found.")
    return job.status_dict(queue_position)


@router.get("/generate-background/jobs/{job_id}/result")
async def background_generation_job_result(job_id: str, request: Request):
    job, _ = get_background_job(job_id, _background_job_owner(request))
    if job is None:
        raise HTTPException(status_code=404, detail="Background generation job not found.")
    if job.status == "error":
        raise HTTPException(status_code=502, detail=job.error or "Background generation failed.")
    if job.result is None:
        raise HTTPException(status_code=425, detail="Generated background is not ready.")
    result = job.result
    return Response(
        content=result.image_bytes,
        media_type=result.content_type,
        headers=image_response_headers(result.width, result.height, result.processing_ms),
    )


@router.post("/generate-image")
async def generate_image(
    prompt: str = Form(...),
    style: str = Form("photorealistic"),
    width: int = Form(1024),
    height: int = Form(1024),
):
    clean = prompt.strip()
    if len(clean) < 2:
        raise HTTPException(status_code=400, detail="Please enter a prompt to generate an image.")
    if len(clean) > 1000:
        raise HTTPException(status_code=400, detail="Prompt must be under 1000 characters.")

    try:
        result = await generate_image_from_prompt(
            prompt=clean,
            style=style,
            width=width,
            height=height,
        )
    except UpstreamImageServiceError as exc:
        logger.warning("Image generation unavailable: %s", exc)
        raise HTTPException(
            status_code=502,
            detail="The image service is busy and did not return an image in time. "
                   "Please try again in a minute.",
        ) from exc
    except Exception as exc:
        logger.exception("Image generation failed: %s", exc)
        raise HTTPException(
            status_code=502,
            detail="Image generation service is busy or unavailable. Please try again.",
        ) from exc

    return Response(
        content=result.image_bytes,
        media_type=result.content_type,
        headers=image_response_headers(result.width, result.height, result.processing_ms),
    )


@router.post("/generate-video")
async def generate_video(
    prompt: str = Form(...),
    style: str = Form("photorealistic"),
    motion: MotionType = Form("zoom-in"),
    duration_sec: int = Form(3),
    width: int = Form(768),
    height: int = Form(432),
):
    clean = prompt.strip()
    if len(clean) < 2:
        raise HTTPException(status_code=400, detail="Please enter a prompt to generate a video.")
    if len(clean) > 1000:
        raise HTTPException(status_code=400, detail="Prompt must be under 1000 characters.")

    try:
        result = await generate_video_from_prompt(
            prompt=clean,
            style=style,
            motion=motion,
            duration_sec=duration_sec,
            width=width,
            height=height,
        )
    except Exception as exc:
        logger.exception("Video generation failed: %s", exc)
        raise HTTPException(
            status_code=502,
            detail="Video generation service is busy or unavailable. Please try again.",
        )

    return Response(
        content=result.video_bytes,
        media_type=result.content_type,
        headers=image_response_headers(
            result.width,
            result.height,
            result.processing_ms,
            extra={"X-Duration-Sec": str(result.duration_sec)},
        ),
    )
