import io
from pathlib import Path
import sys

import cv2
from fastapi.testclient import TestClient
import numpy as np
from PIL import Image, ImageCms
import pytest
from skimage.color import deltaE_ciede2000, rgb2lab

BACKEND_DIR = str(Path(__file__).resolve().parents[1])
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.config import get_settings
from app.main import app
from app.services import upscaler
from app.services.upscaler import (
    UpscaleLimitError,
    apply_edge_masked_sharpen,
    process_upscale,
    upscale_4x_tiled,
)


def _bicubic_stub(tile_f: np.ndarray) -> np.ndarray:
    h, w = tile_f.shape[:2]
    return np.clip(
        cv2.resize(tile_f, (w * 4, h * 4), interpolation=cv2.INTER_CUBIC),
        0.0,
        1.0,
    ).astype(np.float32)


def _make_photo_bytes(
    width: int = 120,
    height: int = 90,
    mode: str = "RGB",
    fmt: str = "PNG",
    icc_profile: bytes | None = None,
) -> bytes:
    yy, xx = np.mgrid[:height, :width]
    r = np.clip(80 + 120 * (xx / max(1, width - 1)), 0, 255)
    g = np.clip(60 + 130 * (yy / max(1, height - 1)), 0, 255)
    b = np.full_like(r, 140)
    if mode == "RGBA":
        a = np.full_like(r, 220)
        arr = np.stack([r, g, b, a], axis=-1).astype(np.uint8)
    else:
        arr = np.stack([r, g, b], axis=-1).astype(np.uint8)
    img = Image.fromarray(arr, mode=mode)
    buf = io.BytesIO()
    save_kwargs = {"icc_profile": icc_profile} if icc_profile else {}
    img.save(buf, format=fmt, **save_kwargs)
    return buf.getvalue()


def test_process_upscale_colour_shift_under_limit() -> None:
    raw = _make_photo_bytes(120, 90, mode="RGB", fmt="PNG")
    res = process_upscale(
        raw,
        scale=4,
        sharpen=0.3,
        denoise=0.0,
        fidelity=85.0,
        face_enhance=False,
        keep_grain=True,
        export_format="png",
        sr_tile_fn=_bicubic_stub,
    )
    out_np = np.asarray(Image.open(io.BytesIO(res.image_bytes)).convert("RGB"))

    orig_pil = Image.open(io.BytesIO(raw)).convert("RGB")
    lanczos_np = np.asarray(
        orig_pil.resize((res.width, res.height), Image.Resampling.LANCZOS)
    )

    lab_out = rgb2lab(out_np.astype(np.float32) / 255.0)
    lab_ref = rgb2lab(lanczos_np.astype(np.float32) / 255.0)
    mean_de = float(np.mean(deltaE_ciede2000(lab_out, lab_ref)))
    assert mean_de < 2.0


def test_icc_profile_kept_and_srgb_embedded() -> None:
    srgb_bytes = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    raw = _make_photo_bytes(80, 60, mode="RGB", fmt="JPEG", icc_profile=srgb_bytes)

    res_jpeg = process_upscale(
        raw,
        scale=2,
        sharpen=0.3,
        fidelity=85.0,
        face_enhance=False,
        export_format="jpeg",
        sr_tile_fn=_bicubic_stub,
    )
    out_jpeg = Image.open(io.BytesIO(res_jpeg.image_bytes))
    assert out_jpeg.format == "JPEG"
    assert out_jpeg.info.get("icc_profile") == srgb_bytes
    assert out_jpeg.info.get("progression") is None


def test_exif_orientation_applied_and_metadata_preserved() -> None:
    img = Image.new("RGB", (80, 60), (90, 120, 150))
    exif = img.getexif()
    exif[274] = 6
    exif[315] = "Zenvyra test"
    raw_buf = io.BytesIO()
    img.save(raw_buf, format="JPEG", exif=exif)

    result = process_upscale(
        raw_buf.getvalue(),
        scale=2,
        fidelity=85.0,
        face_enhance=False,
        sr_tile_fn=_bicubic_stub,
    )
    output = Image.open(io.BytesIO(result.image_bytes))

    assert (result.width, result.height) == (120, 160)
    output_exif = output.getexif()
    assert output_exif.get(274) == 1
    assert output_exif.get(315) == "Zenvyra test"


def test_tiled_upscale_has_no_seams_compared_to_untiled() -> None:
    rng = np.random.default_rng(42)
    h, w = 130, 150
    yy, xx = np.mgrid[:h, :w]
    base = np.stack(
        [
            0.2 + 0.6 * (xx / w),
            0.15 + 0.65 * (yy / h),
            0.3 + 0.4 * np.sin(xx * 0.08) * np.cos(yy * 0.08),
        ],
        axis=-1,
    ).astype(np.float32)
    src = np.clip(base + rng.normal(0.0, 0.01, size=base.shape).astype(np.float32), 0.0, 1.0)

    untiled = _bicubic_stub(src)
    tiled = upscale_4x_tiled(src, tile_size=64, overlap=16, tile_fn=_bicubic_stub)

    assert tiled.shape == untiled.shape
    max_diff = float(np.max(np.abs(tiled - untiled)))
    mean_diff = float(np.mean(np.abs(tiled - untiled)))
    assert mean_diff < 1e-3
    assert max_diff < 0.03


