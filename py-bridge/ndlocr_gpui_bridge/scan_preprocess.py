"""Scanned-document preprocessing and ruled-table reconstruction (OpenCV + NumPy).

Designed specifically for scanned Japanese official certificates and forms such as
履歴事項全部証明書 (corporate registry certificates), 住民票, tax certificates, and
ruled application forms where:

1. Background security watermarks / copy-guard patterns (pale green/blue/gray
   「法務局」「複写」 patterns and colored red/blue seals) cause OCR models to emit
   spurious characters and break table detection.
2. Large full-page ruled grid tables with long multi-line cells and `rowspan` /
   `colspan` (e.g. 商号 / 本店 / 目的 / 役員に関する事項) are far more faithfully
   reconstructed from the actual black grid rules than from generic TableCenterNet
   proposals alone — while carefully ignoring strikethrough/cancellation underlines
   (抹消下線) that do not span between vertical grid borders.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from html import escape as html_escape
from typing import Any, Dict, List, Optional, Sequence, Tuple
import xml.etree.ElementTree as ET

import numpy as np


# ---------------------------------------------------------------------------
# 1. Watermark & security background pattern removal
# ---------------------------------------------------------------------------


def clean_scan_watermark(img_rgb: np.ndarray) -> np.ndarray:
    """Remove pale colored / light-gray watermarks & security patterns from a scanned page.

    Preserves dark black ink (text and table rules) at the exact original image dimensions
    (zero coordinate drift for XML / viz / PDF text-layer embedding) while whitening:
      - Pastel / colored security patterns (e.g. pale green 法務局 watermarks)
      - Colored seals (e.g. red 登記官印 overlapping black text) via max-channel black-ink isolation
      - Light-gray monochrome copy-guard patterns via local illumination normalization + soft
        white-point stretching that preserves text anti-aliasing for PARSeq accuracy.
    """
    if img_rgb is None or img_rgb.ndim != 3 or img_rgb.shape[2] < 3:
        return img_rgb

    import cv2

    rgb = img_rgb[:, :, :3]
    h, w = rgb.shape[:2]
    if h < 16 or w < 16:
        return rgb

    # 1. Black-ink channel isolation:
    # True black/dark-gray ink is dark in ALL three RGB channels, so max(R, G, B) stays low.
    # Pale green/cyan/yellow security patterns AND red/blue stamps all have at least one bright
    # channel, so taking max(R, G, B) immediately suppresses colored watermarks and overlapping
    # red stamps without damaging black characters underneath!
    r = rgb[:, :, 0].astype(np.int16)
    g = rgb[:, :, 1].astype(np.int16)
    b = rgb[:, :, 2].astype(np.int16)
    max_ch = np.maximum(np.maximum(r, g), b)
    min_ch = np.minimum(np.minimum(r, g), b)
    chroma = max_ch - min_ch

    # Start from max_ch as our black-ink luminance proxy.
    # Pixels with noticeable chroma (colored watermark / stamp) that are NOT dark in all
    # channels are pushed smoothly to white. Also whiten deep crimson/vermilion red stamp ink
    # where R strongly dominates G and B even when R is around 70..120.
    ink_gray = max_ch.astype(np.float32)
    colored_bg = ((chroma >= 18) & (max_ch >= 120)) | (
        ((r - np.maximum(g, b)) >= 32) & (r >= 65)
    )
    ink_gray[colored_bg] = 255.0

    # 2. Local background illumination normalization (handles uneven scanner shading/folds):
    # Compute morphological closing at 0.25x scale with a large effective radius (~8% of page
    # width) so even large bold headings / seals never hollow out while uneven shadows normalize.
    ds_w = max(32, w // 4)
    ds_h = max(32, h // 4)
    small = cv2.resize(ink_gray.astype(np.uint8), (ds_w, ds_h), interpolation=cv2.INTER_AREA)
    k = max(15, min(61, int(round(min(ds_h, ds_w) * 0.12)) | 1))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    small_bg = cv2.morphologyEx(small, cv2.MORPH_CLOSE, kernel)
    small_bg = cv2.GaussianBlur(small_bg, (0, 0), sigmaX=max(2.0, k * 0.2))
    local_bg = cv2.resize(small_bg, (w, h), interpolation=cv2.INTER_LINEAR).astype(np.float32)
    local_bg = np.maximum(local_bg, 160.0)
    norm = np.clip((ink_gray / local_bg) * 255.0, 0.0, 255.0)

    # 3. Adaptive soft white-point stretch to eliminate light-gray monochrome watermarks
    # while keeping genuine black text and its smooth anti-aliased edges intact.
    # Measure Otsu threshold on pixels darker than pure paper (< 245) when present.
    norm_u8 = norm.astype(np.uint8)
    non_white = norm_u8[norm_u8 < 245]
    if non_white.size >= 64:
        otsu_t, _ = cv2.threshold(non_white, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        # Keep white_clip conservative enough never to erase faint genuine ink, yet aggressive
        # enough to eliminate pale gray security watermarks (typically 175..235).
        white_clip = float(np.clip(otsu_t + 18.0, 155.0, 195.0))
    else:
        white_clip = 185.0

    black_clip = 32.0
    stretched = np.clip((norm - black_clip) / max(white_clip - black_clip, 1.0) * 255.0, 0.0, 255.0)
    out_gray = stretched.astype(np.uint8)

    # 4. Suppress tiny isolated halftone / security micro-dots (1-2px specks far from real strokes)
    # without touching punctuation (periods, dakuten, commas).
    dark_mask = (out_gray < 210).astype(np.uint8)
    n_labels, labels, stats, _ = cv2.connectedComponentsWithStats(dark_mask, connectivity=8)
    if n_labels > 1:
        areas = stats[1:, cv2.CC_STAT_AREA]
        tiny_ids = np.where(areas <= 2)[0] + 1
        if tiny_ids.size > 0 and tiny_ids.size < n_labels:
            # Only wipe tiny specks that have no larger dark component within a 6px radius
            large_mask = dark_mask.copy()
            tiny_lut = np.zeros(n_labels, dtype=np.uint8)
            tiny_lut[tiny_ids] = 1
            is_tiny = tiny_lut[labels] > 0
            large_mask[is_tiny] = 0
            near_large = cv2.dilate(
                large_mask, cv2.getStructuringElement(cv2.MORPH_RECT, (13, 13))
            )
            isolated_specks = is_tiny & (near_large == 0)
            out_gray[isolated_specks] = 255

    return np.stack([out_gray, out_gray, out_gray], axis=-1)


# ---------------------------------------------------------------------------
# 1.2. QR code & official stamp (印鑑 / 朱印 / 角印 / 丸印) exclusion
# ---------------------------------------------------------------------------


def _detect_qr_boxes(gray: np.ndarray) -> List[Tuple[int, int, int, int]]:
    """Detect QR code bounding boxes via OpenCV QRCodeDetector + concentric finder-pattern fallback."""
    import cv2

    h, w = gray.shape[:2]
    if h < 60 or w < 60:
        return []

    boxes: List[Tuple[int, int, int, int]] = []

    def _add_poly_box(pts: np.ndarray) -> None:
        xs = pts[:, 0]
        ys = pts[:, 1]
        bx0, bx1 = float(np.min(xs)), float(np.max(xs))
        by0, by1 = float(np.min(ys)), float(np.max(ys))
        bw, bh = bx1 - bx0, by1 - by0
        if bw < 28 or bh < 28:
            return
        if not (0.60 <= (bw / max(bh, 1.0)) <= 1.67):
            return
        pad = max(6, int(round(max(bw, bh) * 0.08)))
        boxes.append(
            (
                max(0, int(math.floor(bx0)) - pad),
                max(0, int(math.floor(by0)) - pad),
                min(w, int(math.ceil(bx1)) + pad),
                min(h, int(math.ceil(by1)) + pad),
            )
        )

    # 1. OpenCV native QRCodeDetector (try multi-detect, then single-detect)
    try:
        detector = cv2.QRCodeDetector()
        ok_multi, multi_pts = detector.detectMulti(gray)
        if ok_multi and multi_pts is not None:
            for poly in multi_pts:
                if poly is not None and len(poly) >= 4:
                    _add_poly_box(np.asarray(poly, dtype=np.float32).reshape(-1, 2))
        if not boxes:
            ok_one, one_pts = detector.detect(gray)
            if ok_one and one_pts is not None:
                _add_poly_box(np.asarray(one_pts, dtype=np.float32).reshape(-1, 2))
    except Exception:
        pass

    # 2. Structural fallback: 3 L-shaped concentric square finder patterns (handles noisy/damaged QR)
    if not boxes:
        try:
            adap = cv2.adaptiveThreshold(
                gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 25, 10
            )
            contours, hierarchy = cv2.findContours(
                adap, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE
            )
            if hierarchy is not None and len(contours) > 0:
                hier = hierarchy[0]
                finders: List[Tuple[float, float, float, float, float]] = []
                max_finder = min(w, h) * 0.14
                for idx, cnt in enumerate(contours):
                    # Check nesting depth >= 2 (outer black -> inner white -> center black)
                    child = int(hier[idx][2])
                    if child < 0:
                        continue
                    grandchild = int(hier[child][2])
                    if grandchild < 0:
                        continue
                    x, y, bw, bh = cv2.boundingRect(cnt)
                    if bw < 10 or bh < 10 or bw > max_finder or bh > max_finder:
                        continue
                    if not (0.72 <= (bw / float(bh)) <= 1.38):
                        continue
                    area = cv2.contourArea(cnt)
                    if area < bw * bh * 0.50:
                        continue
                    # Verify grandchild is centered roughly inside outer square
                    gx, gy, gw, gh = cv2.boundingRect(contours[grandchild])
                    if gw < 3 or gh < 3 or not (0.55 <= (gw / float(gh)) <= 1.8):
                        continue
                    cx, cy = x + bw * 0.5, y + bh * 0.5
                    gcx, gcy = gx + gw * 0.5, gy + gh * 0.5
                    if abs(cx - gcx) > bw * 0.22 or abs(cy - gcy) > bh * 0.22:
                        continue
                    finders.append((cx, cy, float(bw), float(bh), float(x), float(y)))  # type: ignore[arg-type]

                # Deduplicate overlapping finder candidates
                dedup: List[Tuple[float, float, float]] = []
                for item in finders:
                    cx, cy, bw, bh = item[0], item[1], item[2], item[3]
                    sz = 0.5 * (bw + bh)
                    if not any(
                        math.hypot(cx - ox, cy - oy) < max(sz, osz) * 0.6
                        for ox, oy, osz in dedup
                    ):
                        dedup.append((cx, cy, sz))

                # Find triples of similar-sized finders arranged in a right-angle L-shape
                n_f = len(dedup)
                used_f = [False] * n_f
                for i in range(n_f):
                    if used_f[i]:
                        continue
                    for j in range(i + 1, n_f):
                        if used_f[j]:
                            continue
                        for k in range(j + 1, n_f):
                            if used_f[k]:
                                continue
                            pts3 = [dedup[i], dedup[j], dedup[k]]
                            sizes = [p[2] for p in pts3]
                            if max(sizes) / max(min(sizes), 1.0) > 1.55:
                                continue
                            avg_s = sum(sizes) / 3.0
                            d01 = math.hypot(pts3[0][0] - pts3[1][0], pts3[0][1] - pts3[1][1])
                            d12 = math.hypot(pts3[1][0] - pts3[2][0], pts3[1][1] - pts3[2][1])
                            d02 = math.hypot(pts3[0][0] - pts3[2][0], pts3[0][1] - pts3[2][1])
                            ds = sorted([d01, d12, d02])
                            if ds[0] < avg_s * 1.6 or ds[1] > avg_s * 14.0:
                                continue
                            # Two shorter legs roughly equal, hypotenuse ~ sqrt(2) * leg
                            if ds[1] / max(ds[0], 1.0) > 1.25:
                                continue
                            if not (1.22 <= (ds[2] / max(ds[0], 1.0)) <= 1.62):
                                continue
                            min_cx = min(p[0] for p in pts3)
                            max_cx = max(p[0] for p in pts3)
                            min_cy = min(p[1] for p in pts3)
                            max_cy = max(p[1] for p in pts3)
                            half_s = avg_s * 0.65
                            qx0 = max(0, int(math.floor(min_cx - half_s)))
                            qy0 = max(0, int(math.floor(min_cy - half_s)))
                            qx1 = min(w, int(math.ceil(max_cx + half_s)))
                            qy1 = min(h, int(math.ceil(max_cy + half_s)))
                            region = adap[qy0:qy1, qx0:qx1]
                            if region.size == 0:
                                continue
                            dark_ratio = float(np.mean(region > 0))
                            if 0.16 <= dark_ratio <= 0.84:
                                pad = max(6, int(round(avg_s * 0.35)))
                                boxes.append(
                                    (
                                        max(0, qx0 - pad),
                                        max(0, qy0 - pad),
                                        min(w, qx1 + pad),
                                        min(h, qy1 + pad),
                                    )
                                )
                                used_f[i] = used_f[j] = used_f[k] = True
                                break
                        if used_f[i]:
                            break
        except Exception:
            pass

    return boxes


def _mask_red_stamp_pixels(img_rgb: np.ndarray) -> Tuple[np.ndarray, int]:
    """Whiten red / vermilion official stamp ink (朱印・登記官印) while keeping black text intact."""
    import cv2

    out = img_rgb.copy()
    h, w = out.shape[:2]
    if h < 40 or w < 40:
        return (out, 0)

    r = out[:, :, 0].astype(np.int16)
    g = out[:, :, 1].astype(np.int16)
    b = out[:, :, 2].astype(np.int16)
    hsv = cv2.cvtColor(out, cv2.COLOR_RGB2HSV)
    hue = hsv[:, :, 0]
    sat = hsv[:, :, 1]

    # Red / vermilion / crimson hue band (OpenCV H in [0..17] or [160..179])
    red_core = (
        ((hue <= 18) | (hue >= 160))
        & (sat >= 55)
        & ((r - np.maximum(g, b)) >= 30)
        & (r >= 65)
    )
    if int(red_core.sum()) < 60:
        return (out, 0)

    # Group nearby red strokes into cohesive stamp regions
    k = max(7, min(25, int(round(min(h, w) * 0.012)) | 1))
    dilated = cv2.dilate(
        red_core.astype(np.uint8) * 255,
        cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)),
    )
    n_lbl, labels, stats, _ = cv2.connectedComponentsWithStats(dilated, connectivity=8)

    min_dim = max(28, int(round(min(h, w) * 0.025)))
    max_dim = int(round(min(h, w) * 0.30))
    stamp_count = 0

    # Slightly broader red-fringe mask (anti-aliased pink/red edges around stamp strokes,
    # strictly excluding dark neutral black ink where max(r,g,b) < 95 and chroma < 24).
    red_fringe = (
        ((hue <= 22) | (hue >= 156))
        & (sat >= 30)
        & ((r - np.maximum(g, b)) >= 16)
        & (r >= 60)
    )

    for idx in range(1, n_lbl):
        x = int(stats[idx, cv2.CC_STAT_LEFT])
        y = int(stats[idx, cv2.CC_STAT_TOP])
        bw = int(stats[idx, cv2.CC_STAT_WIDTH])
        bh = int(stats[idx, cv2.CC_STAT_HEIGHT])
        if max(bw, bh) < min_dim or max(bw, bh) > max_dim:
            continue
        aspect = bw / max(bh, 1)
        if not (0.45 <= aspect <= 2.25):
            continue
        roi_core = red_core[y : y + bh, x : x + bw]
        if int(roi_core.sum()) < 80:
            continue
        # Whiten only red/vermilion stamp pixels inside this stamp region so any overlapping
        # black text characters remain completely readable!
        roi_fringe = red_fringe[y : y + bh, x : x + bw]
        roi_out = out[y : y + bh, x : x + bw]
        roi_out[roi_fringe] = 255
        stamp_count += 1

    return (out, stamp_count)


def _detect_grayscale_stamp_boxes(
    gray: np.ndarray,
    existing_boxes: Sequence[Tuple[int, int, int, int]],
) -> List[Tuple[int, int, int, int]]:
    """Detect standalone grayscale square seals (角印 / 登記官印) and circular seals (丸印).

    Designed for monochrome / grayscale scans where red color information is lost.
    Strictly distinguishes standalone seals from kanji characters (minimum size >= 4.5% of page
    width) and from table cells (requires isolated contour + closed 4-side frame or high
    circularity + dense seal-script interior).
    """
    import cv2

    h, w = gray.shape[:2]
    if h < 120 or w < 120:
        return []

    adap = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 25, 10
    )
    global_dark = (gray < 170).astype(np.uint8) * 255
    binary = cv2.bitwise_or(adap, global_dark)

    # Clear already-detected QR regions
    for bx0, by0, bx1, by1 in existing_boxes:
        binary[by0:by1, bx0:bx1] = 0

    # Bridge tiny 1-2px breaks on the seal outer ring/frame
    closed = cv2.morphologyEx(
        binary, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    )
    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    min_sz = max(52, int(round(min(w, h) * 0.045)))
    max_sz = int(round(min(w, h) * 0.23))
    boxes: List[Tuple[int, int, int, int]] = []

    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        if bw < min_sz or bh < min_sz or bw > max_sz or bh > max_sz:
            continue
        aspect = bw / float(bh)
        if not (0.78 <= aspect <= 1.28):
            continue

        roi = binary[y : y + bh, x : x + bw]
        if roi.size == 0:
            continue

        # Check inner core ink density (seals contain dense seal-script strokes, not empty boxes)
        mx = max(4, int(round(bw * 0.14)))
        my = max(4, int(round(bh * 0.14)))
        core = roi[my : bh - my, mx : bw - mx]
        if core.size == 0:
            continue
        core_dark = float(np.mean(core > 0))
        if not (0.14 <= core_dark <= 0.82):
            continue

        # Must also have complex internal stroke transitions (rejects simple solid blocks/icons)
        h_trans = float(np.mean(np.abs(np.diff((core > 0).astype(np.int8), axis=1))))
        v_trans = float(np.mean(np.abs(np.diff((core > 0).astype(np.int8), axis=0))))
        if (h_trans + v_trans) < 0.04:
            continue

        # Case 1: Square stamp (角印 / 登記官印) — all 4 outer edges have strong border ink
        edge_t = max(3, int(round(min(bw, bh) * 0.07)))
        top_cov = float(np.mean(np.any(roi[:edge_t, :] > 0, axis=0)))
        bot_cov = float(np.mean(np.any(roi[bh - edge_t :, :] > 0, axis=0)))
        lft_cov = float(np.mean(np.any(roi[:, :edge_t] > 0, axis=1)))
        rgt_cov = float(np.mean(np.any(roi[:, bw - edge_t :] > 0, axis=1)))
        is_square_seal = (
            min(top_cov, bot_cov, lft_cov, rgt_cov) >= 0.62
            and core_dark >= 0.18
        )

        # Case 2: Circular stamp (丸印) — contour perimeter/area circularity is high
        area = float(cv2.contourArea(cnt))
        perim = float(cv2.arcLength(cnt, True))
        circularity = (4.0 * math.pi * area / (perim * perim)) if perim > 1.0 else 0.0
        is_round_seal = circularity >= 0.66 and area >= (bw * bh * 0.55)

        if is_square_seal or is_round_seal:
            pad = 4
            boxes.append(
                (
                    max(0, x - pad),
                    max(0, y - pad),
                    min(w, x + bw + pad),
                    min(h, y + bh + pad),
                )
            )

    return boxes


def mask_qr_and_stamps(
    img_rgb: np.ndarray,
) -> Tuple[np.ndarray, Dict[str, int]]:
    """Mask QR codes and official stamps (red/vermilion seals, grayscale square/round seals)
    out of a scanned image before OCR so they are never misread as gibberish text.

    Preserves exact image dimensions `(H, W, 3)` and preserves black text overlapped by red seals.
    """
    if img_rgb is None or img_rgb.ndim != 3 or img_rgb.shape[2] < 3:
        return (img_rgb, {"qr_count": 0, "red_stamp_count": 0, "gray_stamp_count": 0})

    import cv2

    rgb = img_rgb[:, :, :3].copy()
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)

    # 1. Detect and whiten QR codes
    qr_boxes = _detect_qr_boxes(gray)
    for x0, y0, x1, y1 in qr_boxes:
        rgb[y0:y1, x0:x1] = 255

    # 2. Detect and whiten red / vermilion stamp ink (preserving overlapped black text)
    rgb, red_count = _mask_red_stamp_pixels(rgb)

    # 3. Detect and whiten standalone grayscale square / round seals (for B&W scans)
    gray_after = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    gray_stamp_boxes = _detect_grayscale_stamp_boxes(gray_after, qr_boxes)
    for x0, y0, x1, y1 in gray_stamp_boxes:
        rgb[y0:y1, x0:x1] = 255

    return (
        rgb,
        {
            "qr_count": len(qr_boxes),
            "red_stamp_count": red_count,
            "gray_stamp_count": len(gray_stamp_boxes),
        },
    )


def preprocess_scan_image(
    img_rgb: np.ndarray,
    *,
    remove_watermark: bool = False,
    exclude_qr_and_stamps: bool = True,
) -> np.ndarray:
    """Run pre-OCR scan cleaning in optimal order:
    1. Mask QR codes & red/vermilion/grayscale stamps while RGB color is intact.
    2. Optionally remove security watermarks / background patterns.
    3. Re-check QR & monochrome stamps on the watermark-cleaned image so QR codes or seals
       previously obscured by pale green security patterns are also reliably masked.
    """
    if img_rgb is None or img_rgb.ndim < 2:
        return img_rgb
    out = img_rgb
    if exclude_qr_and_stamps:
        out, _ = mask_qr_and_stamps(out)
    if remove_watermark:
        out = clean_scan_watermark(out)
        if exclude_qr_and_stamps:
            out, _ = mask_qr_and_stamps(out)
    return out


# ---------------------------------------------------------------------------
# 1.5. Pseudo-separator / dashed-line / underline hallucination filter
# ---------------------------------------------------------------------------


def _is_horizontal_separator_crop(
    gray: np.ndarray,
    x: float,
    y: float,
    w: float,
    h: float,
    page_median_h: float,
) -> bool:
    """Return True when an OCR `<LINE>` box actually contains only a thin horizontal
    line, dashed/dotted pseudo-separator (e.g. `ーーーーーーーー`, `--------`, `…………`),
    or cancellation underline rather than genuine characters.

    Uses per-column vertical stroke thickness and collinearity along the fitted line so
    it stays accurate even on slightly skewed scans (up to ~4.5 degrees) while strictly
    protecting all real text (including short kanji like `一`, `二`, and actual `TO TO`).
    """
    img_h, img_w = gray.shape[:2]
    # Must be clearly horizontal and long enough never to match single-character `一`/`-`
    if w < max(56.0, page_median_h * 2.6) or h <= 0 or w < h * 2.2:
        return False

    x0 = max(0, int(math.floor(x)))
    y0 = max(0, int(math.floor(y)))
    x1 = min(img_w, int(math.ceil(x + w)))
    y1 = min(img_h, int(math.ceil(y + h)))
    if (x1 - x0) < 40 or (y1 - y0) < 2:
        return False

    crop = gray[y0:y1, x0:x1]
    bg = float(np.percentile(crop, 90))
    if bg < 80.0:
        return False

    thresh = min(bg - 28.0, 210.0)
    if bg >= 220.0:
        thresh = max(thresh, 175.0)
    ink = crop < thresh
    total_ink = int(ink.sum())
    if total_ink < 12:
        return False

    ys, xs = np.where(ink)
    ink_w = int(xs.max() - xs.min()) + 1
    if ink_w < max(54, int(round(page_median_h * 2.5))):
        return False

    col_has_ink = ink.any(axis=0)
    active_cols = np.where(col_has_ink)[0]
    if active_cols.size < 14:
        return False

    # Measure vertical stroke thickness, run count, and vertical center per active column
    col_spans = np.empty(active_cols.size, dtype=np.float32)
    col_runs = np.empty(active_cols.size, dtype=np.float32)
    col_cys = np.empty(active_cols.size, dtype=np.float32)
    for i, cx in enumerate(active_cols):
        cys = np.where(ink[:, cx])[0]
        col_spans[i] = float(cys[-1] - cys[0] + 1)
        col_runs[i] = float(1 + np.sum(np.diff(cys) > 1)) if cys.size > 1 else 1.0
        col_cys[i] = 0.5 * float(cys[0] + cys[-1])

    p90_span = float(np.percentile(col_spans, 90))
    max_allowed_span = max(7.0, page_median_h * 0.30)
    if p90_span > max_allowed_span:
        return False

    mean_runs = float(np.mean(col_runs))
    if mean_runs > 1.18:
        return False

    if (ink_w / max(p90_span, 1.0)) < 8.0:
        return False

    # Fit straight line y = slope * x + intercept across active columns to allow slight skew
    ax = active_cols.astype(np.float64)
    ay = col_cys.astype(np.float64)
    ax_mean = float(np.mean(ax))
    ay_mean = float(np.mean(ay))
    denom = float(np.sum((ax - ax_mean) ** 2))
    if denom <= 1e-6:
        return False
    slope = float(np.sum((ax - ax_mean) * (ay - ay_mean)) / denom)
    if abs(slope) > 0.08:
        return False
    intercept = ay_mean - slope * ax_mean
    residuals = np.abs(ay - (slope * ax + intercept))
    p90_resid = float(np.percentile(residuals, 90))
    if p90_resid > max(3.0, page_median_h * 0.14):
        return False

    return True


def _rebuild_page_result_from_xml(
    page_result: Dict[str, Any],
    page_elem: ET.Element,
    *,
    markdown_builder: Optional[Any] = None,
) -> Dict[str, Any]:
    """Rebuild synchronized `page_xml`, `text`, `json_lines`, `text_layer_lines`, and `markdown_text`."""
    remaining_lines = list(page_elem.findall(".//LINE"))
    new_texts: List[str] = []
    new_json_lines: List[Dict[str, Any]] = []
    new_text_layer: List[Dict[str, Any]] = []
    for idx, el in enumerate(remaining_lines):
        el.set("ORDER", str(idx))
        txt = str(el.get("STRING") or "")
        x = int(round(float(el.get("X") or 0)))
        y = int(round(float(el.get("Y") or 0)))
        w = int(round(float(el.get("WIDTH") or 0)))
        h = int(round(float(el.get("HEIGHT") or 0)))
        conf = float(el.get("CONF") or 1.0)
        is_vert = str(el.get("IS_VERTICAL") or "").lower() == "true" or h > w
        if txt.strip():
            new_texts.append(txt)
        new_json_lines.append(
            {
                "id": idx + 1,
                "boundingBox": [[x, y], [x, y + h], [x + w, y], [x + w, y + h]],
                "text": txt,
                "isVertical": "true" if is_vert else "false",
                "isTextline": "true",
                "confidence": conf,
            }
        )
        new_text_layer.append(
            {
                "x": x,
                "y": y,
                "width": w,
                "height": h,
                "text": txt,
                "is_vertical": is_vert,
            }
        )

    updated = dict(page_result)
    updated["page_xml"] = ET.tostring(page_elem, encoding="unicode")
    updated["text"] = "\n".join(new_texts)
    updated["json_lines"] = new_json_lines
    updated["text_layer_lines"] = new_text_layer
    if markdown_builder is not None:
        try:
            from .ruby_processor import unescape_ruby_markdown

            updated["markdown_text"] = unescape_ruby_markdown(
                markdown_builder(
                    page_elem,
                    markdown_styles=updated.get("markdown_styles"),
                )
            )
        except Exception:
            updated["markdown_text"] = updated["text"]
    else:
        updated["markdown_text"] = updated["text"]
    return updated


def filter_pseudo_separator_lines(
    page_result: Dict[str, Any],
    img_rgb: Optional[np.ndarray],
    *,
    markdown_builder: Optional[Any] = None,
) -> Dict[str, Any]:
    """Remove OCR `<LINE>` hallucinations caused by horizontal/dashed separator lines or underlines.

    When DEIMv2 mistakenly boxes a horizontal rule, dashed pseudo-separator (`ーーーーーーーー`),
    or cancellation underline, PARSeq hallucinates arbitrary characters (e.g. `TO TO TO...`).
    Inspecting the cropped image pixels reliably identifies and drops these non-text lines
    across `page_xml`, `text`, `json_lines`, `text_layer_lines`, and `markdown_text`.
    """
    if img_rgb is None or img_rgb.ndim < 2:
        return page_result
    page_xml = str(page_result.get("page_xml") or "")
    if not page_xml:
        return page_result

    import cv2

    if img_rgb.ndim == 3:
        gray = cv2.cvtColor(img_rgb[:, :, :3], cv2.COLOR_RGB2GRAY)
    else:
        gray = img_rgb

    try:
        page_elem = ET.fromstring(page_xml)
    except ET.ParseError:
        return page_result

    # Build parent map so we can remove offending <LINE> elements even inside <TEXTBLOCK>/<BLOCK>
    parent_map: Dict[ET.Element, ET.Element] = {}
    for parent in page_elem.iter():
        for child in parent:
            parent_map[child] = parent

    line_elems = list(page_elem.findall(".//LINE"))
    if not line_elems:
        return page_result

    heights = sorted(
        float(el.get("HEIGHT") or 0)
        for el in line_elems
        if float(el.get("HEIGHT") or 0) > 4.0
    )
    if not heights:
        return page_result
    page_median_h = heights[len(heights) // 2]

    removed_coords: List[Tuple[float, float, float, float]] = []
    for el in line_elems:
        x = float(el.get("X") or 0)
        y = float(el.get("Y") or 0)
        w = float(el.get("WIDTH") or 0)
        h = float(el.get("HEIGHT") or 0)
        if _is_horizontal_separator_crop(gray, x, y, w, h, page_median_h):
            parent = parent_map.get(el)
            if parent is not None:
                parent.remove(el)
                removed_coords.append((x, y, x + w, y + h))

    if not removed_coords:
        return page_result

    return _rebuild_page_result_from_xml(
        page_result, page_elem, markdown_builder=markdown_builder
    )


# ---------------------------------------------------------------------------
# 1.6. Wide-spaced / multi-column footer & full-width-tracked line re-OCR
# ---------------------------------------------------------------------------


def _extract_x_runs(col_has_ink: np.ndarray) -> List[Tuple[int, int]]:
    """Return inclusive `(x_start, x_end)` horizontal ink runs from a 1-D boolean array."""
    idx = np.where(col_has_ink)[0]
    if idx.size == 0:
        return []
    splits = np.where(np.diff(idx) > 1)[0]
    starts = np.concatenate(([idx[0]], idx[splits + 1]))
    ends = np.concatenate((idx[splits], [idx[-1]]))
    return [(int(s), int(e)) for s, e in zip(starts, ends)]


def _merge_x_runs(runs: Sequence[Tuple[int, int]], max_gap: int) -> List[Tuple[int, int]]:
    if not runs:
        return []
    merged: List[Tuple[int, int]] = [runs[0]]
    for s, e in runs[1:]:
        ps, pe = merged[-1]
        if (s - pe - 1) <= max_gap:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def _ensure_horizontal_parseq_aspect(sub_crop: np.ndarray) -> np.ndarray:
    """Pad left/right with background color when a short horizontal segment (e.g. `1/3`, `商号`)
    has `h > w * 0.72` so upstream `PARSEQ.preprocess` (`h > w * 0.8`) never misclassifies it
    as vertical text and rotates it 90 degrees CCW."""
    sh, sw = sub_crop.shape[:2]
    min_w = int(math.ceil(sh * 1.45)) + 4
    if sw >= min_w:
        return sub_crop
    pad_total = min_w - sw
    pad_left = pad_total // 2
    pad_right = pad_total - pad_left
    bg_vals = np.percentile(sub_crop, 90, axis=(0, 1)).astype(np.uint8)
    padded = np.empty((sh, sw + pad_total, sub_crop.shape[2]), dtype=np.uint8)
    padded[:, :] = bg_vals
    padded[:, pad_left : pad_left + sw] = sub_crop
    return padded


def _select_best_recognizer(
    est_chars: float,
    recognizer30: Any,
    recognizer50: Any,
    recognizer100: Any,
) -> Any:
    """Pick the PARSeq model whose sequence length best matches the crop's estimated character count."""
    if est_chars <= 22.0:
        return recognizer30 or recognizer50 or recognizer100
    if est_chars <= 42.0:
        return recognizer50 or recognizer100 or recognizer30
    return recognizer100 or recognizer50 or recognizer30


