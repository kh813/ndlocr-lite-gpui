"""Fast document-wide pre-OCR scanner for writing direction and PDF composition.

Scans all pages (or up to 24 evenly spaced representative pages for large books)
immediately when a user selects a file or directory, before OCR starts:
- Detects document writing direction (`vertical`, `horizontal`, `mixed`, `unknown`)
  using PDF text-layer geometry + consecutive glyph step vectors for digital PDFs
  and fast NumPy projection-profile variance for scanned PDFs and image files.
- Summarizes PDF page composition (`embedded_text`, `hybrid`, `full_ocr`) so the UI
  can display recommendations and let the user confirm or override parameters
  before clicking OCR.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .pdf_pipeline import PageAnalysis, analyze_pdf_page


VALID_WRITING_DIRECTIONS = ("auto", "vertical", "horizontal")
_MAX_SAMPLED_PAGES = 24


def normalize_writing_direction(value: Any) -> str:
    val = str(value or "auto").strip().lower()
    if val in VALID_WRITING_DIRECTIONS:
        return val
    return "auto"


def _sample_indices(total: int, max_samples: int = _MAX_SAMPLED_PAGES) -> List[int]:
    if total <= 0:
        return []
    if total <= max_samples:
        return list(range(total))
    if max_samples <= 1:
        return [0]
    step = (total - 1) / float(max_samples - 1)
    indices = sorted({int(round(i * step)) for i in range(max_samples)})
    return indices


def detect_direction_from_embedded_blocks(analysis: PageAnalysis) -> Tuple[str, float]:
    """Infer writing direction from extracted PDF embedded text blocks.

    Handles both multi-character line rects (tall vs wide aspect ratio) and
    single-glyph vertical PDFs (square 1-char rects stepping downward along columns).
    """
    blocks = analysis.embedded_blocks
    if not blocks:
        return ("unknown", 0.0)

    vert_chars = 0
    horiz_chars = 0
    for blk in blocks:
        n_chars = sum(1 for ch in blk.text if not ch.isspace())
        if n_chars <= 0:
            continue
        w = max(blk.x1 - blk.x0, 0.5)
        h = max(blk.y1 - blk.y0, 0.5)
        if h >= w * 1.45 and n_chars >= 2:
            vert_chars += n_chars
        elif w >= h * 1.45 and n_chars >= 2:
            horiz_chars += n_chars

    total_oriented = vert_chars + horiz_chars
    if total_oriented >= 8:
        v_ratio = vert_chars / float(total_oriented)
        if v_ratio >= 0.65:
            return ("vertical", min(1.0, v_ratio))
        if v_ratio <= 0.35:
            return ("horizontal", min(1.0, 1.0 - v_ratio))
        return ("mixed", 0.5)

    # Fallback for glyph-placed PDFs (each character is an individual near-square rect):
    # Measure nearest-neighbor / sequential column vs row alignment among character centers.
    centers = [((b.x0 + b.x1) * 0.5, (b.y0 + b.y1) * 0.5, b.x1 - b.x0, b.y1 - b.y0) for b in blocks]
    if len(centers) >= 4:
        widths = sorted(max(c[2], 1.0) for c in centers)
        heights = sorted(max(c[3], 1.0) for c in centers)
        med_w = widths[len(widths) // 2]
        med_h = heights[len(heights) // 2]

        # Count how many glyphs have a close neighbor directly below vs directly to the right
        vert_links = 0
        horiz_links = 0
        # Cap O(N^2) work for dense pages while staying exact for typical pages
        sample = centers[:300]
        for i, (cx, cy, _w, _h) in enumerate(sample):
            best_v = False
            best_h = False
            for j, (ox, oy, _ow, _oh) in enumerate(sample):
                if i == j:
                    continue
                dx = abs(ox - cx)
                dy = abs(oy - cy)
                if dx <= med_w * 0.45 and 0.3 * med_h <= (oy - cy) <= med_h * 2.2:
                    best_v = True
                if dy <= med_h * 0.45 and 0.3 * med_w <= (ox - cx) <= med_w * 2.2:
                    best_h = True
                if best_v and best_h:
                    break
            if best_v and not best_h:
                vert_links += 1
            elif best_h and not best_v:
                horiz_links += 1

        total_links = vert_links + horiz_links
        if total_links >= 4:
            v_ratio = vert_links / float(total_links)
            if v_ratio >= 0.62:
                return ("vertical", min(1.0, v_ratio))
            if v_ratio <= 0.38:
                return ("horizontal", min(1.0, 1.0 - v_ratio))

    return ("unknown", 0.0)


def detect_direction_from_grayscale_array(gray: Any, np_mod: Any) -> Tuple[str, float]:
    """Infer writing direction of a scanned page image via projection-profile variance.

    Vertical Japanese text has prominent vertical white gutters between columns
    (high X-projection variance relative to Y-projection variance), whereas
    horizontal text has prominent horizontal white gutters between lines.
    """
    arr = np_mod.asarray(gray)
    if arr.ndim == 3:
        arr = arr[:, :, :3].mean(axis=2)
    h, w = arr.shape[:2]
    if h < 32 or w < 32:
        return ("unknown", 0.0)

    # Trim 5% outer page border to avoid scan shadow edges
    my, mx = max(1, int(h * 0.05)), max(1, int(w * 0.05))
    roi = arr[my : h - my, mx : w - mx]
    if roi.size == 0:
        return ("unknown", 0.0)

    # Adaptive ink threshold relative to page background luminance
    bg = float(np_mod.percentile(roi, 85))
    thresh = max(40.0, min(225.0, bg - 35.0))
    ink = (roi < thresh).astype(np_mod.float32)
    ink_count = float(ink.sum())
    if ink_count < 80.0:
        return ("unknown", 0.0)

    ys, xs = np_mod.where(ink > 0)
    sub = ink[int(ys.min()) : int(ys.max()) + 1, int(xs.min()) : int(xs.max()) + 1]
    if sub.shape[0] < 24 or sub.shape[1] < 24:
        return ("unknown", 0.0)

    # Compute normalized variance of column projection (x_proj) vs row projection (y_proj)
    x_proj = sub.mean(axis=0)
    y_proj = sub.mean(axis=1)
    mean_ink = float(sub.mean())
    denom = mean_ink * mean_ink + 1e-6
    x_var = float(np_mod.var(x_proj)) / denom
    y_var = float(np_mod.var(y_proj)) / denom

    # Also inspect fraction of near-empty white gutter bands along each axis
    gutter_thr = max(0.005, mean_ink * 0.15)
    x_gutters = float((x_proj <= gutter_thr).mean())
    y_gutters = float((y_proj <= gutter_thr).mean())

    ratio = x_var / (y_var + 1e-6)
    # Combine variance ratio with gutter ratio for stability on noisy scans
    gutter_ratio = (x_gutters + 0.05) / (y_gutters + 0.05)
    combined = ratio * (gutter_ratio ** 0.35)

    if combined >= 1.32:
        conf = min(0.98, 0.55 + 0.43 * min(1.0, (combined - 1.0) / 2.5))
        return ("vertical", round(conf, 3))
    if combined <= 0.76:
        inv = 1.0 / max(combined, 1e-4)
        conf = min(0.98, 0.55 + 0.43 * min(1.0, (inv - 1.0) / 2.5))
        return ("horizontal", round(conf, 3))
    return ("mixed", 0.5)


def detect_watermark_from_rgb_array(rgb: Any, np_mod: Any) -> Tuple[bool, float]:
    """Detect full-page pale pastel security watermarks / copy-guard patterns
    (e.g. pale green/blue/cyan 「法務局」「複写」 backgrounds on official certificates).

    Strictly rejects:
      - Clean B&W scans or digital documents
      - Localized corner logos or red stamps (requires pastel pattern distributed across >= 4 of 3x3 cells)
      - Full-color photographs / brochures (requires white paper background >= 30% and low vivid saturation)
    """
    arr = np_mod.asarray(rgb)
    if arr.ndim != 3 or arr.shape[2] < 3:
        return (False, 0.0)
    h, w = arr.shape[:2]
    if h < 48 or w < 48:
        return (False, 0.0)

    my, mx = max(2, int(h * 0.06)), max(2, int(w * 0.06))
    roi = arr[my : h - my, mx : w - mx, :3].astype(np_mod.int16)
    rh, rw = roi.shape[:2]
    if rh < 30 or rw < 30:
        return (False, 0.0)

    r = roi[:, :, 0]
    g = roi[:, :, 1]
    b = roi[:, :, 2]
    max_ch = np_mod.maximum(np_mod.maximum(r, g), b)
    min_ch = np_mod.minimum(np_mod.minimum(r, g), b)
    chroma = max_ch - min_ch

    # Must look like a document page with substantial white/light paper and low vivid photo area
    white_ratio = float(((min_ch >= 220) | ((max_ch >= 235) & (chroma <= 18))).mean())
    if white_ratio < 0.30:
        return (False, 0.0)
    vivid_ratio = float((chroma > 110).mean())
    if vivid_ratio > 0.12:
        return (False, 0.0)

    # Pale pastel security pattern band (e.g. pale green (155..215, 195..240, 160..215))
    pastel = (
        (max_ch >= 145)
        & (min_ch >= 95)
        & (min_ch <= 238)
        & (chroma >= 14)
        & (chroma <= 98)
    )
    pastel_ratio = float(pastel.mean())
    if not (0.03 <= pastel_ratio <= 0.65):
        return _detect_monochrome_pattern(arr)

    # Must be spatially distributed across the page (>= 4 cells of a 3x3 grid)
    distributed_cells = 0
    for gy in range(3):
        y0 = (gy * rh) // 3
        y1 = ((gy + 1) * rh) // 3
        for gx in range(3):
            x0 = (gx * rw) // 3
            x1 = ((gx + 1) * rw) // 3
            cell = pastel[y0:y1, x0:x1]
            if cell.size > 0 and float(cell.mean()) >= 0.015:
                distributed_cells += 1

    if distributed_cells < 4:
        return _detect_monochrome_pattern(arr)
    return (True, round(min(1.0, pastel_ratio * 3.0), 3))


def _detect_monochrome_pattern(arr: Any) -> Tuple[bool, float]:
    """Gray (non-colored) 地紋 / tiled 「複写」 copy-guard layers on grayscale scans & copies."""
    try:
        from .scan_preprocess import detect_light_pattern_layer

        detected, coverage = detect_light_pattern_layer(arr)
    except Exception:
        return (False, 0.0)
    return (bool(detected), round(min(1.0, float(coverage) * 3.0), 3) if detected else 0.0)


def analyze_document(
    *,
    pdf_paths: Sequence[str],
    image_paths: Sequence[str],
    preview_paths: Sequence[str],
    open_pdf_fn: Any,
    pil_image_mod: Any,
    np_mod: Any,
    max_samples: int = _MAX_SAMPLED_PAGES,
) -> Dict[str, Any]:
    """Scan loaded PDFs and/or images to summarize writing direction and PDF composition."""
    vertical_pages = 0
    horizontal_pages = 0
    mixed_pages = 0
    unknown_pages = 0
    watermark_pages = 0
    pdf_strategy_counts: Dict[str, int] = {
        "embedded_text": 0,
        "hybrid": 0,
        "full_ocr": 0,
    }
    total_pages = 0
    scanned_pages = 0

    # 1. Inspect PDF documents
    pdf_items: List[Tuple[str, int]] = []
    for pdf_path in pdf_paths:
        try:
            doc = open_pdf_fn(pdf_path)
            try:
                cnt = len(doc)
            finally:
                doc.close()
        except Exception:
            cnt = 0
        if cnt > 0:
            pdf_items.append((pdf_path, cnt))
            total_pages += cnt

    total_pages += len(image_paths)

    if total_pages == 0:
        return {
            "total_pages": 0,
            "scanned_pages": 0,
            "detected_direction": "unknown",
            "confidence": 0.0,
            "vertical_pages": 0,
            "horizontal_pages": 0,
            "mixed_pages": 0,
            "unknown_pages": 0,
            "recommended_writing_direction": "auto",
            "recommended_pdf_mode": "smart",
            "watermark_detected": False,
            "watermark_pages": 0,
            "recommended_remove_watermark": False,
            "pdf_strategy_counts": pdf_strategy_counts,
            "summary_ja": "文書が読み込まれていません",
            "summary_en": "No document loaded",
        }

    # Budget samples proportionally across PDFs and standalone images
    pdf_total = sum(cnt for _, cnt in pdf_items)
    pdf_budget = max(1, int(round(max_samples * pdf_total / total_pages))) if pdf_total else 0
    img_budget = max(0, max_samples - pdf_budget)

    preview_cursor = 0
    for pdf_path, cnt in pdf_items:
        doc_budget = max(1, int(round(pdf_budget * cnt / max(pdf_total, 1))))
        indices = _sample_indices(cnt, doc_budget)
        try:
            doc = open_pdf_fn(pdf_path)
        except Exception:
            preview_cursor += cnt
            continue
        try:
            for idx in indices:
                scanned_pages += 1
                page = doc[idx]
                try:
                    analysis = analyze_pdf_page(page, idx, pdf_mode="smart")
                    pdf_strategy_counts[analysis.strategy] = (
                        pdf_strategy_counts.get(analysis.strategy, 0) + 1
                    )
                    direction, _conf = ("unknown", 0.0)
                    rgb_thumb = None
                    if analysis.embedded_blocks:
                        direction, _conf = detect_direction_from_embedded_blocks(analysis)
                    if direction == "unknown" or analysis.strategy in ("full_ocr", "hybrid"):
                        # Use already-rendered preview if available, else render low-DPI thumbnail
                        preview_idx = preview_cursor + idx
                        if 0 <= preview_idx < len(preview_paths) and Path(preview_paths[preview_idx]).is_file():
                            try:
                                with pil_image_mod.open(preview_paths[preview_idx]) as pim:
                                    rgb_thumb = np_mod.asarray(pim.convert("RGB"))
                            except Exception:
                                rgb_thumb = None
                        if rgb_thumb is None:
                            bmp = page.render(scale=96.0 / 72.0)
                            rgb_thumb = np_mod.asarray(bmp.to_pil().convert("RGB"))
                        if direction == "unknown":
                            direction, _conf = detect_direction_from_grayscale_array(rgb_thumb, np_mod)
                        if analysis.strategy in ("full_ocr", "hybrid"):
                            has_wm, _wm_sc = detect_watermark_from_rgb_array(rgb_thumb, np_mod)
                            if has_wm:
                                watermark_pages += 1
                finally:
                    page.close()

                if direction == "vertical":
                    vertical_pages += 1
                elif direction == "horizontal":
                    horizontal_pages += 1
                elif direction == "mixed":
                    mixed_pages += 1
                else:
                    unknown_pages += 1
        finally:
            doc.close()
        preview_cursor += cnt

    # 2. Inspect standalone images
    if image_paths and img_budget > 0:
        img_indices = _sample_indices(len(image_paths), img_budget)
        for idx in img_indices:
            scanned_pages += 1
            direction = "unknown"
            try:
                from PIL import ImageOps

                with pil_image_mod.open(image_paths[idx]) as pim:
                    pim = ImageOps.exif_transpose(pim)
                    # Downsample very large images for fast scanning
                    if max(pim.size) > 1200:
                        pim = pim.copy()
                        pim.thumbnail((1200, 1200))
                    rgb_thumb = np_mod.asarray(pim.convert("RGB"))
                direction, _conf = detect_direction_from_grayscale_array(rgb_thumb, np_mod)
                has_wm, _wm_sc = detect_watermark_from_rgb_array(rgb_thumb, np_mod)
                if has_wm:
                    watermark_pages += 1
            except Exception:
                direction = "unknown"

            if direction == "vertical":
                vertical_pages += 1
            elif direction == "horizontal":
                horizontal_pages += 1
            elif direction == "mixed":
                mixed_pages += 1
            else:
                unknown_pages += 1

    # Aggregate document-level verdict
    decided = vertical_pages + horizontal_pages + mixed_pages
    if decided == 0:
        detected = "unknown"
        confidence = 0.0
        recommended_dir = "auto"
    else:
        v_share = vertical_pages / float(decided)
        h_share = horizontal_pages / float(decided)
        if v_share >= 0.6 and vertical_pages > horizontal_pages:
            detected = "vertical"
            confidence = round(v_share, 3)
            recommended_dir = "vertical"
        elif h_share >= 0.6 and horizontal_pages > vertical_pages:
            detected = "horizontal"
            confidence = round(h_share, 3)
            recommended_dir = "horizontal"
        else:
            detected = "mixed"
            confidence = round(max(v_share, h_share, 0.5), 3)
            recommended_dir = "auto"

    # Build human-readable JA/EN summaries
    dir_ja = {
        "vertical": "縦書き",
        "horizontal": "横書き",
        "mixed": "縦横混在",
        "unknown": "判定不能",
    }[detected]
    dir_en = {
        "vertical": "Vertical",
        "horizontal": "Horizontal",
        "mixed": "Mixed",
        "unknown": "Unknown",
    }[detected]

    pdf_parts_ja: List[str] = []
    pdf_parts_en: List[str] = []
    if pdf_total > 0:
        if pdf_strategy_counts["embedded_text"] and not pdf_strategy_counts["full_ocr"] and not pdf_strategy_counts["hybrid"]:
            pdf_parts_ja.append("テキスト埋め込みPDF")
            pdf_parts_en.append("Digital text PDF")
        elif pdf_strategy_counts["full_ocr"] and not pdf_strategy_counts["embedded_text"] and not pdf_strategy_counts["hybrid"]:
            pdf_parts_ja.append("スキャン画像PDF")
            pdf_parts_en.append("Scanned PDF")
        else:
            pdf_parts_ja.append("ハイブリッドPDF")
            pdf_parts_en.append("Hybrid PDF")
        recommended_pdf_mode = "smart"
    else:
        pdf_parts_ja.append(f"画像 {len(image_paths)}件")
        pdf_parts_en.append(f"{len(image_paths)} image(s)")
        recommended_pdf_mode = "smart"

    watermark_detected = watermark_pages > 0
    if watermark_detected:
        pdf_parts_ja.append("透かし検出（透かし除去推奨）")
        pdf_parts_en.append("Watermark detected")

    if detected in ("vertical", "horizontal"):
        match_cnt = vertical_pages if detected == "vertical" else horizontal_pages
        pct = int(round(confidence * 100))
        summary_ja = f"自動判別: {dir_ja} ({match_cnt}/{scanned_pages}ページ・信頼度 {pct}%) / {'・'.join(pdf_parts_ja)}"
        summary_en = f"Detected: {dir_en} ({match_cnt}/{scanned_pages} pages, {pct}%) / {', '.join(pdf_parts_en)}"
    else:
        summary_ja = f"自動判別: {dir_ja} ({scanned_pages}ページ解析) / {'・'.join(pdf_parts_ja)}"
        summary_en = f"Detected: {dir_en} ({scanned_pages} pages scanned) / {', '.join(pdf_parts_en)}"

    return {
        "total_pages": total_pages,
        "scanned_pages": scanned_pages,
        "detected_direction": detected,
        "confidence": confidence,
        "vertical_pages": vertical_pages,
        "horizontal_pages": horizontal_pages,
        "mixed_pages": mixed_pages,
        "unknown_pages": unknown_pages,
        "recommended_writing_direction": recommended_dir,
        "recommended_pdf_mode": recommended_pdf_mode,
        "watermark_detected": watermark_detected,
        "watermark_pages": watermark_pages,
        "recommended_remove_watermark": watermark_detected,
        "pdf_strategy_counts": pdf_strategy_counts,
        "summary_ja": summary_ja,
        "summary_en": summary_en,
    }