def test_sharpen_mask_leaves_flat_regions_unchanged() -> None:
    img = np.full((120, 120, 3), 0.4, dtype=np.float32)
    # Add a sharp bright square in the center; borders >= 12px away remain flat.
    img[45:75, 45:75] = 0.85

    sharpened = apply_edge_masked_sharpen(img, sharpen=1.5)

    # Outer flat margin must be completely unchanged.
    np.testing.assert_array_equal(sharpened[:30, :30], img[:30, :30])
    np.testing.assert_array_equal(sharpened[-30:, -30:], img[-30:, -30:])
    # Center interior flat square far from edges is also untouched.
    np.testing.assert_array_equal(sharpened[55:65, 55:65], img[55:65, 55:65])


def test_clean_photo_denoise_hint_and_face_blend() -> None:
    raw = _make_photo_bytes(100, 100, mode="RGB", fmt="PNG")
    called_faces: list[tuple[int, int]] = []

    def fake_detect(rgb_f: np.ndarray):
        return [(40, 40, 80, 80)]

    def fake_gfpgan(crop_512: np.ndarray) -> np.ndarray:
        called_faces.append(crop_512.shape[:2])
        return np.clip(crop_512 * 1.05, 0.0, 1.0).astype(np.float32)

    res = process_upscale(
        raw,
        scale=2,
        sharpen=0.3,
        denoise=1.2,
        fidelity=85.0,
        face_enhance=True,
        face_strength=40.0,
        export_format="png",
        sr_tile_fn=_bicubic_stub,
        face_detect_fn=fake_detect,
        face_restore_fn=fake_gfpgan,
    )
    assert res.denoise_hint == "Photo is clean, denoise not needed"
    assert res.faces_detected == 1
    assert called_faces == [(512, 512)]


def test_max_pixels_limit_returns_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "bg_upscale_max_pixels", 10_000)

    raw = _make_photo_bytes(80, 80, mode="RGB", fmt="PNG")
    with pytest.raises(UpscaleLimitError, match="limit"):
        process_upscale(raw, scale=2, sr_tile_fn=_bicubic_stub, face_enhance=False)

    monkeypatch.setattr(upscaler, "_run_sr_tile", _bicubic_stub)
    client = TestClient(app)
    resp = client.post(
        "/api/v1/upscale",
        files={"file": ("big.png", raw, "image/png")},
        data={"scale": "2", "face_enhance": "false"},
    )
    assert resp.status_code == 400
    assert "limit" in resp.json()["detail"].lower()


def test_upscale_endpoint_returns_headers_and_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(upscaler, "_run_sr_tile", _bicubic_stub)
    monkeypatch.setattr(upscaler, "_detect_faces", lambda _rgb: [])

    client = TestClient(app)
    raw = _make_photo_bytes(64, 48, mode="RGB", fmt="JPEG")
    resp = client.post(
        "/api/v1/upscale",
        files={"file": ("photo.jpg", raw, "image/jpeg")},
        data={
            "scale": "2",
            "fidelity": "85",
            "sharpen": "0.3",
            "denoise": "1.0",
            "face_enhance": "true",
            "face_strength": "30",
            "keep_grain": "true",
            "export_format": "jpeg",
        },
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert resp.headers["X-Original-Width"] == "128"
    assert resp.headers["X-Original-Height"] == "96"
    assert resp.headers["X-Denoise-Hint"] == "Photo is clean, denoise not needed"


def test_upscale_async_job_flow_and_low_ram_face_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as _time

    monkeypatch.setattr(upscaler, "_run_sr_tile", _bicubic_stub)
    monkeypatch.setattr(upscaler, "_detect_faces", lambda _rgb: [(10, 10, 40, 40)])
    monkeypatch.setattr(upscaler, "available_ram_gb", lambda: 0.4)

    client = TestClient(app)
    raw = _make_photo_bytes(80, 60, mode="RGB", fmt="JPEG")
    create_resp = client.post(
        "/api/v1/upscale/process",
        files={"file": ("portrait.jpg", raw, "image/jpeg")},
        data={
            "scale": "2",
            "fidelity": "85",
            "sharpen": "0.3",
            "face_enhance": "true",
            "face_strength": "30",
            "export_format": "jpeg",
        },
    )
    assert create_resp.status_code == 200
    job_id = create_resp.json()["job_id"]

    status = None
    for _ in range(50):
        poll = client.get(f"/api/v1/upscale/jobs/{job_id}")
        assert poll.status_code == 200
        status = poll.json()
        if status["status"] in {"complete", "error", "cancelled"}:
            break
        _time.sleep(0.05)

    assert status is not None and status["status"] == "complete"
    result_resp = client.get(f"/api/v1/upscale/jobs/{job_id}/result")
    assert result_resp.status_code == 200
    assert result_resp.headers["X-Original-Width"] == "160"
    assert result_resp.headers["X-Original-Height"] == "120"
    assert "0.9 gb" in result_resp.headers.get("X-Quality-Warning", "").lower()
