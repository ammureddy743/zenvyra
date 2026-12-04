from __future__ import annotations

import numpy as np
from PIL import Image

from .. import models
from ..common import (analyze, decontaminate, defringe_light_bg, keep_main_subject,
                      refine_with_matting, remove_specks, restore_thick_regions, safe_step)
from .base import Engine, EngineOutput, EngineUnavailable
from .pro import ProEngine


class UltraEngine(ProEngine):
    """Maximum detail. BiRefNet at 2048 px + person model union + full-size matting. Needs 8 GB+ RAM.
    If the server is too small the registry silently falls back to Pro."""

    tier = "ultra"
    label = "Ultra HD (8 GB+ RAM)"
    min_ram_gb = 6.0
    fallback = "pro"
    primary_model = "birefnet-general"
    max_model_side = 2048
    matting_side = 1200

    def run(self, img: Image.Image) -> EngineOutput:
        try:
            return super().run(img)
        except ImportError as exc:       # model package missing
            raise EngineUnavailable(str(exc))
