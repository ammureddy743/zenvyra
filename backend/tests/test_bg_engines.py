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
    from bg_engines.stages import STAGE_BY_ID

    raw_bytes, subject = _make_synthetic_png(3000, 2000)
    _install_fake_segment(monkeypatch, subject)
    monkeypatch.setattr(bg_engines, "available_ram_gb", lambda: 8.0)

    result = process_background_removal(raw_bytes, tier=tier)
    max_px = int(STAGE_BY_ID[tier]["features"]["max_output_px"])
    expected_w = min(3000, max_px)
    expected_h = round(2000 * expected_w / 3000)
    assert result.content_type == "image/png"
    assert (result.width, result.height) == (expected_w, expected_h)

    out_img = Image.open(io.BytesIO(result.image_bytes))
    assert out_img.format == "PNG"
    assert out_img.mode == "RGBA"
    assert out_img.size == (expected_w, expected_h)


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


def test_suggest_bg_stage_portrait_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    # Build synthetic image with skin-colored upper oval so YCbCr skin rule triggers portrait
    h, w = 200, 200
    yy, xx = np.mgrid[:h, :w]
    subj = ((xx - 100) ** 2 / 45 ** 2 + (yy - 100) ** 2 / 70 ** 2) < 1
    img_rgb = np.full((h, w, 3), 235, dtype=np.uint8)
    img_rgb[subj & (yy < 100)] = (210, 155, 120)
    img_rgb[subj & (yy >= 100)] = (25, 55, 110)
    buf = io.BytesIO()
    Image.fromarray(img_rgb, mode="RGB").save(buf, format="PNG")
    raw = buf.getvalue()

    def fake_seg_skin(im: Image.Image, model: str, max_side: int) -> np.ndarray:
        sw, sh = im.size
        m = Image.fromarray((subj.astype(np.float32)), mode="F").resize((sw, sh), Image.Resampling.BILINEAR)
        return np.asarray(m, dtype=np.float32)

    monkeypatch.setattr(models, "segment", fake_seg_skin)
    client = TestClient(app)
    r = client.post("/api/bg/suggest", files={"file": ("face.png", raw, "image/png")})
    assert r.status_code == 200
    assert r.json()["suggested_tier"] == "portrait"

    # Non-image MIME rejected with 415
    bad = client.post("/api/bg/suggest", files={"file": ("note.txt", b"hello", "text/plain")})
    assert bad.status_code == 415

    # Fine semi-transparent border triggers pro
    img_neutral = np.full((h, w, 3), 235, dtype=np.uint8)
    img_neutral[subj] = (30, 50, 90)
    buf2 = io.BytesIO()
    Image.fromarray(img_neutral, mode="RGB").save(buf2, format="PNG")
    soft = ndi.gaussian_filter(subj.astype(np.float32), 2.5)

    def fake_seg_soft(im: Image.Image, model: str, max_side: int) -> np.ndarray:
        sw, sh = im.size
        m = Image.fromarray(soft, mode="F").resize((sw, sh), Image.Resampling.BILINEAR)
        return np.asarray(m, dtype=np.float32)

    monkeypatch.setattr(models, "segment", fake_seg_soft)
    r_pro = client.post("/api/bg/suggest", files={"file": ("hair.png", buf2.getvalue(), "image/png")})
    assert r_pro.status_code == 200
    assert r_pro.json()["suggested_tier"] == "pro"

    # Crisp edge neutral object triggers balanced
    def fake_seg_crisp(im: Image.Image, model: str, max_side: int) -> np.ndarray:
        sw, sh = im.size
        m = Image.fromarray(subj.astype(np.float32), mode="F").resize((sw, sh), Image.Resampling.NEAREST)
        return np.asarray(m, dtype=np.float32)

    monkeypatch.setattr(models, "segment", fake_seg_crisp)
    r_bal = client.post("/api/bg/suggest", files={"file": ("box.png", buf2.getvalue(), "image/png")})
    assert r_bal.status_code == 200
    assert r_bal.json()["suggested_tier"] == "balanced"


