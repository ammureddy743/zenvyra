from io import BytesIO
import json
import logging

from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
import numpy as np
from PIL import Image, ImageOps
from scipy import ndimage as ndi  # pyrefly: ignore[untyped-import]

from app.routers.deps import read_and_validate_bg_image
from bg_engines import _LOCK
from bg_engines.click_edit import click_remove
from bg_engines.common import free_memory
from bg_engines.engines import ENGINES
from bg_engines.stages import STAGES

logger = logging.getLogger("zenvyra.api.bg_studio")
router = APIRouter(prefix="/api/bg", tags=["Background Studio"])


@router.get("/stages")
async def list_bg_stages():
    """Return photographer-facing stage metadata for Background Remover."""
    return STAGES


def _suggest_stage_sync(raw_bytes: bytes) -> dict[str, str]:
    """Analyze a 512px thumbnail with the quick engine to recommend the best stage."""
    try:
        thumb = ImageOps.exif_transpose(Image.open(BytesIO(raw_bytes))).convert("RGB")
        thumb.thumbnail((512, 512), Image.Resampling.LANCZOS)

        if not _LOCK.acquire(timeout=5.0):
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

        return {"suggested_tier": "balanced", "reason": "clean subject silhouette"}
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
    with _LOCK:
        try:
            new_alpha = click_remove(orig_u8, alpha_f32, point=point, rect=rect, log=log)
        finally:
            free_memory()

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
