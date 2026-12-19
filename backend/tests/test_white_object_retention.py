"""Regression: a light-coloured SOLID object attached to the subject - a white
hat, a white dress, a pale saree - must survive background removal.

The failure this pins: the model marks the hat at ~0.8 confidence (not >=0.88),
so refine_with_matting put the whole region in the trimap's "unknown" band and
let colour matting decide it. A white hat against a bright wall is almost
exactly the background colour, so matting resolved the entire object to
background and the hat vanished. restore_thick_regions should have rescued it
but tested `m > 0.8`, which 0.80 fails.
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

H, W = 480, 360
_yy, _xx = np.mgrid[:H, :W]
TORSO = (_xx > 150) & (_xx < 330) & (_yy > 210)
HEAD = ((_xx - 245) ** 2 / 55**2 + (_yy - 150) ** 2 / 70**2) < 1
BABY = ((_xx - 120) ** 2 / 55**2 + (_yy - 300) ** 2 / 95**2) < 1
BABY_HEAD = ((_xx - 120) ** 2 / 42**2 + (_yy - 195) ** 2 / 45**2) < 1
HAT = ((_xx - 120) ** 2 / 52**2 + (_yy - 140) ** 2 / 38**2) < 1
SOLID = TORSO | HEAD | BABY | BABY_HEAD


def _scene() -> bytes:
    """Bright interior; dark adult; baby in peach; near-white hat on a near-white wall."""
    rgb = np.full((H, W, 3), 238, dtype=np.uint8)
    rgb[:, :, 0] = 243
    rgb[:, :, 2] = 236
    rgb[TORSO] = (55, 65, 70)
    rgb[HEAD] = (70, 55, 45)
    rgb[BABY] = (240, 185, 160)
    rgb[BABY_HEAD] = (235, 190, 170)
    rgb[HAT] = (250, 248, 244)       # ~5/255 from the background
    buf = io.BytesIO()
    Image.fromarray(rgb, "RGB").save(buf, format="PNG")
    return buf.getvalue()


def _alpha_of(result) -> np.ndarray:
    rgba = np.asarray(Image.open(io.BytesIO(result.image_bytes)).convert("RGBA"))
    return rgba[:, :, 3].astype(np.float32) / 255.0


@pytest.fixture
def stub_segmentation(monkeypatch):
    """Model output with a configurable confidence over the hat."""

    def install(hat_confidence: float):
        def stub(img, model, max_side):
            w, h = img.size
            m = np.where(SOLID, 1.0, 0.0).astype(np.float32)
            m[HAT] = hat_confidence
            pil = Image.fromarray((m * 255).astype(np.uint8), "L").resize(
                (w, h), Image.Resampling.BILINEAR
            )
            return np.asarray(pil, dtype=np.float32) / 255.0

        monkeypatch.setattr(models, "segment", stub)
        monkeypatch.setattr(
            models, "segment_with_model", lambda img, mo, ms: (stub(img, mo, ms), mo)
        )

    return install


# >= 0.5 means the model leans foreground, which is the line the interior
# foreground seed uses. Below it the model is net-against the region, and
# forcing a rescue there would start making backgrounds sticky.
@pytest.mark.parametrize("hat_confidence", [0.80, 0.70, 0.55, 0.50])
def test_white_hat_survives_at_moderate_model_confidence(
    stub_segmentation, hat_confidence
):
    stub_segmentation(hat_confidence)
    result = bg_engines.process_background_removal(
        _scene(), tier="pro", export_format="png"
    )
    alpha = _alpha_of(result)
    assert alpha[HAT].mean() > 0.5, (
        f"white hat erased at model confidence {hat_confidence} "
        f"(alpha {alpha[HAT].mean():.3f})"
    )
    # The rest of the subject must be unharmed by the rescue.
    assert alpha[TORSO].mean() > 0.9


def test_background_is_still_removed(stub_segmentation):
    """The rescue must not make the background sticky."""
    stub_segmentation(0.80)
    result = bg_engines.process_background_removal(
        _scene(), tier="pro", export_format="png"
    )
    alpha = _alpha_of(result)
    far_bg = np.zeros((H, W), dtype=bool)
    far_bg[0:60, 300:360] = True          # top-right corner, far from any subject
    far_bg[430:480, 0:40] = True          # bottom-left corner
    assert alpha[far_bg].mean() < 0.1, "background was retained"


@pytest.mark.parametrize("hat_confidence", [0.02, 0.30])
def test_object_the_model_rejects_is_not_resurrected(stub_segmentation, hat_confidence):
    """A region the model is net-against must stay removed."""
    stub_segmentation(hat_confidence)
    result = bg_engines.process_background_removal(
        _scene(), tier="pro", export_format="png"
    )
    alpha = _alpha_of(result)
    assert alpha[HAT].mean() < 0.5, "a rejected region must not be restored"


# --------------------------------------------------------------------------
# Translucent fabric: tulle, lace, chiffon, a frilly dress over skin.
#
# Measured on a real photo (baby in a peach tulle dress, held in a shop): the
# GENERAL model reads the dress at 0.794 and a white fleece hat at only 0.317,
# while the PERSON model reads them at 0.996 and 0.709. That is the realistic
# split - the person model is the confident one about what a person is wearing.
#
# So the case to defend is a garment the general model is unsure about, with
# the person model present and sure. An earlier version of this test had the
# person model at 0.18 over the whole dress, which no measurement supports; it
# forced the clothing threshold down to 0.50, and at 0.50 a retail shelf
# reading 0.602 became unremovable.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("dress_confidence", [0.85, 0.75, 0.65, 0.55, 0.45])
def test_translucent_dress_is_not_punched_through(
    monkeypatch: pytest.MonkeyPatch, dress_confidence: float
) -> None:
    """A dress the person model misses must survive at ANY confidence in A."""
    from bg_engines import models
    import bg_engines.engines.pro as pro_mod

    monkeypatch.setattr(pro_mod, "available_ram_gb", lambda: 8.0)

    h, w = 420, 360
    yy, xx = np.mgrid[:h, :w]
    man = (((xx - 235) ** 2 / 42 ** 2 + (yy - 95) ** 2 / 52 ** 2) <= 1.0) | (
        (xx >= 165) & (xx <= 330) & (yy >= 140) & (yy <= 419)
    )
    baby_head = ((xx - 140) ** 2 / 34 ** 2 + (yy - 150) ** 2 / 38 ** 2) <= 1.0
    dress = ((xx - 140) ** 2 / 62 ** 2 + (yy - 280) ** 2 / 92 ** 2) <= 1.0

    rgb8 = np.full((h, w, 3), 232, dtype=np.uint8)
    rgb8[man] = (46, 58, 66)
    rgb8[baby_head] = (226, 192, 170)
    rgb8[dress] = (242, 240, 235)

    mask_a = (man | baby_head | dress).astype(np.float32)
    mask_a[dress] = dress_confidence          # general model: unsure about tulle
    mask_b = (man | baby_head | dress).astype(np.float32)
    mask_b[dress] = 0.95                      # person model: sure, it is worn

    def fake_seg(im: Image.Image, model: str, _max_side: int) -> np.ndarray:
        src = mask_b if model == "u2net_human_seg" else mask_a
        return np.asarray(
            Image.fromarray(src, mode="F").resize(im.size, Image.Resampling.BILINEAR),
            dtype=np.float32,
        )

    monkeypatch.setattr(models, "segment", fake_seg)

    out = pro_mod.ProEngine().run(Image.fromarray(rgb8, "RGB"))
    holes = float(((out.alpha < 0.5) & dress).sum()) / float(dress.sum())
    assert holes < 0.05, f"{holes:.0%} of the dress was punched through"
    assert float(out.alpha[dress].mean()) > 0.6, float(out.alpha[dress].mean())
    # The man must not be damaged in the process, and the background must stay out.
    assert float(out.alpha[man].mean()) > 0.85
    assert float(out.alpha[~(man | baby_head | dress)].mean()) < 0.05