def _compact_wide_tracked_cjk_crop(
    seg_rgb: np.ndarray,
    seg_ink: np.ndarray,
    ink_h: float,
) -> Optional[np.ndarray]:
    """If a horizontal crop contains CJK text with unusually wide inter-character tracking
    (e.g. `御　請　求　書`, `商　号`, or widely tracked footer notes), build a compacted RGB
    crop with natural Japanese kerning (`~0.14 * ink_h`) so PARSeq reads it accurately.

    Returns `None` for normal kerning or Latin/European prose (where words merge into wide
    multi-letter clusters so word spaces are never disturbed).
    """
    runs = _extract_x_runs(seg_ink.any(axis=0))
    if len(runs) < 2:
        return None

    # Merge kanji radicals / Latin word letters within normal intra-glyph / intra-word kerning
    merge_tol = max(2, int(round(ink_h * 0.20)))
    glyphs = _merge_x_runs(runs, merge_tol)
    if len(glyphs) < 2:
        return None

    g_widths = [float(gx1 - gx0 + 1) for gx0, gx1 in glyphs]
    gaps = [float(glyphs[i + 1][0] - glyphs[i][1] - 1) for i in range(len(glyphs) - 1)]
    if not gaps:
        return None

    med_gw = float(np.median(g_widths))
    med_gap = float(np.median(gaps))

    if len(glyphs) == 2:
        # Conservative 2-character CJK label check (e.g. `商　号`, `本　店`, `合　計`):
        # both glyphs must be near-square CJK characters and the gap must be clearly wide
        # yet below the multi-column split threshold.
        if not all(0.72 * ink_h <= gw <= 1.42 * ink_h for gw in g_widths):
            return None
        if not (max(ink_h * 0.52, 9.0) <= gaps[0] < max(ink_h * 1.80, 26.0)):
            return None
    else:
        # 3+ glyphs: ensure clusters are single-character CJK-sized (Latin words are 2..6x ink_h)
        if not (0.55 <= (med_gw / max(ink_h, 1.0)) <= 1.55):
            return None
        wide_cluster_ratio = sum(1 for gw in g_widths if gw > ink_h * 1.85) / len(g_widths)
        if wide_cluster_ratio > 0.25:
            return None
        if med_gap < max(ink_h * 0.34, 6.0):
            return None
        wide_gap_count = sum(1 for g in gaps if g >= max(ink_h * 0.28, 5.0))
        if wide_gap_count < max(2, int(math.ceil(len(gaps) * 0.60))):
            return None

    target_gap = max(3, int(round(ink_h * 0.14)))
    word_gap = max(target_gap + 4, int(round(ink_h * 0.42)))
    word_gap_threshold = max(med_gap * 1.75, ink_h * 0.58)
    margin = max(6, int(round(ink_h * 0.25)))

    out_gaps: List[int] = []
    for g in gaps:
        if len(glyphs) >= 3 and g >= word_gap_threshold:
            out_gaps.append(word_gap)
        else:
            out_gaps.append(min(int(round(g)), target_gap))

    total_w = margin * 2 + sum(gx1 - gx0 + 1 for gx0, gx1 in glyphs) + sum(out_gaps)
    if total_w <= 4 or total_w >= seg_rgb.shape[1] - 2:
        return None

    bg_vals = np.percentile(seg_rgb, 90, axis=(0, 1)).astype(np.uint8)
    canvas = np.empty((seg_rgb.shape[0], total_w, seg_rgb.shape[2]), dtype=np.uint8)
    canvas[:, :] = bg_vals

    cur_x = margin
    for idx, (gx0, gx1) in enumerate(glyphs):
        gw_int = gx1 - gx0 + 1
        canvas[:, cur_x : cur_x + gw_int] = seg_rgb[:, gx0 : gx1 + 1]
        cur_x += gw_int
        if idx < len(out_gaps):
            cur_x += out_gaps[idx]
    return canvas


