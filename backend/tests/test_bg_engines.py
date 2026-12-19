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
        # Stub the ONNX call, not the model CHOICE: resolve through the real
        # gates and record the trace exactly as models.segment would, so tests
        # that assert X-Model-Used are testing the gates rather than a string
        # the engine happened to pass in.
        models._SEGMENT_TRACE.model = models.affordable_model(model)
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
    # The machine-readable header keeps tier ids; the human-readable warning
    # names stages the way the UI labels them, so "ultra" reads as "Max".
    warning = resp.headers.get("X-Quality-Warning", "")
    assert "Max" in warning, warning
    assert "Studio" in warning, warning


def test_api_low_ram_512mb_falls_back_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_bytes, subject = _make_synthetic_png(160, 120)
    _install_fake_segment(monkeypatch, subject)
    monkeypatch.setattr(bg_engines, "available_ram_gb", lambda: 0.4)
    import bg_engines.engines.quick as quick_mod
    monkeypatch.setattr(quick_mod, "available_ram_gb", lambda: 0.4)
    # models.affordable_model owns the per-model RAM gates, so the scenario is
    # only real if it sees the same 0.4 GB (the autouse fixture pins 8.0).
    # A 512 MB container is HARD limited: overshooting is an OOM kill, not a
    # page-out, so no paging allowance applies and u2netp is the only safe pick.
    monkeypatch.setenv("ZENVYRA_AVAILABLE_RAM_GB", "0.4")
    monkeypatch.setenv("ZENVYRA_HARD_MEMORY_LIMIT", "1")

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

    # Pro is the default recommendation even for a crisp edge.
    def fake_seg_crisp(im: Image.Image, model: str, max_side: int) -> np.ndarray:
        sw, sh = im.size
        m = Image.fromarray(subj.astype(np.float32), mode="F").resize((sw, sh), Image.Resampling.NEAREST)
        return np.asarray(m, dtype=np.float32)

    monkeypatch.setattr(models, "segment", fake_seg_crisp)
    r_bal = client.post("/api/bg/suggest", files={"file": ("box.png", buf2.getvalue(), "image/png")})
    assert r_bal.status_code == 200
    assert r_bal.json()["suggested_tier"] == "pro"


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
    corner_px = np.asarray(out_img.convert("RGB"))[5, 5]
    assert tuple(int(c) for c in corner_px) == (255, 255, 255)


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

    # Cleared background regions (refined <= 0.02) must stay 0 even at hair_detail=50
    stripped_bg = blend_hair_detail(
        np.array([[0.85]], dtype=np.float32),
        np.array([[0.0]], dtype=np.float32),
        50,
    )
    assert float(stripped_bg[0, 0]) == 0.0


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


def _make_subject_with_bag(width: int = 400, height: int = 400) -> tuple[bytes, bytes]:
    yy, xx = np.mgrid[:height, :width]
    ellipse = ((xx - 200) ** 2 / 100 ** 2 + (yy - 200) ** 2 / 130 ** 2) <= 1.0
    bag = (xx >= 295) & (xx <= 330) & (yy >= 180) & (yy <= 220)
    subj = ellipse | bag

    rgb = np.full((height, width, 3), 235, dtype=np.uint8)
    rgb[ellipse] = (80, 140, 200)
    rgb[bag] = (20, 20, 25)
    alpha_u8 = (subj.astype(np.uint8) * 255)

    rgb_buf = io.BytesIO()
    Image.fromarray(rgb, mode="RGB").save(rgb_buf, format="PNG")
    alpha_buf = io.BytesIO()
    Image.fromarray(alpha_u8, mode="L").save(alpha_buf, format="PNG")
    return rgb_buf.getvalue(), alpha_buf.getvalue()


