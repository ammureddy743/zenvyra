import io
from pathlib import Path
import sys

from fastapi.testclient import TestClient
import numpy as np
from PIL import Image
import pytest
from scipy import ndimage as ndi  # pyrefly: ignore[untyped-import]

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import bg_engines
from bg_engines import Tier, models, process_background_removal
from app.main import app


def _make_synthetic_png(width: int = 160, height: int = 120) -> tuple[bytes, np.ndarray]:
    yy, xx = np.mgrid[:height, :width]
    subject = ((xx - width / 2) ** 2 / (width * 0.25) ** 2 + (yy - height / 2) ** 2 / (height * 0.32) ** 2) < 1
    img = np.full((height, width, 3), 0.88, dtype=np.float32)
    img[subject] = (0.15, 0.25, 0.40)

    buf = io.BytesIO()
    Image.fromarray((img * 255).astype(np.uint8), mode="RGB").save(buf, format="PNG")
    return buf.getvalue(), subject


def _install_fake_segment(monkeypatch: pytest.MonkeyPatch, subject: np.ndarray) -> None:
    soft_mask = np.clip(ndi.gaussian_filter(subject.astype(np.float32), 1.5), 0.0, 1.0)

    def fake_segment(img: Image.Image, model: str, max_side: int) -> np.ndarray:
        assert model in {
            "isnet-general-use",
            "u2net_human_seg",
            "birefnet-general",
            "u2netp",
        }
        w, h = img.size
        if (h, w) == subject.shape:
            return soft_mask.copy()
        resized = Image.fromarray(soft_mask, mode="F").resize((w, h), Image.Resampling.BILINEAR)
        return np.clip(np.asarray(resized, dtype=np.float32), 0.0, 1.0)

    monkeypatch.setattr(models, "segment", fake_segment)


TIERS: tuple[Tier, ...] = ("quick", "balanced", "portrait", "pro", "ultra")


@pytest.mark.parametrize("tier", TIERS)
def test_process_background_removal_each_tier(monkeypatch: pytest.MonkeyPatch, tier: Tier) -> None:
    raw_bytes, subject = _make_synthetic_png(160, 120)
    _install_fake_segment(monkeypatch, subject)

    result = process_background_removal(raw_bytes, tier=tier)

    assert result.content_type == "image/png"
    assert result.tier_requested == tier
    assert (result.width, result.height) == (160, 120)

    out_img = Image.open(io.BytesIO(result.image_bytes))
    assert out_img.format == "PNG"
    assert out_img.mode == "RGBA"
    assert out_img.size == (160, 120)


@pytest.mark.parametrize(
    ("legacy_model", "expected_tier"),
    [
        ("isnet-general-use", "pro"),
        ("u2net", "balanced"),
        ("u2net_human_seg", "portrait"),
        ("u2netp", "quick"),
        ("birefnet-general", "ultra"),
        ("birefnet-portrait", "ultra"),
    ],
)
def test_api_accepts_legacy_model_ids(
    monkeypatch: pytest.MonkeyPatch,
    legacy_model: str,
    expected_tier: str,
) -> None:
    raw_bytes, subject = _make_synthetic_png(160, 120)
    _install_fake_segment(monkeypatch, subject)
    monkeypatch.setattr(bg_engines, "available_ram_gb", lambda: 8.0)

    client = TestClient(app)
    resp = client.post(
        "/api/v1/remove-background",
        files={"file": ("sample.png", raw_bytes, "image/png")},
        data={"model": legacy_model, "feather": "1", "smooth": "1", "shift_edge": "0"},
    )
    assert resp.status_code == 200
    assert resp.headers["X-Tier-Used"] == expected_tier
    assert resp.headers["X-Model-Used"]
    assert resp.headers["X-Original-Width"] == "160"
    assert resp.headers["X-Original-Height"] == "120"
    assert resp.headers["X-Processing-Ms"]

    out_img = Image.open(io.BytesIO(resp.content))
    assert out_img.format == "PNG"
    assert out_img.mode == "RGBA"
    assert out_img.size == (160, 120)


def test_api_tier_fallback_sets_warning_header(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_bytes, subject = _make_synthetic_png(160, 120)
    _install_fake_segment(monkeypatch, subject)
    monkeypatch.setattr(bg_engines, "available_ram_gb", lambda: 2.0)

    client = TestClient(app)
    resp = client.post(
        "/api/v1/remove-background",
        files={"file": ("sample.png", raw_bytes, "image/png")},
        data={"tier": "ultra"},
    )
    assert resp.status_code == 200
    assert resp.headers["X-Tier-Used"] == "pro"
    assert "ultra" in resp.headers.get("X-Quality-Warning", "").lower()


def test_api_low_ram_512mb_falls_back_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_bytes, subject = _make_synthetic_png(160, 120)
    _install_fake_segment(monkeypatch, subject)
    monkeypatch.setattr(bg_engines, "available_ram_gb", lambda: 0.4)
    import bg_engines.engines.quick as quick_mod
    monkeypatch.setattr(quick_mod, "available_ram_gb", lambda: 0.4)

    client = TestClient(app)
    resp = client.post(
        "/api/v1/remove-background",
        files={"file": ("sample.png", raw_bytes, "image/png")},
        data={"tier": "pro"},
    )
    assert resp.status_code == 200
    assert resp.headers["X-Tier-Used"] == "quick"
    assert resp.headers["X-Model-Used"] == "u2netp"
    assert "pro" in resp.headers.get("X-Quality-Warning", "").lower()


@pytest.mark.parametrize("tier", TIERS)
def test_full_resolution_3000x2000_output_each_tier(monkeypatch: pytest.MonkeyPatch, tier: Tier) -> None:
    raw_bytes, subject = _make_synthetic_png(3000, 2000)
    _install_fake_segment(monkeypatch, subject)
    monkeypatch.setattr(bg_engines, "available_ram_gb", lambda: 8.0)

    result = process_background_removal(raw_bytes, tier=tier)
    assert result.content_type == "image/png"
    assert (result.width, result.height) == (3000, 2000)

    out_img = Image.open(io.BytesIO(result.image_bytes))
    assert out_img.format == "PNG"
    assert out_img.mode == "RGBA"
    assert out_img.size == (3000, 2000)


def test_get_bg_stages_endpoint() -> None:
    client = TestClient(app)
    resp = client.get("/api/bg/stages")
    assert resp.status_code == 200
    stages = resp.json()
    assert [s["id"] for s in stages] == ["quick", "balanced", "portrait", "pro", "ultra"]
    assert [s["name"] for s in stages] == ["Proof", "Standard", "Portrait", "Studio", "Max"]
    studio = next(s for s in stages if s["id"] == "pro")
    assert studio["recommended"] is True
    assert "use_for" in studio and "speed" in studio and "min_ram_gb" in studio
