from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from PIL import Image


class EngineUnavailable(Exception):
    """Raised when an engine cannot run here (not enough RAM, model missing). Registry falls back."""


@dataclass
class EngineOutput:
    rgb: np.ndarray            # float32 HxWx3 [0,1]
    alpha: np.ndarray          # float32 HxW   [0,1]
    model_used: str
    log: list[str] = field(default_factory=list)


class Engine:
    """One engine = one quality level. Subclasses implement run()."""

    tier: str = ""
    label: str = ""
    min_ram_gb: float = 0.0
    fallback: str | None = None   # tier to use if this one cannot run

    def check_resources(self, ram_gb: float) -> None:
        if ram_gb < self.min_ram_gb:
            raise EngineUnavailable(
                f"{self.tier} needs {self.min_ram_gb:.2f} GB free RAM, have {ram_gb:.2f}"
            )

    def run(self, img: Image.Image) -> EngineOutput:  # pragma: no cover
        raise NotImplementedError
