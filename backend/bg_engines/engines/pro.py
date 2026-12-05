from __future__ import annotations

import numpy as np
import cv2
from PIL import Image

from .. import models
from ..common import (analyze, apply_consensus, available_ram_gb, clean_hair_wall_pockets,
                      decontaminate, defringe_light_bg, keep_main_subject, refine_with_matting,
                      remove_foreign_fringe, remove_specks, restore_thick_regions, safe_step)
from .base import Engine, EngineOutput
from ..runtime import timed


def _preview_has_face(preview: Image.Image, person_mask: np.ndarray) -> bool:
    """Cheap 512px face signal using Haar when present and a skin-region fallback."""
    rgb = np.asarray(preview.convert("RGB"), dtype=np.uint8)
    try:
        cascade_type = getattr(cv2, "CascadeClassifier", None)
        cascade_path = getattr(getattr(cv2, "data", None), "haarcascades", "")
        if cascade_type is not None and cascade_path:
            detector = cascade_type(cascade_path + "haarcascade_frontalface_default.xml")
            faces = detector.detectMultiScale(
                cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY),
                scaleFactor=1.15,
                minNeighbors=4,
                minSize=(18, 18),
            )
            if len(faces) > 0:
                return True
    except Exception:
        pass

    ycbcr = np.asarray(Image.fromarray(rgb, mode="RGB").convert("YCbCr"))
    cb, cr = ycbcr[:, :, 1], ycbcr[:, :, 2]
    skin = (cb >= 77) & (cb <= 127) & (cr >= 133) & (cr <= 173)
    subject = person_mask > 0.5
    ys = np.where(subject)[0]
    if ys.size == 0:
        return False
    upper = subject & (np.arange(subject.shape[0])[:, None] <= int(ys.min() + 0.45 * (ys.max() - ys.min())))
    return int((skin & upper).sum()) >= max(24, int(subject.sum() * 0.015))


class ProEngine(Engine):
    """Best all-round. TWO models (general + person) are merged so large details (white hat/dress)
    are never lost, then matting + consensus + guarded cleanup."""

    tier = "pro"
    label = "Pro Quality (Recommended)"
    min_ram_gb = 1.8
    primary_model = "isnet-general-use"
    max_model_side = 1280
    matting_side = 640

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
            preview = img.copy()
            preview.thumbnail((512, 512), Image.Resampling.LANCZOS)
            b_preview = models.segment(preview, "u2net_human_seg", 512)
            a_preview = np.asarray(
                Image.fromarray(a.astype(np.float32), mode="F").resize(
                    preview.size, Image.Resampling.BICUBIC
                ),
                dtype=np.float32,
            )
            area_a_preview = float((a_preview > 0.5).mean())
            area_b_preview = float((b_preview > 0.5).mean())
            face_found = _preview_has_face(preview, b_preview)

            run_full_person = face_found or (
                area_b_preview > 0 and area_a_preview < 0.60 * area_b_preview
            )
            if not run_full_person:
                models.free()
                log.append("union: skipped full person model (preview found no face and masks agree)")
                return union, used, a, None

            b = models.segment(img, "u2net_human_seg", 1024)
            models.free()
            area_a, area_b = float((a > 0.5).mean()), float((b > 0.5).mean())
            if area_a > 0 and area_b >= 0.02 and 0.15 * area_a <= area_b <= 3.0 * area_a:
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
        union, used, mask_a, mask_b = timed("union", self.build_union, img, log)
        from ..common import resize_f32
        _, preview_size = (1.0, (min(640, rgb.shape[1]), min(640, rgb.shape[0])))
        stats = analyze(resize_f32(rgb, preview_size), resize_f32(union, preview_size))
        log.append(f"analysis: {stats}")
        alpha = refine_with_matting(rgb, union, work_side=self.matting_side, tier=self.tier, log=log)
        alpha = safe_step("consensus", alpha, lambda a: apply_consensus(a, mask_a, mask_b, union, log), 0.65, log)
        thick_safe = np.where((alpha > 0.35) | ((mask_b if mask_b is not None else union) > 0.5), union, mask_b if mask_b is not None else union)
        alpha = restore_thick_regions(alpha, thick_safe, log)     # hat / white dress safety net without restoring BG props
        alpha = safe_step("remove_specks", alpha, lambda a: remove_specks(a, 0.02), 0.10, log)
        alpha = safe_step("keep_main_subject", alpha, lambda a: keep_main_subject(a, rgb, 0.05, log), 0.35, log)
        alpha = clean_hair_wall_pockets(rgb, alpha, log)
        rgb, alpha = defringe_light_bg(rgb, alpha, stats, log, union_mask=union)
        alpha = safe_step("remove_foreign_fringe", alpha, lambda a: remove_foreign_fringe(rgb, a, thick_safe, log), 0.05, log)
        alpha = np.where(alpha < np.float32(0.02), np.float32(0.0), alpha).astype(np.float32)
        rgb = decontaminate(rgb, alpha)
        return EngineOutput(rgb, alpha, used, log)
