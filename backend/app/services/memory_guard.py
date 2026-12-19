"""Container memory-limit inspection, low-RAM 503 guards, and heavy-request logging."""
from __future__ import annotations

import logging
import os

from fastapi.responses import JSONResponse

from bg_engines.common import available_ram_gb

logger = logging.getLogger("zenvyra.memory")

LOW_RAM_LIMIT_GB = 2.0
LOW_RAM_STAGE_ERROR = (
    "This server is too small for this stage. Use a lighter stage or enable the GPU provider."
)


def container_ram_limit_gb() -> float | None:
    """Return cgroup memory limit in GiB, or None when running without a container cap."""
    env_mb = os.getenv("CONTAINER_MEMORY_LIMIT_MB")
    if env_mb is not None:
        try:
            mb = float(env_mb.strip())
            if mb > 0:
                return mb / 1024.0
        except ValueError:
            pass

    for path in (
        "/sys/fs/cgroup/memory.max",
        "/sys/fs/cgroup/memory/memory.limit_in_bytes",
    ):
        try:
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8") as fh:
                raw = fh.read().strip()
            if raw.isdigit():
                val = int(raw)
                if 0 < val < (1 << 50):
                    return val / float(1024 ** 3)
        except Exception:
            continue
    return None


def is_low_ram_container(min_gb: float = LOW_RAM_LIMIT_GB) -> bool:
    """True when running inside a container whose memory limit is under `min_gb`."""
    limit = container_ram_limit_gb()
    return limit is not None and limit < min_gb


def low_ram_503_response() -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"error": LOW_RAM_STAGE_ERROR, "detail": LOW_RAM_STAGE_ERROR},
    )


def user_facing_engine_error(exc: Exception, tool: str = "Background removal") -> str:
    """Translate an engine exception into something a user can act on.

    Raw ONNX Runtime text leaks internal build paths and graph node names and
    tells the user nothing, so it is logged rather than displayed.
    """
    from bg_engines.models import is_allocation_failure

    if is_allocation_failure(exc):
        return (
            "This photo needed more memory than the server has free. "
            "Close other heavy apps and retry, pick a lighter stage "
            "(Proof or Standard), or upload a smaller version of the photo."
        )
    return f"{tool} failed. Please retry, or try a lighter stage."


def log_heavy_start(tool: str, size: str, stage: str) -> None:
    logger.info(
        "HEAVY_START tool=%s size=%s stage=%s free_ram_gb=%.2f",
        tool,
        size,
        stage,
        available_ram_gb(),
    )


def log_heavy_end(tool: str, status: int | str, ms: int) -> None:
    logger.info(
        "HEAVY_END tool=%s status=%s ms=%d free_ram_gb=%.2f",
        tool,
        status,
        ms,
        available_ram_gb(),
    )
