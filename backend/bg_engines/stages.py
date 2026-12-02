"""Photographer-facing stage metadata for bg_engines (metadata only, no processing logic)."""
from __future__ import annotations

STAGES: list[dict[str, object]] = [
    {
        "id": "quick",
        "name": "Proof",
        "use_for": "Client previews, culling 100 photos",
        "speed": "fastest",
        "best_for": ["Client previews", "Culling", "Plain backgrounds"],
        "min_ram_gb": 0.0,
        "recommended": False,
    },
    {
        "id": "balanced",
        "name": "Standard",
        "use_for": "Products, pets, everyday photos",
        "speed": "fast",
        "best_for": ["Products", "Pets", "Everyday photos"],
        "min_ram_gb": 1.0,
        "recommended": False,
    },
    {
        "id": "portrait",
        "name": "Portrait",
        "use_for": "Weddings, studio portraits, hair detail",
        "speed": "medium",
        "best_for": ["Weddings", "Studio portraits", "Hair detail"],
        "min_ram_gb": 1.2,
        "recommended": False,
    },
    {
        "id": "pro",
        "name": "Studio",
        "use_for": "Final delivery, jewellery, saree, white dress, tricky edges",
        "speed": "thorough",
        "best_for": ["Final delivery", "Jewellery", "Saree", "White dress", "Tricky edges"],
        "min_ram_gb": 1.8,
        "recommended": True,
    },
    {
        "id": "ultra",
        "name": "Max",
        "use_for": "Large prints, magazine, album covers",
        "speed": "slowest",
        "best_for": ["Large prints", "Magazine", "Album covers"],
        "min_ram_gb": 6.0,
        "recommended": False,
    },
]
