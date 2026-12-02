from __future__ import annotations

import numpy as np
from PIL import Image

from .. import models
from ..common import available_ram_gb, decontaminate, remove_specks, safe_step
from .base import Engine, EngineOutput


class QuickEngine(Engine):
    """Fastest. One light model + colour cleanup. For plain backgrounds and simple objects."""

    tier = "quick"
    label = "Quick Draft (Fastest)"
    min_ram_gb = 0.0

    def run(self, img: Image.Image) -> EngineOutput:
        log: list[str] = []
        rgb = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
        # On 512 MB containers, use lightweight pre-cached u2netp at <=960px to avoid OOM.
        low_ram = available_ram_gb() < 0.75
        model_name = "u2netp" if low_ram else "isnet-general-use"
        max_side = 960 if low_ram else 1024
        mask = models.segment(img, model_name, max_side)
        models.free()
        alpha = safe_step("remove_specks", mask, lambda a: remove_specks(a, 0.02), 0.10, log)
        rgb = decontaminate(rgb, alpha)
        return EngineOutput(rgb, alpha, model_name, log)
