"""Interactive Click Remove using OpenCV GrabCut on a small bounded ROI."""
from __future__ import annotations

from typing import Any, cast

import cv2  # pyrefly: ignore[untyped-import]
import numpy as np


def _append_log(log: list[str] | None, msg: str) -> None:
    if log is not None:
        log.append(msg)


def _compute_roi(
    width: int,
    height: int,
    point: tuple[int, int] | None,
    rect: tuple[int, int, int, int] | None,
) -> tuple[int, int, int, int, tuple[int, int] | None, tuple[int, int, int, int] | None]:
    """Compute clipped ROI [x0, y0, x1, y1) and normalized input coordinates."""
    if rect is not None:
        rx0, ry0, rx1, ry1 = rect
        ux0 = max(0, min(width - 1, round(min(rx0, rx1))))
        ux1 = max(ux0 + 1, min(width, round(max(rx0, rx1))))
        uy0 = max(0, min(height - 1, round(min(ry0, ry1))))
        uy1 = max(uy0 + 1, min(height, round(max(ry0, ry1))))
        rw = ux1 - ux0
        rh = uy1 - uy0
        pad_x = max(4, round(0.20 * rw))
        pad_y = max(4, round(0.20 * rh))
        x0 = max(0, ux0 - pad_x)
        x1 = min(width, ux1 + pad_x)
        y0 = max(0, uy0 - pad_y)
        y1 = min(height, uy1 + pad_y)
        return x0, y0, x1, y1, None, (ux0, uy0, ux1, uy1)

    if point is None:
        raise ValueError("Either point or rect must be provided.")
    px = max(0, min(width - 1, round(point[0])))
    py = max(0, min(height - 1, round(point[1])))
    side = max(16, round(0.28 * min(width, height)))
    half = side // 2
    x0 = max(0, px - half)
    y0 = max(0, py - half)
    x1 = min(width, x0 + side)
    y1 = min(height, y0 + side)
    # Re-shift origin if clipped at far border so ROI keeps requested span when possible
    if x1 - x0 < side:
        x0 = max(0, x1 - side)
    if y1 - y0 < side:
        y0 = max(0, y1 - side)
    return x0, y0, x1, y1, (px, py), None