def _prepare_wide_spaced_line_crops(
    crop_rgb: np.ndarray,
    crop_gray: np.ndarray,
) -> Optional[List[Tuple[np.ndarray, float]]]:
    """Analyze a single horizontal line crop and return `(sub_crop_rgb, est_chars)` items
    ONLY when wide multi-column gaps or wide CJK inter-character tracking are detected.

    Returns `None` for normal lines so they incur zero extra OCR work.
    """
    ch, cw = crop_gray.shape[:2]
    if cw < 40 or ch < 10 or cw < ch * 1.4:
        return None

    bg = float(np.percentile(crop_gray, 90))
    if bg < 80.0:
        return None
    thresh = min(bg - 26.0, 210.0)
    if bg >= 220.0:
        thresh = max(thresh, 175.0)
    ink = crop_gray < thresh
    if int(ink.sum()) < 24:
        return None

    # Exclude 1-2px horizontal table borders that occasionally graze the top/bottom crop edge
    row_cov = ink.mean(axis=1)
    y_top = 0
    while y_top < min(3, ch // 4) and row_cov[y_top] >= 0.80:
        y_top += 1
    y_bot = ch
    while y_bot > max(ch - 3, (ch * 3) // 4) and row_cov[y_bot - 1] >= 0.80:
        y_bot -= 1
    if (y_bot - y_top) < 8:
        return None

    body_ink = ink[y_top:y_bot, :]
    row_counts = body_ink.sum(axis=1)
    active_rows = np.where(row_counts >= 2)[0]
    if active_rows.size < 6:
        active_rows = np.where(row_counts >= 1)[0]
    if active_rows.size < 6:
        return None
    ink_h = float(min(int(active_rows[-1] - active_rows[0] + 1), ch))
    if ink_h < 8.0:
        return None

    runs = _extract_x_runs(body_ink.any(axis=0))
    if len(runs) < 2:
        return None

    # Case A: Check if the ENTIRE line is a single uniformly wide-tracked CJK heading
    # (e.g. `御　　請　　求　　書` where every inter-character gap might even exceed 1.8 * ink_h).
    merge_tol = max(2, int(round(ink_h * 0.20)))
    all_glyphs = _merge_x_runs(runs, merge_tol)
    if len(all_glyphs) >= 3:
        all_gw = [float(gx1 - gx0 + 1) for gx0, gx1 in all_glyphs]
        all_gaps = [
            float(all_glyphs[i + 1][0] - all_glyphs[i][1] - 1)
            for i in range(len(all_glyphs) - 1)
        ]
        med_gw = float(np.median(all_gw))
        med_gap = float(np.median(all_gaps))
        max_gap = max(all_gaps)
        if (
            0.55 <= (med_gw / ink_h) <= 1.55
            and (sum(1 for gw in all_gw if gw > ink_h * 1.85) / len(all_gw)) <= 0.25
            and med_gap >= max(ink_h * 0.34, 6.0)
            and max_gap <= max(med_gap * 1.90, ink_h * 2.40)
        ):
            compacted = _compact_wide_tracked_cjk_crop(crop_rgb, body_ink, ink_h)
            if compacted is not None:
                est_chars = float(compacted.shape[1]) / max(ink_h * 0.85, 1.0)
                return [(compacted, est_chars)]

    # Case B: Split on wide multi-column gaps (e.g. registry footer:
    # `整理番号 今12345       *下線のあるものは抹消事項であることを示す          1/3`)
    split_gap = max(26, int(round(ink_h * 1.80)))
    raw_segments = _merge_x_runs(runs, split_gap - 1)

    # Filter out tiny stray specks
    segments: List[Tuple[int, int]] = []
    min_seg_w = max(4, int(round(ink_h * 0.18)))
    min_seg_ink = max(8, int(round(ink_h * 0.40)))
    for sx0, sx1 in raw_segments:
        sw = sx1 - sx0 + 1
        if sw < min_seg_w and int(body_ink[:, sx0 : sx1 + 1].sum()) < min_seg_ink:
            continue
        segments.append((sx0, sx1))

    if len(segments) >= 2:
        pad = max(3, int(round(ink_h * 0.16)))
        prepared: List[Tuple[np.ndarray, float]] = []
        for sx0, sx1 in segments:
            cx0 = max(0, sx0 - pad)
            cx1 = min(cw, sx1 + 1 + pad)
            seg_rgb = np.ascontiguousarray(crop_rgb[:, cx0:cx1])
            seg_ink = body_ink[:, cx0:cx1]
            compacted = _compact_wide_tracked_cjk_crop(seg_rgb, seg_ink, ink_h)
            final_crop = compacted if compacted is not None else seg_rgb
            est_chars = float(final_crop.shape[1]) / max(ink_h * 0.85, 1.0)
            prepared.append((final_crop, est_chars))
        return prepared

    # Case C: Single segment with wide CJK tracking (including 2-char labels like `商　号`
    # or single lines with both wide tracking and a wider intentional word break).
    compacted = _compact_wide_tracked_cjk_crop(crop_rgb, body_ink, ink_h)
    if compacted is not None:
        est_chars = float(compacted.shape[1]) / max(ink_h * 0.85, 1.0)
        return [(compacted, est_chars)]

    return None


def re_recognize_wide_spaced_lines(
    page_result: Dict[str, Any],
    img_rgb: Optional[np.ndarray],
    *,
    recognizer30: Any = None,
    recognizer50: Any = None,
    recognizer100: Any = None,
    text_transform: Optional[Any] = None,
    markdown_builder: Optional[Any] = None,
) -> Dict[str, Any]:
    """Re-recognize horizontal OCR lines that suffer from wide multi-column gaps
    (e.g. corporate registry footers `整理番号 今xxxxx   *下線のあるものは...   1/3`)
    or wide Japanese inter-character tracking (`御　請　求　書`, `商　号`).

    Normal lines and Western/Latin prose are skipped untouched with zero extra inference cost.
    """
    if img_rgb is None or img_rgb.ndim < 2:
        return page_result
    if recognizer30 is None and recognizer50 is None and recognizer100 is None:
        return page_result
    page_xml = str(page_result.get("page_xml") or "")
    if not page_xml:
        return page_result

    import cv2

    if img_rgb.ndim == 3:
        rgb = img_rgb[:, :, :3]
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    else:
        gray = img_rgb
        rgb = np.stack([gray, gray, gray], axis=-1)

    try:
        page_elem = ET.fromstring(page_xml)
    except ET.ParseError:
        return page_result

    img_h, img_w = gray.shape[:2]
    changed = False

    for el in page_elem.findall(".//LINE"):
        if str(el.get("IS_VERTICAL") or "").lower() == "true":
            continue
        try:
            x = float(el.get("X") or 0)
            y = float(el.get("Y") or 0)
            w = float(el.get("WIDTH") or 0)
            h = float(el.get("HEIGHT") or 0)
        except ValueError:
            continue
        if w < 40.0 or h < 10.0 or w < h * 1.4:
            continue

        x0 = max(0, int(math.floor(x)))
        y0 = max(0, int(math.floor(y)))
        x1 = min(img_w, int(math.ceil(x + w)))
        y1 = min(img_h, int(math.ceil(y + h)))
        if (x1 - x0) < 40 or (y1 - y0) < 10:
            continue

        crop_rgb = rgb[y0:y1, x0:x1]
        crop_gray = gray[y0:y1, x0:x1]
        prepared = _prepare_wide_spaced_line_crops(crop_rgb, crop_gray)
        if not prepared:
            continue

        parts: List[str] = []
        for sub_crop, est_chars in prepared:
            rec = _select_best_recognizer(
                est_chars, recognizer30, recognizer50, recognizer100
            )
            if rec is None:
                continue
            safe_crop = _ensure_horizontal_parseq_aspect(sub_crop)
            try:
                seg_txt = str(rec.read(np.ascontiguousarray(safe_crop)) or "").strip()
            except Exception:
                seg_txt = ""
            if seg_txt:
                if text_transform is not None:
                    seg_txt = text_transform(seg_txt)
                parts.append(seg_txt)

        if not parts:
            continue

        new_text = "  ".join(parts)
        old_text = str(el.get("STRING") or "")
        if new_text and new_text != old_text:
            el.set("STRING", new_text)
            changed = True

    if not changed:
        return page_result

    return _rebuild_page_result_from_xml(
        page_result, page_elem, markdown_builder=markdown_builder
    )


# ---------------------------------------------------------------------------
# 2. Scanned image ruled-table detection (OpenCV morphological grid analysis)
# ---------------------------------------------------------------------------


@dataclass
class _RuleSeg:
    x0: float
    y0: float
    x1: float
    y1: float
    horizontal: bool

    @property
    def length(self) -> float:
        return (self.x1 - self.x0) if self.horizontal else (self.y1 - self.y0)

    @property
    def coord(self) -> float:
        return (self.y0 + self.y1) * 0.5 if self.horizontal else (self.x0 + self.x1) * 0.5


@dataclass
class _OcrLineItem:
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    line_type: str = ""

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) * 0.5

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) * 0.5


