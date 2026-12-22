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

    # 2.5. Monochrome (gray) background pattern layer removal (地紋 / guilloche waves, tiled
    # 「複写」 copy-guard text, decorative tint) that survives the color isolation above. Without
    # this, a page-wide gray pattern dominates the Otsu statistics below and stays visible.
    light_layer = _light_pattern_layer_mask(norm)
    if light_layer is not None:
        norm = norm.copy()
        norm[light_layer] = 255.0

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


def _light_pattern_layer_mask(
    gray: np.ndarray,
    *,
    min_page_ratio: float = 0.008,
    min_nonwhite_ratio: float = 0.25,
) -> Optional[np.ndarray]:
    """Return a boolean mask of a page-wide *lighter* printed layer (gray 地紋 waves, tiled
    「複写」/「COPY」 copy-guard text, decorative tint patterns) that sits clearly above the
    page's real text-ink level, or `None` when no such layer exists.

    Genuine text is protected by hysteresis: every pixel within a small radius of a dark ink
    core (anti-aliased edges, thin strokes, and pattern pixels touching characters) is kept.
    A layer is reported only when it is substantial, mostly far from any text core, and
    spread across the page — so ordinary clean scans (whose mid-gray pixels are almost all
    anti-aliasing next to strokes) are never touched.
    """
    import cv2

    if gray is None or gray.ndim != 2:
        return None
    h, w = gray.shape[:2]
    if h < 48 or w < 48:
        return None

    nonwhite = gray < 235.0
    n_nonwhite = int(nonwhite.sum())
    if n_nonwhite < 200:
        return None
    ink_ref = float(np.percentile(gray[nonwhite], 1.0))
    if ink_ref > 110.0:
        # No dark text to anchor against (e.g. a faint pencil page): never strip anything.
        return None
    span = 255.0 - ink_ref
    core_t = ink_ref + 0.30 * span
    mid_t = max(125.0, ink_ref + 0.45 * span)

    core = (gray < core_t).astype(np.uint8)
    if int(core.sum()) < 50:
        return None
    r = max(2, int(round(min(h, w) / 800.0)))
    near_core = cv2.dilate(
        core, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
    ) > 0
    light = (gray >= mid_t) & nonwhite & ~near_core
    n_light = int(light.sum())
    if n_light < min_page_ratio * h * w or n_light < min_nonwhite_ratio * n_nonwhite:
        return None

    # Must be distributed across the page (>= 4 of 3x3 cells), not a single gray logo/photo.
    cells = 0
    for gy in range(3):
        for gx in range(3):
            cell = light[(gy * h) // 3 : ((gy + 1) * h) // 3, (gx * w) // 3 : ((gx + 1) * w) // 3]
            if cell.size and float(cell.mean()) >= 0.003:
                cells += 1
    if cells < 4:
        return None

    # Printed patterns are thin line-work / small glyphs next to bare paper; flat gray fills
    # (table-header shading, photos, gradients) are not patterns and are left alone.
    paper = (gray >= 235.0).astype(np.uint8)
    near_paper = cv2.dilate(paper, np.ones((5, 5), np.uint8)) > 0
    if float((light & near_paper).sum()) < 0.6 * n_light:
        return None

    # Security tints are printed edge-to-edge, so they also cover the page margins, whereas
    # genuine gray-printed text/labels only live inside the text area.
    mh, mw = max(2, int(h * 0.06)), max(2, int(w * 0.08))
    margin = np.zeros((h, w), dtype=bool)
    margin[:mh] = True
    margin[-mh:] = True
    margin[:, :mw] = True
    margin[:, -mw:] = True
    margin_density = float(light[margin].mean())
    center_density = float(light[~margin].mean())
    if center_density <= 0.0 or margin_density < 0.6 * center_density:
        return None
    return light


def remove_dither_dot_pattern(img_rgb: np.ndarray) -> Tuple[np.ndarray, int]:
    """Erase a page-wide *binary dithered* background pattern (地紋 printed on 登記簿 /
    certificate paper and captured by a 1-bit black & white scanner as a field of isolated
    1-2 px black dots).

    Such dot fields are invisible to gray-level watermark logic (every dot is pure black),
    yet they make DEIMv2 box empty paper and PARSeq invent strings such as `0,000000000…`,
    and they turn dashed separators into "tall" ink that escapes the separator filter.

    Only tiny connected components (area scaled to ~4 px at 300 dpi, i.e. far smaller than
    any period, dakuten or `・`) are removed, and only when they are abundant across the page,
    so clean scans and digital renders are returned untouched. Returns `(image, n_removed)`.
    """
    if img_rgb is None or img_rgb.ndim < 2:
        return img_rgb, 0

    import cv2

    if img_rgb.ndim == 3:
        gray = cv2.cvtColor(np.ascontiguousarray(img_rgb[:, :, :3]), cv2.COLOR_RGB2GRAY)
    else:
        gray = img_rgb
    h, w = gray.shape[:2]
    if h < 64 or w < 64:
        return img_rgb, 0

    # Resolution-relative speck size: 4 px area at A4 300 dpi (long side ~3508 px).
    scale = max(h, w) / 3508.0
    max_area = max(2, int(round(4.0 * scale * scale)))

    ink = (gray < 235).astype(np.uint8)  # includes the anti-aliased halo of rendered dots
    n_labels, labels, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    if n_labels <= 1:
        return img_rgb, 0
    areas = stats[:, cv2.CC_STAT_AREA].copy()
    areas[0] = 1 << 30  # background label never counts as a speck
    tiny = areas <= max_area
    n_tiny = int(tiny.sum())
    # Dot count scales with paper area, not pixel count: >= 0.002 dots per 300-dpi pixel².
    paper_px_300dpi = (h * w) / max(scale * scale, 1e-6)
    if n_tiny < max(2000, 0.002 * paper_px_300dpi):
        return img_rgb, 0

    # Must cover the page (>= 6 of 3x3 cells), not just a noisy corner or a halftone photo.
    tiny_mask = tiny[labels]
    cells = 0
    for gy in range(3):
        for gx in range(3):
            cell = tiny_mask[(gy * h) // 3 : ((gy + 1) * h) // 3, (gx * w) // 3 : ((gx + 1) * w) // 3]
            if cell.size and float(cell.mean()) >= 0.001:
                cells += 1
    if cells < 6:
        return img_rgb, 0

    out = np.array(img_rgb, copy=True)
    out[tiny_mask] = 255
    return out, n_tiny


def detect_light_pattern_layer(img: np.ndarray) -> Tuple[bool, float]:
    """Detect a page-wide monochrome background pattern (gray 地紋 / copy-guard layer).

    Complements the pastel-color watermark detector so grayscale scans/copies of 登記簿 and
    certificates also get `remove_watermark` recommended. Returns `(detected, coverage)`.
    """
    if img is None:
        return (False, 0.0)
    arr = np.asarray(img)
    if arr.ndim == 3:
        # max(R, G, B) = black-ink luminance proxy (same as `clean_scan_watermark`)
        gray = arr[:, :, :3].max(axis=2).astype(np.float32)
    elif arr.ndim == 2:
        gray = arr.astype(np.float32)
    else:
        return (False, 0.0)
    mask = _light_pattern_layer_mask(gray)
    if mask is None:
        return (False, 0.0)
    return (True, round(float(mask.mean()), 4))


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

    def _is_plausible_qr_roi(bx0: int, by0: int, bx1: int, by1: int) -> bool:
        """Verify a candidate QR box actually has dense 2D QR module structure and 3 corner
        finder patterns, rejecting OpenCV `QRCodeDetector.detect()` false positives on kanji."""
        roi = gray[by0:by1, bx0:bx1]
        rh, rw = roi.shape[:2]
        if rh < 24 or rw < 24:
            return False
        bg = float(np.percentile(roi, 90))
        if bg < 80.0:
            return False
        thr = min(bg - 26.0, 200.0)
        dark = roi < thr
        overall = float(dark.mean())
        if not (0.24 <= overall <= 0.80):
            return False
        # Every quadrant of a real QR code carries dense modules (unlike sparse text lines)
        mh, mw = rh // 2, rw // 2
        quads = (
            dark[:mh, :mw],
            dark[:mh, mw:],
            dark[mh:, :mw],
            dark[mh:, mw:],
        )
        if min(float(q.mean()) for q in quads) < 0.16:
            return False
        # At least 3 of the 4 outer corners (32% x 32%) must have strong finder-pattern density
        ch, cw = max(6, int(round(rh * 0.32))), max(6, int(round(rw * 0.32)))
        corners = (
            dark[:ch, :cw],
            dark[:ch, rw - cw :],
            dark[rh - ch :, :cw],
            dark[rh - ch :, rw - cw :],
        )
        dense_corners = sum(1 for c in corners if float(c.mean()) >= 0.28)
        if dense_corners < 3:
            return False
        # Must exhibit frequent dark/light transitions along BOTH axes
        d_i8 = dark.astype(np.int8)
        h_trans = float(np.mean(np.abs(np.diff(d_i8, axis=1))))
        v_trans = float(np.mean(np.abs(np.diff(d_i8, axis=0))))
        return min(h_trans, v_trans) >= 0.04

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
        ix0, iy0 = max(0, int(math.floor(bx0))), max(0, int(math.floor(by0)))
        ix1, iy1 = min(w, int(math.ceil(bx1))), min(h, int(math.ceil(by1)))
        if not _is_plausible_qr_roi(ix0, iy0, ix1, iy1):
            return
        pad = max(6, int(round(max(bw, bh) * 0.08)))
        boxes.append(
            (
                max(0, ix0 - pad),
                max(0, iy0 - pad),
                min(w, ix1 + pad),
                min(h, iy1 + pad),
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


def _weighted_median(values: Sequence[float], weights: Sequence[float]) -> float:
    pairs = sorted(zip(values, weights), key=lambda p: p[0])
    total = sum(w for _, w in pairs)
    if total <= 0.0:
        return 0.0
    acc = 0.0
    half = total * 0.5
    for val, w in pairs:
        acc += w
        if acc >= half:
            return float(val)
    return float(pairs[-1][0])


def estimate_scan_skew_angle(
    img_rgb: np.ndarray,
    *,
    min_angle_deg: float = 0.35,
    max_angle_deg: float = 8.0,
) -> float:
    """Estimate fine clockwise scan skew angle in degrees (`+` means image is tilted CW,
    so rotating by `-angle` in OpenCV CCW / `+angle` in `getRotationMatrix2D` straightens it).

    Returns `0.0` for already-straight pages (`|angle| < min_angle_deg`), blank pages,
    or ambiguous images so clean scans are never degraded.
    """
    if img_rgb is None or img_rgb.ndim < 2:
        return 0.0

    import cv2

    if img_rgb.ndim == 3:
        gray = cv2.cvtColor(img_rgb[:, :, :3], cv2.COLOR_RGB2GRAY)
    else:
        gray = img_rgb
    h, w = gray.shape[:2]
    if h < 120 or w < 120:
        return 0.0

    # Downsample large pages for fast, deterministic skew detection (~15ms)
    scale = min(1.0, 1400.0 / float(max(h, w)))
    if scale < 0.99:
        work = cv2.resize(
            gray,
            (max(64, int(round(w * scale))), max(64, int(round(h * scale)))),
            interpolation=cv2.INTER_AREA,
        )
    else:
        work = gray
    wh, ww = work.shape[:2]

    # Trim 4% border to exclude dark scanner edges
    mx, my = max(4, int(ww * 0.04)), max(4, int(wh * 0.04))
    roi = work[my : wh - my, mx : ww - mx]
    rh, rw = roi.shape[:2]
    if rh < 80 or rw < 80:
        return 0.0

    bg = float(np.percentile(roi, 90))
    if bg < 80.0:
        return 0.0
    thresh = min(bg - 28.0, 210.0)
    if bg >= 220.0:
        thresh = max(thresh, 175.0)
    ink = (roi < thresh).astype(np.uint8) * 255
    if int(np.count_nonzero(ink)) < 200:
        return 0.0

    # Signal A: Long straight lines (table rules, form borders, underlined headings)
    edges = cv2.Canny(roi, 60, 160, apertureSize=3)
    min_line_len = max(80, int(round(min(rw, rh) * 0.14)))
    lines = cv2.HoughLinesP(
        edges,
        rho=1,
        theta=math.pi / 720.0,  # 0.25 deg resolution
        threshold=60,
        minLineLength=min_line_len,
        maxLineGap=max(6, int(round(min(rw, rh) * 0.012))),
    )
    if lines is not None and len(lines) >= 4:
        angles: List[float] = []
        weights: List[float] = []
        # Coarse position bucket (orientation, row/column) of each segment, so evidence from a
        # single text row / band (Canny edges along one printed line) cannot drive rotation.
        buckets: List[Tuple[int, int]] = []
        bucket_h = max(4.0, rh * 0.03)
        bucket_w = max(4.0, rw * 0.03)
        for seg in lines[:, 0, :]:
            x1, y1, x2, y2 = float(seg[0]), float(seg[1]), float(seg[2]), float(seg[3])
            dx = x2 - x1
            dy = y2 - y1
            length = math.hypot(dx, dy)
            if length < min_line_len:
                continue
            deg = math.degrees(math.atan2(dy, dx))
            # Fold to [-90, 90)
            while deg >= 90.0:
                deg -= 180.0
            while deg < -90.0:
                deg += 180.0
            # Map near-horizontal or near-vertical lines into [-max_angle, +max_angle]
            if abs(deg) <= max_angle_deg + 0.5:
                angles.append(deg)
                weights.append(length)
                buckets.append((0, int(((y1 + y2) * 0.5) // bucket_h)))
            elif abs(abs(deg) - 90.0) <= max_angle_deg + 0.5:
                v_deg = deg - 90.0 if deg > 0 else deg + 90.0
                angles.append(v_deg)
                weights.append(length)
                buckets.append((1, int(((x1 + x2) * 0.5) // bucket_w)))

        if len(angles) >= 4:
            med = _weighted_median(angles, weights)
            inliers = [
                (a, wt) for a, wt in zip(angles, weights) if abs(a - med) <= 1.2
            ]
            in_buckets = {
                bk for a, bk in zip(angles, buckets) if abs(a - med) <= 1.2
            }
            # Merge adjacent buckets (one thick rule / text row can straddle a boundary).
            distinct_rows = 0
            for kind in (0, 1):
                prev: Optional[int] = None
                for b in sorted(bk[1] for bk in in_buckets if bk[0] == kind):
                    if prev is None or b - prev > 1:
                        distinct_rows += 1
                    prev = b
            if len(inliers) >= 4 and (sum(wt for _, wt in inliers) / max(sum(weights), 1.0)) >= 0.55:
                refined = _weighted_median(
                    [a for a, _ in inliers], [wt for _, wt in inliers]
                )
                # Genuine ruled lines on a tilted scan agree within ~0.3 deg. Incoherent
                # "lines" (wavy 地紋 border bands, dotted footers, text baselines) scatter by
                # ±1 deg and must not trigger a rotation: fall through to the projection sweep.
                in_w = sum(wt for _, wt in inliers)
                spread = sum(abs(a - refined) * wt for a, wt in inliers) / max(in_w, 1.0)
                if spread > 0.35 or distinct_rows < 2:
                    pass
                elif min_angle_deg <= abs(refined) <= max_angle_deg:
                    return round(refined, 3)
                if abs(refined) < min_angle_deg:
                    return 0.0

    # Signal B: Projection-profile variance sweep (handles plain-text scans without rules)
    p_scale = min(1.0, 480.0 / float(max(rh, rw)))
    small = cv2.resize(
        ink,
        (max(48, int(round(rw * p_scale))), max(48, int(round(rh * p_scale)))),
        interpolation=cv2.INTER_AREA,
    )
    sh, sw = small.shape[:2]
    center = (sw * 0.5, sh * 0.5)

    def _proj_score(deg: float) -> float:
        if abs(deg) < 1e-4:
            rot = small
        else:
            mat = cv2.getRotationMatrix2D(center, deg, 1.0)
            rot = cv2.warpAffine(
                small, mat, (sw, sh), flags=cv2.INTER_LINEAR, borderValue=0
            )
        arr = rot.astype(np.float32) * (1.0 / 255.0)
        return max(float(np.var(arr.mean(axis=1))), float(np.var(arr.mean(axis=0))))

    base_score = _proj_score(0.0)
    if base_score <= 1e-6:
        return 0.0

    best_deg = 0.0
    best_score = base_score
    # Coarse search: -8.0 .. +8.0 deg step 0.5
    steps = int(round(max_angle_deg * 2))
    for k in range(-steps, steps + 1):
        deg = k * 0.5
        sc = _proj_score(deg)
        if sc > best_score:
            best_score = sc
            best_deg = deg

    if best_score < base_score * 1.08 or abs(best_deg) < min_angle_deg * 0.5:
        return 0.0

    # Fine search: best_deg - 0.5 .. +0.5 step 0.1
    coarse_best = best_deg
    for dk in range(-5, 6):
        deg = coarse_best + dk * 0.1
        if abs(deg) > max_angle_deg:
            continue
        sc = _proj_score(deg)
        if sc > best_score:
            best_score = sc
            best_deg = deg

    if best_score >= base_score * 1.10 and min_angle_deg <= abs(best_deg) <= max_angle_deg:
        return round(best_deg, 3)
    return 0.0


def deskew_scan_image(
    img_rgb: np.ndarray,
    *,
    min_angle_deg: float = 0.35,
    max_angle_deg: float = 8.0,
) -> Tuple[np.ndarray, float]:
    """Automatically straighten slightly skewed scans (`0.35° <= |angle| <= 8.0°`).

    Returns `(deskewed_img, applied_angle_deg)`. Straight images are returned untouched
    with `applied_angle_deg == 0.0`.
    """
    if img_rgb is None or img_rgb.ndim < 2:
        return (img_rgb, 0.0)

    angle = estimate_scan_skew_angle(
        img_rgb, min_angle_deg=min_angle_deg, max_angle_deg=max_angle_deg
    )
    if abs(angle) < min_angle_deg:
        return (img_rgb, 0.0)

    import cv2

    h, w = img_rgb.shape[:2]
    center = (w * 0.5, h * 0.5)
    # In image coords (+Y down), clockwise tilt `dy/dx > 0` gives positive `angle`.
    # OpenCV `getRotationMatrix2D(center, +angle, 1.0)` rotates counter-clockwise by `angle`,
    # which directly removes clockwise tilt!
    mat = cv2.getRotationMatrix2D(center, angle, 1.0)
    if img_rgb.ndim == 3:
        bg_vals = tuple(int(v) for v in np.percentile(img_rgb[:, :, :3], 90, axis=(0, 1)))
    else:
        bg_vals = (int(np.percentile(img_rgb, 90)),)
    rotated = cv2.warpAffine(
        img_rgb,
        mat,
        (w, h),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=bg_vals,
    )
    return (rotated, angle)


def prepare_upscaled_for_ocr(
    img_rgb: np.ndarray,
    *,
    max_dim_cap: int = 2800,
) -> Tuple[np.ndarray, float]:
    """Upscale low-resolution screenshots / small crops so DEIMv2 and PARSeq receive
    crisp ~28-36px tall characters, returning `(ocr_img, scale_factor)`.

    High-resolution pages (`max(h, w) > 1800` or glyphs already >= 18px tall) are returned
    untouched with `scale_factor == 1.0`.
    """
    if img_rgb is None or img_rgb.ndim < 2:
        return (img_rgb, 1.0)
    h, w = img_rgb.shape[:2]
    max_dim = max(h, w)
    min_dim = min(h, w)
    if min_dim < 20 or max_dim > 1800:
        return (img_rgb, 1.0)

    import cv2

    gray = cv2.cvtColor(img_rgb[:, :, :3], cv2.COLOR_RGB2GRAY) if img_rgb.ndim == 3 else img_rgb
    bg = float(np.percentile(gray, 90))
    if bg < 60.0:
        return (img_rgb, 1.0)
    thresh = min(bg - 26.0, 210.0)
    if bg >= 220.0:
        thresh = max(thresh, 175.0)
    ink = (gray < thresh).astype(np.uint8)
    n_lbl, _labels, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    glyph_heights: List[float] = []
    for idx in range(1, n_lbl):
        area = int(stats[idx, cv2.CC_STAT_AREA])
        bw = int(stats[idx, cv2.CC_STAT_WIDTH])
        bh = int(stats[idx, cv2.CC_STAT_HEIGHT])
        if area < 6 or bh < 5 or bh > int(h * 0.45) or bw > int(w * 0.45):
            continue
        if bw > bh * 6:
            continue  # skip thin horizontal rules
        glyph_heights.append(float(bh))

    if len(glyph_heights) >= 1:
        med_gh = float(np.median(glyph_heights))
        if med_gh >= 18.0:
            return (img_rgb, 1.0)
        desired_scale = 28.0 / max(med_gh, 10.0)
    else:
        # No clear components detected: only upscale genuinely tiny crops
        if max_dim >= 400:
            return (img_rgb, 1.0)
        desired_scale = 2.0

    scale = min(2.0, max(1.5, desired_scale))
    if max_dim * scale > max_dim_cap:
        scale = float(max_dim_cap) / float(max_dim)
    if scale < 1.25:
        return (img_rgb, 1.0)

    new_w = max(w + 1, int(round(w * scale)))
    new_h = max(h + 1, int(round(h * scale)))
    actual_scale = float(new_w) / float(w)
    up = cv2.resize(img_rgb, (new_w, new_h), interpolation=cv2.INTER_CUBIC)
    # Very gentle unsharp mask to preserve crisp kanji stroke edges without ringing
    blurred = cv2.GaussianBlur(up, (0, 0), sigmaX=1.0)
    sharpened = cv2.addWeighted(up, 1.22, blurred, -0.22, 0)
    return (sharpened, actual_scale)


def scale_page_result_coordinates(
    page_result: Dict[str, Any],
    *,
    orig_w: int,
    orig_h: int,
    scale: float,
) -> Dict[str, Any]:
    """Scale OCR coordinates (`page_xml`, `json_lines`, `text_layer_lines`, `img_width/height`)
    back from an upscaled OCR image to the exact original `(orig_w, orig_h)` pixel dimensions."""
    if scale <= 1.01:
        return page_result

    inv = 1.0 / float(scale)
    updated = dict(page_result)
    updated["img_width"] = int(orig_w)
    updated["img_height"] = int(orig_h)

    def _sx(v: float) -> int:
        return max(0, min(orig_w, int(round(v * inv))))

    def _sy(v: float) -> int:
        return max(0, min(orig_h, int(round(v * inv))))

    page_xml = str(updated.get("page_xml") or "")
    if page_xml:
        try:
            page_elem = ET.fromstring(page_xml)
            page_elem.set("WIDTH", str(int(orig_w)))
            page_elem.set("HEIGHT", str(int(orig_h)))
            for el in page_elem.iter():
                if el is page_elem:
                    continue
                if "X" in el.attrib and "WIDTH" in el.attrib:
                    try:
                        x0 = _sx(float(el.get("X") or 0))
                        x1 = _sx(float(el.get("X") or 0) + float(el.get("WIDTH") or 0))
                        el.set("X", str(x0))
                        el.set("WIDTH", str(max(1, x1 - x0)))
                    except ValueError:
                        pass
                if "Y" in el.attrib and "HEIGHT" in el.attrib:
                    try:
                        y0 = _sy(float(el.get("Y") or 0))
                        y1 = _sy(float(el.get("Y") or 0) + float(el.get("HEIGHT") or 0))
                        el.set("Y", str(y0))
                        el.set("HEIGHT", str(max(1, y1 - y0)))
                    except ValueError:
                        pass
            updated["page_xml"] = ET.tostring(page_elem, encoding="unicode")
        except ET.ParseError:
            pass

    new_json_lines: List[Dict[str, Any]] = []
    for item in updated.get("json_lines") or []:
        row = dict(item)
        bbox = row.get("boundingBox")
        if isinstance(bbox, list):
            row["boundingBox"] = [
                [_sx(float(pt[0])), _sy(float(pt[1]))]
                if isinstance(pt, (list, tuple)) and len(pt) >= 2
                else pt
                for pt in bbox
            ]
        new_json_lines.append(row)
    updated["json_lines"] = new_json_lines

    new_text_layer: List[Dict[str, Any]] = []
    for item in updated.get("text_layer_lines") or []:
        row = dict(item)
        if "x" in row:
            x0 = _sx(float(row["x"]))
            w_key = "width" if "width" in row else ("w" if "w" in row else None)
            if w_key is not None:
                x1 = _sx(float(row["x"]) + float(row[w_key]))
                row["width"] = max(1, x1 - x0)
                if w_key != "width":
                    row.pop(w_key, None)
            row["x"] = x0
        if "y" in row:
            y0 = _sy(float(row["y"]))
            h_key = "height" if "height" in row else ("h" if "h" in row else None)
            if h_key is not None:
                y1 = _sy(float(row["y"]) + float(row[h_key]))
                row["height"] = max(1, y1 - y0)
                if h_key != "height":
                    row.pop(h_key, None)
            row["y"] = y0
        new_text_layer.append(row)
    updated["text_layer_lines"] = new_text_layer
    return updated


def preprocess_scan_image(
    img_rgb: np.ndarray,
    *,
    remove_watermark: bool = False,
    exclude_qr_and_stamps: bool = True,
    auto_deskew: bool = True,
    remove_dot_pattern: bool = True,
) -> np.ndarray:
    """Run pre-OCR scan cleaning in optimal order:
    0. Erase page-wide binary dithered 地紋 dot fields (1-bit B&W scans of 登記簿 paper);
       auto-gated, so clean scans are untouched.
    1. Mask QR codes & red/vermilion/grayscale stamps while RGB color is intact.
    2. Optionally remove security watermarks / background patterns.
    3. Re-check QR & monochrome stamps on the watermark-cleaned image so QR codes or seals
       previously obscured by pale green security patterns are also reliably masked.
    4. Automatically deskew slightly tilted scans (`0.35° <= |angle| <= 8.0°`) so table
       grid rules and DEIMv2 line boxes stay cleanly aligned.
    """
    if img_rgb is None or img_rgb.ndim < 2:
        return img_rgb
    out = img_rgb
    if remove_dot_pattern:
        out, _ = remove_dither_dot_pattern(out)
    if exclude_qr_and_stamps:
        out, _ = mask_qr_and_stamps(out)
    if remove_watermark:
        out = clean_scan_watermark(out)
        if exclude_qr_and_stamps:
            out, _ = mask_qr_and_stamps(out)
    if auto_deskew:
        out, _ = deskew_scan_image(out)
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
# 1.55. Background-pattern / decorative-border hallucination filter
# ---------------------------------------------------------------------------

_PATTERN_SYMBOL_CHARS = frozenset("●○◎◯〇◇◆□■△▲▽▼☆★※＊*#＃~〜～=＝+＋|｜/／\\＼_＿^＾§¶")


def _text_repetitiveness(text: str) -> float:
    """`1 - unique/total` over non-space characters (0 for short strings).

    Hallucinations on periodic printed patterns repeat a handful of glyphs
    (`●いひの●ゆのひ●●…`, `CON OF OF OF…`, `複写 複写 複写…`), while real prose does not.
    """
    chars = [c for c in text if not c.isspace()]
    if len(chars) < 6:
        return 0.0
    return 1.0 - len(set(chars)) / float(len(chars))


def _symbol_ratio(text: str) -> float:
    import unicodedata

    chars = [c for c in text if not c.isspace()]
    if not chars:
        return 0.0
    n = 0
    for c in chars:
        if c in _PATTERN_SYMBOL_CHARS or unicodedata.category(c).startswith("S"):
            n += 1
    return n / float(len(chars))


_DASH_LIKE_CHARS = frozenset("-‐‑‒–—―－ーｰ─━_＿=＝~〜～\"'`＂＇|｜Iil1!！.．・")


def _is_cjk_char(c: str) -> bool:
    o = ord(c)
    return (
        0x3040 <= o <= 0x30FF  # kana
        or 0x3400 <= o <= 0x9FFF  # CJK ideographs
        or 0xF900 <= o <= 0xFAFF
        or 0xFF66 <= o <= 0xFF9D
    )


def _is_dash_like_only(text: str) -> bool:
    """Rule / hatch residue such as `--------`, `- - - -`, `111111---1`, `IIIII` (not text)."""
    chars = [c for c in text if not c.isspace()]
    return len(chars) >= 4 and all(c in _DASH_LIKE_CHARS for c in chars)


def _is_latin_gibberish(text: str) -> bool:
    """ASCII-only fragments with letters, such as `CON CON CONTER`, `MARE TON 196 19`,
    `on RS 10M ander --` (on a Japanese page these come from 地紋, not from the text)."""
    chars = [c for c in text if not c.isspace()]
    if len(chars) < 4 or not all(c.isascii() for c in chars):
        return False
    return sum(1 for c in chars if c.isalpha()) >= 3


def _token_repetition(text: str) -> float:
    toks = [t for t in text.split() if len(t) >= 2]
    if len(toks) < 3:
        return 0.0
    return 1.0 - len(set(toks)) / float(len(toks))


def _looks_like_recognition_loop(text: str) -> bool:
    """PARSeq occasionally loops on a clean line (`当社は、当社は、当社は、…`,
    `長期電力価格、長期電力価格、長期電力価勢、…`). Detect a dominant short period."""
    s = "".join(c for c in text if not c.isspace())
    n = len(s)
    if n < 8:
        return False
    for u in range(2, 13):
        if n < 3 * u:
            break
        matched = [s[i] for i in range(n - u) if s[i] == s[i + u]]
        if len(matched) / float(n - u) >= 0.75:
            # A run of one repeated character (`00000`, `ーーーー`) is handled elsewhere, and
            # digit groups (`10,000,000,000`) are legitimately periodic.
            if len(set(s)) <= 2:
                return False
            if not any(_is_cjk_char(c) or c.isalpha() for c in matched):
                return False
            return True
    return False


def _strip_degenerate_runs(text: str) -> str:
    """Remove pattern residue that PARSeq appends to genuine lines:
    - wide-gap pieces made only of dashes / bars (`  ------------`),
    - degenerate runs of one character (`11,0000000000000…`, `X IIIIIIIIIIIII`),
    - trailing dash runs (`調整前行使価額×--------`)."""
    import re

    if not text:
        return text
    pieces = re.split(r"(\s{2,})", text)
    out: List[str] = []
    for piece in pieces:
        if not piece or piece.isspace():
            out.append(piece)
            continue
        if _is_dash_like_only(piece):
            out.append("")
            continue
        # Run of >= 15 identical characters (`000000000000000…`, `IIIIIIIIIIIIIII…`): longer
        # than any genuine number (1兆 = 13 digits) and typical of PARSeq reading a pattern.
        m = re.search(r"(\S)\1{14,}", piece)
        if m:
            head = re.sub(r"[,.\-‐－ー\s]+$", "", piece[: m.start()])
            # A lead-in that is only digits/punctuation (`11,000` of `11,0000000…`) is residue too
            if not any(_is_cjk_char(c) or c.isalpha() for c in head):
                head = ""
            piece = head
        piece = re.sub(r"(?:\s?[-‐－ーｰ─━―_=＝]){6,}\s*$", "", piece)
        out.append(piece)
    cleaned = "".join(out)
    cleaned = re.sub(r"\s{2,}$", "", cleaned)
    cleaned = re.sub(r"^\s{2,}", "", cleaned)
    cleaned = re.sub(r"(\s{2,})(?:\s{2,})+", r"\1", cleaned)
    return cleaned.rstrip()


def _is_pattern_piece(
    seg_txt: str,
    rec: Any,
    crop: np.ndarray,
    *,
    cjk_page: bool = True,
    min_conf: float = 0.0,
) -> bool:
    """True when a recognised piece was read from blank 地紋-printed paper rather than text
    (`CON CON CONTER`, `0,000000…`, `--------` appended after `…切り捨てる。`, or a hatch
    band "recovered" as a missed table-cell line)."""
    if _is_dash_like_only(seg_txt) or not _strip_degenerate_runs(seg_txt).strip():
        return True
    # Genuine print has solid ink; what is left of a removed dot/hatch 地紋 is only faint
    # halo pixels (p1 ~170-255) that PARSeq still turns into `"`, `………`, `ミュニュー`.
    try:
        if crop.size and float(np.percentile(crop, 1)) > 150.0:
            return True
    except Exception:
        pass
    suspicious = (
        _text_repetitiveness(seg_txt) >= 0.6
        or _token_repetition(seg_txt) >= 0.5
        or (_symbol_ratio(seg_txt) >= 0.3 and len(seg_txt) >= 3)
        or (cjk_page and _is_latin_gibberish(seg_txt))
    )
    if not suspicious and min_conf <= 0.0:
        return False
    conf = parseq_mean_confidence(rec, crop)
    if conf is None:
        return False
    return conf < min_conf or (suspicious and conf < 0.9)


def parseq_decode_with_char_confidence(
    recognizer: Any, crop_rgb: np.ndarray
) -> Optional[Tuple[List[str], List[float]]]:
    """Greedy PARSeq decode returning each output character with its softmax probability."""
    charlist = getattr(recognizer, "charlist", None)
    if not charlist:
        return None
    try:
        tensor = recognizer.preprocess(np.ascontiguousarray(crop_rgb))
        logits = recognizer.session.run(
            recognizer.output_names, {recognizer.input_names[0]: tensor}
        )[0][0]
    except Exception:
        return None
    logits = np.asarray(logits, dtype=np.float64)
    if logits.ndim != 2:
        return None
    logits = logits - logits.max(axis=1, keepdims=True)
    probs = np.exp(logits)
    probs /= probs.sum(axis=1, keepdims=True)
    idx = probs.argmax(axis=1)
    chars: List[str] = []
    confs: List[float] = []
    for t, k in enumerate(idx):
        if k == 0:
            break
        if 1 <= k <= len(charlist):
            chars.append(str(charlist[k - 1]))
            confs.append(float(probs[t, k]))
    return chars, confs


def _trim_low_confidence_ascii_tail(
    text: str, recognizer: Any, crop_rgb: np.ndarray
) -> str:
    """`…株券を発行する。 Mar-L Brither 2912, 195` → `…株券を発行する。` when the ASCII tail
    that PARSeq read from the 地紋 beside the sentence has low per-character confidence."""
    import re

    m = re.search(r"([\u3000-\u30ff\u3400-\u9fff\uff01-\uff5e])(\s*[\x21-\x7e][\x20-\x7e]{3,})$", text)
    if not m:
        return text
    tail = m.group(2)
    tail_chars = [c for c in tail if not c.isspace()]
    if sum(1 for c in tail_chars if c.isalpha()) < 3:
        return text
    dec = parseq_decode_with_char_confidence(recognizer, crop_rgb)
    if not dec:
        return text
    chars, confs = dec
    pairs = [(c, p) for c, p in zip(chars, confs) if not c.isspace()]
    n = len(tail_chars)
    if len(pairs) < n or "".join(c for c, _ in pairs[-n:]) != "".join(tail_chars):
        return text
    tail_conf = sum(p for _, p in pairs[-n:]) / float(n)
    if tail_conf < 0.8:
        return text[: m.start(2)].rstrip()
    return text


def parseq_mean_confidence(recognizer: Any, crop_rgb: np.ndarray) -> Optional[float]:
    """Mean softmax probability of PARSeq's greedy decode (characters + end token).

    Upstream `PARSEQ.read()` discards the logits, so ndlocr-lite never exposes a recognition
    confidence (`<LINE CONF>` is the *detector* score). Real text scores ~0.9-1.0; strings
    invented from background patterns typically score ~0.5-0.7.
    """
    try:
        tensor = recognizer.preprocess(np.ascontiguousarray(crop_rgb))
        logits = recognizer.session.run(
            recognizer.output_names, {recognizer.input_names[0]: tensor}
        )[0][0]
    except Exception:
        return None
    logits = np.asarray(logits, dtype=np.float64)
    if logits.ndim != 2 or logits.shape[0] == 0:
        return None
    logits = logits - logits.max(axis=1, keepdims=True)
    probs = np.exp(logits)
    probs /= probs.sum(axis=1, keepdims=True)
    idx = probs.argmax(axis=1)
    stops = np.where(idx == 0)[0]
    end = int(stops[0]) + 1 if stops.size else int(idx.size)
    return float(probs[np.arange(end), idx[:end]].mean())


def filter_background_pattern_lines(
    page_result: Dict[str, Any],
    img_rgb: Optional[np.ndarray],
    *,
    recognizer30: Any = None,
    recognizer50: Any = None,
    recognizer100: Any = None,
    markdown_builder: Optional[Any] = None,
) -> Dict[str, Any]:
    """Drop OCR `<LINE>` hallucinations produced from non-text printing on the paper:
    security tint patterns (地紋), tiled copy-guard text (「複写」), decorative borders and
    ornamental frames on 登記簿 / certificates / award forms.

    A line is removed when either:
      1. **Faint layer** — its darkest ink is far lighter than the page's real text ink
         (e.g. pale gray 「複写 複写 …」 rows), or
      2. **Pattern graphic** — its text is repetitive/symbolic or its ink is noticeably lighter
         than the body text, *and* PARSeq's own recognition confidence is low
         (e.g. `●いひの●ゆのひ●●…` / `CON OF OF OF…` read from a chain-of-circles border).

    Genuine lines (dark ink, confident recognition, natural character variety) are kept,
    including short low-confidence words, numbers like `0100-01-123456`, and gray labels
    that are only moderately lighter than body text.
    """
    if img_rgb is None or img_rgb.ndim < 2:
        return page_result
    page_xml = str(page_result.get("page_xml") or "")
    if not page_xml:
        return page_result

    import cv2

    if img_rgb.ndim == 3:
        rgb = img_rgb[:, :, :3]
        # Luminance (not max-channel) so genuine blue/red printed text stays "dark ink".
        gray = cv2.cvtColor(np.ascontiguousarray(rgb), cv2.COLOR_RGB2GRAY)
    else:
        gray = img_rgb
        rgb = np.stack([gray, gray, gray], axis=-1)

    try:
        page_elem = ET.fromstring(page_xml)
    except ET.ParseError:
        return page_result

    parent_map: Dict[ET.Element, ET.Element] = {}
    for parent in page_elem.iter():
        for child in parent:
            parent_map[child] = parent

    img_h, img_w = gray.shape[:2]
    items: List[Tuple[ET.Element, Tuple[int, int, int, int], float]] = []
    for el in page_elem.findall(".//LINE"):
        try:
            x = float(el.get("X") or 0)
            y = float(el.get("Y") or 0)
            w = float(el.get("WIDTH") or 0)
            h = float(el.get("HEIGHT") or 0)
        except ValueError:
            continue
        x0 = max(0, int(math.floor(x)))
        y0 = max(0, int(math.floor(y)))
        x1 = min(img_w, int(math.ceil(x + w)))
        y1 = min(img_h, int(math.ceil(y + h)))
        if (x1 - x0) < 4 or (y1 - y0) < 4:
            continue
        crop = gray[y0:y1, x0:x1]
        items.append((el, (x0, y0, x1, y1), float(np.percentile(crop, 2))))

    if len(items) < 2:
        return page_result

    # Reference text-ink level: the darker lines on the page. A low percentile (not the median)
    # stays anchored to real text even when pattern lines outnumber it (tiled 「複写」 pages).
    ink_values = sorted(v for _, _, v in items)
    ink_ref = float(np.percentile(ink_values, 15))
    if ink_ref > 110.0:
        return page_result  # whole page is faint: nothing reliable to compare against
    span = 255.0 - ink_ref
    faint_t = max(160.0, ink_ref + 0.62 * span)
    lighter_t = ink_ref + 0.25 * span

    have_rec = any(r is not None for r in (recognizer30, recognizer50, recognizer100))
    recs = [r for r in (recognizer100, recognizer50, recognizer30) if r is not None]

    all_chars = [c for el, _, _ in items for c in str(el.get("STRING") or "") if not c.isspace()]
    cjk_page = bool(all_chars) and (
        sum(1 for c in all_chars if _is_cjk_char(c)) / float(len(all_chars)) >= 0.4
    )
    heights = sorted(
        (y1 - y0) if (x1 - x0) >= (y1 - y0) else (x1 - x0) for _, (x0, y0, x1, y1), _ in items
    )
    median_h = float(heights[len(heights) // 2]) if heights else 0.0

    def _crop_for(box: Tuple[int, int, int, int]) -> Tuple[np.ndarray, float]:
        bx0, by0, bx1, by1 = box
        bw, bh = bx1 - bx0, by1 - by0
        is_vert = bh > bw
        long_side = bh if is_vert else bw
        short_side = bw if is_vert else bh
        est = long_side / max(short_side * 0.85, 1.0)
        c = rgb[by0:by1, bx0:bx1]
        if not is_vert:
            c = _ensure_horizontal_parseq_aspect(c)
        return np.ascontiguousarray(c), est

    def _repair_loop(box: Tuple[int, int, int, int]) -> Optional[str]:
        """Re-read a looping line with every recognizer and two mild image variants."""
        import cv2

        crop, _est = _crop_for(box)
        variants = [crop]
        pad = max(2, crop.shape[0] // 6)
        variants.append(
            cv2.copyMakeBorder(crop, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=(255, 255, 255))
        )
        variants.append(cv2.GaussianBlur(crop, (0, 0), 0.7))
        best: Optional[Tuple[float, str]] = None
        for rec in recs:
            for v in variants:
                try:
                    cand = str(rec.read(np.ascontiguousarray(v)) or "").strip()
                except Exception:
                    continue
                if not cand or _looks_like_recognition_loop(cand):
                    continue
                conf = parseq_mean_confidence(rec, v) or 0.0
                if best is None or conf > best[0] or (
                    abs(conf - best[0]) < 1e-3 and len(cand) > len(best[1])
                ):
                    best = (conf, cand)
        return best[1] if best else None

    removed = 0
    changed = False
    for el, (x0, y0, x1, y1), line_ink in items:
        text = str(el.get("STRING") or "")
        box = (x0, y0, x1, y1)
        bw, bh = x1 - x0, y1 - y0
        short_side = float(min(bw, bh))
        long_side = float(max(bw, bh))
        drop = False

        # 0. PARSeq repetition loop on a (possibly pattern-disturbed) genuine line
        if have_rec and text and _looks_like_recognition_loop(text):
            fixed = _repair_loop(box)
            if fixed and fixed != text:
                text = fixed
                el.set("STRING", text)
                changed = True

        # 1. Strip pattern residue appended to real text (degenerate runs, dash pieces,
        #    low-confidence ASCII tails read from the 地紋 right of a Japanese sentence)
        cleaned = _strip_degenerate_runs(text)
        if have_rec and cjk_page and cleaned and (x1 - x0) >= (y1 - y0):
            crop_t, est_t = _crop_for(box)
            rec_t = _select_best_recognizer(est_t, recognizer30, recognizer50, recognizer100)
            if rec_t is not None:
                cleaned = _trim_low_confidence_ascii_tail(cleaned, rec_t, crop_t)
        if cleaned != text:
            text = cleaned
            el.set("STRING", text)
            changed = True
        nchars = len([c for c in text if not c.isspace()])

        if not text.strip():
            drop = True
        elif line_ink >= faint_t:
            drop = True
        elif nchars > 3.5 * (long_side / max(short_side, 1.0)) + 4.0:
            # Far more characters than the box can physically hold: PARSeq rambling on texture
            drop = True
        elif median_h > 0 and short_side < 0.45 * median_h and (
            _is_latin_gibberish(text)
            or _is_dash_like_only(text)
            or _text_repetitiveness(text) >= 0.5
        ):
            # Tiny boxes (hatch specks near page numbers / rules) holding non-text strings
            drop = True
        else:
            rep = _text_repetitiveness(text)
            sym = _symbol_ratio(text)
            latin_junk = cjk_page and _is_latin_gibberish(text)
            suspicious_text = (
                (rep >= 0.6)
                or (sym >= 0.3 and len(text.strip()) >= 3)
                or _is_dash_like_only(text)
                or _token_repetition(text) >= 0.5
                or latin_junk
            )
            lighter = line_ink >= lighter_t
            if have_rec and (suspicious_text or (lighter and rep >= 0.4)):
                crop_rgb, est_chars = _crop_for(box)
                rec = _select_best_recognizer(est_chars, recognizer30, recognizer50, recognizer100)
                conf = parseq_mean_confidence(rec, crop_rgb) if rec is not None else None
                if rec is not None and suspicious_text:
                    # Whole-box re-read: a dashed separator split into "pieces" by the wide-gap
                    # re-recognizer yields `CON COND PROND …`, but reads as `-----` in one go.
                    try:
                        whole = str(rec.read(crop_rgb) or "").strip()
                    except Exception:
                        whole = ""
                    if whole and (
                        _is_dash_like_only(whole) or not _strip_degenerate_runs(whole).strip()
                    ):
                        conf = 0.0
                if conf is not None:
                    # Near-degenerate repetition (`con of con of …`) and Latin gibberish on a
                    # Japanese page are almost never real text: a modest confidence dip suffices.
                    conf_t = 0.85 if (rep >= 0.75 or latin_junk) else 0.72
                    if conf < conf_t and (suspicious_text or lighter):
                        drop = True
                    elif conf < 0.5:
                        drop = True
            elif not have_rec and suspicious_text and lighter and rep >= 0.6:
                drop = True
        if drop:
            parent = parent_map.get(el)
            if parent is not None:
                parent.remove(el)
                removed += 1

    if not removed and not changed:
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
        # both glyphs must be near-square CJK characters and the gap must be clearly wide.
        if not all(0.68 * ink_h <= gw <= 1.45 * ink_h for gw in g_widths):
            return None
        if not (max(ink_h * 0.50, 9.0) <= gaps[0] <= max(ink_h * 3.20, 48.0)):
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

    # Case A2: 2-character wide-spaced CJK label (e.g. `商　　号`, `本　　店`, `目　　的`)
    # must be checked BEFORE multi-column splitting because registry left-column headers
    # frequently place 2 kanji 2.0..3.0 * ink_h apart.
    if len(all_glyphs) == 2:
        compacted_2 = _compact_wide_tracked_cjk_crop(crop_rgb, body_ink, ink_h)
        if compacted_2 is not None:
            est_chars = float(compacted_2.shape[1]) / max(ink_h * 0.85, 1.0)
            return [(compacted_2, est_chars)]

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


def _split_ultra_long_line_crops(
    crop_rgb: np.ndarray,
    crop_gray: np.ndarray,
    *,
    orig_text_len: int = 0,
    max_chunk_chars: float = 62.0,
) -> Optional[List[Tuple[np.ndarray, float, str]]]:
    """Split an ultra-long single horizontal line (> ~82 estimated chars or >= 88 recognized chars)
    into clean chunks at inter-glyph whitespace near target cut points so PARSeq `recognizer100`
    never silently truncates the end of the line.

    Returns `(sub_crop_rgb, est_chars, join_sep_before)` where `join_sep_before` is `""` for
    tight Japanese intra-line cuts and `" "` when cutting across a word-sized space.
    """
    ch, cw = crop_gray.shape[:2]
    if cw < 240 or ch < 10 or cw < ch * 4.0:
        return None

    bg = float(np.percentile(crop_gray, 90))
    if bg < 80.0:
        return None
    thresh = min(bg - 26.0, 210.0)
    if bg >= 220.0:
        thresh = max(thresh, 175.0)
    ink = crop_gray < thresh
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
        return None
    ink_h = float(min(int(active_rows[-1] - active_rows[0] + 1), ch))
    if ink_h < 8.0:
        return None

    est_total_chars = float(cw) / max(ink_h * 0.85, 1.0)
    if est_total_chars < 82.0 and orig_text_len < 88:
        return None

    runs = _extract_x_runs(body_ink.any(axis=0))
    if len(runs) < 6:
        return None

    n_chunks = max(2, int(math.ceil(max(est_total_chars, float(orig_text_len)) / max_chunk_chars)))
    # Choose cut gaps closest to ideal evenly spaced X coordinates
    cuts: List[Tuple[int, int]] = []  # (cut_x, gap_width)
    x_start = runs[0][0]
    x_end = runs[-1][1]
    span = max(1, x_end - x_start)

    for ci in range(1, n_chunks):
        target_x = x_start + span * (ci / float(n_chunks))
        window = span * (0.20 / float(n_chunks)) + ink_h * 2.5
        best_candidate: Optional[Tuple[float, int, int]] = None
        for r_idx in range(len(runs) - 1):
            g_left = runs[r_idx][1] + 1
            g_right = runs[r_idx + 1][0] - 1
            gap_w = g_right - g_left + 1
            if gap_w < 1:
                continue
            mid_x = (g_left + g_right) * 0.5
            dist = abs(mid_x - target_x)
            if dist > window:
                continue
            # Prefer wider clean gaps close to target_x
            score = gap_w * 2.5 - (dist / max(ink_h, 1.0)) * 0.8
            if best_candidate is None or score > best_candidate[0]:
                best_candidate = (score, int(round(mid_x)), gap_w)
        if best_candidate is not None:
            cut_x, gap_w = best_candidate[1], best_candidate[2]
            if not cuts or cut_x > cuts[-1][0] + int(ink_h * 3):
                cuts.append((cut_x, gap_w))

    if not cuts:
        return None

    pad = max(3, int(round(ink_h * 0.16)))
    bounds: List[Tuple[int, int, str]] = []
    prev_x = 0
    for idx, (cut_x, gap_w) in enumerate(cuts):
        sep = "" if idx == 0 else (" " if cuts[idx - 1][1] >= max(5, int(round(ink_h * 0.34))) else "")
        bounds.append((prev_x, cut_x, sep))
        prev_x = cut_x
    last_sep = " " if cuts[-1][1] >= max(5, int(round(ink_h * 0.34))) else ""
    bounds.append((prev_x, cw, last_sep))

    out_chunks: List[Tuple[np.ndarray, float, str]] = []
    for bx0, bx1, sep in bounds:
        cx0 = max(0, bx0 - (pad if bx0 > 0 else 0))
        cx1 = min(cw, bx1 + (pad if bx1 < cw else 0))
        if (cx1 - cx0) < int(ink_h * 1.5):
            continue
        sub = np.ascontiguousarray(crop_rgb[:, cx0:cx1])
        est_c = float(sub.shape[1]) / max(ink_h * 0.85, 1.0)
        out_chunks.append((sub, est_c, sep))

    return out_chunks if len(out_chunks) >= 2 else None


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
    """Re-recognize horizontal OCR lines that suffer from:
    1. Wide multi-column gaps (e.g. corporate registry footers `整理番号 今xxxxx  *下線...  1/3`),
    2. Wide Japanese inter-character tracking (`御　請　求　書`, `商　号`), or
    3. Ultra-long dense lines (> ~85 chars) that risk PARSeq `recognizer100` tail truncation.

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

    page_chars = [
        c for el in page_elem.findall(".//LINE") for c in str(el.get("STRING") or "") if not c.isspace()
    ]
    cjk_page = bool(page_chars) and (
        sum(1 for c in page_chars if _is_cjk_char(c)) / float(len(page_chars)) >= 0.4
    )

    def _recognize_crop_with_enhancements(
        c_rgb: np.ndarray,
        c_gray: np.ndarray,
        *,
        old_text: str = "",
        force_direct: bool = False,
    ) -> Optional[str]:
        prepared_wide = _prepare_wide_spaced_line_crops(c_rgb, c_gray)
        prepared_items: Optional[List[Tuple[np.ndarray, float, str]]] = None
        if prepared_wide:
            prepared_items = [
                (sub, est, "" if idx == 0 else "  ")
                for idx, (sub, est) in enumerate(prepared_wide)
            ]
        else:
            prepared_items = _split_ultra_long_line_crops(
                c_rgb, c_gray, orig_text_len=len(old_text.strip())
            )
        if not prepared_items:
            if not force_direct:
                return None
            est_c = float(c_rgb.shape[1]) / max(float(c_rgb.shape[0]) * 0.85, 1.0)
            prepared_items = [(c_rgb, est_c, "")]

        pieces: List[Tuple[str, str]] = []
        for sub_crop, est_chars, sep_before in prepared_items:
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
            if seg_txt and len(prepared_items) > 1 and _is_pattern_piece(
                seg_txt, rec, np.ascontiguousarray(safe_crop), cjk_page=cjk_page
            ):
                seg_txt = ""
            if seg_txt:
                if text_transform is not None:
                    seg_txt = text_transform(seg_txt)
                pieces.append((sep_before, seg_txt))

        if not pieces:
            return None
        return "".join(
            (sep if idx > 0 else "") + txt for idx, (sep, txt) in enumerate(pieces)
        )

    # 1. Re-recognize existing horizontal <LINE> elements with wide gaps / tracking / >85 chars
    existing_boxes: List[Tuple[float, float, float, float]] = []
    for el in page_elem.findall(".//LINE"):
        try:
            x = float(el.get("X") or 0)
            y = float(el.get("Y") or 0)
            w = float(el.get("WIDTH") or 0)
            h = float(el.get("HEIGHT") or 0)
        except ValueError:
            continue
        existing_boxes.append((x, y, x + w, y + h))
        if str(el.get("IS_VERTICAL") or "").lower() == "true":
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
        old_text = str(el.get("STRING") or "")
        new_text = _recognize_crop_with_enhancements(
            crop_rgb, crop_gray, old_text=old_text, force_direct=False
        )
        if new_text and new_text != old_text:
            el.set("STRING", new_text)
            changed = True

    # 2. Recover orphan <BLOCK TYPE="柱"> / <BLOCK TYPE="ノンブル"> that upstream DEIMv2
    #    emitted without any child <LINE> (so upstream PARSeq never read those footers/headers!).
    for blk in list(page_elem.findall(".//BLOCK")):
        btype = str(blk.get("TYPE") or "")
        if btype not in ("柱", "ノンブル"):
            continue
        if blk.find(".//LINE") is not None:
            continue
        try:
            bx = float(blk.get("X") or 0)
            by = float(blk.get("Y") or 0)
            bw = float(blk.get("WIDTH") or 0)
            bh = float(blk.get("HEIGHT") or 0)
        except ValueError:
            continue
        if bw < 10.0 or bh < 10.0 or bh > bw * 2.5:
            continue
        # Skip if an existing <LINE> already covers this block
        b_area = max(bw * bh, 1.0)
        overlapped = False
        for ex0, ey0, ex1, ey1 in existing_boxes:
            ix = max(0.0, min(bx + bw, ex1) - max(bx, ex0))
            iy = max(0.0, min(by + bh, ey1) - max(by, ey0))
            if (ix * iy) / b_area >= 0.25:
                overlapped = True
                break
        if overlapped:
            continue

        pad = 4
        x0 = max(0, int(math.floor(bx)) - pad)
        y0 = max(0, int(math.floor(by)) - pad)
        x1 = min(img_w, int(math.ceil(bx + bw)) + pad)
        y1 = min(img_h, int(math.ceil(by + bh)) + pad)
        if (x1 - x0) < 10 or (y1 - y0) < 10:
            continue
        crop_rgb = rgb[y0:y1, x0:x1]
        crop_gray = gray[y0:y1, x0:x1]
        if _is_horizontal_separator_crop(gray, float(x0), float(y0), float(x1 - x0), float(y1 - y0), max(bh, 18.0)):
            continue
        rec_txt = _recognize_crop_with_enhancements(
            crop_rgb, crop_gray, old_text="", force_direct=True
        )
        if rec_txt:
            ln_el = ET.SubElement(blk, "LINE")
            ln_el.set("TYPE", btype)
            ln_el.set("X", str(int(round(bx))))
            ln_el.set("Y", str(int(round(by))))
            ln_el.set("WIDTH", str(int(round(bw))))
            ln_el.set("HEIGHT", str(int(round(bh))))
            ln_el.set("CONF", str(blk.get("CONF") or "0.80"))
            ln_el.set("STRING", rec_txt)
            existing_boxes.append((bx, by, bx + bw, by + bh))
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
    # Printed underline under this line (fractions of its width), e.g. 登記簿の抹消下線
    ul: Optional[Tuple[float, float]] = None

    @property
    def marked_text(self) -> str:
        """Text with underline marks (only for the Markdown / Word renderings)."""
        from .underline import mark_underlined

        return mark_underlined(self.text.strip(), self.ul) if self.ul else self.text.strip()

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
                from .underline import parse_span

                items.append(
                    _OcrLineItem(
                        x0=x,
                        y0=y,
                        x1=x + w,
                        y1=y + h,
                        text=txt,
                        line_type=str(line_el.get("TYPE") or ""),
                        ul=parse_span(line_el.get("UNDERLINE")),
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


def _recover_missed_cell_lines(
    img_rgb: np.ndarray,
    gray: np.ndarray,
    cx0: float,
    cy0: float,
    cx1: float,
    cy1: float,
    existing_lines: Sequence[_OcrLineItem],
    *,
    recognizer30: Any = None,
    recognizer50: Any = None,
    recognizer100: Any = None,
    text_transform: Optional[Any] = None,
    ref_line_h: float = 0.0,
) -> List[_OcrLineItem]:
    """Detect and OCR printed text lines inside a ruled table cell that upstream DEIMv2
    missed (e.g. when DEIMv2 misclassified a large bordered table as `<BLOCK TYPE="図版">`).

    Strictly preserves existing DEIMv2 lines (no duplicates) and filters out cancellation
    underlines (抹消下線) and dashed separators (`ーーーーーーーー`).
    """
    if recognizer30 is None and recognizer50 is None and recognizer100 is None:
        return []
    ih, iw = gray.shape[:2]
    pad_x = max(6, int(round((cx1 - cx0) * 0.015)))
    pad_y = max(6, int(round((cy1 - cy0) * 0.02)))
    ix0 = max(0, int(math.ceil(cx0)) + pad_x)
    iy0 = max(0, int(math.ceil(cy0)) + pad_y)
    ix1 = min(iw, int(math.floor(cx1)) - pad_x)
    iy1 = min(ih, int(math.floor(cy1)) - pad_y)
    if (ix1 - ix0) < 20 or (iy1 - iy0) < 16:
        return []

    cell_gray = gray[iy0:iy1, ix0:ix1]
    bg = float(np.percentile(cell_gray, 90))
    if bg < 80.0:
        return []
    thresh = min(bg - 28.0, 210.0)
    if bg >= 220.0:
        thresh = max(thresh, 175.0)
    ink = cell_gray < thresh
    if int(ink.sum()) < 28:
        return []

    # Group dark rows into horizontal text bands
    row_counts = ink.sum(axis=1)
    y_runs = _extract_x_runs(row_counts >= 3)
    y_bands = _merge_x_runs(y_runs, max_gap=4)

    recovered: List[_OcrLineItem] = []
    for by0_rel, by1_rel in y_bands:
        band_h = by1_rel - by0_rel + 1
        if band_h < 10:
            continue
        band_ink = ink[by0_rel : by1_rel + 1, :]
        if int(band_ink.sum()) < 24:
            continue

        x_runs = _extract_x_runs(band_ink.any(axis=0))
        if not x_runs:
            continue
        bx0_rel = x_runs[0][0]
        bx1_rel = x_runs[-1][1]
        band_w = bx1_rel - bx0_rel + 1
        if band_w < 10:
            continue

        abs_y0 = float(iy0 + by0_rel)
        abs_y1 = float(iy0 + by1_rel + 1)
        abs_x0 = float(ix0 + bx0_rel)
        abs_x1 = float(ix0 + bx1_rel + 1)

        # Skip bands already covered by an existing DEIMv2 OCR line
        already_covered = False
        for ex in existing_lines:
            ov_y = max(0.0, min(abs_y1, ex.y1) - max(abs_y0, ex.y0))
            ov_x = max(0.0, min(abs_x1, ex.x1) - max(abs_x0, ex.x0))
            if ov_y >= band_h * 0.40 and ov_x >= min(band_w, ex.x1 - ex.x0) * 0.35:
                already_covered = True
                break
        if already_covered:
            continue

        # Skip cancellation underlines (抹消下線) & dashed separators (`ーーーーーーーー`)
        if _is_horizontal_separator_crop(
            gray,
            abs_x0,
            abs_y0,
            band_w,
            band_h,
            max(float(band_h), 22.0),
        ):
            continue

        cpad_y = max(4, int(round(band_h * 0.22)))
        cpad_x = max(6, int(round(band_h * 0.25)))
        rx0 = max(ix0, int(math.floor(abs_x0)) - cpad_x)
        ry0 = max(iy0, int(math.floor(abs_y0)) - cpad_y)
        rx1 = min(ix1, int(math.ceil(abs_x1)) + cpad_x)
        ry1 = min(iy1, int(math.ceil(abs_y1)) + cpad_y)
        if (rx1 - rx0) < 12 or (ry1 - ry0) < 10:
            continue

        crop_rgb = np.ascontiguousarray(img_rgb[ry0:ry1, rx0:rx1, :3])
        crop_gray = gray[ry0:ry1, rx0:rx1]

        prepared_wide = _prepare_wide_spaced_line_crops(crop_rgb, crop_gray)
        if prepared_wide:
            items = [
                (sub, est, "" if idx == 0 else "  ")
                for idx, (sub, est) in enumerate(prepared_wide)
            ]
        else:
            long_items = _split_ultra_long_line_crops(crop_rgb, crop_gray)
            if long_items:
                items = long_items
            else:
                est_c = float(crop_rgb.shape[1]) / max(float(band_h) * 0.85, 1.0)
                items = [(crop_rgb, est_c, "")]

        pieces: List[Tuple[str, str]] = []
        for sub_crop, est_chars, sep_before in items:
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
            # No detector box backs these bands up, so a 地紋 / hatch band inside an empty
            # cell must prove itself: confident and not pattern-like.
            # Bands much thinner or taller than a printed text line (hatch slivers, 地紋
            # blobs) must be read with high confidence to count as text.
            odd_band = ref_line_h > 0 and (
                band_h < 0.7 * ref_line_h or band_h > 1.8 * ref_line_h
            )
            meaningful = sum(1 for c in seg_txt if c.isalnum() or _is_cjk_char(c))
            if seg_txt and (
                meaningful < 2
                or _is_pattern_piece(
                    seg_txt,
                    rec,
                    np.ascontiguousarray(safe_crop),
                    min_conf=0.9 if odd_band else 0.6,
                )
            ):
                seg_txt = ""
            if seg_txt:
                if text_transform is not None:
                    seg_txt = text_transform(seg_txt)
                pieces.append((sep_before, seg_txt))

        if pieces:
            txt = "".join(
                (sep if idx > 0 else "") + t for idx, (sep, t) in enumerate(pieces)
            )
            if txt.strip():
                recovered.append(
                    _OcrLineItem(
                        x0=abs_x0,
                        y0=abs_y0,
                        x1=abs_x1,
                        y1=abs_y1,
                        text=txt,
                        line_type="本文",
                    )
                )

    return recovered


def _build_grid_table(
    comp_h: Sequence[_RuleSeg],
    comp_v: Sequence[_RuleSeg],
    lines: Sequence[_OcrLineItem],
    img_w: float,
    img_h: float,
    *,
    img_rgb: Optional[np.ndarray] = None,
    gray: Optional[np.ndarray] = None,
    recognizer30: Any = None,
    recognizer50: Any = None,
    recognizer100: Any = None,
    text_transform: Optional[Any] = None,
) -> Optional[Tuple[Dict[str, Any], set]]:
    """Build a single HTML/Markdown ruled table with exact rowspan & colspan."""
    _line_hs = sorted(
        min(ln.x1 - ln.x0, ln.y1 - ln.y0) for ln in lines if (ln.x1 - ln.x0) > 0 and (ln.y1 - ln.y0) > 0
    ) if lines else []
    ref_line_h = float(_line_hs[len(_line_hs) // 2]) if _line_hs else 0.0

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

    has_rec = recognizer30 is not None or recognizer50 is not None or recognizer100 is not None
    inside_indices = {
        idx
        for idx, ln in enumerate(lines)
        if (tx0 - grid_tol) <= ln.cx <= (tx1 + grid_tol)
        and (ty0 - grid_tol) <= ln.cy <= (ty1 + grid_tol)
    }
    if len(inside_indices) < 2 and not has_rec:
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
            if has_rec and img_rgb is not None and gray is not None:
                missed = _recover_missed_cell_lines(
                    img_rgb,
                    gray,
                    cx0,
                    cy0,
                    cx1,
                    cy1,
                    c_lines,
                    ref_line_h=ref_line_h,
                    recognizer30=recognizer30,
                    recognizer50=recognizer50,
                    recognizer100=recognizer100,
                    text_transform=text_transform,
                )
                if missed:
                    c_lines.extend(missed)
            # Sort lines inside cell top-to-bottom, merging same-row items left-to-right
            c_lines.sort(key=lambda b: (b.cy, b.x0))
            align = _detect_cell_align(c_lines, cx0, cx1)
            grid_rows[r].append((c, cs, rs, c_lines, align))

    populated_cells = sum(
        1 for row in grid_rows for cell in row if any(b.text.strip() for b in cell[3])
    )
    # A printed ruled frame is reproduced even when only one of its cells holds text
    # (e.g. a registry continuation page: empty label column + one large content cell).
    large_frame = (
        num_rows * num_cols >= 2
        and (tx1 - tx0) * (ty1 - ty0) >= img_w * img_h * 0.15
    )
    if populated_cells < (1 if large_frame else 2):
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
            out_lines.append(" ".join(b.marked_text for b in grp if b.text.strip()))
        return [s for s in out_lines if s]

    # Column widths as printed (proportional to the ruled grid), e.g. a registry's narrow
    # label column next to its wide content column
    total_w = max(float(xs[-1] - xs[0]), 1.0)
    colgroup = "".join(
        f'<col style="width:{100.0 * (xs[i + 1] - xs[i]) / total_w:.2f}%"/>' for i in range(num_cols)
    )
    html_parts: List[str] = ["<table>", f"<colgroup>{colgroup}</colgroup>"]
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
            from .underline import strip_underline_marks, to_html_underline

            formatted = _format_cell_lines(c_lines)
            cell_html = "<br/>".join(to_html_underline(html_escape(s)) for s in formatted)
            html_parts.append(f"<td{attr_str}>{cell_html}</td>")

            cell_md = "<br>".join(to_html_underline(s.replace("|", "\\|")) for s in formatted)
            md_matrix[r][c] = cell_md
            if formatted:
                row_texts.append(" ".join(strip_underline_marks(s) for s in formatted))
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
        # The printed frame as a fraction of the page, so Word can put the table where and
        # as wide as it is printed
        "frame_ratio": (
            round(tx0 / max(img_w, 1.0), 5),
            round(ty0 / max(img_h, 1.0), 5),
            round(tx1 / max(img_w, 1.0), 5),
            round(ty1 / max(img_h, 1.0), 5),
        ),
        "html": "".join(html_parts),
        "markdown": "\n".join(md_lines),
        "plain_text": "\n".join(plain_rows),
        "row_count": num_rows,
        "col_count": num_cols,
    }
    return (table_elem, inside_indices)


def _faint_vertical_dividers(gray: Any, frame_v: Sequence[_RuleSeg], frame_h: Sequence[_RuleSeg]) -> List[_RuleSeg]:
    """Column dividers inside a ruled frame that the scan printed too faintly (broken into
    dots on 1-bit scans) for rule extraction, e.g. the line between a registry's label and
    content columns. A divider is a thin, isolated ink column spanning the frame's height;
    a column of left-aligned text is neither thin nor isolated."""
    import numpy as np

    if not frame_v or not frame_h:
        return []
    fx0 = int(min(r.coord for r in frame_v))
    fx1 = int(max(r.coord for r in frame_v))
    fy0 = int(min(r.coord for r in frame_h))
    fy1 = int(max(r.coord for r in frame_h))
    if fx1 - fx0 < 200 or fy1 - fy0 < 400:
        return []
    ink = np.asarray(gray)[fy0 + 12 : fy1 - 12, fx0 + 12 : fx1 - 12] < 140
    if ink.size == 0:
        return []
    col = ink.mean(axis=0)
    band = np.convolve(col, np.ones(3) / 3.0, mode="same")
    known = [r.coord for r in frame_v]
    found: List[_RuleSeg] = []
    for i in np.argsort(band)[::-1]:
        if band[i] < 0.25:
            break
        x = fx0 + 12 + int(i)
        if any(abs(x - k) <= 15 for k in known) or any(abs(x - f.coord) <= 15 for f in found):
            continue
        left = col[max(0, i - 9) : max(0, i - 4)]
        right = col[i + 4 : i + 9]
        neighbour = max(left.mean() if left.size else 0.0, right.mean() if right.size else 0.0)
        if neighbour > 0.08:
            continue  # a column of text, not a thin line
        bins = np.array_split(ink[:, max(0, i - 2) : i + 3].any(axis=1), 20)
        if sum(1 for b in bins if b.size and b.mean() > 0.3) < 16:
            continue
        found.append(_RuleSeg(x0=float(x), y0=float(fy0), x1=float(x), y1=float(fy1), horizontal=False))
    return found


def build_scanned_ruled_table_layout(
    img_rgb: np.ndarray,
    page_result: Dict[str, Any],
    *,
    recognizer30: Any = None,
    recognizer50: Any = None,
    recognizer100: Any = None,
    text_transform: Optional[Any] = None,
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
    has_rec = recognizer30 is not None or recognizer50 is not None or recognizer100 is not None
    if len(lines) < 2 and not has_rec:
        return None

    import cv2

    gray = (
        cv2.cvtColor(img_rgb[:, :, :3], cv2.COLOR_RGB2GRAY)
        if img_rgb.ndim == 3
        else img_rgb
    )
    rgb3 = img_rgb[:, :, :3] if img_rgb.ndim == 3 else np.stack([gray, gray, gray], axis=-1)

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
        cv = cv + _faint_vertical_dividers(gray, cv, ch)
        built = _build_grid_table(
            ch,
            cv,
            lines,
            img_w,
            img_h,
            img_rgb=rgb3,
            gray=gray,
            recognizer30=recognizer30,
            recognizer50=recognizer50,
            recognizer100=recognizer100,
            text_transform=text_transform,
        )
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
        txt = ln.marked_text
        if not ln.text.strip():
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
            from .underline import strip_underline_marks, to_html_underline

            marked = str(el.get("text") or "").strip()
            if not marked:
                continue
            plain_chunks.append(strip_underline_marks(marked))
            txt = marked  # Markdown keeps the printed underline as <u>…</u>
            align = el.get("align", "left")
            h_lv = int(el.get("heading_level") or 0)
            if h_lv == 1:
                if align == "center":
                    md_chunks.append(f'<h1 align="center">{to_html_underline(html_escape(txt))}</h1>')
                elif align == "right":
                    md_chunks.append(f'<h1 align="right">{to_html_underline(html_escape(txt))}</h1>')
                else:
                    md_chunks.append(f"# {to_html_underline(txt)}")
            elif align == "center":
                md_chunks.append(f'<div align="center">{to_html_underline(html_escape(txt))}</div>')
            elif align == "right":
                md_chunks.append(f'<div align="right">{to_html_underline(html_escape(txt))}</div>')
            else:
                md_chunks.append(to_html_underline(txt))

    return (elements, "\n\n".join(md_chunks), "\n".join(plain_chunks), len(tables))
