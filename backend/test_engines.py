import io, numpy as np
from PIL import Image
from scipy import ndimage as ndi
import bg_engines
from bg_engines import models, process_background_removal

H, W = 900, 700
yy, xx = np.mgrid[:H, :W]
wall = np.zeros((H, W, 3), np.float32); wall[:] = (0.86, 0.87, 0.90)
body = ((xx-350)**2/(200**2) + (yy-650)**2/(300**2)) < 1
head = ((xx-350)**2/(110**2) + (yy-330)**2/(130**2)) < 1
hat  = ((xx-350)**2/(120**2) + (yy-170)**2/(70**2)) < 1       # thick WHITE hat
sign = (abs(xx-600) < 40) & (abs(yy-120) < 25)                 # detached red sign
img = wall.copy()
img[body] = (0.10, 0.25, 0.30); img[head] = (0.75, 0.55, 0.42)
img[hat] = (0.97, 0.97, 0.95); img[sign] = (0.9, 0.2, 0.3)
pil = Image.fromarray((img*255).astype(np.uint8))
buf = io.BytesIO(); pil.save(buf, "PNG"); raw = buf.getvalue()

def soft(m): return np.clip(ndi.gaussian_filter(m.astype(np.float32), 2.0), 0, 1)
def fake_segment(im, model, max_side):
    if model == "u2net_human_seg":   # person model: includes hat, ignores sign
        return soft(body | head | hat)
    if model == "u2netp":
        return soft(body | head | sign)
    return soft(body | head | sign)  # general model: MISSES the white hat, keeps the sign
models.segment = fake_segment

for tier in ["quick", "balanced", "portrait", "pro", "ultra"]:
    r = process_background_removal(raw, tier=tier)
    out = np.asarray(Image.open(io.BytesIO(r.image_bytes)))
    a = out[..., 3] / 255.0
    print(f"{tier:9s} -> used={r.tier_used:9s} hat_kept={a[hat].mean():.2f} sign_kept={a[sign].mean():.2f} face_kept={a[head].mean():.2f} warn={r.quality_warning}")
