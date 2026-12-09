from __future__ import annotations

import numpy as np
from PIL import Image

from .. import models
from ..common import (clean_hair_wall_pockets, decontaminate,
                      defringe_light_bg, keep_main_subject, refine_with_matting, safe_step)
from .base import Engine, EngineOutput


class BalancedEngine(Engine):
    """Photos, pets, objects. Model + matting on the uncertain edge + background-object cleanup."""

    tier = "balanced"
    label = "Balanced Studio"
    min_ram_gb = 1.0

    def run(self, img: Image.Image) -> EngineOutput:
        log: list[str] = []
        rgb = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
        mask = models.segment(img, "isnet-general-use", 1024)
        used = "isnet-general-use"
        # Keep Standard on the general segmentation mask. Unioning a separate
        # person mask is recall-biased: it can reintroduce nearby background
        # (chairs, scenery, and floor) around otherwise clean subject edges.
        # Portrait/Studio remain available when human-specific detail matters.
        models.free()
        alpha = refine_with_matting(rgb, mask, work_side=512, tier=self.tier, log=log)
        alpha = safe_step("keep_main_subject", alpha, lambda a: keep_main_subject(a, rgb, 0.05, log), 0.35, log)
        alpha = clean_hair_wall_pockets(rgb, alpha, log)
        rgb, alpha = defringe_light_bg(rgb, alpha, None, log, union_mask=mask)
        alpha = np.where(alpha < np.float32(0.02), np.float32(0.0), alpha).astype(np.float32)
        rgb = decontaminate(rgb, alpha)
        return EngineOutput(rgb, alpha, used, log)