def _merge_collinear_rules(rules: List[_RuleSeg], pos_tol: float, gap_tol: float) -> List[_RuleSeg]:
    if not rules:
        return []
    is_h = rules[0].horizontal
    ordered = sorted(
        rules,
        key=lambda r: (r.coord, r.x0 if is_h else r.y0),
    )
    groups: List[List[_RuleSeg]] = []
    for seg in ordered:
        if groups and abs(seg.coord - groups[-1][0].coord) <= pos_tol:
            groups[-1].append(seg)
        else:
            groups.append([seg])

    merged: List[_RuleSeg] = []
    for grp in groups:
        if is_h:
            grp.sort(key=lambda r: r.x0)
            cur_x0, cur_x1 = grp[0].x0, grp[0].x1
            cur_y0, cur_y1 = grp[0].y0, grp[0].y1
            for s in grp[1:]:
                if s.x0 <= cur_x1 + gap_tol:
                    cur_x1 = max(cur_x1, s.x1)
                    cur_y0 = min(cur_y0, s.y0)
                    cur_y1 = max(cur_y1, s.y1)
                else:
                    merged.append(_RuleSeg(cur_x0, cur_y0, cur_x1, cur_y1, True))
                    cur_x0, cur_x1, cur_y0, cur_y1 = s.x0, s.x1, s.y0, s.y1
            merged.append(_RuleSeg(cur_x0, cur_y0, cur_x1, cur_y1, True))
        else:
            grp.sort(key=lambda r: r.y0)
            cur_y0, cur_y1 = grp[0].y0, grp[0].y1
            cur_x0, cur_x1 = grp[0].x0, grp[0].x1
            for s in grp[1:]:
                if s.y0 <= cur_y1 + gap_tol:
                    cur_y1 = max(cur_y1, s.y1)
                    cur_x0 = min(cur_x0, s.x0)
                    cur_x1 = max(cur_x1, s.x1)
                else:
                    merged.append(_RuleSeg(cur_x0, cur_y0, cur_x1, cur_y1, False))
                    cur_x0, cur_x1, cur_y0, cur_y1 = s.x0, s.x1, s.y0, s.y1
            merged.append(_RuleSeg(cur_x0, cur_y0, cur_x1, cur_y1, False))
    return merged


