from __future__ import annotations

import logging

import numpy as np
from PIL import Image

from .. import models
from ..common import (analyze, apply_consensus, available_ram_gb, clean_hair_wall_pockets,
                      decontaminate, defringe_light_bg, keep_main_subject,
                      consensus_safe_mask, refine_with_matting, restore_thick_regions, safe_step,
                      union_near_base_mask)
from .base import Engine, EngineOutput
from ..runtime import timed

_logger = logging.getLogger("zenvyra.bg.pro")


class ProEngine(Engine):
    """Best all-round. Merge general and person masks, refine edges, and preserve foreground details."""

    tier = "pro"
    label = "Pro Quality (Recommended)"
    # Gate the PIPELINE, not the model: models.affordable_model() now picks a
    # backbone that fits, so Pro's matting/consensus/defringe chain can still
    # run on a small machine instead of collapsing to the quick engine.
    min_ram_gb = 0.8
    primary_model = "birefnet-general"
    max_model_side = 1280
    matting_side = 640

    def build_union(
        self, img: Image.Image, log: list[str]
    ) -> tuple[np.ndarray, str, np.ndarray, np.ndarray | None]:
        models.clear_segment_trace()
        a = models.segment(img, self.primary_model, self.max_model_side)
        actual_primary = models.last_segment_model(self.primary_model)
        models.free()
        used = actual_primary
        union = a
        b_valid: np.ndarray | None = None
        # Measured need, not a guess: see models.can_run. The comment below has
        # always said "always include the person model when resources allow";
        # a 1.5 GB threshold against a 708 MB model meant it rarely did.
        if not models.can_run("u2net_human_seg"):
            log.append("union: skipped person model (low RAM)")
            return union, used, a, None
        try:
            # Always include the person model when resources allow. Face detectors and
            # low-resolution mask agreement can miss hair, profile faces, and fine
            # person details, so they must not decide whether the detail mask runs.
            models.clear_segment_trace()
            b = models.segment(img, "u2net_human_seg", 768)
            actual_person = models.last_segment_model("u2net_human_seg")
            models.free()
            area_a, area_b = float((a > 0.5).mean()), float((b > 0.5).mean())
            if area_a > 0 and area_b >= 0.02 and 0.15 * area_a <= area_b <= 3.0 * area_a:
                union = union_near_base_mask(a, b)
                used += f"+{actual_person}"
                b_valid = b
            else:
                log.append(f"union: ignored person model (areas A={area_a:.2f} B={area_b:.2f})")
        except Exception as exc:
            log.append(f"union: person model failed ({exc!r})")
        return union, used, a, b_valid

    def run(self, img: Image.Image) -> EngineOutput:
        log: list[str] = []
        rgb = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
        union, used, mask_a, mask_b = timed("union", self.build_union, img, log)
        log.append(f"model_used: {used}")
        _logger.info("Background-removal model(s) used: %s", used)
        from ..common import resize_f32
        _, preview_size = (1.0, (min(640, rgb.shape[1]), min(640, rgb.shape[0])))
        stats = analyze(resize_f32(rgb, preview_size), resize_f32(union, preview_size))
        log.append(f"analysis: {stats}")
        alpha = refine_with_matting(rgb, union, work_side=self.matting_side, tier=self.tier, log=log)
        pre_consensus = alpha
        alpha = safe_step(
            "consensus",
            alpha,
            lambda a: apply_consensus(a, mask_a, mask_b, union, log, rgb=rgb),
            0.65,
            log,
        )
        thick_safe = consensus_safe_mask(pre_consensus, alpha, union, mask_a, mask_b)
        alpha = restore_thick_regions(alpha, thick_safe, log)     # preserve clothing and other solid foreground details
        # Remove detached background regions while retaining details connected
        # to the main subject and a soft guard around its silhouette.
        alpha = safe_step("keep_main_subject", alpha, lambda a: keep_main_subject(a, rgb, 0.05, log), 0.35, log)
        alpha = clean_hair_wall_pockets(rgb, alpha, log)
        rgb, alpha = defringe_light_bg(rgb, alpha, stats, log, union_mask=union)
        alpha = np.where(alpha < np.float32(0.02), np.float32(0.0), alpha).astype(np.float32)
        rgb = decontaminate(rgb, alpha, log=log)
        return EngineOutput(rgb, alpha, used, log)
