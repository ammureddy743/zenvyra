"""Regression: details belonging to the subject must survive, while real
background objects must still be removed.

The failure this pins: refine_with_matting replaced the model's mask outright
inside the uncertain band (`view[crop_band] = alpha_crop[crop_band]`). Colour
matting reads a thin but opaque part against a similar-coloured background - a
finger on a bright wall, a glasses arm, a chain - as background, so the model
could score a pixel 0.85 and still have it deleted. Matting now cannot push a
pixel below a floor set by the model's own confidence.
"""
import io
from pathlib import Path
import sys

import numpy as np
import pytest
from PIL import Image

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import bg_engines
from bg_engines import models

H, W = 600, 460
_yy, _xx = np.mgrid[:H, :W]

HEAD = ((_xx - 230) ** 2 / 70**2 + (_yy - 150) ** 2 / 85**2) < 1
TORSO = (_xx > 140) & (_xx < 325) & (_yy > 230) & (_yy < 560)
NECK = (_xx > 205) & (_xx < 258) & (_yy > 220) & (_yy < 250)
BODY = HEAD | TORSO | NECK

EARRING = ((_xx - 298) ** 2 / 9**2 + (_yy - 186) ** 2 / 13**2) < 1
NECKLACE = (np.abs((_yy - 262) - 0.0045 * (_xx - 230) ** 2) < 2) & (np.abs(_xx - 230) < 62)
PENDANT = ((_xx - 230) ** 2 / 8**2 + (_yy - 286) ** 2 / 8**2) < 1
HAIRWISP = (np.abs(_xx - (168 + 7 * np.sin(_yy / 9.0))) < 1.6) & (_yy > 95) & (_yy < 215)
FINGER = (_xx > 322) & (_xx < 334) & (_yy > 430) & (_yy < 492)

SUBJECT = BODY | EARRING | NECKLACE | PENDANT | HAIRWISP | FINGER

SHELF = (_yy > 60) & (_yy < 95) & (_xx > 20) & (_xx < 130)
WALLTEXT = ((_xx - 400) ** 2 / 26**2 + (_yy - 330) ** 2 / 16**2) < 1


def _scene() -> bytes:
    rgb = np.full((H, W, 3), 232, dtype=np.uint8)
    rgb[:, :, 2] = 226
    rgb[BODY] = (62, 70, 78)
    rgb[HEAD] = (78, 60, 48)
    rgb[EARRING] = (228, 196, 92)
    rgb[NECKLACE] = (222, 192, 96)
    rgb[PENDANT] = (230, 200, 98)
    rgb[HAIRWISP] = (70, 52, 42)
    rgb[FINGER] = (206, 162, 138)      # light skin on a light wall
    rgb[SHELF] = (198, 186, 170)
    rgb[WALLTEXT] = (150, 150, 158)
    buf = io.BytesIO()
    Image.fromarray(rgb, "RGB").save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def stubbed_model(monkeypatch):
    """A competent model: body confident, thin/small parts a little softer,
    background objects not marked at all."""

    def stub(img, model, max_side):
        w, h = img.size
        m = np.zeros((H, W), dtype=np.float32)
        m[SUBJECT] = 0.97
        for part in (EARRING, NECKLACE, PENDANT, HAIRWISP):
            m[part] = 0.72
        m[FINGER] = 0.85
        pil = Image.fromarray((m * 255).astype(np.uint8), "L").resize(
            (w, h), Image.Resampling.BILINEAR
        )
        return np.asarray(pil, dtype=np.float32) / 255.0

    monkeypatch.setattr(models, "segment", stub)
    monkeypatch.setattr(
        models, "segment_with_model", lambda i, mo, ms: (stub(i, mo, ms), mo)
    )


@pytest.fixture
def cutout(stubbed_model):
    result = bg_engines.process_background_removal(
        _scene(), tier="pro", export_format="png"
    )
    rgba = np.asarray(Image.open(io.BytesIO(result.image_bytes)).convert("RGBA"))
    return rgba[:, :, 3].astype(np.float32) / 255.0


@pytest.mark.parametrize(
    "name,region",
    [
        ("earring", EARRING),
        ("necklace chain", NECKLACE),
        ("pendant", PENDANT),
        ("hair wisp", HAIRWISP),
        ("finger", FINGER),
    ],
)
def test_subject_detail_is_retained(cutout, name, region):
    retained = float(cutout[region].mean())
    assert retained > 0.5, f"{name} was removed from the subject (alpha {retained:.3f})"


def test_body_is_intact(cutout):
    assert float(cutout[BODY].mean()) > 0.9


@pytest.mark.parametrize("name,region", [("shelf", SHELF), ("wall text", WALLTEXT)])
def test_background_objects_still_removed(cutout, name, region):
    kept = float(cutout[region].mean())
    assert kept < 0.15, f"{name} was kept as subject (alpha {kept:.3f})"
