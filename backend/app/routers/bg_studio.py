from fastapi import APIRouter

from bg_engines.stages import STAGES

router = APIRouter(prefix="/api/bg", tags=["Background Studio"])


@router.get("/stages")
async def list_bg_stages():
    """Return photographer-facing stage metadata for Background Remover."""
    return STAGES
