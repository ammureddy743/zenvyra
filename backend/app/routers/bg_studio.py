from io import BytesIO
import logging

from fastapi import APIRouter, File, UploadFile
from fastapi.concurrency import run_in_threadpool
import numpy as np
from PIL import Image, ImageOps
from scipy import ndimage as ndi  # pyrefly: ignore[untyped-import]

from app.routers.deps import read_and_validate_bg_image
from bg_engines import _LOCK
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

        with _LOCK:
            try:
                out = ENGINES["quick"].run(thumb)
            finally:
                free_memory()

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
