from __future__ import annotations

import numpy as np
from PIL import Image

from .. import models
from ..common import (analyze, apply_consensus, available_ram_gb, clean_hair_wall_pockets,
                      decontaminate, defringe_light_bg, keep_main_subject, refine_with_matting,
                      remove_foreign_fringe, remove_specks, resize_f32, restore_thick_regions, safe_step)
from .base import Engine, EngineOutput


class PortraitEngine(Engine):
    """People. High-detail general + person union + fast edge matting + light-wall hair cleanup."""

    tier = "portrait"
    label = "Portrait & People"
    min_ram_gb = 1.2

    def run(self, img: Image.Image) -> EngineOutput:
        log: list[str] = []
        rgb = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
        mask_a = models.segment(img, "isnet-general-use", 1024)
        used = "isnet-general-use"
        mask = mask_a
        mask_b: np.ndarray | None = None
        if available_ram_gb() >= 1.5:
            try:
                cand_b = models.segment(img, "u2net_human_seg", 768)
                area_a, area_b = float((mask_a > 0.5).mean()), float((cand_b > 0.5).mean())
                if area_a > 0 and area_b >= 0.02 and 0.15 * area_a <= area_b <= 2.5 * area_a:
                    mask = np.maximum(mask_a, cand_b)
                    mask_b = cand_b
                    used += "+u2net_human_seg"
                else:
                    log.append(f"portrait: skipped person union (areas A={area_a:.2f} B={area_b:.2f})")
            except Exception as exc:
                log.append(f"portrait: person union failed ({exc!r})")
        models.free()

        _, preview_size = (1.0, (min(640, rgb.shape[1]), min(640, rgb.shape[0])))
        rgb_preview = resize_f32(rgb, preview_size)
        mask_preview = resize_f32(mask, preview_size)
        stats = analyze(rgb_preview, mask_preview)
        log.append(f"analysis: {stats}")
        alpha = refine_with_matting(rgb, mask, work_side=512, tier=self.tier, log=log)
        alpha = safe_step("consensus", alpha, lambda a: apply_consensus(a, mask_a, mask_b, mask, log), 0.65, log)
        thick_safe = np.where((alpha > 0.35) | ((mask_b if mask_b is not None else mask) > 0.5), mask, mask_b if mask_b is not None else mask)
        alpha = restore_thick_regions(alpha, thick_safe, log)
        alpha = safe_step("remove_specks", alpha, lambda a: remove_specks(a, 0.02), 0.10, log)
        alpha = safe_step("keep_main_subject", alpha, lambda a: keep_main_subject(a, rgb, 0.05, log), 0.35, log)
        alpha = clean_hair_wall_pockets(rgb, alpha, log)
        rgb, alpha = defringe_light_bg(rgb, alpha, stats, log, union_mask=mask)   # skips itself when not needed
        alpha = safe_step("remove_foreign_fringe", alpha, lambda a: remove_foreign_fringe(rgb, a, thick_safe, log), 0.05, log)
        alpha = np.where(alpha < np.float32(0.02), np.float32(0.0), alpha).astype(np.float32)
        rgb = decontaminate(rgb, alpha)
        return EngineOutput(rgb, alpha, used, log)