def test_mask_export_returns_grayscale_png_full_size(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_bytes, subject = _make_synthetic_png(240, 180)
    _install_fake_segment(monkeypatch, subject)
    monkeypatch.setattr(bg_engines, "available_ram_gb", lambda: 8.0)

    res = process_background_removal(raw_bytes, tier="pro", export_format="mask")
    assert res.content_type == "image/png"
    mask_img = Image.open(io.BytesIO(res.image_bytes))
    assert mask_img.format == "PNG"
    assert mask_img.mode == "L"
    assert mask_img.size == (240, 180)

    client = TestClient(app)
    resp = client.post(
        "/api/v1/remove-background",
        files={"file": ("photo.png", raw_bytes, "image/png")},
        data={"tier": "pro", "export_format": "mask"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    api_mask = Image.open(io.BytesIO(resp.content))
    assert api_mask.format == "PNG"
    assert api_mask.mode == "L"
    assert api_mask.size == (240, 180)


def test_solid_color_jpeg_server_side_composite(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_bytes, subject = _make_synthetic_png(200, 150)
    _install_fake_segment(monkeypatch, subject)
    monkeypatch.setattr(bg_engines, "available_ram_gb", lambda: 8.0)

    client = TestClient(app)
    resp = client.post(
        "/api/v1/remove-background",
        files={"file": ("photo.png", raw_bytes, "image/png")},
        data={"tier": "pro", "export_format": "jpeg", "bg_color": "#112233"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    out_img = Image.open(io.BytesIO(resp.content))
    assert out_img.format == "JPEG"
    assert out_img.mode == "RGB"
    assert out_img.size == (200, 150)
    corner = np.asarray(out_img)[0, 0]
    assert np.allclose(corner, [17, 34, 51], atol=4)


def test_stage_feature_enforcement_returns_400(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_bytes, subject = _make_synthetic_png(160, 120)
    _install_fake_segment(monkeypatch, subject)
    client = TestClient(app)

    # Proof (quick) rejects mask export, jpg format, and edge sliders
    r_mask = client.post(
        "/api/v1/remove-background",
        files={"file": ("p.png", raw_bytes, "image/png")},
        data={"tier": "quick", "export_format": "mask"},
    )
    assert r_mask.status_code == 400
    assert "Standard" in r_mask.json()["detail"]

    r_jpg = client.post(
        "/api/v1/remove-background",
        files={"file": ("p.png", raw_bytes, "image/png")},
        data={"tier": "quick", "export_format": "jpg"},
    )
    assert r_jpg.status_code == 400
    assert "Standard" in r_jpg.json()["detail"]

    r_edge = client.post(
        "/api/v1/remove-background",
        files={"file": ("p.png", raw_bytes, "image/png")},
        data={"tier": "quick", "feather": "3"},
    )
    assert r_edge.status_code == 200  # edge sliders safely ignored when locked on Proof

    # Portrait rejects drop_shadow and ecommerce; suggests Studio
    r_shadow = client.post(
        "/api/v1/remove-background",
        files={"file": ("p.png", raw_bytes, "image/png")},
        data={"tier": "portrait", "drop_shadow": "true"},
    )
    assert r_shadow.status_code == 400
    assert "Studio" in r_shadow.json()["detail"]

    r_ecom = client.post(
        "/api/v1/remove-background",
        files={"file": ("p.png", raw_bytes, "image/png")},
        data={"tier": "portrait", "ecommerce": "true"},
    )
    assert r_ecom.status_code == 400
    assert "Studio" in r_ecom.json()["detail"]

    # Standard (balanced) rejects hair_detail -> Portrait, and batch > 50
    r_hair = client.post(
        "/api/v1/remove-background",
        files={"file": ("p.png", raw_bytes, "image/png")},
        data={"tier": "balanced", "hair_detail": "80"},
    )
    assert r_hair.status_code == 400
    assert "Portrait" in r_hair.json()["detail"]

    r_batch = client.post(
        "/api/v1/remove-background",
        files={"file": ("p.png", raw_bytes, "image/png")},
        data={"tier": "pro", "batch_size": "30"},
    )
    assert r_batch.status_code == 400


def test_ecommerce_preset_output_size_and_padding(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_bytes, subject = _make_synthetic_png(600, 400)
    _install_fake_segment(monkeypatch, subject)
    monkeypatch.setattr(bg_engines, "available_ram_gb", lambda: 8.0)

    client = TestClient(app)
    resp = client.post(
        "/api/v1/remove-background",
        files={"file": ("prod.png", raw_bytes, "image/png")},
        data={
            "tier": "pro",
            "export_format": "png",
            "ecommerce": "true",
            "ecommerce_size": "1200",
            "ecommerce_padding": "10",
            "ecommerce_bg": "#ffffff",
        },
    )
    assert resp.status_code == 200
    out_img = Image.open(io.BytesIO(resp.content))
    assert out_img.size == (1200, 1200)
    # 10% padding border at corner must match white background
    assert tuple(out_img.convert("RGB").getpixel((5, 5))) == (255, 255, 255)


def test_drop_shadow_and_formats_with_icc(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import ImageCms

    h, w = 200, 200
    yy, xx = np.mgrid[:h, :w]
    subj = ((xx - 100) ** 2 / 40 ** 2 + (yy - 80) ** 2 / 40 ** 2) < 1
    arr = np.full((h, w, 3), 240, dtype=np.uint8)
    arr[subj] = (30, 60, 120)
    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    buf = io.BytesIO()
    Image.fromarray(arr, "RGB").save(buf, "PNG", icc_profile=srgb)
    raw_icc = buf.getvalue()
    _install_fake_segment(monkeypatch, subj)
    monkeypatch.setattr(bg_engines, "available_ram_gb", lambda: 8.0)

    res_shadow = process_background_removal(
        raw_icc,
        tier="pro",
        export_format="png",
        drop_shadow=True,
        shadow_opacity=40,
        shadow_blur=20,
        shadow_offset_y=20,
    )
    shadow_img = Image.open(io.BytesIO(res_shadow.image_bytes))
    assert shadow_img.mode == "RGBA"
    assert len(shadow_img.info.get("icc_profile", b"")) > 0
    # Pixels directly below subject (y=130, x=100) should have non-zero shadow alpha
    alpha_arr = np.asarray(shadow_img)[:, :, 3]
    assert int(alpha_arr[130, 100]) > 5

    for fmt, expected_pil in [("webp", "WEBP"), ("tiff", "TIFF")]:
        res_fmt = process_background_removal(raw_icc, tier="pro", export_format=fmt)  # type: ignore[arg-type]
        fmt_img = Image.open(io.BytesIO(res_fmt.image_bytes))
        assert fmt_img.format == expected_pil
        assert fmt_img.mode == "RGBA"
        assert len(fmt_img.info.get("icc_profile", b"")) > 0

    # Standard (balanced) has keep_icc=False, so ICC profile is omitted
    res_no_icc = process_background_removal(raw_icc, tier="balanced", export_format="webp")
    no_icc_img = Image.open(io.BytesIO(res_no_icc.image_bytes))
    assert no_icc_img.format == "WEBP"
    assert len(no_icc_img.info.get("icc_profile", b"")) == 0


def test_hair_detail_blend_between_mask_and_refined(monkeypatch: pytest.MonkeyPatch) -> None:
    from bg_engines.common import blend_hair_detail

    raw_mask = np.array([[0.0, 0.2, 0.8, 1.0]], dtype=np.float32)
    refined = np.array([[0.0, 0.6, 0.4, 1.0]], dtype=np.float32)

    out_0 = blend_hair_detail(raw_mask, refined, 0)
    out_50 = blend_hair_detail(raw_mask, refined, 50)
    out_100 = blend_hair_detail(raw_mask, refined, 100)

    assert np.allclose(out_0, raw_mask, atol=1e-5)
    assert np.allclose(out_50, 0.5 * raw_mask + 0.5 * refined, atol=1e-5)
    assert np.allclose(out_100, refined, atol=1e-5)


def test_png_flat_solid_color_composite_and_hex_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_bytes, subject = _make_synthetic_png(200, 150)
    orig_rgb = np.asarray(Image.open(io.BytesIO(raw_bytes)).convert("RGB"))
    _install_fake_segment(monkeypatch, subject)
    monkeypatch.setattr(bg_engines, "available_ram_gb", lambda: 8.0)

    client = TestClient(app)
    resp = client.post(
        "/api/v1/remove-background",
        files={"file": ("photo.png", raw_bytes, "image/png")},
        data={"tier": "pro", "export_format": "png_flat", "bg_color": "#ff0000"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    out_img = Image.open(io.BytesIO(resp.content))
    assert out_img.format == "PNG"
    assert out_img.mode == "RGB"
    assert out_img.size == (200, 150)

    out_arr = np.asarray(out_img)
    # Clearly background pixel (alpha == 0 in mocked mask) is exact (255, 0, 0)
    assert tuple(int(c) for c in out_arr[0, 0]) == (255, 0, 0)
    # Clearly subject center pixel preserves original pixel colour
    assert tuple(int(c) for c in out_arr[75, 100]) == tuple(int(c) for c in orig_rgb[75, 100])

    # Invalid bg_color returns HTTP 400
    bad_hex = client.post(
        "/api/v1/remove-background",
        files={"file": ("photo.png", raw_bytes, "image/png")},
        data={"tier": "pro", "export_format": "png_flat", "bg_color": "red"},
    )
    assert bad_hex.status_code == 400
    bad_short = client.post(
        "/api/v1/remove-background",
        files={"file": ("photo.png", raw_bytes, "image/png")},
        data={"tier": "pro", "export_format": "png_flat", "bg_color": "#fff"},
    )
    assert bad_short.status_code == 400
