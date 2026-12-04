from __future__ import annotations

from io import BytesIO
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from bg_engines import _CACHE_BYTES, _CUTOUT_CACHE, ENGINES, process_background_removal
from bg_engines import models
from bg_engines.common import refine_with_matting
from bg_engines.engines.base import EngineOutput
from bg_engines.engines.pro import ProEngine
import bg_engines.common as common
import bg_engines as bg
import bg_engines.engines.pro as pro


def _matting_stub(monkeypatch: pytest.MonkeyPatch, calls: list[tuple[int, int]]):
    def lkm(image, trimap, cg_kwargs=None):
        calls.append(image.shape[:2])
        return np.full(trimap.shape, 0.45, dtype=np.float32)

    fake = SimpleNamespace(
        estimate_alpha_lkm=lkm,
        estimate_alpha_cf=lkm,
        ichol=object(),
        jacobi=object(),
    )
    monkeypatch.setitem(sys.modules, "pymatting", fake)


def test_matting_only_changes_dilated_uncertain_crops(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []
    _matting_stub(monkeypatch, calls)
    mask = np.zeros((160, 200), dtype=np.float32)
    mask[30:130, 40:160] = 1.0
    mask[28:30, 40:160] = 0.5
    mask[130:132, 40:160] = 0.5
    mask[30:130, 38:40] = 0.5
    mask[30:130, 160:162] = 0.5
    image = np.full((160, 200, 3), 0.5, dtype=np.float32)
    band = common.ndi.binary_dilation((mask > 0.04) & (mask < 0.92), iterations=2)

    refined = refine_with_matting(image, mask, work_side=900, tier="pro")

    assert calls
    np.testing.assert_array_equal(refined[~band], mask[~band])
    assert refined[band].mean() != pytest.approx(mask[band].mean())


def test_matting_budget_stops_before_first_crop(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []
    _matting_stub(monkeypatch, calls)
    monkeypatch.setenv("BG_MATTING_BUDGET_S", "0.1")
    ticks = iter((0.0, 0.2))
    mask = np.zeros((120, 120), dtype=np.float32)
    mask[20:100, 20:100] = 1.0
    mask[18:20, 20:100] = 0.5
    mask[100:102, 20:100] = 0.5
    log: list[str] = []

    refined = refine_with_matting(
        np.full((120, 120, 3), 0.5, dtype=np.float32),
        mask,
        tier="pro",
        log=log,
        clock=lambda: next(ticks),
    )

    assert calls == []
    assert "matting budget hit" in log
    np.testing.assert_array_equal(refined, mask)


def test_cached_engine_output_reused_when_only_feather_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bg, "_CUTOUT_CACHE", type(_CUTOUT_CACHE)())
    monkeypatch.setattr(bg, "_CACHE_BYTES", 0)
    calls = 0

    def fake_run(_img):
        nonlocal calls
        calls += 1
        h, w = 80, 100
        rgb = np.full((h, w, 3), 0.4, dtype=np.float32)
        alpha = np.zeros((h, w), dtype=np.float32)
        alpha[10:70, 20:80] = 1.0
        alpha[8:72, 18:82] = np.maximum(alpha[8:72, 18:82], 0.5)
        return EngineOutput(rgb, alpha, "stub", [])

    monkeypatch.setattr(ENGINES["balanced"], "run", fake_run)
    image = Image.new("RGB", (100, 80), (120, 130, 140))
    stream = BytesIO()
    image.save(stream, format="PNG")
    raw = stream.getvalue()

    first = process_background_removal(raw, tier="balanced", feather=0)
    second = process_background_removal(raw, tier="balanced", feather=3)

    assert calls == 1
    assert "mask_cache: hit" in second.log
    assert first.image_bytes != second.image_bytes


def test_person_model_full_resolution_skipped_without_face_or_mask_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, int]] = []

    def segment(img: Image.Image, model: str, max_side: int) -> np.ndarray:
        calls.append((model, max_side))
        h, w = img.height, img.width
        mask = np.zeros((h, w), dtype=np.float32)
        mask[h // 8 : 7 * h // 8, w // 4 : 3 * w // 4] = 1.0
        return mask

    class NoFaceDetector:
        def __init__(self, _path: str):
            pass

        def detectMultiScale(self, *_args, **_kwargs):
            return ()

    monkeypatch.setattr(models, "segment", segment)
    monkeypatch.setattr(models, "free", lambda **_kwargs: None)
    monkeypatch.setattr(pro, "available_ram_gb", lambda: 8.0)
    monkeypatch.setattr("cv2.CascadeClassifier", NoFaceDetector)
    log: list[str] = []

    ProEngine().build_union(Image.new("RGB", (1200, 800), (120, 120, 120)), log)

    assert calls == [("isnet-general-use", 1280), ("u2net_human_seg", 512)]
    assert any("skipped full person model" in item for item in log)