def click_remove(
    original_rgb_u8: np.ndarray,
    alpha_f32: np.ndarray,
    point: tuple[int, int] | None = None,
    rect: tuple[int, int, int, int] | None = None,
    log: list[str] | None = None,
) -> np.ndarray:
    """Remove a single unwanted subject-attached object via GrabCut inside a local ROI.

    Returns a float32 alpha array matching `alpha_f32.shape`. Never modifies pixels outside the ROI.
    If the safety check rejects the mask, returns `alpha_f32` unchanged (as a float32 copy) and logs why.
    """
    out_alpha = alpha_f32.astype(np.float32, copy=True)
    height, width = alpha_f32.shape[:2]
    if height < 8 or width < 8:
        _append_log(log, "rejected: image too small")
        return out_alpha

    rx0, ry0, rx1, ry1, norm_pt, norm_rect = _compute_roi(width, height, point, rect)
    roi_w = rx1 - rx0
    roi_h = ry1 - ry0
    if roi_w < 8 or roi_h < 8:
        _append_log(log, "rejected: ROI too small")
        return out_alpha

    # Step b: downscale ROI crop so long side <= 640 px
    scale = min(1.0, 640.0 / float(max(roi_w, roi_h)))
    crop_w = max(8, round(roi_w * scale))
    crop_h = max(8, round(roi_h * scale))

    roi_rgb = original_rgb_u8[ry0:ry1, rx0:rx1]
    roi_alpha = out_alpha[ry0:ry1, rx0:rx1]
    interp_down = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
    crop_rgb = cv2.resize(roi_rgb, (crop_w, crop_h), interpolation=interp_down)
    crop_bgr = cv2.cvtColor(crop_rgb, cv2.COLOR_RGB2BGR)
    crop_alpha = cv2.resize(roi_alpha, (crop_w, crop_h), interpolation=cv2.INTER_LINEAR)

    # Step c: build GrabCut mask
    subj = crop_alpha > 0.05
    subj_count = int(subj.sum())
    if subj_count < 20:
        _append_log(log, "rejected: no subject pixels in ROI")
        return out_alpha

    mask = np.full((crop_h, crop_w), cv2.GC_PR_BGD, dtype=np.uint8)
    mask[~subj] = cv2.GC_BGD

    yy, xx = np.mgrid[:crop_h, :crop_w]
    cpx = 0
    cpy = 0
    cx0, cy0, cx1, cy1 = 0, 0, crop_w, crop_h
    click_disk = np.zeros((crop_h, crop_w), dtype=bool)

    if norm_rect is not None:
        ux0, uy0, ux1, uy1 = norm_rect
        cx0 = max(0, min(crop_w - 1, round((ux0 - rx0) * scale)))
        cx1 = max(cx0 + 1, min(crop_w, round((ux1 - rx0) * scale)))
        cy0 = max(0, min(crop_h - 1, round((uy0 - ry0) * scale)))
        cy1 = max(cy0 + 1, min(crop_h, round((uy1 - ry0) * scale)))
        in_rect = (xx >= cx0) & (xx < cx1) & (yy >= cy0) & (yy < cy1)
        mask[in_rect & subj] = cv2.GC_PR_FGD

        # 3 px border band around the selection rect as sure background/rest-of-subject
        near_rect = (
            (xx >= max(0, cx0 - 3))
            & (xx < min(crop_w, cx1 + 3))
            & (yy >= max(0, cy0 - 3))
            & (yy < min(crop_h, cy1 + 3))
        )
        rect_border_band = near_rect & ~in_rect
        mask[rect_border_band] = cv2.GC_BGD
    elif norm_pt is not None:
        cpx = max(0, min(crop_w - 1, round((norm_pt[0] - rx0) * scale)))
        cpy = max(0, min(crop_h - 1, round((norm_pt[1] - ry0) * scale)))
        disk_r = max(2, round(0.02 * min(height, width) * scale))
        dist = np.hypot(xx - cpx, yy - cpy)
        click_disk = dist <= disk_r
        mask[click_disk & subj] = cv2.GC_FGD

        roi_radius = 0.5 * float(max(crop_w, crop_h))
        far_mask = dist > (0.85 * roi_radius)
        mask[far_mask & subj] = cv2.GC_BGD

    has_fg = bool(np.any((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD)))
    has_bg = bool(np.any((mask == cv2.GC_BGD) | (mask == cv2.GC_PR_BGD)))
    if not has_fg or not has_bg:
        _append_log(log, "rejected: insufficient foreground/background seeds")
        return out_alpha

    # Step d: run GrabCut (5 iterations)
    bgd_model = np.zeros((1, 65), np.float64)
    fgd_model = np.zeros((1, 65), np.float64)
    try:
        cv2.grabCut(crop_bgr, mask, cast(Any, None), bgd_model, fgd_model, 5, cv2.GC_INIT_WITH_MASK)
    except cv2.error as exc:
        _append_log(log, f"rejected: grabCut failed ({exc})")
        return out_alpha

    # Step e: restrict to subject pixels and isolate target connected component
    obj_all = ((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD)) & subj
    if not np.any(obj_all):
        _append_log(log, "rejected: empty object mask")
        return out_alpha

    num_labels, labels = cv2.connectedComponents(obj_all.astype(np.uint8))
    if num_labels <= 1:
        _append_log(log, "rejected: no connected object component")
        return out_alpha

    chosen_label = 0
    if norm_rect is not None:
        rect_labels = labels[cy0:cy1, cx0:cx1]
        unique, counts = np.unique(rect_labels[rect_labels > 0], return_counts=True)
        if len(unique) > 0:
            chosen_label = int(unique[int(np.argmax(counts))])
    else:
        lbl = int(labels[cpy, cpx])
        if lbl > 0:
            chosen_label = lbl
        elif np.any(click_disk):
            disk_labels = labels[click_disk & (labels > 0)]
            if disk_labels.size > 0:
                unique, counts = np.unique(disk_labels, return_counts=True)
                chosen_label = int(unique[int(np.argmax(counts))])

    if chosen_label == 0:
        _append_log(log, "rejected: click/rect missed isolated object")
        return out_alpha

    obj_cc = labels == chosen_label
    obj_count = int(obj_cc.sum())

    # Step f: safety check (< 20 px, > 35% of subject in ROI for point mode or > 35% of total subject for rect mode)
    if obj_count < 20:
        _append_log(log, f"rejected: object too small ({obj_count} px < 20)")
        return out_alpha
    if norm_pt is not None:
        if (obj_count / float(subj_count)) > 0.35:
            _append_log(
                log,
                f"rejected: object covered {obj_count}/{subj_count} ({obj_count / subj_count:.1%} > 35%) of ROI subject",
            )
            return out_alpha
        rest_subj = subj & ~obj_cc
        if np.any(rest_subj):
            obj_mean = crop_rgb[obj_cc].astype(np.float32).mean(axis=0)
            rest_mean = crop_rgb[rest_subj].astype(np.float32).mean(axis=0)
            if float(np.linalg.norm(obj_mean - rest_mean)) < 8.0:
                _append_log(
                    log,
                    "rejected: clicked region is indistinguishable from surrounding subject (> 35% likely subject)",
                )
                return out_alpha
    else:
        total_subj_crop_equiv = float(np.sum(out_alpha > 0.05)) * (scale * scale)
        if total_subj_crop_equiv > 0 and (obj_count / total_subj_crop_equiv) > 0.35:
            _append_log(
                log,
                f"rejected: rectangle selection covered {obj_count / total_subj_crop_equiv:.1%} > 35% of subject",
            )
            return out_alpha

    # Step g: dilate 1 px, upsample to ROI size, gaussian sigma 1.5, update alpha inside ROI only
    kernel = np.ones((3, 3), dtype=np.uint8)
    obj_dil = cv2.dilate(obj_cc.astype(np.uint8), kernel, iterations=1).astype(np.float32)
    obj_roi = cv2.resize(obj_dil, (roi_w, roi_h), interpolation=cv2.INTER_LINEAR)
    obj_soft = cv2.GaussianBlur(obj_roi, (0, 0), sigmaX=1.5, sigmaY=1.5)
    obj_soft = np.clip(obj_soft, 0.0, 1.0).astype(np.float32)

    out_alpha[ry0:ry1, rx0:rx1] = np.clip(roi_alpha * (1.0 - obj_soft), 0.0, 1.0).astype(
        np.float32
    )
    _append_log(log, f"click_remove: removed {obj_count} px ({obj_count / subj_count:.1%} of ROI subject)")
    return out_alpha
