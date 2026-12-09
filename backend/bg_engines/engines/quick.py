from __future__ import annotations

import numpy as np
from PIL import Image

from .. import models
from ..common import available_ram_gb, decontaminate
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
        # Add the person-specific mask when memory allows so the fastest tier still
        # keeps hair and face silhouettes that the general model can miss.
        if not low_ram:
            try:
                person_mask = models.segment(img, "u2net_human_seg", 512)
                if float((person_mask > 0.5).mean()) >= 0.02:
                    mask = np.maximum(mask, person_mask)
                    model_name += "+u2net_human_seg"
                else:
                    log.append("quick: ignored empty person mask")
            except Exception as exc:
                log.append(f"quick: person mask unavailable ({exc!r})")
        models.free()
        # Preserve every model-detected detail in the fast path; connected
        # component pruning can mistake small accessories or hair for specks.
        alpha = mask
        rgb = decontaminate(rgb, alpha, log=log)
        return EngineOutput(rgb, alpha, model_name, log)