def _cluster_coords(values: Sequence[float], tol: float) -> List[float]:
    if not values:
        return []
    ordered = sorted(values)
    clusters: List[List[float]] = [[ordered[0]]]
    for v in ordered[1:]:
        if v - clusters[-1][-1] <= tol:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    return [sum(c) / len(c) for c in clusters]


def _has_wall(
    rules: Sequence[_RuleSeg],
    coord: float,
    span_start: float,
    span_end: float,
    *,
    pos_tol: float,
    min_cov: float = 0.55,
) -> bool:
    span = max(span_end - span_start, 1.0)
    covered = 0.0
    intervals: List[Tuple[float, float]] = []
    for r in rules:
        if abs(r.coord - coord) > pos_tol:
            continue
        a = max(span_start, r.x0 if r.horizontal else r.y0)
        b = min(span_end, r.x1 if r.horizontal else r.y1)
        if b > a:
            intervals.append((a, b))
    if not intervals:
        return False
    intervals.sort()
    ca, cb = intervals[0]
    for a, b in intervals[1:]:
        if a <= cb + 2.0:
            cb = max(cb, b)
        else:
            covered += cb - ca
            ca, cb = a, b
    covered += cb - ca
    return (covered / span) >= min_cov


def _extract_image_rule_segments(
    img_rgb: np.ndarray,
) -> Tuple[List[_RuleSeg], List[_RuleSeg]]:
    """Extract horizontal and vertical black table rules from a scanned page image.

    Filters out cancellation underlines (抹消下線) inside cells by requiring every kept
    horizontal rule to connect/touch at least two distinct vertical rules (e.g. left border
    to right border, or column divider to right border).
    """
    import cv2

    if img_rgb.ndim == 3:
        gray = cv2.cvtColor(img_rgb[:, :, :3], cv2.COLOR_RGB2GRAY)
    else:
        gray = img_rgb
    h, w = gray.shape[:2]
    if h < 120 or w < 120:
        return ([], [])

    # Combine adaptive threshold + dark threshold so both thin 1px rules and thick 4px rules
    # are captured cleanly without hollowing out.
    adap = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 25, 10
    )
    global_dark = (gray < 175).astype(np.uint8) * 255
    binary = cv2.bitwise_or(adap, global_dark)

    # Extract long horizontal lines (> 4.5% of page width, >= 28px)
    h_len = max(28, int(round(w * 0.045)))
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (h_len, 1))
    h_mask = cv2.morphologyEx(binary, cv2.MORPH_OPEN, h_kernel)
    # Bridge tiny 2-4px scan breaks along the line
    h_mask = cv2.dilate(h_mask, cv2.getStructuringElement(cv2.MORPH_RECT, (7, 1)))

    # Extract long vertical lines (> 2.5% of page height, >= 28px)
    v_len = max(28, int(round(h * 0.025)))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, v_len))
    v_mask = cv2.morphologyEx(binary, cv2.MORPH_OPEN, v_kernel)
    v_mask = cv2.dilate(v_mask, cv2.getStructuringElement(cv2.MORPH_RECT, (1, 7)))

    max_rule_thickness = max(14.0, min(w, h) * 0.015)

    h_raw: List[_RuleSeg] = []
    n_h, _, stats_h, _ = cv2.connectedComponentsWithStats(h_mask, connectivity=8)
    for idx in range(1, n_h):
        x = float(stats_h[idx, cv2.CC_STAT_LEFT])
        y = float(stats_h[idx, cv2.CC_STAT_TOP])
        bw = float(stats_h[idx, cv2.CC_STAT_WIDTH])
        bh = float(stats_h[idx, cv2.CC_STAT_HEIGHT])
        if bw >= h_len and bh <= max_rule_thickness and bw >= bh * 4.0:
            h_raw.append(_RuleSeg(x, y, x + bw, y + bh, True))

    v_raw: List[_RuleSeg] = []
    n_v, _, stats_v, _ = cv2.connectedComponentsWithStats(v_mask, connectivity=8)
    for idx in range(1, n_v):
        x = float(stats_v[idx, cv2.CC_STAT_LEFT])
        y = float(stats_v[idx, cv2.CC_STAT_TOP])
        bw = float(stats_v[idx, cv2.CC_STAT_WIDTH])
        bh = float(stats_v[idx, cv2.CC_STAT_HEIGHT])
        if bh >= v_len and bw <= max_rule_thickness and bh >= bw * 3.0:
            v_raw.append(_RuleSeg(x, y, x + bw, y + bh, False))

    pos_tol = max(6.0, min(w, h) * 0.005)
    gap_tol = max(10.0, min(w, h) * 0.008)
    h_rules = _merge_collinear_rules(h_raw, pos_tol=pos_tol, gap_tol=gap_tol)
    v_rules = _merge_collinear_rules(v_raw, pos_tol=pos_tol, gap_tol=gap_tol)

    if len(v_rules) < 2 or len(h_rules) < 2:
        return ([], [])

    # Critical filter for 履歴事項全部証明書 (corporate registry certificates):
    # Reject cancellation underlines (抹消下線) floating inside a cell by keeping only
    # horizontal rules whose left AND right ends each meet a vertical rule (within touch_tol).
    touch_tol = max(14.0, w * 0.012)
    valid_h: List[_RuleSeg] = []
    for hr in h_rules:
        hy = hr.coord
        touched_vx: List[float] = []
        for vr in v_rules:
            if (vr.y0 - touch_tol) <= hy <= (vr.y1 + touch_tol):
                vx = vr.coord
                if (hr.x0 - touch_tol) <= vx <= (hr.x1 + touch_tol):
                    touched_vx.append(vx)
        if len(touched_vx) < 2:
            continue
        left_ok = any(abs(vx - hr.x0) <= touch_tol for vx in touched_vx)
        right_ok = any(abs(vx - hr.x1) <= touch_tol for vx in touched_vx)
        if left_ok and right_ok:
            valid_h.append(hr)

    # Also keep only vertical rules that intersect at least 2 valid horizontal rules
    valid_v: List[_RuleSeg] = []
    for vr in v_rules:
        vx = vr.coord
        hits = 0
        for hr in valid_h:
            if (
                (hr.x0 - touch_tol) <= vx <= (hr.x1 + touch_tol)
                and (vr.y0 - touch_tol) <= hr.coord <= (vr.y1 + touch_tol)
            ):
                hits += 1
        if hits >= 2:
            valid_v.append(vr)

    return (valid_h, valid_v)


