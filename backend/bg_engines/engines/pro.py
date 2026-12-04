from __future__ import annotations

import numpy as np
from PIL import Image

from .. import models
from ..common import (analyze, apply_consensus, available_ram_gb, decontaminate, defringe_light_bg,
                      keep_main_subject, refine_with_matting, remove_foreign_fringe, remove_specks,
                      restore_thick_regions, safe_step)
from .base import Engine, EngineOutput


class ProEngine(Engine):
    """Best all-round. TWO models (general + person) are merged so large details (white hat/dress)
    are never lost, then matting + consensus + guarded cleanup."""

    tier = "pro"
    label = "Pro Quality (Recommended)"
    min_ram_gb = 1.8
    primary_model = "isnet-general-use"
    max_model_side = 1536
    matting_side = 1600

    def build_union(
        self, img: Image.Image, log: list[str]
    ) -> tuple[np.ndarray, str, np.ndarray, np.ndarray | None]:
        a = models.segment(img, self.primary_model, self.max_model_side)
        models.free()
        used = self.primary_model
        union = a
        b_valid: np.ndarray | None = None
        if available_ram_gb() < 1.5:
            log.append("union: skipped person model (low RAM)")
            return union, used, a, None
        try:
            b = models.segment(img, "u2net_human_seg", 1024)
            models.free()
            area_a, area_b = float((a > 0.5).mean()), float((b > 0.5).mean())
            if area_a > 0 and 0.3 * area_a <= area_b <= 3.0 * area_a:
                union = np.maximum(a, b)
                used += "+u2net_human_seg"
                b_valid = b
            else:
                log.append(f"union: ignored person model (areas A={area_a:.2f} B={area_b:.2f})")
        except Exception as exc:
            log.append(f"union: person model failed ({exc!r})")
        return union, used, a, b_valid

    def run(self, img: Image.Image) -> EngineOutput:
        log: list[str] = []
        rgb = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
        union, used, mask_a, mask_b = self.build_union(img, log)
        stats = analyze(rgb, union)
        log.append(f"analysis: {stats}")
        alpha = refine_with_matting(rgb, union, work_side=self.matting_side)
        alpha = safe_step("consensus", alpha, lambda a: apply_consensus(a, mask_a, mask_b, union, log), 0.04, log)
        alpha = restore_thick_regions(alpha, union, log)           # hat / white dress safety net
        alpha = safe_step("remove_specks", alpha, lambda a: remove_specks(a, 0.02), 0.10, log)
        alpha = safe_step("keep_main_subject", alpha, lambda a: keep_main_subject(a, rgb, 0.10, log), 0.35, log)
        rgb, alpha = defringe_light_bg(rgb, alpha, stats, log)
        alpha = safe_step("remove_foreign_fringe", alpha, lambda a: remove_foreign_fringe(rgb, a, union, log), 0.05, log)
        rgb = decontaminate(rgb, alpha)
        return EngineOutput(rgb, alpha, used, log)
