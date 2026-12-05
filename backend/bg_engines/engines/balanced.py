from __future__ import annotations

import numpy as np
from PIL import Image

from .. import models
from ..common import (available_ram_gb, clean_hair_wall_pockets, decontaminate, defringe_light_bg, keep_main_subject,
                      refine_with_matting, remove_foreign_fringe, remove_specks, safe_step)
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
        if available_ram_gb() >= 1.5:
            try:
                person_mask = models.segment(img, "u2net_human_seg", 640)
                if float((person_mask > 0.5).mean()) >= 0.02:
                    mask = np.maximum(mask, person_mask)
                    used += "+u2net_human_seg"
                else:
                    log.append("balanced: ignored empty person mask")
            except Exception as exc:
                log.append(f"balanced: person mask unavailable ({exc!r})")
        models.free()
        alpha = refine_with_matting(rgb, mask, work_side=512, tier=self.tier, log=log)
        alpha = safe_step("remove_specks", alpha, lambda a: remove_specks(a, 0.02), 0.10, log)
        alpha = safe_step("keep_main_subject", alpha, lambda a: keep_main_subject(a, rgb, 0.05, log), 0.35, log)
        alpha = clean_hair_wall_pockets(rgb, alpha, log)
        rgb, alpha = defringe_light_bg(rgb, alpha, None, log, union_mask=mask)
        alpha = safe_step("remove_foreign_fringe", alpha, lambda a: remove_foreign_fringe(rgb, a, mask, log), 0.05, log)
        alpha = np.where(alpha < np.float32(0.02), np.float32(0.0), alpha).astype(np.float32)
        rgb = decontaminate(rgb, alpha)
        return EngineOutput(rgb, alpha, used, log)