def _extract_ocr_lines_from_page_result(page_result: Dict[str, Any]) -> List[_OcrLineItem]:
    """Extract positioned OCR line items from `page_result['page_xml']` or `json_lines`."""
    items: List[_OcrLineItem] = []
    page_xml = str(page_result.get("page_xml") or "")
    if page_xml:
        try:
            root = ET.fromstring(page_xml)
            for line_el in root.findall(".//LINE"):
                txt = str(line_el.get("STRING") or "").strip()
                if not txt:
                    continue
                x = float(line_el.get("X") or 0)
                y = float(line_el.get("Y") or 0)
                w = float(line_el.get("WIDTH") or 0)
                h = float(line_el.get("HEIGHT") or 0)
                if w <= 0 or h <= 0:
                    continue
                items.append(
                    _OcrLineItem(
                        x0=x,
                        y0=y,
                        x1=x + w,
                        y1=y + h,
                        text=txt,
                        line_type=str(line_el.get("TYPE") or ""),
                    )
                )
        except ET.ParseError:
            items = []

    if not items and isinstance(page_result.get("json_lines"), list):
        for entry in page_result["json_lines"]:
            if not isinstance(entry, dict):
                continue
            txt = str(entry.get("text") or entry.get("contents") or "").strip()
            bb = entry.get("boundingBox")
            if not txt or not isinstance(bb, list) or len(bb) < 4:
                continue
            try:
                xs = [float(p[0]) for p in bb]
                ys = [float(p[1]) for p in bb]
            except Exception:
                continue
            items.append(
                _OcrLineItem(
                    x0=min(xs),
                    y0=min(ys),
                    x1=max(xs),
                    y1=max(ys),
                    text=txt,
                )
            )
    return items