def test_click_remove_removes_attached_bag() -> None:
    orig_bytes, alpha_bytes = _make_subject_with_bag()
    client = TestClient(app)
    resp = client.post(
        "/api/bg/click-remove",
        files={
            "file": ("orig.png", orig_bytes, "image/png"),
            "alpha": ("alpha.png", alpha_bytes, "image/png"),
        },
        data={"selection": '{"x": 312, "y": 200}'},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.headers.get("x-click-remove-rejected") == "false"

    out_img = Image.open(io.BytesIO(resp.content))
    assert out_img.mode == "L"
    assert out_img.size == (400, 400)
    out_alpha = np.asarray(out_img, dtype=np.float32) / 255.0

    # Bag area drops below 0.2 while ellipse center stays above 0.95
    assert float(out_alpha[190:210, 305:320].mean()) < 0.2
    assert float(out_alpha[200, 200]) > 0.95


def test_click_remove_rejects_middle_of_subject() -> None:
    orig_bytes, alpha_bytes = _make_subject_with_bag()
    in_alpha = np.asarray(Image.open(io.BytesIO(alpha_bytes)), dtype=np.uint8)

    client = TestClient(app)
    resp = client.post(
        "/api/bg/click-remove",
        files={
            "file": ("orig.png", orig_bytes, "image/png"),
            "alpha": ("alpha.png", alpha_bytes, "image/png"),
        },
        data={"selection": '{"x": 200, "y": 200}'},
    )
    assert resp.status_code == 200
    assert resp.headers.get("x-click-remove-rejected") == "true"

    out_img = Image.open(io.BytesIO(resp.content))
    assert out_img.mode == "L"
    out_alpha = np.asarray(out_img, dtype=np.uint8)
    assert np.array_equal(out_alpha, in_alpha)


@pytest.mark.parametrize("tier", ["quick", "pro"])
def test_remove_background_text_strips_wall_text_keeps_subject(
    monkeypatch: pytest.MonkeyPatch, tier: Tier
) -> None:
    import cv2

    h, w = 480, 600
    yy, xx = np.mgrid[:h, :w]
    body = ((xx - 260) ** 2 / 100 ** 2 + (yy - 310) ** 2 / 145 ** 2) < 1
    head = ((xx - 260) ** 2 / 55 ** 2 + (yy - 140) ** 2 / 65 ** 2) < 1
    subject = body | head

    rgb = np.full((h, w, 3), 235, dtype=np.uint8)
    rgb[body] = (40, 65, 115)
    rgb[head] = (205, 155, 120)
    cv2.putText(rgb, "STUDIO PRO", (390, 90), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (30, 30, 30), 3)
    cv2.putText(rgb, "2026 SIGN", (20, 120), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (35, 35, 35), 2)

    buf = io.BytesIO()
    Image.fromarray(rgb, mode="RGB").save(buf, format="PNG")
    raw_bytes = buf.getvalue()

    # Fake model mistakenly retains background wall text along with the person
    text_pixels = (rgb.mean(axis=2) < 120) & ~subject
    leaky_mask = np.clip(ndi.gaussian_filter((subject | text_pixels).astype(np.float32), 1.0), 0.0, 1.0)

    def fake_leaky_segment(im: Image.Image, model: str, max_side: int) -> np.ndarray:
        sw, sh = im.size
        resized = Image.fromarray(leaky_mask, mode="F").resize((sw, sh), Image.Resampling.BILINEAR)
        return np.clip(np.asarray(resized, dtype=np.float32), 0.0, 1.0)

    monkeypatch.setattr(models, "segment", fake_leaky_segment)
    monkeypatch.setattr(bg_engines, "available_ram_gb", lambda: 8.0)

    res = process_background_removal(raw_bytes, tier=tier)
    out = np.asarray(Image.open(io.BytesIO(res.image_bytes)))
    out_alpha = out[..., 3] / 255.0

    # Background text regions must be cleanly stripped while person stays solid
    assert float(out_alpha[35:105, 385:585].max()) < 0.05
    assert float(out_alpha[85:135, 15:195].max()) < 0.05
    assert float(out_alpha[head].mean()) > 0.95
    assert float(out_alpha[body].mean()) > 0.95


@pytest.mark.parametrize(
    "blob_rgb",
    [
        (0.95, 0.45, 0.70),   # pink
        (0.15, 0.85, 0.25),   # green
        (0.15, 0.40, 0.95),   # blue
        (0.55, 0.55, 0.55),   # grey
    ],
)
def test_remove_foreign_fringe_any_hue_blob(blob_rgb: tuple[float, float, float]) -> None:
    from bg_engines.common import remove_foreign_fringe

    h, w = 240, 240
    yy, xx = np.mgrid[:h, :w]
    subj = ((xx - 110) ** 2 / 55 ** 2 + (yy - 120) ** 2 / 75 ** 2) <= 1.0
    blob = ((xx - 190) ** 2 + (yy - 120) ** 2) <= 10 ** 2  # ~314 px < 4% of subj (~12950 px)

    rgb = np.full((h, w, 3), 0.90, dtype=np.float32)
    rgb[subj] = (0.12, 0.14, 0.18)
    rgb[blob] = blob_rgb

    alpha = subj.astype(np.float32)
    alpha[blob] = 0.65  # soft blob (< 0.9) next to subject

    cleaned = remove_foreign_fringe(rgb, alpha, first_mask=alpha)
    assert float(cleaned[blob].mean()) < 0.10
    assert float(cleaned[120, 110]) > 0.98


def test_person_mask_union_keeps_small_anchored_detail_but_limits_large_extension() -> None:
    from bg_engines.common import union_near_base_mask

    h = w = 240
    yy, xx = np.mgrid[:h, :w]
    base_region = (xx - 120) ** 2 + (yy - 120) ** 2 <= 24 ** 2
    hat = ((xx - 120) ** 2 / 15 ** 2 + (yy - 78) ** 2 / 10 ** 2) <= 1.0
    large_extension = (xx >= 140) & (xx <= 174) & (yy >= 103) & (yy <= 137)

    base = base_region.astype(np.float32)
    detail = (base_region | hat | large_extension).astype(np.float32)
    combined = union_near_base_mask(base, detail)

    assert float(combined[hat].mean()) > 0.95
    assert float(combined[large_extension & (xx > 152)].mean()) < 0.05


def test_cleanup_preserves_red_bangles_gold_ring_and_white_hat() -> None:
    from bg_engines.common import (
        apply_consensus,
        keep_main_subject,
        remove_background_text,
        remove_foreign_fringe,
        remove_specks,
        restore_thick_regions,
    )

    h, w = 320, 320
    yy, xx = np.mgrid[:h, :w]
    body = ((xx - 160) ** 2 / 70 ** 2 + (yy - 210) ** 2 / 90 ** 2) <= 1.0
    head = ((xx - 160) ** 2 / 35 ** 2 + (yy - 110) ** 2 / 42 ** 2) <= 1.0
    hat = ((xx - 160) ** 2 / 48 ** 2 + (yy - 60) ** 2 / 24 ** 2) <= 1.0
    red_bangles = (xx >= 100) & (xx <= 118) & (yy >= 190) & (yy <= 212)
    gold_ring = ((xx - 205) ** 2 + (yy - 220) ** 2) <= 5 ** 2

    subj = body | head | hat | red_bangles | gold_ring
    rgb = np.full((h, w, 3), 0.85, dtype=np.float32)
    rgb[body] = (0.10, 0.25, 0.45)
    rgb[head] = (0.76, 0.56, 0.42)
    rgb[hat] = (0.97, 0.97, 0.96)
    rgb[red_bangles] = (0.92, 0.12, 0.15)
    rgb[gold_ring] = (0.95, 0.78, 0.18)

    alpha = subj.astype(np.float32)
    first_mask = alpha.copy()
    log: list[str] = []

    out = restore_thick_regions(alpha, first_mask, log)
    out = apply_consensus(out, first_mask, first_mask, first_mask, log)
    out = remove_specks(out, 0.02)
    out = keep_main_subject(out, rgb, 0.10, log)
    out = remove_background_text(out, log)
    out = remove_foreign_fringe(rgb, out, first_mask, log)

    assert float(out[red_bangles].min()) > 0.95
    assert float(out[gold_ring].min()) > 0.95
    assert float(out[hat].mean()) > 0.95
    assert float(out[head].mean()) > 0.95


def test_consensus_removes_model_a_soft_region_keeps_model_b_thick_hat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bg_engines.engines.pro import ProEngine

    h, w = 280, 280
    yy, xx = np.mgrid[:h, :w]
    body = ((xx - 140) ** 2 / 55 ** 2 + (yy - 180) ** 2 / 75 ** 2) <= 1.0
    hat = ((xx - 140) ** 2 / 44 ** 2 + (yy - 75) ** 2 / 24 ** 2) <= 1.0
    soft_outlier = ((xx - 225) ** 2 + (yy - 160) ** 2) <= 14 ** 2

    rgb = np.full((h, w, 3), 235, dtype=np.uint8)
    rgb[body] = (30, 60, 110)
    rgb[hat] = (248, 248, 246)
    rgb[soft_outlier] = (140, 150, 165)

    mask_a = body.astype(np.float32)
    mask_a[soft_outlier] = 0.65  # soft outlier only in primary model A
    mask_b = (body | hat).astype(np.float32)  # thick hat only in person model B

    def fake_consensus_seg(im: Image.Image, model: str, max_side: int) -> np.ndarray:
        sw, sh = im.size
        src = mask_b if model == "u2net_human_seg" else mask_a
        return np.asarray(
            Image.fromarray(src, mode="F").resize((sw, sh), Image.Resampling.BILINEAR),
            dtype=np.float32,
        )

    monkeypatch.setattr(models, "segment", fake_consensus_seg)
    monkeypatch.setattr("bg_engines.engines.pro.available_ram_gb", lambda: 8.0)
    # The person-specific mask participates whenever sufficient RAM is available.

    engine = ProEngine()
    out = engine.run(Image.fromarray(rgb, mode="RGB"))
    assert float(out.alpha[soft_outlier].mean()) < 0.25
    assert float(out.alpha[hat].mean()) > 0.90


def test_consensus_strips_attached_shelf_and_wall_text_from_general_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bg_engines.engines.pro import ProEngine

    h, w = 320, 320
    yy, xx = np.mgrid[:h, :w]
    body = ((xx - 190) ** 2 / 55 ** 2 + (yy - 205) ** 2 / 85 ** 2) <= 1.0
    hat = ((xx - 155) ** 2 / 36 ** 2 + (yy - 95) ** 2 / 24 ** 2) <= 1.0
    # Attached background shelf touching bottom-left of body (confident in general model only)
    shelf = (xx >= 55) & (xx <= 155) & (yy >= 200) & (yy <= 300) & (~body)
    # Wall sign on the background, outside the face-protection region.
    wall_text = (xx >= 35) & (xx <= 75) & (yy >= 65) & (yy <= 72)

    rgb = np.full((h, w, 3), 240, dtype=np.uint8)
    rgb[body] = (32, 52, 74)
    rgb[hat] = (246, 245, 242)
    rgb[shelf] = (155, 150, 148)
    rgb[wall_text] = (232, 165, 160)

    mask_a = (body | hat).astype(np.float32)
    mask_a[shelf] = 0.96
    mask_a[wall_text] = 0.85
    mask_b = (body | hat).astype(np.float32)
    mask_b[wall_text] = 0.28

    def fake_seg(im: Image.Image, model: str, _max_side: int) -> np.ndarray:
        sw, sh = im.size
        src = mask_b if model == "u2net_human_seg" else mask_a
        return np.asarray(
            Image.fromarray(src, mode="F").resize((sw, sh), Image.Resampling.BILINEAR),
            dtype=np.float32,
        )

    monkeypatch.setattr(models, "segment", fake_seg)
    monkeypatch.setattr("bg_engines.engines.pro.available_ram_gb", lambda: 8.0)
    # The synthetic RGB fixture can trigger the heuristic face detector; this
    # test isolates consensus removal of mask-A background artifacts.
    monkeypatch.setattr(
        "bg_engines.common._detect_face_ellipse",
        lambda _rgb, alpha: np.zeros(alpha.shape, dtype=bool),
    )

    out = ProEngine().run(Image.fromarray(rgb, mode="RGB"))
    assert float(out.alpha[shelf].mean()) < 0.10
    assert float(out.alpha[wall_text].mean()) < 0.15
    assert float(out.alpha[hat].mean()) > 0.90
    assert float(out.alpha[body].mean()) > 0.95


def test_remove_background_text_breaks_across_wall_color_gap() -> None:
    from bg_engines.common import remove_background_text

    h, w = 240, 240
    yy, xx = np.mgrid[:h, :w]
    head = ((xx - 150) ** 2 + (yy - 110) ** 2) <= 36 ** 2
    torso = ((xx - 150) ** 2 / 55 ** 2 + (yy - 190) ** 2 / 48 ** 2) <= 1.0
    pom = ((xx - 150) ** 2 + (yy - 66) ** 2) <= 8 ** 2
    # Thin wall text stroke (<= 5 px tall, eroded by binary_opening) bridged by alpha=0.55 smear
    wall_letter = (xx >= 52) & (xx <= 98) & (yy >= 108) & (yy <= 112)
    wall_bridge = (xx >= 98) & (xx <= 116) & (yy >= 108) & (yy <= 112) & (~head)

    rgb = np.full((h, w, 3), 0.94, dtype=np.float32)
    rgb[head] = (0.18, 0.20, 0.25)
    rgb[torso] = (0.12, 0.22, 0.35)
    rgb[pom] = (0.95, 0.55, 0.15)
    rgb[wall_letter] = (0.90, 0.45, 0.48)
    # wall_bridge intentionally stays wall-colored (0.94) despite alpha=0.55 smear

    alpha = (head | torso | pom).astype(np.float32)
    alpha[wall_letter] = 0.92
    alpha[wall_bridge] = 0.55

    cleaned = remove_background_text(alpha, rgb=rgb)
    assert float(cleaned[wall_letter].mean()) < 0.05
    assert float(cleaned[head].mean()) > 0.98
    assert float(cleaned[torso].mean()) > 0.98
    assert float(cleaned[pom].mean()) > 0.95


def test_consensus_preserves_white_skirt_when_person_model_misses_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bg_engines.engines.portrait import PortraitEngine
    from bg_engines.engines.pro import ProEngine

    h, w = 320, 320
    yy, xx = np.mgrid[:h, :w]
    dad = (xx >= 50) & (xx <= 115) & (yy >= 80) & (yy <= 319)
    boy = (xx >= 210) & (xx <= 265) & (yy >= 130) & (yy <= 319)
    girl_top = (xx >= 130) & (xx <= 195) & (yy >= 120) & (yy <= 215)
    white_skirt = (xx >= 122) & (xx <= 202) & (yy >= 210) & (yy <= 319)
    wall_text = (xx >= 140) & (xx <= 185) & (yy >= 45) & (yy <= 52)

    rgb = np.full((h, w, 3), 240, dtype=np.uint8)
    rgb[dad] = (170, 210, 175)
    rgb[boy] = (165, 205, 170)
    rgb[girl_top] = (205, 45, 55)
    rgb[white_skirt] = (238, 236, 232)
    rgb[wall_text] = (225, 130, 130)

    mask_a = (dad | boy | girl_top | white_skirt).astype(np.float32)
    mask_a[wall_text] = 0.85
    mask_b = (dad | boy | girl_top).astype(np.float32)

    def fake_seg(im: Image.Image, model: str, _max_side: int) -> np.ndarray:
        src = mask_b if model == "u2net_human_seg" else mask_a
        return np.asarray(
            Image.fromarray(src, mode="F").resize(im.size, Image.Resampling.BILINEAR),
            dtype=np.float32,
        )

    monkeypatch.setattr(models, "segment", fake_seg)
    monkeypatch.setattr("bg_engines.engines.pro.available_ram_gb", lambda: 8.0)
    monkeypatch.setattr("bg_engines.engines.portrait.available_ram_gb", lambda: 8.0)

    for engine in (PortraitEngine(), ProEngine()):
        out = engine.run(Image.fromarray(rgb, mode="RGB"))
        assert float(out.alpha[white_skirt].mean()) > 0.85
        assert float(out.alpha[girl_top].mean()) > 0.95
        assert float(out.alpha[wall_text].mean()) < 0.15


def test_score_result_flags_fragments_and_passes_clean() -> None:
    from bg_engines.common import score_result

    h, w = 240, 240
    yy, xx = np.mgrid[:h, :w]
    main = ((xx - 120) ** 2 + (yy - 120) ** 2) <= 50 ** 2
    rgb = np.full((h, w, 3), 0.90, dtype=np.float32)
    rgb[main] = (0.15, 0.25, 0.45)

    clean_alpha = main.astype(np.float32)
    clean_score = score_result(rgb, clean_alpha, clean_alpha, {"bg_luma": 0.90, "is_group": False})
    assert clean_score["fragment_count"] == 1
    assert clean_score["ok"] is True

    # Add 9 extra detached fragments (total 10 > limit 3)
    frag_alpha = clean_alpha.copy()
    for i in range(9):
        cx = 20 + (i % 5) * 45
        cy = 20 + (i // 5) * 195
        frag = ((xx - cx) ** 2 + (yy - cy) ** 2) <= 8 ** 2
        frag_alpha[frag] = 1.0
    frag_score = score_result(rgb, frag_alpha, clean_alpha, {"bg_luma": 0.90, "is_group": False})
    assert frag_score["fragment_count"] == 10
    assert frag_score["ok"] is False


def test_retry_runs_once_on_bad_initial_score(monkeypatch: pytest.MonkeyPatch) -> None:
    h, w = 240, 240
    yy, xx = np.mgrid[:h, :w]
    subj = ((xx - 120) ** 2 + (yy - 120) ** 2) <= 55 ** 2
    rgb = np.full((h, w, 3), 235, dtype=np.uint8)
    rgb[subj] = (30, 60, 120)
    buf = io.BytesIO()
    Image.fromarray(rgb, mode="RGB").save(buf, format="PNG")
    raw_bytes = buf.getvalue()

    calls: list[str] = []

    def fake_seg_retry(im: Image.Image, model: str, max_side: int) -> np.ndarray:
        calls.append(model)
        sw, sh = im.size
        if len(calls) == 1:
            # First run (quick): main circle + 9 spurious corner/edge blobs (>45% extra area so safe_step reverts, fragment_count=10 > 8 -> not ok)
            sy, sx = np.mgrid[:sh, :sw]
            m = (((sx - sw * 0.5) ** 2 + (sy - sh * 0.5) ** 2) <= (sw * 0.21) ** 2).astype(np.float32)
            positions = [
                (0.12, 0.12), (0.50, 0.10), (0.88, 0.12),
                (0.10, 0.50),               (0.90, 0.50),
                (0.12, 0.88), (0.50, 0.90), (0.88, 0.88),
                (0.24, 0.24),
            ]
            for cx_f, cy_f in positions:
                frag = ((sx - sw * cx_f) ** 2 + (sy - sh * cy_f) ** 2) <= (sw * 0.085) ** 2
                m[frag] = 1.0
            return m
        # Retry (balanced): clean mask
        s = np.asarray(
            Image.fromarray(subj.astype(np.float32), mode="F").resize((sw, sh), Image.Resampling.BILINEAR),
            dtype=np.float32,
        )
        return s

    monkeypatch.setattr(models, "segment", fake_seg_retry)
    monkeypatch.setattr(bg_engines, "available_ram_gb", lambda: 8.0)

    res = process_background_removal(raw_bytes, tier="quick")
    assert len(calls) == 4  # quick and one balanced retry, each runs two segmentation models
    assert res.tier_requested == "quick"
    assert res.tier_used == "balanced"
    assert res.score is not None and res.score["ok"] is True
    assert any("retry:" in line for line in res.log)
