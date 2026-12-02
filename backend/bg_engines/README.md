# bg_engines

Five independent engines, one entry point.

    from bg_engines import process_background_removal
    r = process_background_removal(raw_bytes, tier="pro")   # quick | balanced | portrait | pro | ultra

Install: pip install rembg onnxruntime numpy scipy pillow pymatting
(pymatting is optional; without it matting is skipped and the model mask is used.)

Files
- common.py        shared steps (matting, decontaminate, keep_main_subject, restore_thick_regions ...)
- models.py        model loading (one ONNX session in memory at a time)
- engines/         quick.py, balanced.py, portrait.py, pro.py, ultra.py (one module per quality level)
- __init__.py      process_background_removal(): resize cap, RAM check, fallback, export

To change one quality level, edit only that engine file.