def _detect_cell_align(lines: Sequence[_OcrLineItem], cx0: float, cx1: float) -> str:
    if not lines:
        return "left"
    cw = max(cx1 - cx0, 1.0)
    if len(lines) == 1:
        b = lines[0]
        bw = b.x1 - b.x0
        if bw < cw * 0.72:
            left_gap = b.x0 - cx0
            right_gap = cx1 - b.x1
            if left_gap > cw * 0.25 and right_gap < left_gap * 0.45:
                return "right"
            if abs(left_gap - right_gap) <= max(cw * 0.14, 14.0) and left_gap > cw * 0.12:
                return "center"
    return "left"


def _build_grid_table(
    comp_h: Sequence[_RuleSeg],
    comp_v: Sequence[_RuleSeg],
    lines: Sequence[_OcrLineItem],
    img_w: float,
    img_h: float,
) -> Optional[Tuple[Dict[str, Any], set]]:
    """Build a single HTML/Markdown ruled table with exact rowspan & colspan."""
    tx0 = min(r.x0 for r in comp_h + comp_v)
    ty0 = min(r.y0 for r in comp_h + comp_v)
    tx1 = max(r.x1 for r in comp_h + comp_v)
    ty1 = max(r.y1 for r in comp_h + comp_v)

    if (tx1 - tx0) < img_w * 0.22 or (ty1 - ty0) < img_h * 0.05:
        return None

    grid_tol = max(10.0, min(img_w, img_h) * 0.008)
    wall_pos_tol = max(10.0, min(img_w, img_h) * 0.009)

    xs = _cluster_coords([r.coord for r in comp_v], tol=grid_tol)
    ys_raw = [r.coord for r in comp_h]
    # Handle open-bottom multi-page registry tables where vertical borders continue down
    # past the last horizontal divider without a closing bottom rule.
    max_vy1 = max(r.y1 for r in comp_v)
    if ys_raw and (max_vy1 - max(ys_raw)) > max(24.0, img_h * 0.025):
        ys_raw.append(max_vy1)
    ys = _cluster_coords(ys_raw, tol=grid_tol)

    if len(xs) < 2 or len(ys) < 2:
        return None

    # Drop sliver columns/rows narrower than ~12px
    clean_xs = [xs[0]]
    for x in xs[1:]:
        if (x - clean_xs[-1]) >= max(12.0, img_w * 0.012):
            clean_xs.append(x)
    clean_ys = [ys[0]]
    for y in ys[1:]:
        if (y - clean_ys[-1]) >= max(12.0, img_h * 0.008):
            clean_ys.append(y)
    xs, ys = clean_xs, clean_ys
    if len(xs) < 2 or len(ys) < 2:
        return None

    num_rows = len(ys) - 1
    num_cols = len(xs) - 1
    if num_rows * num_cols > 600:
        return None

    inside_indices = {
        idx
        for idx, ln in enumerate(lines)
        if (tx0 - grid_tol) <= ln.cx <= (tx1 + grid_tol)
        and (ty0 - grid_tol) <= ln.cy <= (ty1 + grid_tol)
    }
    if len(inside_indices) < 2:
        return None

    visited = [[False] * num_cols for _ in range(num_rows)]
    grid_rows: List[List[Tuple[int, int, int, List[_OcrLineItem], str]]] = [
        [] for _ in range(num_rows)
    ]

    for r in range(num_rows):
        for c in range(num_cols):
            if visited[r][c]:
                continue
            cs = 1
            while (c + cs) < num_cols and not visited[r][c + cs]:
                if _has_wall(comp_v, xs[c + cs], ys[r], ys[r + 1], pos_tol=wall_pos_tol):
                    break
                cs += 1
            rs = 1
            while (r + rs) < num_rows:
                if any(visited[r + rs][cc] for cc in range(c, c + cs)):
                    break
                if _has_wall(comp_h, ys[r + rs], xs[c], xs[c + cs], pos_tol=wall_pos_tol):
                    break
                if c > 0 and not _has_wall(
                    comp_v, xs[c], ys[r + rs], ys[r + rs + 1], pos_tol=wall_pos_tol
                ):
                    break
                if (c + cs) < num_cols and not _has_wall(
                    comp_v, xs[c + cs], ys[r + rs], ys[r + rs + 1], pos_tol=wall_pos_tol
                ):
                    break
                rs += 1

            for rr in range(r, r + rs):
                for cc in range(c, c + cs):
                    visited[rr][cc] = True

            cx0, cx1 = xs[c], xs[c + cs]
            cy0, cy1 = ys[r], ys[r + rs]
            c_lines = [
                lines[idx]
                for idx in inside_indices
                if (cx0 - 4.0) <= lines[idx].cx <= (cx1 + 4.0)
                and (cy0 - 4.0) <= lines[idx].cy <= (cy1 + 4.0)
            ]
            # Sort lines inside cell top-to-bottom, merging same-row items left-to-right
            c_lines.sort(key=lambda b: (b.cy, b.x0))
            align = _detect_cell_align(c_lines, cx0, cx1)
            grid_rows[r].append((c, cs, rs, c_lines, align))

    populated_cells = sum(
        1 for row in grid_rows for cell in row if any(b.text.strip() for b in cell[3])
    )
    if populated_cells < 2:
        return None

    # Merge OCR lines that sit on the same horizontal baseline inside a cell (e.g. "取締役  山田太郎")
    def _format_cell_lines(c_lines: Sequence[_OcrLineItem]) -> List[str]:
        if not c_lines:
            return []
        avg_h = sum(max(1.0, b.y1 - b.y0) for b in c_lines) / len(c_lines)
        row_tol = max(avg_h * 0.45, 6.0)
        grouped: List[List[_OcrLineItem]] = []
        for ln in sorted(c_lines, key=lambda b: (b.cy, b.x0)):
            if grouped and abs(ln.cy - grouped[-1][0].cy) <= row_tol:
                grouped[-1].append(ln)
            else:
                grouped.append([ln])
        out_lines: List[str] = []
        for grp in grouped:
            grp.sort(key=lambda b: b.x0)
            out_lines.append(" ".join(b.text.strip() for b in grp if b.text.strip()))
        return [s for s in out_lines if s]

    html_parts: List[str] = ["<table>"]
    md_matrix: List[List[str]] = [[""] * num_cols for _ in range(num_rows)]
    plain_rows: List[str] = []

    for r, row in enumerate(grid_rows):
        html_parts.append("<tr>")
        row_texts: List[str] = []
        for c, cs, rs, c_lines, align in row:
            attrs: List[str] = []
            if cs > 1:
                attrs.append(f'colspan="{cs}"')
            if rs > 1:
                attrs.append(f'rowspan="{rs}"')
            if align in ("center", "right"):
                attrs.append(f'data-align="{align}"')
                attrs.append(f'style="text-align:{align}"')
            attr_str = (" " + " ".join(attrs)) if attrs else ""
            formatted = _format_cell_lines(c_lines)
            cell_html = "<br/>".join(html_escape(s) for s in formatted)
            html_parts.append(f"<td{attr_str}>{cell_html}</td>")

            cell_md = "<br>".join(s.replace("|", "\\|") for s in formatted)
            md_matrix[r][c] = cell_md
            if formatted:
                row_texts.append(" ".join(formatted))
        html_parts.append("</tr>")
        if row_texts:
            plain_rows.append("\t".join(row_texts))
    html_parts.append("</table>")

    # Build GFM Markdown table (if any cell uses rowspan/colspan, keep clean GFM matrix with empty
    # continuation slots so Markdown preview renders a clean aligned grid while Word .docx gets
    # the exact HTML rowspan/colspan!).
    md_lines: List[str] = []
    if md_matrix:
        md_lines.append("| " + " | ".join(md_matrix[0]) + " |")
        md_lines.append("| " + " | ".join([":---"] * num_cols) + " |")
        for row_cells in md_matrix[1:]:
            md_lines.append("| " + " | ".join(row_cells) + " |")

    table_elem = {
        "type": "table",
        "x0": tx0,
        "y0": ty0,
        "x1": tx1,
        "y1": ty1,
        "html": "".join(html_parts),
        "markdown": "\n".join(md_lines),
        "plain_text": "\n".join(plain_rows),
        "row_count": num_rows,
        "col_count": num_cols,
    }
    return (table_elem, inside_indices)


