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
        # Ask for the good model and let models.affordable_model() decide what
        # actually fits - it owns the measured per-model RAM gates. A second
        # hardcoded threshold here used to pin anything under 0.75 GB to
        # u2netp (4.4 MB), so a machine with 0.61 GB free silently got
        # toy-model quality even though isnet-general-use (170 MB) runs there
        # in under 8 seconds.
        ram = available_ram_gb()
        mask = models.segment(img, "isnet-general-use", 1024)
        model_name = models.last_segment_model("isnet-general-use")
        # Skip the second pass only when the person model itself will not fit;
        # 0.45 GB is its measured requirement, not a guess.
        low_ram = ram < 0.45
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
