"""Single source of truth for stage metadata and feature gating (metadata only, no engine logic)."""
from __future__ import annotations

from typing import Any

STAGES: list[dict[str, Any]] = [
    {
        "id": "quick",
        "name": "Proof",
        "use_for": "Client previews, culling 100 photos",
        "speed": "fastest",
        "best_for": ["Client previews", "Culling", "Plain backgrounds"],
        "min_ram_gb": 0.0,
        "recommended": False,
        "features": {
            "max_output_px": 1600,
            "formats": ["png"],
            "solid_bg": True,
            "edge_sliders": False,
            "mask_export": False,
            "batch_max": 50,
            "erase_restore": False,
            "hair_detail": False,
            "drop_shadow": False,
            "ecommerce_preset": False,
            "keep_icc": False,
            "presets": False,
            "click_to_edit": False,
        },
    },
    {
        "id": "balanced",
        "name": "Standard",
        "use_for": "Products, pets, everyday photos",
        "speed": "fast",
        "best_for": ["Products", "Pets", "Everyday photos"],
        "min_ram_gb": 1.0,
        "recommended": False,
        "features": {
            "max_output_px": 3000,
            "formats": ["png", "jpg", "webp"],
            "solid_bg": True,
            "edge_sliders": True,
            "mask_export": True,
            "batch_max": 50,
            "erase_restore": True,
            "hair_detail": False,
            "drop_shadow": True,
            "ecommerce_preset": True,
            "keep_icc": False,
            "presets": True,
            "click_to_edit": False,
        },
    },
    {
        "id": "portrait",
        "name": "Portrait",
        "use_for": "Weddings, studio portraits, hair detail",
        "speed": "medium",
        "best_for": ["Weddings", "Studio portraits", "Hair detail"],
        "min_ram_gb": 1.2,
        "recommended": False,
        "features": {
            "max_output_px": 6000,
            "formats": ["png", "jpg", "webp"],
            "solid_bg": True,
            "edge_sliders": True,
            "mask_export": True,
            "batch_max": 25,
            "erase_restore": True,
            "hair_detail": True,
            "drop_shadow": False,
            "ecommerce_preset": False,
            "keep_icc": True,
            "presets": True,
            "click_to_edit": False,
        },
    },
    {
        "id": "pro",
        "name": "Studio",
        "use_for": "Final delivery, jewellery, saree, white dress, tricky edges",
        "speed": "thorough",
        "best_for": ["Final delivery", "Jewellery", "Saree", "White dress", "Tricky edges"],
        "min_ram_gb": 1.8,
        "recommended": True,
        "features": {
            "max_output_px": 6000,
            "formats": ["png", "jpg", "webp", "tiff"],
            "solid_bg": True,
            "edge_sliders": True,
            "mask_export": True,
            "batch_max": 25,
            "erase_restore": True,
            "hair_detail": True,
            "drop_shadow": True,
            "ecommerce_preset": True,
            "keep_icc": True,
            "presets": True,
            "click_to_edit": False,
        },
    },
    {
        "id": "ultra",
        "name": "Max",
        "use_for": "Large prints, magazine, album covers",
        "speed": "slowest",
        "best_for": ["Large prints", "Magazine", "Album covers"],
        "min_ram_gb": 6.0,
        "recommended": False,
        "features": {
            "max_output_px": 8000,
            "formats": ["png", "jpg", "webp", "tiff"],
            "solid_bg": True,
            "edge_sliders": True,
            "mask_export": True,
            "batch_max": 10,
            "erase_restore": True,
            "hair_detail": True,
            "drop_shadow": True,
            "ecommerce_preset": True,
            "keep_icc": True,
            "presets": True,
            "click_to_edit": False,
        },
    },
]

STAGE_BY_ID: dict[str, dict[str, Any]] = {s["id"]: s for s in STAGES}


def normalize_format(fmt: str) -> str:
    f = fmt.strip().lower()
    return "jpg" if f == "jpeg" else f


def lowest_stage_for_feature(feature: str, current_tier: str | None = None) -> str:
    """Return the lowest stage name supporting `feature` (preferring one above `current_tier` if applicable)."""
    curr_idx = next((i for i, s in enumerate(STAGES) if s["id"] == current_tier), -1)
    # First check stages above current_tier (natural upgrade), then fall back to first stage overall
    for s in STAGES[curr_idx + 1 :] + STAGES:
        if s["features"].get(feature):
            return str(s["name"])
    return "Studio"


def lowest_stage_for_format(fmt: str, current_tier: str | None = None) -> str:
    norm = normalize_format(fmt)
    curr_idx = next((i for i, s in enumerate(STAGES) if s["id"] == current_tier), -1)
    for s in STAGES[curr_idx + 1 :] + STAGES:
        if norm in s["features"]["formats"]:
            return str(s["name"])
    return "Studio"
