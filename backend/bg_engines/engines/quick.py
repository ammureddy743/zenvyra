from __future__ import annotations

import numpy as np
from PIL import Image

from .. import models
from ..common import analyze, decontaminate, remove_specks, safe_step
from .base import Engine, EngineOutput


class QuickEngine(Engine):
    """Fastest. One light model + colour cleanup. For plain backgrounds and simple objects."""

    tier = "quick"
    label = "Quick Draft (Fastest)"
    min_ram_gb = 0.7

    def run(self, img: Image.Image) -> EngineOutput:
        log: list[str] = []
        rgb = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
        mask = models.segment(img, "isnet-general-use", 1024)
        models.free()
        alpha = safe_step("remove_specks", mask, lambda a: remove_specks(a, 0.02), 0.10, log)
        rgb = decontaminate(rgb, alpha)
        return EngineOutput(rgb, alpha, "isnet-general-use", log)
