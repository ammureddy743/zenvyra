from __future__ import annotations

import numpy as np
from PIL import Image

from .. import models
from ..common import (apply_consensus, available_ram_gb, clean_hair_wall_pockets,
                      decontaminate, defringe_light_bg, keep_main_subject,
                      consensus_safe_mask, refine_with_matting, restore_thick_regions, safe_step,
                      union_near_base_mask)
from .base import Engine, EngineOutput


class BalancedEngine(Engine):
    """Photos, pets, objects. Model + matting on the uncertain edge + background-object cleanup."""

    tier = "balanced"
    label = "Balanced Studio"
    min_ram_gb = 0.6

    def run(self, img: Image.Image) -> EngineOutput:
        log: list[str] = []
        rgb = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
        mask_a = models.segment(img, "isnet-general-use", 1024)
        mask = mask_a
        mask_b: np.ndarray | None = None
        used = "isnet-general-use"
        # Use a person mask only as a second opinion. A raw union can retain
        # nearby scenery; consensus below removes disagreements while restoring
        # solid hair, skin, and clothing details.
        # Measured need, not a guess: see models.can_run.
        if models.can_run("u2net_human_seg"):
            try:
                candidate = models.segment(img, "u2net_human_seg", 640)
                area_a = float((mask_a > 0.5).mean())
                area_b = float((candidate > 0.5).mean())
                if area_a > 0 and area_b >= 0.02 and 0.15 * area_a <= area_b <= 2.5 * area_a:
                    mask_b = candidate
                    mask = union_near_base_mask(mask_a, candidate)
                    used += "+u2net_human_seg"
                else:
                    log.append(f"balanced: skipped person mask (areas A={area_a:.2f} B={area_b:.2f})")
            except Exception as exc:
                log.append(f"balanced: person mask unavailable ({exc!r})")
        models.free()
        alpha = refine_with_matting(rgb, mask, work_side=512, tier=self.tier, log=log)
        pre_consensus = alpha
        alpha = safe_step(
            "consensus",
            alpha,
            lambda a: apply_consensus(a, mask_a, mask_b, mask, log, rgb=rgb),
            0.65,
            log,
        )
        thick_safe = consensus_safe_mask(pre_consensus, alpha, mask, mask_a, mask_b)
        alpha = restore_thick_regions(alpha, thick_safe, log)
        alpha = safe_step("keep_main_subject", alpha, lambda a: keep_main_subject(a, rgb, 0.05, log), 0.35, log)
        alpha = clean_hair_wall_pockets(rgb, alpha, log)
        rgb, alpha = defringe_light_bg(rgb, alpha, None, log, union_mask=mask)
        alpha = np.where(alpha < np.float32(0.02), np.float32(0.0), alpha).astype(np.float32)
        rgb = decontaminate(rgb, alpha, log=log)
        return EngineOutput(rgb, alpha, used, log)