def build_scanned_ruled_table_layout(
    img_rgb: np.ndarray,
    page_result: Dict[str, Any],
) -> Optional[Tuple[List[Dict[str, Any]], str, str, int]]:
    """Detect ruled grid tables directly on a scanned image and build structured layout outputs.

    Returns `(layout_elements, layout_markdown, plain_text, table_count)` when at least one
    high-confidence ruled grid table (e.g. 履歴事項全部証明書 / ruled form) is found, or `None`
    when the page does not contain a ruled grid table (allowing fallback to TableCenterNet).
    """
    if img_rgb is None or img_rgb.ndim < 2:
        return None
    img_h, img_w = float(img_rgb.shape[0]), float(img_rgb.shape[1])
    lines = _extract_ocr_lines_from_page_result(page_result)
    if len(lines) < 2:
        return None

    h_rules, v_rules = _extract_image_rule_segments(img_rgb)
    if len(h_rules) < 2 or len(v_rules) < 2:
        return None

    # Connected components of intersecting H and V rules
    touch_tol = max(14.0, img_w * 0.012)
    n_h = len(h_rules)
    n_v = len(v_rules)
    adj: List[List[int]] = [[] for _ in range(n_h + n_v)]
    for hi, hr in enumerate(h_rules):
        for vi, vr in enumerate(v_rules):
            if (
                (hr.x0 - touch_tol) <= vr.coord <= (hr.x1 + touch_tol)
                and (vr.y0 - touch_tol) <= hr.coord <= (vr.y1 + touch_tol)
            ):
                adj[hi].append(n_h + vi)
                adj[n_h + vi].append(hi)

    seen = [False] * (n_h + n_v)
    tables: List[Dict[str, Any]] = []
    consumed: set = set()

    for start in range(n_h + n_v):
        if seen[start] or not adj[start]:
            continue
        stack = [start]
        seen[start] = True
        ch: List[_RuleSeg] = []
        cv: List[_RuleSeg] = []
        while stack:
            node = stack.pop()
            if node < n_h:
                ch.append(h_rules[node])
            else:
                cv.append(v_rules[node - n_h])
            for nxt in adj[node]:
                if not seen[nxt]:
                    seen[nxt] = True
                    stack.append(nxt)
        if len(ch) < 2 or len(cv) < 2:
            continue
        built = _build_grid_table(ch, cv, lines, img_w, img_h)
        if built is not None:
            tbl, used = built
            tables.append(tbl)
            consumed.update(used)

    if not tables:
        return None

    # Combine non-table lines (e.g. title "履歴事項全部証明書" above, certification note below)
    # with the detected ruled tables in vertical reading order.
    positioned: List[Tuple[float, Dict[str, Any]]] = []
    for tbl in tables:
        positioned.append((float(tbl["y0"]), tbl))

    for idx, ln in enumerate(lines):
        if idx in consumed:
            continue
        txt = ln.text.strip()
        if not txt:
            continue
        # Detect centered title or right-aligned header/footer lines outside the table
        lw = ln.x1 - ln.x0
        align = "left"
        if lw < img_w * 0.65:
            left_m = ln.x0
            right_m = img_w - ln.x1
            if abs(left_m - right_m) <= max(img_w * 0.08, 30.0) and left_m > img_w * 0.14:
                align = "center"
            elif left_m > img_w * 0.45 and right_m < left_m * 0.45:
                align = "right"
        positioned.append(
            (
                ln.y0,
                {
                    "type": "paragraph",
                    "text": txt,
                    "align": align,
                    "heading_level": 1 if (align == "center" and ln.y0 < img_h * 0.18) else 0,
                },
            )
        )

    positioned.sort(key=lambda item: item[0])
    elements: List[Dict[str, Any]] = [item[1] for item in positioned]

    md_chunks: List[str] = []
    plain_chunks: List[str] = []
    for el in elements:
        etype = el["type"]
        if etype == "table":
            md_chunks.append(el["markdown"])
            if el.get("plain_text"):
                plain_chunks.append(el["plain_text"])
        else:
            txt = str(el.get("text") or "").strip()
            if not txt:
                continue
            plain_chunks.append(txt)
            align = el.get("align", "left")
            h_lv = int(el.get("heading_level") or 0)
            if h_lv == 1:
                if align == "center":
                    md_chunks.append(f'<h1 align="center">{html_escape(txt)}</h1>')
                elif align == "right":
                    md_chunks.append(f'<h1 align="right">{html_escape(txt)}</h1>')
                else:
                    md_chunks.append(f"# {txt}")
            elif align == "center":
                md_chunks.append(f'<div align="center">{html_escape(txt)}</div>')
            elif align == "right":
                md_chunks.append(f'<div align="right">{html_escape(txt)}</div>')
            else:
                md_chunks.append(txt)

    return (elements, "\n\n".join(md_chunks), "\n".join(plain_chunks), len(tables))
