from __future__ import annotations

import numpy as np
from PIL import Image

from .. import models
from ..common import (analyze, decontaminate, defringe_light_bg, keep_main_subject,
                      refine_with_matting, remove_foreign_fringe, remove_specks, safe_step)
from .base import Engine, EngineOutput


class PortraitEngine(Engine):
    """People. Person-trained model + matting + (adaptive) light-wall hair cleanup."""

    tier = "portrait"
    label = "Portrait & People"
    min_ram_gb = 1.2

    def run(self, img: Image.Image) -> EngineOutput:
        log: list[str] = []
        rgb = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
        mask = models.segment(img, "u2net_human_seg", 1024)
        models.free()
        _, preview_size = (1.0, (min(640, rgb.shape[1]), min(640, rgb.shape[0])))
        from ..common import resize_f32
        rgb_preview = resize_f32(rgb, preview_size)
        mask_preview = resize_f32(mask, preview_size)
        stats = analyze(rgb_preview, mask_preview)
        log.append(f"analysis: {stats}")
        alpha = refine_with_matting(rgb, mask, work_side=768, tier=self.tier, log=log)
        alpha = safe_step("remove_specks", alpha, lambda a: remove_specks(a, 0.02), 0.10, log)
        alpha = safe_step("keep_main_subject", alpha, lambda a: keep_main_subject(a, rgb, 0.10, log), 0.35, log)
        rgb, alpha = defringe_light_bg(rgb, alpha, stats, log)   # skips itself when not needed
        alpha = safe_step("remove_foreign_fringe", alpha, lambda a: remove_foreign_fringe(rgb, a, mask, log), 0.05, log)
        rgb = decontaminate(rgb, alpha)
        return EngineOutput(rgb, alpha, "u2net_human_seg", log)
