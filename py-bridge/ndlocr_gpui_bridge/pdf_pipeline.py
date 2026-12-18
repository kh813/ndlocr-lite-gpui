"""Smart PDF analysis, hybrid embedded-text + OCR merging, and sequential streaming output.

This module extends NDLOCR-Lite Alt with intelligent PDF handling while leaving the
upstream `ndlocr-lite` package completely unmodified:

1. Embedded-text pages (e.g. Word/PowerPoint exports) extract text directly from the
   PDF text layer with zero OCR overhead and zero recognition errors.
2. Hybrid pages (embedded text + embedded figures/screenshots/tables) preserve the
   embedded text and run NDLOCR-Lite OCR only on non-overlapping image regions,
   merging both streams in natural reading order.
3. Scanned/image-only pages run full-page NDLOCR-Lite OCR sequentially from page 1
   to the end, appending each completed page to temporary streaming files before
   atomically finalizing outputs.
"""

from __future__ import annotations

from ctypes import c_double, c_float, c_int, c_uint
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from uuid import uuid4
from xml.sax.saxutils import escape as xml_escape


VALID_PDF_MODES = ("smart", "ocr_only", "text_only")

# Minimum thresholds for treating an embedded PDF image object as a candidate for OCR
_MIN_IMAGE_PT_SIZE = 28.0
_MIN_IMAGE_PX_SIZE = 32
_FULL_PAGE_IMAGE_AREA_RATIO = 0.65
_SEARCHABLE_OVERLAP_CHAR_THRESHOLD = 20
_IMAGE_TEXT_OVERLAP_CHAR_THRESHOLD = 10
_SCANNED_PAGE_MIN_EMBEDDED_CHARS = 15


def normalize_pdf_mode(value: Any) -> str:
    mode = str(value or "smart").strip().lower()
    if mode in VALID_PDF_MODES:
        return mode
    return "smart"


def parse_page_selection(pages_spec: Optional[str], page_count: int) -> List[int]:
    """Parse a 1-based page range spec like '1-3,5,7-8' into sorted 0-based indices.

    When `pages_spec` is None or blank, returns all pages `0..page_count-1`.
    """
    if page_count <= 0:
        return []
    if not pages_spec or not str(pages_spec).strip():
        return list(range(page_count))

    selected: Set[int] = set()
    for token in str(pages_spec).split(","):
        part = token.strip()
        if not part:
            continue
        if "-" in part:
            bounds = part.split("-", 1)
            if len(bounds) != 2:
                raise ValueError(f"Invalid page range token: {part!r}")
            start_s, end_s = bounds[0].strip(), bounds[1].strip()
            start = int(start_s) if start_s else 1
            end = int(end_s) if end_s else page_count
            if start < 1 or end < start:
                raise ValueError(f"Invalid page range: {part!r}")
            for p in range(start, min(end, page_count) + 1):
                selected.add(p - 1)
        else:
            p = int(part)
            if p < 1:
                raise ValueError(f"Page numbers must be >= 1, got {p}")
            if p <= page_count:
                selected.add(p - 1)

    if not selected:
        raise ValueError(
            f"Page selection {pages_spec!r} matched no pages (PDF has {page_count} pages)"
        )
    return sorted(selected)


def _clean_text(raw: str) -> str:
    if not raw:
        return ""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.strip() for line in text.split("\n")]
    out: List[str] = []
    prev_blank = False
    for line in lines:
        if not line:
            if out and not prev_blank:
                out.append("")
            prev_blank = True
        else:
            out.append(line)
            prev_blank = False
    while out and not out[-1]:
        out.pop()
    return "\n".join(out)


def _non_ws_count(text: str) -> int:
    return sum(1 for ch in text if not ch.isspace())


def _rect_intersection_area(
    a: Tuple[float, float, float, float], b: Tuple[float, float, float, float]
) -> float:
    x0 = max(a[0], b[0])
    y0 = max(a[1], b[1])
    x1 = min(a[2], b[2])
    y1 = min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return (x1 - x0) * (y1 - y0)


def _rect_area(r: Tuple[float, float, float, float]) -> float:
    return max(0.0, r[2] - r[0]) * max(0.0, r[3] - r[1])


@dataclass
class TextBlock:
    """A single text line or block in top-down PDF point coordinates (or pixel coordinates)."""

    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    source: str = "embedded"  # "embedded" | "ocr"
    is_vertical: bool = False
    confidence: float = 1.0
    font_size: float = 0.0

    @property
    def rect(self) -> Tuple[float, float, float, float]:
        return (self.x0, self.y0, self.x1, self.y1)


@dataclass
class ImageRegion:
    """An embedded image region on a PDF page in top-down PDF point coordinates."""

    x0: float
    y0: float
    x1: float
    y1: float
    px_width: int
    px_height: int
    area_ratio: float
    overlapping_text_chars: int = 0

    @property
    def rect(self) -> Tuple[float, float, float, float]:
        return (self.x0, self.y0, self.x1, self.y1)


@dataclass
class PageAnalysis:
    """Classification and extracted structure for a single PDF page."""

    page_index: int
    page_width_pt: float
    page_height_pt: float
    strategy: str  # "embedded_text" | "hybrid" | "full_ocr"
    embedded_text: str
    embedded_char_count: int
    embedded_blocks: List[TextBlock] = field(default_factory=list)
    candidate_image_regions: List[ImageRegion] = field(default_factory=list)
    total_image_count: int = 0
    has_full_page_scan_image: bool = False


def _merge_overlapping_image_regions(regions: List[ImageRegion]) -> List[ImageRegion]:
    """Merge duplicate or heavily overlapping image boxes so each figure is OCR'd once."""
    if len(regions) <= 1:
        return regions

    ordered = sorted(regions, key=lambda r: (r.y0, r.x0))
    merged: List[ImageRegion] = []
    for reg in ordered:
        combined = False
        for idx, existing in enumerate(merged):
            inter = _rect_intersection_area(existing.rect, reg.rect)
            smaller = min(_rect_area(existing.rect), _rect_area(reg.rect))
            if smaller > 0 and (inter / smaller) >= 0.6:
                merged[idx] = ImageRegion(
                    x0=min(existing.x0, reg.x0),
                    y0=min(existing.y0, reg.y0),
                    x1=max(existing.x1, reg.x1),
                    y1=max(existing.y1, reg.y1),
                    px_width=max(existing.px_width, reg.px_width),
                    px_height=max(existing.px_height, reg.px_height),
                    area_ratio=max(existing.area_ratio, reg.area_ratio),
                    overlapping_text_chars=min(
                        existing.overlapping_text_chars, reg.overlapping_text_chars
                    ),
                )
                combined = True
                break
        if not combined:
            merged.append(reg)
    return merged


_AffineMatrix = Tuple[float, float, float, float, float, float]
_IDENTITY_MATRIX: _AffineMatrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _mat_mul(m1: _AffineMatrix, m2: _AffineMatrix) -> _AffineMatrix:
    """Compose two PDF 2D affine matrices (apply m2 first, then m1)."""
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )


def _apply_mat(m: _AffineMatrix, x: float, y: float) -> Tuple[float, float]:
    a, b, c, d, e, f = m
    return (a * x + c * y + e, b * x + d * y + f)


def _pdf_corners_to_topdown_pt(
    page: Any,
    page_width_pt: float,
    page_height_pt: float,
    corners: Sequence[Tuple[float, float]],
) -> Optional[Tuple[float, float, float, float]]:
    """Map PDF user-space corner points into visual top-down page coordinates [0..W] x [0..H].

    Uses PDFium's `FPDF_PageToDevice` so page `/Rotate` (90/180/270), non-zero
    `CropBox` / `MediaBox` origins, and `/UserUnit` scaling match `page.render()`
    to sub-pixel accuracy. Returns None if the mapped box lies completely outside
    the visible page bounds.
    """
    if not corners:
        return None
    try:
        import pypdfium2.raw as pdfium_c

        # Use a high-precision virtual device canvas (avoiding 32-bit int overflow on huge pages)
        max_dim = max(page_width_pt, page_height_pt, 1.0)
        prec = min(100.0, 1_000_000.0 / max_dim)
        dev_w = max(1, int(round(page_width_pt * prec)))
        dev_h = max(1, int(round(page_height_pt * prec)))
        xs: List[float] = []
        ys: List[float] = []
        for px, py in corners:
            dx = c_int()
            dy = c_int()
            ok = pdfium_c.FPDF_PageToDevice(
                page, 0, 0, dev_w, dev_h, 0, float(px), float(py), dx, dy
            )
            if not ok:
                raise RuntimeError("FPDF_PageToDevice failed")
            xs.append(dx.value / prec)
            ys.append(dy.value / prec)
        raw_x0, raw_x1 = min(xs), max(xs)
        raw_y0, raw_y1 = min(ys), max(ys)
    except Exception:
        # Fallback for non-PDFium mock objects
        xs = [float(p[0]) for p in corners]
        ys = [page_height_pt - float(p[1]) for p in corners]
        raw_x0, raw_x1 = min(xs), max(xs)
        raw_y0, raw_y1 = min(ys), max(ys)

    # Discard geometry completely outside the visible CropBox
    if raw_x1 <= 0.0 or raw_y1 <= 0.0 or raw_x0 >= page_width_pt or raw_y0 >= page_height_pt:
        return None

    x0 = max(0.0, min(raw_x0, page_width_pt))
    x1 = max(x0, min(raw_x1, page_width_pt))
    y0 = max(0.0, min(raw_y0, page_height_pt))
    y1 = max(y0, min(raw_y1, page_height_pt))
    if (x1 - x0) <= 0.05 or (y1 - y0) <= 0.05:
        return None
    return (x0, y0, x1, y1)


def _iter_page_image_boxes(
    page: Any,
    page_width_pt: float,
    page_height_pt: float,
    *,
    max_depth: int = 6,
) -> List[Tuple[float, float, float, float, int, int]]:
    """Collect all visible image objects on a PDF page with accurate visual coordinates.

    Recursively traverses Form XObjects (`FPDF_PAGEOBJ_FORM`), accumulating each
    ancestor Form's affine matrix (`FPDFPageObj_GetMatrix`) before mapping the
    image's 4 corners through `FPDF_PageToDevice`. This accurately handles nested,
    translated, scaled, rotated, and Y-flipped (Quartz/Skia) Form XObjects.
    """
    import pypdfium2.raw as pdfium_c

    results: List[Tuple[float, float, float, float, int, int]] = []

    def _walk(is_page: bool, container: Any, mat: _AffineMatrix, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            count = (
                int(pdfium_c.FPDFPage_CountObjects(container))
                if is_page
                else int(pdfium_c.FPDFFormObj_CountObjects(container))
            )
        except Exception:
            return

        for i in range(count):
            try:
                obj = (
                    pdfium_c.FPDFPage_GetObject(container, i)
                    if is_page
                    else pdfium_c.FPDFFormObj_GetObject(container, i)
                )
                if not obj:
                    continue
                otype = pdfium_c.FPDFPageObj_GetType(obj)
            except Exception:
                continue

            if otype == pdfium_c.FPDF_PAGEOBJ_FORM:
                fm = pdfium_c.FS_MATRIX()
                try:
                    ok = pdfium_c.FPDFPageObj_GetMatrix(obj, fm)
                except Exception:
                    ok = False
                child_mat = (
                    _mat_mul(mat, (float(fm.a), float(fm.b), float(fm.c), float(fm.d), float(fm.e), float(fm.f)))
                    if ok
                    else mat
                )
                _walk(False, obj, child_mat, depth + 1)
            elif otype == pdfium_c.FPDF_PAGEOBJ_IMAGE:
                l, b, r, t = c_float(), c_float(), c_float(), c_float()
                try:
                    if not pdfium_c.FPDFPageObj_GetBounds(obj, l, b, r, t):
                        continue
                except Exception:
                    continue
                corners = [
                    _apply_mat(mat, float(l.value), float(b.value)),
                    _apply_mat(mat, float(r.value), float(b.value)),
                    _apply_mat(mat, float(l.value), float(t.value)),
                    _apply_mat(mat, float(r.value), float(t.value)),
                ]
                mapped = _pdf_corners_to_topdown_pt(
                    page, page_width_pt, page_height_pt, corners
                )
                if mapped is None:
                    continue
                x0, y0, x1, y1 = mapped
                pw_c, ph_c = c_uint(), c_uint()
                try:
                    if pdfium_c.FPDFImageObj_GetImagePixelSize(obj, pw_c, ph_c):
                        px_w, px_h = int(pw_c.value), int(ph_c.value)
                    else:
                        px_w, px_h = int((x1 - x0) * 2), int((y1 - y0) * 2)
                except Exception:
                    px_w, px_h = int((x1 - x0) * 2), int((y1 - y0) * 2)
                results.append((x0, y0, x1, y1, px_w, px_h))

    _walk(True, page, _IDENTITY_MATRIX, 0)
    return results


def _is_cjk_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x3000 <= cp <= 0x9FFF
        or 0xF900 <= cp <= 0xFAFF
        or 0xFF00 <= cp <= 0xFFEF
        or 0x20000 <= cp <= 0x2FA1F
    )


def _page_to_topdown_affine(
    page: Any, page_width_pt: float, page_height_pt: float
) -> Optional[Tuple[float, float, float, float, float, float]]:
    """Compute exact 2D affine mapping from PDF user-space to visual top-down pt [0..W] x [0..H].

    Calls `FPDF_PageToDevice` only 3 times per page instead of 4 times per character,
    making character-level reconstruction ~100x faster while remaining exact across all
    rotations (0/90/180/270), non-zero CropBox/MediaBox origins, and /UserUnit scales.
    """
    try:
        import pypdfium2.raw as pdfium_c

        max_dim = max(page_width_pt, page_height_pt, 1.0)
        prec = min(100.0, 1_000_000.0 / max_dim)
        dev_w = max(1, int(round(page_width_pt * prec)))
        dev_h = max(1, int(round(page_height_pt * prec)))

        def _p2d(px: float, py: float) -> Tuple[float, float]:
            dx = c_int()
            dy = c_int()
            ok = pdfium_c.FPDF_PageToDevice(
                page, 0, 0, dev_w, dev_h, 0, px, py, dx, dy
            )
            if not ok:
                raise RuntimeError("FPDF_PageToDevice failed")
            return dx.value / prec, dy.value / prec

        x00, y00 = _p2d(0.0, 0.0)
        x10, y10 = _p2d(1000.0, 0.0)
        x01, y01 = _p2d(0.0, 1000.0)
        return (
            x00,
            (x10 - x00) / 1000.0,
            (x01 - x00) / 1000.0,
            y00,
            (y10 - y00) / 1000.0,
            (y01 - y00) / 1000.0,
        )
    except Exception:
        return None


_NO_SPACE_BEFORE = set(":;,.)]}!?_-・。、")
_NO_SPACE_AFTER = set("([{-_")


_PUNCT_INK_SHORTFALL_AFTER = {
    **{c: 0.6 for c in "、。，．）」』】〕〉》"},
    **{c: 0.35 for c in "：；・！？"},
}
_PUNCT_INK_SHORTFALL_BEFORE = {
    **{c: 0.6 for c in "（「『【〔〈《"},
    **{c: 0.35 for c in "：；・"},
}


def _join_horizontal_chars(
    seg: Sequence[Tuple[str, float, float, float, float, float, int, bool]], fs: float
) -> str:
    """Join horizontally sorted characters, preserving explicit PDF spaces without splitting narrow glyphs."""
    if not seg:
        return ""
    parts: List[str] = [seg[0][0]]
    for prev, curr in zip(seg, seg[1:]):
        prev_ch = prev[0]
        curr_ch = curr[0]
        # Character boxes cover only the ink: full-width punctuation (「、」「）」「（」…)
        # leaves part of its cell empty, which is not blank space between characters
        gap = curr[2] - prev[4] - fs * (
            _PUNCT_INK_SHORTFALL_AFTER.get(prev_ch, 0.0) + _PUNCT_INK_SHORTFALL_BEFORE.get(curr_ch, 0.0)
        )
        prev_idx = prev[6]
        curr_idx = curr[6]
        curr_had_space = curr[7]
        if curr_idx == prev_idx + 1:
            # Consecutive characters in the PDF text stream with no space between them
            # (e.g. "100,000", "2026年12月15日"): avoid inserting false spaces after narrow
            # glyphs like '1' unless there is an unmistakable visual jump.
            if gap >= max(fs * 0.65, 4.5):
                parts.append(" ")
        elif curr_had_space and 1 < (curr_idx - prev_idx) <= 4 and gap >= -fs * 0.15:
            # Explicit space character in the PDF text stream (e.g. "株式会社サンプル 御中")
            parts.append(" ")
        elif gap >= max(fs * 0.50, 3.0):
            parts.append(" ")
        elif (
            gap >= max(fs * 0.28, 2.2)
            and curr_ch not in _NO_SPACE_BEFORE
            and prev_ch not in _NO_SPACE_AFTER
            and (not _is_cjk_char(prev_ch) or not _is_cjk_char(curr_ch))
        ):
            parts.append(" ")
        parts.append(curr_ch)
    return "".join(parts)


def _extract_char_level_text_blocks(
    page: Any, textpage: Any, page_width_pt: float, page_height_pt: float
) -> Optional[List[TextBlock]]:
    """Reconstruct clean TextBlocks directly from PDFium character boxes + font sizes.

    Avoids PDFium `FPDFText_GetRect()` mis-grouping on vertical Japanese PDFs where ruby
    (e.g. 5.3pt), running headers (7.1pt), and body text (10.6pt) are often merged across
    adjacent columns or scrambled out of reading order.
    """
    affine = _page_to_topdown_affine(page, page_width_pt, page_height_pt)
    if affine is None:
        return None
    try:
        import pypdfium2.raw as pdfium_c

        char_count = int(pdfium_c.FPDFText_CountChars(textpage))
    except Exception:
        return None
    if char_count <= 0:
        return []

    x00, ax, bx, y00, ay, by = affine
    chars: List[Tuple[str, float, float, float, float, float, int, bool]] = []
    l, r, b, t = c_double(), c_double(), c_double(), c_double()
    pending_space = False

    for i in range(char_count):
        u = int(pdfium_c.FPDFText_GetUnicode(textpage, i))
        if u in (0x20, 0xA0, 0x3000, 0x09):
            pending_space = True
            continue
        if u < 32 or (0x7F <= u <= 0x9F):
            pending_space = False
            continue
        ch = chr(u)
        if ch.isspace():
            pending_space = True
            continue
        if not pdfium_c.FPDFText_GetCharBox(textpage, i, l, r, b, t):
            continue
        fs = max(1.0, float(pdfium_c.FPDFText_GetFontSize(textpage, i)))
        lv, rv, bv, tv = l.value, r.value, b.value, t.value
        xs = (
            x00 + ax * lv + bx * bv,
            x00 + ax * rv + bx * bv,
            x00 + ax * lv + bx * tv,
            x00 + ax * rv + bx * tv,
        )
        ys = (
            y00 + ay * lv + by * bv,
            y00 + ay * rv + by * bv,
            y00 + ay * lv + by * tv,
            y00 + ay * rv + by * tv,
        )
        cx0, cx1 = min(xs), max(xs)
        cy0, cy1 = min(ys), max(ys)
        if cx1 <= 0.0 or cy1 <= 0.0 or cx0 >= page_width_pt or cy0 >= page_height_pt:
            continue
        cx0 = max(0.0, cx0)
        cx1 = min(page_width_pt, cx1)
        cy0 = max(0.0, cy0)
        cy1 = min(page_height_pt, cy1)
        if (cx1 - cx0) <= 0.05 and (cy1 - cy0) <= 0.05:
            continue
        chars.append((ch, fs, cx0, cy0, cx1, cy1, i, pending_space))
        pending_space = False

    if not chars:
        return []

    # Partition characters into distinct font-size tiers (ratio <= 1.22) so ruby (e.g. 5.3pt),
    # running headers (7.1pt), and body text (10.6pt) never bleed into one another.
    unique_fs = sorted({round(c[1], 1) for c in chars})
    tier_scales: List[List[float]] = []
    for fs in unique_fs:
        if tier_scales and (fs / max(tier_scales[-1][0], 0.5)) <= 1.22:
            tier_scales[-1].append(fs)
        else:
            tier_scales.append([fs])

    fs_to_tier: Dict[float, int] = {}
    for ti, group_fs in enumerate(tier_scales):
        for fs in group_fs:
            fs_to_tier[fs] = ti

    tier_chars: List[List[Tuple[str, float, float, float, float, float, int, bool]]] = [
        [] for _ in tier_scales
    ]
    for c in chars:
        tier_chars[fs_to_tier[round(c[1], 1)]].append(c)

    dom_ti = max(range(len(tier_chars)), key=lambda idx: len(tier_chars[idx]))
    dom_fs = sum(c[1] for c in tier_chars[dom_ti]) / max(len(tier_chars[dom_ti]), 1)

    blocks: List[TextBlock] = []
    for group in tier_chars:
        if not group:
            continue
        fs = sum(c[1] for c in group) / len(group)
        is_small_tier = fs <= dom_fs * 0.72

        # Determine whether this font-size tier is laid out vertically or horizontally
        v_links = 0
        h_links = 0
        sample = group[:250]
        if len(sample) >= 2:
            for i, a in enumerate(sample):
                ax_c = (a[2] + a[4]) * 0.5
                ay_c = (a[3] + a[5]) * 0.5
                has_v = False
                has_h = False
                for j, b_ch in enumerate(sample):
                    if i == j:
                        continue
                    bx_c = (b_ch[2] + b_ch[4]) * 0.5
                    by_c = (b_ch[3] + b_ch[5]) * 0.5
                    if abs(bx_c - ax_c) <= fs * 0.55 and 0.25 * fs <= (by_c - ay_c) <= fs * 2.2:
                        has_v = True
                    if abs(by_c - ay_c) <= fs * 0.55 and 0.25 * fs <= (bx_c - ax_c) <= fs * 2.2:
                        has_h = True
                    if has_v and has_h:
                        break
                if has_v and not has_h:
                    v_links += 1
                elif has_h and not has_v:
                    h_links += 1
        tier_is_vertical = v_links > h_links

        if tier_is_vertical:
            tol_x = max(fs * 0.48, 2.8)
            punct_tol_x = max(fs * 0.72, 3.5)
            desc_pad = max(fs * 0.22, 1.5)
            primary_chars = [c for c in group if (c[4] - c[2]) >= fs * 0.32]
            small_punct = [c for c in group if (c[4] - c[2]) < fs * 0.32]

            cols: List[Tuple[float, float, float, List[Tuple[str, float, float, float, float, float, int, bool]]]] = []
            for c in sorted(primary_chars, key=lambda it: (-((it[2] + it[4]) * 0.5), it[3])):
                cx = (c[2] + c[4]) * 0.5
                best_idx = -1
                best_dist = tol_x + 1.0
                for idx, (col_cx, _col_x0, _col_x1, _items) in enumerate(cols):
                    dist = abs(cx - col_cx)
                    if dist <= tol_x and dist < best_dist:
                        best_dist = dist
                        best_idx = idx
                if best_idx >= 0:
                    _col_cx, col_x0, col_x1, items = cols[best_idx]
                    items.append(c)
                    wide = [it for it in items if (it[4] - it[2]) >= fs * 0.45] or items
                    new_cx = sum((it[2] + it[4]) * 0.5 for it in wide) / len(wide)
                    cols[best_idx] = (new_cx, min(col_x0, c[2]), max(col_x1, c[4]), items)
                else:
                    cols.append((cx, c[2], c[4], [c]))

            for c in sorted(small_punct, key=lambda it: (-((it[2] + it[4]) * 0.5), it[3])):
                cx = (c[2] + c[4]) * 0.5
                best_idx = -1
                best_dist = float("inf")
                for idx, (col_cx, col_x0, col_x1, _items) in enumerate(cols):
                    dist = abs(cx - col_cx)
                    if (
                        dist <= punct_tol_x
                        or (
                            c[2] <= col_x1 + desc_pad
                            and c[4] >= col_x0 - desc_pad
                            and dist <= max(fs * 0.85, 4.0)
                        )
                    ) and dist < best_dist:
                        best_dist = dist
                        best_idx = idx
                if best_idx >= 0:
                    col_cx, col_x0, col_x1, items = cols[best_idx]
                    items.append(c)
                    cols[best_idx] = (col_cx, min(col_x0, c[2]), max(col_x1, c[4]), items)
                else:
                    cols.append((cx, c[2], c[4], [c]))

            # Split small ruby tiers at gaps > 1.45*fs so separate rubies on the same lane stay distinct
            max_gap = fs * (1.45 if is_small_tier else 4.0)
            for _col_cx, _col_x0, _col_x1, items in cols:
                items.sort(key=lambda it: (it[3] + it[5]) * 0.5)
                segs: List[List[Tuple[str, float, float, float, float, float, int, bool]]] = [[items[0]]]
                for it in items[1:]:
                    if (it[3] - segs[-1][-1][5]) > max_gap:
                        segs.append([it])
                    else:
                        segs[-1].append(it)
                for seg in segs:
                    txt = "".join(it[0] for it in seg)
                    if not txt.strip():
                        continue
                    blocks.append(
                        TextBlock(
                            x0=min(it[2] for it in seg),
                            y0=min(it[3] for it in seg),
                            x1=max(it[4] for it in seg),
                            y1=max(it[5] for it in seg),
                            text=txt,
                            source="embedded",
                            is_vertical=(len(seg) >= 2 or is_small_tier),
                            font_size=round(fs, 2),
                        )
                    )
        else:
            # Two-pass row clustering: seed baselines strictly on full-height glyphs first
            # using a tight vertical tolerance so adjacent tightly-leaded lines (e.g. French
            # accented capitals 'É' below descenders 'p'/'q') never merge and interleave,
            # then attach tiny punctuation ('.', ',', '_', ''', '-') to the nearest row.
            tol_y = max(fs * 0.45, 2.5)
            punct_tol_y = max(fs * 0.65, 3.5)
            desc_pad = max(fs * 0.22, 1.5)
            primary_chars = [c for c in group if (c[5] - c[3]) >= fs * 0.32]
            small_punct = [c for c in group if (c[5] - c[3]) < fs * 0.32]

            rows: List[Tuple[float, float, float, List[Tuple[str, float, float, float, float, float, int, bool]]]] = []
            for c in sorted(primary_chars, key=lambda it: ((it[3] + it[5]) * 0.5, it[2])):
                cy = (c[3] + c[5]) * 0.5
                best_idx = -1
                best_dist = tol_y + 1.0
                for idx, (row_cy, _row_y0, _row_y1, _items) in enumerate(rows):
                    dist = abs(cy - row_cy)
                    if dist <= tol_y and dist < best_dist:
                        best_dist = dist
                        best_idx = idx
                if best_idx >= 0:
                    _row_cy, row_y0, row_y1, items = rows[best_idx]
                    items.append(c)
                    tall = [it for it in items if (it[5] - it[3]) >= fs * 0.45] or items
                    new_cy = sum((it[3] + it[5]) * 0.5 for it in tall) / len(tall)
                    rows[best_idx] = (new_cy, min(row_y0, c[3]), max(row_y1, c[5]), items)
                else:
                    rows.append((cy, c[3], c[5], [c]))

            for c in sorted(small_punct, key=lambda it: ((it[3] + it[5]) * 0.5, it[2])):
                cy = (c[3] + c[5]) * 0.5
                best_idx = -1
                best_dist = float("inf")
                for idx, (row_cy, row_y0, row_y1, _items) in enumerate(rows):
                    dist = abs(cy - row_cy)
                    if (
                        dist <= punct_tol_y
                        or (
                            c[3] <= row_y1 + desc_pad
                            and c[5] >= row_y0 - desc_pad
                            and dist <= max(fs * 0.85, 4.0)
                        )
                    ) and dist < best_dist:
                        best_dist = dist
                        best_idx = idx
                if best_idx >= 0:
                    row_cy, row_y0, row_y1, items = rows[best_idx]
                    items.append(c)
                    rows[best_idx] = (row_cy, min(row_y0, c[3]), max(row_y1, c[5]), items)
                else:
                    rows.append((cy, c[3], c[5], [c]))

            max_gap = fs * (1.45 if is_small_tier else 3.2)
            for _row_cy, _row_y0, _row_y1, items in rows:
                items.sort(key=lambda it: (it[2] + it[4]) * 0.5)
                segs = [[items[0]]]
                for it in items[1:]:
                    if (it[2] - segs[-1][-1][4]) > max_gap:
                        segs.append([it])
                    else:
                        segs[-1].append(it)
                for seg in segs:
                    txt = _join_horizontal_chars(seg, fs).strip()
                    if not txt:
                        continue
                    blocks.append(
                        TextBlock(
                            x0=min(it[2] for it in seg),
                            y0=min(it[3] for it in seg),
                            x1=max(it[4] for it in seg),
                            y1=max(it[5] for it in seg),
                            text=txt,
                            source="embedded",
                            is_vertical=False,
                            font_size=round(fs, 2),
                        )
                    )

    return blocks


def _extract_embedded_text_blocks(
    page: Any, textpage: Any, page_width_pt: float, page_height_pt: float
) -> Tuple[str, List[TextBlock]]:
    """Extract normalized page text and top-down coordinate TextBlocks from a PdfTextPage."""
    raw_full = ""
    try:
        raw_full = textpage.get_text_bounded() or ""
    except Exception:
        raw_full = ""
    full_text = _clean_text(raw_full)

    # Prefer character-level + font-size-tier reconstruction for exact separation of
    # vertical columns, ruby annotations, and running headers.
    char_blocks = _extract_char_level_text_blocks(
        page, textpage, page_width_pt, page_height_pt
    )
    if char_blocks is not None and char_blocks:
        return full_text, sort_blocks_reading_order(char_blocks)

    blocks: List[TextBlock] = []
    try:
        rect_count = int(textpage.count_rects())
    except Exception:
        rect_count = 0

    for i in range(rect_count):
        try:
            left, bottom, right, top = textpage.get_rect(i)
            snippet = textpage.get_text_bounded(left=left, bottom=bottom, right=right, top=top)
        except Exception:
            continue
        cleaned = _clean_text(snippet)
        if not cleaned:
            continue
        mapped = _pdf_corners_to_topdown_pt(
            page,
            page_width_pt,
            page_height_pt,
            [
                (float(left), float(bottom)),
                (float(right), float(bottom)),
                (float(left), float(top)),
                (float(right), float(top)),
            ],
        )
        if mapped is None:
            continue
        x0, y0, x1, y1 = mapped
        # Split multi-line bounded text into individual lines with proportional Y bands
        sub_lines = [ln for ln in cleaned.split("\n") if ln.strip()]
        if len(sub_lines) <= 1:
            blocks.append(
                TextBlock(
                    x0=x0,
                    y0=y0,
                    x1=x1,
                    y1=y1,
                    text=cleaned,
                    source="embedded",
                    is_vertical=(y1 - y0) > max((x1 - x0) * 1.8, 12.0) and len(cleaned) >= 2,
                )
            )
        else:
            band_h = max(y1 - y0, 1.0) / len(sub_lines)
            for li, ln in enumerate(sub_lines):
                blocks.append(
                    TextBlock(
                        x0=x0,
                        y0=y0 + li * band_h,
                        x1=x1,
                        y1=y0 + (li + 1) * band_h,
                        text=ln.strip(),
                        source="embedded",
                    )
                )

    if not blocks and full_text:
        lines = [ln for ln in full_text.split("\n") if ln.strip()]
        band_h = max(page_height_pt, 1.0) / max(len(lines), 1)
        for idx, ln in enumerate(lines):
            blocks.append(
                TextBlock(
                    x0=0.0,
                    y0=idx * band_h,
                    x1=page_width_pt,
                    y1=(idx + 1) * band_h,
                    text=ln,
                    source="embedded",
                )
            )

    return full_text, sort_blocks_reading_order(blocks)


def _infer_blocks_vertical(blocks: Sequence[TextBlock]) -> bool:
    """Heuristically decide whether a page's TextBlocks are predominantly vertical."""
    vert_chars = 0
    horiz_chars = 0
    for b in blocks:
        n = _non_ws_count(b.text)
        if n <= 0:
            continue
        w = max(b.x1 - b.x0, 0.5)
        h = max(b.y1 - b.y0, 0.5)
        if b.is_vertical or (h >= w * 1.45 and n >= 2):
            vert_chars += n
        elif w >= h * 1.45 and n >= 2:
            horiz_chars += n
    if (vert_chars + horiz_chars) >= 4:
        return vert_chars > horiz_chars

    # Single-glyph vertical PDFs (square per-char rects stacked in columns)
    if len(blocks) >= 4:
        widths = sorted(max(b.x1 - b.x0, 1.0) for b in blocks)
        heights = sorted(max(b.y1 - b.y0, 1.0) for b in blocks)
        med_w = widths[len(widths) // 2]
        med_h = heights[len(heights) // 2]
        sample = blocks[:200]
        v_links = 0
        h_links = 0
        for i, a in enumerate(sample):
            ax, ay = (a.x0 + a.x1) * 0.5, (a.y0 + a.y1) * 0.5
            has_v = False
            has_h = False
            for j, b in enumerate(sample):
                if i == j:
                    continue
                bx, by = (b.x0 + b.x1) * 0.5, (b.y0 + b.y1) * 0.5
                if abs(bx - ax) <= med_w * 0.45 and 0.3 * med_h <= (by - ay) <= med_h * 2.2:
                    has_v = True
                if abs(by - ay) <= med_h * 0.45 and 0.3 * med_w <= (bx - ax) <= med_w * 2.2:
                    has_h = True
                if has_v and has_h:
                    break
            if has_v and not has_h:
                v_links += 1
            elif has_h and not has_v:
                h_links += 1
        if (v_links + h_links) >= 4:
            return v_links > h_links
    return False


def _merge_vertical_column_fragments(
    column: List[TextBlock], median_w: float
) -> List[TextBlock]:
    """Merge vertically stacked single-glyph/fragment embedded blocks in the same column."""
    if len(column) <= 1:
        return column
    # Only merge when fragments look like per-character / tiny embedded pieces
    short_count = sum(
        1 for b in column if b.source == "embedded" and _non_ws_count(b.text) <= 2
    )
    if short_count < 2:
        return column

    max_gap = max(median_w * 1.95, 8.0)
    merged: List[TextBlock] = [column[0]]
    for blk in column[1:]:
        prev = merged[-1]
        gap = blk.y0 - prev.y1
        if (
            prev.source == "embedded"
            and blk.source == "embedded"
            and gap <= max_gap
            and blk.y0 >= prev.y0 - median_w * 0.4
            and (_non_ws_count(blk.text) <= 2 or _non_ws_count(prev.text) <= 2 or prev.is_vertical)
        ):
            merged[-1] = TextBlock(
                x0=min(prev.x0, blk.x0),
                y0=min(prev.y0, blk.y0),
                x1=max(prev.x1, blk.x1),
                y1=max(prev.y1, blk.y1),
                text=prev.text + blk.text,
                source=prev.source,
                is_vertical=True,
                confidence=min(prev.confidence, blk.confidence),
            )
        else:
            merged.append(blk)
    return merged


def sort_blocks_reading_order(
    blocks: Sequence[TextBlock],
    *,
    writing_direction: str = "auto",
) -> List[TextBlock]:
    """Sort text blocks in natural reading order (vertical right-to-left or horizontal left-to-right)."""
    if len(blocks) <= 1:
        return list(blocks)

    direction = str(writing_direction or "auto").strip().lower()
    if direction == "vertical":
        use_vertical = True
    elif direction == "horizontal":
        use_vertical = False
    else:
        use_vertical = _infer_blocks_vertical(blocks)

    if use_vertical:
        # Group into vertical columns right-to-left, and order top-to-bottom within each column.
        widths = sorted(max(b.x1 - b.x0, 4.0) for b in blocks)
        median_w = widths[len(widths) // 2]
        col_tol = max(4.0, median_w * 0.65)

        ordered = sorted(blocks, key=lambda b: (-((b.x0 + b.x1) * 0.5), b.y0))
        columns: List[Tuple[float, List[TextBlock]]] = []
        for blk in ordered:
            cx = (blk.x0 + blk.x1) * 0.5
            placed = False
            for idx, (col_cx, col_items) in enumerate(columns):
                if abs(cx - col_cx) <= col_tol:
                    col_items.append(blk)
                    new_cx = sum((item.x0 + item.x1) * 0.5 for item in col_items) / len(col_items)
                    columns[idx] = (new_cx, col_items)
                    placed = True
                    break
            if not placed:
                columns.append((cx, [blk]))

        columns.sort(key=lambda item: -item[0])
        result: List[TextBlock] = []
        for _col_cx, col_items in columns:
            col_items.sort(key=lambda b: b.y0)
            result.extend(_merge_vertical_column_fragments(col_items, median_w))
        return result

    result = []
    for row in _horizontal_rows(blocks):
        result.extend(row)
    return result


def _horizontal_rows(blocks: Sequence[TextBlock]) -> List[List[TextBlock]]:
    """Group horizontal text blocks into visual lines (top to bottom, each left to right).

    Blocks belong to the same line when their vertical extents overlap, so small glyphs
    whose boxes sit low or high in the line (「、」「。」, brackets, superscripts) stay with
    the line they are printed on instead of forming a line of their own."""
    if not blocks:
        return []
    heights = sorted(max(b.y1 - b.y0, 1.0) for b in blocks)
    median_h = max(heights[len(heights) // 2], 2.0)
    rows: List[Tuple[float, float, List[TextBlock]]] = []  # (top, bottom, blocks)
    for blk in sorted(blocks, key=lambda b: ((b.y0 + b.y1) * 0.5, b.x0)):
        cy = (blk.y0 + blk.y1) * 0.5
        h = max(blk.y1 - blk.y0, 1.0)
        if rows:
            top, bottom, items = rows[-1]
            overlap = min(bottom, blk.y1) - max(top, blk.y0)
            if (top <= cy <= bottom) or overlap >= 0.5 * min(h, bottom - top):
                items.append(blk)
                if h >= 0.6 * median_h:  # only full-height glyphs define the line's extent
                    rows[-1] = (min(top, blk.y0), max(bottom, blk.y1), items)
                continue
        rows.append((blk.y0, blk.y1, [blk]))
    out: List[List[TextBlock]] = []
    for _t, _b, items in rows:
        items.sort(key=lambda b: b.x0)
        out.append(items)
    return out


def _join_fragment_text(left: str, right: str, gap: float, line_h: float) -> str:
    """Join two runs of one printed line; printed blank space between them stays a space
    (a wide gap, e.g. 「甲　：　住所」, as a full-width space)."""
    if not left or not right:
        return left + right
    a, b = left[-1], right[0]
    # Full-width punctuation advances a whole character, but the PDF box covers only its
    # ink (「、」 sits left in its cell, 「（」 right, 「：」 in the middle): count the rest
    # of the cell as part of the glyph, not as blank space.
    gap -= line_h * (_PUNCT_INK_SHORTFALL_AFTER.get(a, 0.0) + _PUNCT_INK_SHORTFALL_BEFORE.get(b, 0.0))
    if gap >= 0.8 * line_h:
        return left + "\u3000" + right
    tight = gap < 0.25 * line_h
    if tight or b in _NO_SPACE_BEFORE or a in _NO_SPACE_AFTER or (_is_cjk_char(a) and _is_cjk_char(b)):
        return left + right
    return left + " " + right


def join_line_runs(runs: Sequence[TextBlock]) -> str:
    """Text of one printed line made of several runs (left to right): runs that touch are
    joined directly, printed blank space between them is kept as a space (a wide gap as
    a full-width space). Never inserts a space the line does not show."""
    items = sorted((b for b in runs if b.text.strip()), key=lambda b: b.x0)
    if not items:
        return ""
    line_h = sorted(max(b.y1 - b.y0, 1.0) for b in items)[len(items) // 2]
    text = items[0].text.strip()
    prev = items[0]
    for blk in items[1:]:
        text = _join_fragment_text(text, blk.text.strip(), blk.x0 - prev.x1, line_h)
        prev = blk
    return text


def merge_line_fragments(blocks: Sequence[TextBlock], *, writing_direction: str = "auto") -> List[TextBlock]:
    """Reading-ordered blocks, with the pieces of one printed line of a text PDF joined.

    A PDF's text layer often splits one printed line into several runs (font changes,
    punctuation, numbering, a label and its value). Those are joined into one line in
    reading order. Only runs very far apart on the same baseline stay separate lines.
    OCR lines are left as they are."""
    direction = str(writing_direction or "auto").strip().lower()
    if len(blocks) <= 1 or direction == "vertical" or (
        direction != "horizontal" and _infer_blocks_vertical(blocks)
    ):
        return sort_blocks_reading_order(blocks, writing_direction=writing_direction)
    out: List[TextBlock] = []
    for row in _horizontal_rows(blocks):
        line_h = sorted(max(b.y1 - b.y0, 1.0) for b in row)[len(row) // 2]
        cur: Optional[TextBlock] = None
        for blk in row:
            if (
                cur is not None
                and cur.source == "embedded"
                and blk.source == "embedded"
                and not blk.is_vertical
                and (blk.x0 - cur.x1) <= 6.0 * line_h
            ):
                cur = TextBlock(
                    x0=min(cur.x0, blk.x0),
                    y0=min(cur.y0, blk.y0),
                    x1=max(cur.x1, blk.x1),
                    y1=max(cur.y1, blk.y1),
                    text=_join_fragment_text(cur.text.rstrip(), blk.text.lstrip(), blk.x0 - cur.x1, line_h),
                    source="embedded",
                    is_vertical=False,
                    confidence=min(cur.confidence, blk.confidence),
                    font_size=max(cur.font_size, blk.font_size),
                )
                continue
            if cur is not None:
                out.append(cur)
            cur = blk
        if cur is not None:
            out.append(cur)
    return out


def analyze_pdf_page(
    page: Any,
    page_index: int,
    *,
    pdf_mode: str = "smart",
) -> PageAnalysis:
    """Inspect a pypdfium2 PdfPage and choose the optimal extraction strategy."""
    mode = normalize_pdf_mode(pdf_mode)
    page_w, page_h = page.get_size()
    page_w = max(float(page_w), 1.0)
    page_h = max(float(page_h), 1.0)
    page_area = page_w * page_h

    if mode == "ocr_only":
        return PageAnalysis(
            page_index=page_index,
            page_width_pt=page_w,
            page_height_pt=page_h,
            strategy="full_ocr",
            embedded_text="",
            embedded_char_count=0,
        )

    textpage = page.get_textpage()
    try:
        embedded_text, embedded_blocks = _extract_embedded_text_blocks(
            page, textpage, page_w, page_h
        )
    finally:
        textpage.close()

    embedded_chars = _non_ws_count(embedded_text)

    if mode == "text_only":
        return PageAnalysis(
            page_index=page_index,
            page_width_pt=page_w,
            page_height_pt=page_h,
            strategy="embedded_text",
            embedded_text=embedded_text,
            embedded_char_count=embedded_chars,
            embedded_blocks=embedded_blocks,
        )

    # Smart mode: inspect embedded image objects (including inside Form XObjects with full CTM)
    all_images: List[ImageRegion] = []
    candidate_images: List[ImageRegion] = []
    has_full_page_scan = False

    for x0, y0, x1, y1, px_w, px_h in _iter_page_image_boxes(page, page_w, page_h):
        w_pt = x1 - x0
        h_pt = y1 - y0
        if w_pt < _MIN_IMAGE_PT_SIZE or h_pt < _MIN_IMAGE_PT_SIZE:
            continue
        if px_w < _MIN_IMAGE_PX_SIZE or px_h < _MIN_IMAGE_PX_SIZE:
            continue

        area_ratio = (w_pt * h_pt) / page_area
        if area_ratio >= _FULL_PAGE_IMAGE_AREA_RATIO:
            has_full_page_scan = True

        # Count embedded text characters overlapping this image's bounding box
        overlap_chars = 0
        img_rect = (x0, y0, x1, y1)
        for blk in embedded_blocks:
            blk_area = _rect_area(blk.rect)
            if blk_area <= 0:
                continue
            inter = _rect_intersection_area(img_rect, blk.rect)
            if (inter / blk_area) >= 0.4:
                overlap_chars += _non_ws_count(blk.text)

        region = ImageRegion(
            x0=x0,
            y0=y0,
            x1=x1,
            y1=y1,
            px_width=px_w,
            px_height=px_h,
            area_ratio=area_ratio,
            overlapping_text_chars=overlap_chars,
        )
        all_images.append(region)

        # Skip already-searchable full-page background scans and images already covered by text
        if (
            area_ratio >= _FULL_PAGE_IMAGE_AREA_RATIO
            and overlap_chars >= _SEARCHABLE_OVERLAP_CHAR_THRESHOLD
        ):
            continue
        if overlap_chars >= _IMAGE_TEXT_OVERLAP_CHAR_THRESHOLD:
            continue
        candidate_images.append(region)

    candidate_images = _merge_overlapping_image_regions(candidate_images)

    # Decide optimal page strategy
    if embedded_chars == 0:
        strategy = "full_ocr"
    elif has_full_page_scan and embedded_chars < _SCANNED_PAGE_MIN_EMBEDDED_CHARS:
        strategy = "full_ocr"
    elif candidate_images:
        strategy = "hybrid"
    else:
        strategy = "embedded_text"

    return PageAnalysis(
        page_index=page_index,
        page_width_pt=page_w,
        page_height_pt=page_h,
        strategy=strategy,
        embedded_text=embedded_text,
        embedded_char_count=embedded_chars,
        embedded_blocks=embedded_blocks,
        candidate_image_regions=candidate_images,
        total_image_count=len(all_images),
        has_full_page_scan_image=has_full_page_scan,
    )


def _blocks_to_page_result(
    blocks: Sequence[TextBlock],
    *,
    page_name: str,
    img_width: int,
    img_height: int,
    strategy: str,
    embedded_char_count: int = 0,
    ocr_image_count: int = 0,
    ocr_char_count: int = 0,
    text_transform: Optional[Callable[[str], str]] = None,
    writing_direction: str = "auto",
) -> Dict[str, Any]:
    """Convert merged/extracted TextBlocks (in pixel coordinates) to upstream-compatible page_result."""
    ordered = merge_line_fragments(blocks, writing_direction=writing_direction)
    json_lines: List[Dict[str, Any]] = []
    text_layer_lines: List[Dict[str, Any]] = []
    xml_lines: List[str] = []
    plain_lines: List[str] = []

    for idx, blk in enumerate(ordered):
        txt = blk.text.strip()
        if text_transform is not None and txt:
            txt = text_transform(txt)
        if not txt:
            continue
        x0 = max(0, min(int(round(blk.x0)), img_width))
        y0 = max(0, min(int(round(blk.y0)), img_height))
        x1 = max(x0 + 1, min(int(round(blk.x1)), img_width)) if img_width > 0 else 1
        y1 = max(y0 + 1, min(int(round(blk.y1)), img_height)) if img_height > 0 else 1
        w = max(1, x1 - x0)
        h = max(1, y1 - y0)

        plain_lines.append(txt)
        json_lines.append(
            {
                "boundingBox": [[x0, y0], [x0, y1], [x1, y0], [x1, y1]],
                "id": idx,
                "isVertical": "true" if blk.is_vertical else "false",
                "text": txt,
                "isTextline": "true",
                "confidence": round(float(blk.confidence), 4),
                "source": blk.source,
            }
        )
        # Only overlay newly OCR'd lines into searchable PDFs so already-embedded text is not duplicated.
        if blk.source == "ocr":
            text_layer_lines.append(
                {
                    "x": x0,
                    "y": y0,
                    "width": w,
                    "height": h,
                    "text": txt,
                    "is_vertical": blk.is_vertical,
                }
            )
        escaped_txt = xml_escape(txt, {'"': "&quot;"})
        xml_lines.append(
            f'    <LINE TYPE="本文" X="{x0}" Y="{y0}" WIDTH="{w}" HEIGHT="{h}" '
            f'CONF="{blk.confidence:.3f}" STRING="{escaped_txt}"/>'
        )

    escaped_page_name = xml_escape(page_name, {'"': "&quot;"})
    page_xml = (
        f'<PAGE IMAGENAME="{escaped_page_name}" '
        f'WIDTH="{img_width}" HEIGHT="{img_height}">\n'
        + "\n".join(xml_lines)
        + ("\n" if xml_lines else "")
        + "</PAGE>"
    )
    plain_text = "\n".join(plain_lines)
    return {
        "img_name": page_name,
        "img_width": img_width,
        "img_height": img_height,
        "text": plain_text,
        "markdown": plain_text,
        "markdown_text": plain_text,
        "markdown_styles": {},
        "json_lines": json_lines,
        "text_layer_lines": text_layer_lines,
        "page_xml": page_xml,
        "strategy": strategy,
        "embedded_char_count": embedded_char_count,
        "ocr_image_count": ocr_image_count,
        "ocr_char_count": ocr_char_count,
    }


def build_embedded_text_page_result(
    analysis: PageAnalysis,
    *,
    page_name: str,
    render_scale: float,
    text_transform: Optional[Callable[[str], str]] = None,
    writing_direction: str = "auto",
) -> Dict[str, Any]:
    """Build an upstream-compatible page_result directly from embedded PDF text (no OCR)."""
    img_w = max(1, int(round(analysis.page_width_pt * render_scale)))
    img_h = max(1, int(round(analysis.page_height_pt * render_scale)))
    scaled_blocks = [
        TextBlock(
            x0=b.x0 * render_scale,
            y0=b.y0 * render_scale,
            x1=b.x1 * render_scale,
            y1=b.y1 * render_scale,
            text=b.text,
            source="embedded",
            is_vertical=b.is_vertical,
            confidence=1.0,
        )
        for b in analysis.embedded_blocks
    ]
    return _blocks_to_page_result(
        scaled_blocks,
        page_name=page_name,
        img_width=img_w,
        img_height=img_h,
        strategy="embedded_text",
        embedded_char_count=analysis.embedded_char_count,
        ocr_image_count=0,
        ocr_char_count=0,
        text_transform=text_transform,
        writing_direction=writing_direction,
    )


def merge_hybrid_page_result(
    analysis: PageAnalysis,
    *,
    page_name: str,
    img_width: int,
    img_height: int,
    render_scale: float,
    ocr_blocks: Sequence[TextBlock],
    ocr_image_count: int,
    text_transform: Optional[Callable[[str], str]] = None,
    writing_direction: str = "auto",
) -> Dict[str, Any]:
    """Combine embedded PDF text blocks with OCR'd image-region blocks in reading order."""
    scale_x = (
        float(img_width) / float(analysis.page_width_pt)
        if analysis.page_width_pt > 0 and img_width > 0
        else render_scale
    )
    scale_y = (
        float(img_height) / float(analysis.page_height_pt)
        if analysis.page_height_pt > 0 and img_height > 0
        else render_scale
    )
    embedded_scaled = [
        TextBlock(
            x0=b.x0 * scale_x,
            y0=b.y0 * scale_y,
            x1=b.x1 * scale_x,
            y1=b.y1 * scale_y,
            text=b.text,
            source="embedded",
            is_vertical=b.is_vertical,
            confidence=1.0,
        )
        for b in analysis.embedded_blocks
    ]

    # Deduplicate OCR blocks that significantly overlap an existing embedded block with similar text
    filtered_ocr: List[TextBlock] = []
    ocr_chars = 0
    for ob in ocr_blocks:
        ob_text = ob.text.strip()
        if not ob_text:
            continue
        ob_area = max(_rect_area(ob.rect), 1.0)
        is_dup = False
        for eb in embedded_scaled:
            inter = _rect_intersection_area(ob.rect, eb.rect)
            if (inter / ob_area) >= 0.5 and (
                ob_text in eb.text or eb.text in ob_text
            ):
                is_dup = True
                break
        if not is_dup:
            filtered_ocr.append(ob)
            ocr_chars += _non_ws_count(ob_text)

    combined = embedded_scaled + filtered_ocr
    effective_strategy = "hybrid" if filtered_ocr else "embedded_text"
    return _blocks_to_page_result(
        combined,
        page_name=page_name,
        img_width=img_width,
        img_height=img_height,
        strategy=effective_strategy,
        embedded_char_count=analysis.embedded_char_count,
        ocr_image_count=ocr_image_count,
        ocr_char_count=ocr_chars,
        text_transform=text_transform,
        writing_direction=writing_direction,
    )


def ocr_lines_to_page_blocks(
    json_lines: Sequence[Dict[str, Any]],
    *,
    offset_x: int,
    offset_y: int,
) -> List[TextBlock]:
    """Convert upstream OCR json_lines from a cropped image back into full-page TextBlocks."""
    blocks: List[TextBlock] = []
    for line in json_lines:
        txt = str(line.get("text", "")).strip()
        if not txt:
            continue
        bbox = line.get("boundingBox") or []
        xs = [int(pt[0]) for pt in bbox if isinstance(pt, (list, tuple)) and len(pt) >= 2]
        ys = [int(pt[1]) for pt in bbox if isinstance(pt, (list, tuple)) and len(pt) >= 2]
        if xs and ys:
            x0, x1 = min(xs) + offset_x, max(xs) + offset_x
            y0, y1 = min(ys) + offset_y, max(ys) + offset_y
        else:
            x0, y0, x1, y1 = offset_x, offset_y, offset_x + 1, offset_y + 1
        blocks.append(
            TextBlock(
                x0=float(x0),
                y0=float(y0),
                x1=float(x1),
                y1=float(y1),
                text=txt,
                source="ocr",
                is_vertical=str(line.get("isVertical", "false")).lower() == "true",
                confidence=float(line.get("confidence", 0.9)),
            )
        )
    return blocks


class StreamingPdfOutputWriter:
    """Sequentially appends per-page results to temporary files before atomic finalization.

    This avoids holding huge multi-hundred-page concatenated outputs in memory while
    processing multi-page PDFs from page 1 to the final page.
    """

    def __init__(
        self,
        output_dir: str | Path,
        output_stem: str,
        *,
        staging_parent: Optional[str | Path] = None,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.output_stem = output_stem
        stage_base = Path(staging_parent) if staging_parent is not None else self.output_dir
        self.staging_dir = (
            stage_base / f".ndlocr_tmp_{output_stem}_{os.getpid()}_{uuid4().hex[:6]}"
        )
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self.txt_tmp_path = self.staging_dir / "pages.txt"
        self.md_tmp_path = self.staging_dir / "pages.md"
        self.xml_tmp_path = self.staging_dir / "pages.xml"
        self.jsonl_tmp_path = self.staging_dir / "pages.jsonl"

        self._txt_fp = self.txt_tmp_path.open("a", encoding="utf-8")
        self._md_fp = self.md_tmp_path.open("a", encoding="utf-8")
        self._xml_fp = self.xml_tmp_path.open("a", encoding="utf-8")
        self._jsonl_fp = self.jsonl_tmp_path.open("a", encoding="utf-8")
        self.pages_appended = 0
        self.strategy_counts: Dict[str, int] = {
            "embedded_text": 0,
            "hybrid": 0,
            "full_ocr": 0,
        }
        self._closed = False

    def append_page(
        self,
        *,
        page_index: int,
        text: str,
        markdown: str,
        page_xml: str,
        json_lines: Any,
        page_info: Dict[str, Any],
        strategy: str,
    ) -> None:
        """Append one completed page in order and flush immediately to disk."""
        if self.pages_appended > 0:
            self._txt_fp.write("\n\n")
            self._md_fp.write("\n\n---\n\n")
            self._xml_fp.write("\n")

        self._txt_fp.write(text)
        self._txt_fp.flush()

        self._md_fp.write(markdown)
        self._md_fp.flush()

        self._xml_fp.write(page_xml)
        self._xml_fp.flush()

        record = {
            "page_index": page_index,
            "strategy": strategy,
            "page_info": page_info,
            "json_lines": json_lines,
        }
        self._jsonl_fp.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._jsonl_fp.flush()

        self.pages_appended += 1
        self.strategy_counts[strategy] = self.strategy_counts.get(strategy, 0) + 1

    def _close_handles(self) -> None:
        if self._closed:
            return
        for fp in (self._txt_fp, self._md_fp, self._xml_fp, self._jsonl_fp):
            try:
                fp.close()
            except OSError:
                pass
        self._closed = True

    def finalize(
        self,
        *,
        write_txt: bool,
        write_markdown: bool,
        write_xml: bool,
        write_json: bool,
        pdf_path: str,
        render_dpi: float,
        details_dir: Optional[str | Path] = None,
    ) -> Dict[str, Path]:
        """Atomically materialize final combined outputs from the sequential temp files.

        Merged human-readable files (.txt, .md) are written to `self.output_dir`.
        Structured/technical files (.xml, .json) are written to `details_dir` (when provided)
        so the top-level job directory stays focused on final merged deliverables.
        """
        self._close_handles()
        written: Dict[str, Path] = {}
        meta_dir = Path(details_dir) if details_dir is not None else self.output_dir
        if write_xml or write_json:
            meta_dir.mkdir(parents=True, exist_ok=True)

        if write_txt:
            target = self.output_dir / f"{self.output_stem}.txt"
            os.replace(self.txt_tmp_path, target)
            written["txt"] = target

        if write_markdown:
            target = self.output_dir / f"{self.output_stem}.md"
            os.replace(self.md_tmp_path, target)
            written["markdown"] = target

        if write_xml:
            target = meta_dir / f"{self.output_stem}.xml"
            xml_stage = self.staging_dir / "final.xml"
            with xml_stage.open("w", encoding="utf-8") as out_f:
                out_f.write("<OCRDATASET>\n")
                with self.xml_tmp_path.open("r", encoding="utf-8") as in_f:
                    shutil.copyfileobj(in_f, out_f)
                out_f.write("\n</OCRDATASET>")
            os.replace(xml_stage, target)
            written["xml"] = target

        if write_json:
            target = meta_dir / f"{self.output_stem}.json"
            all_json_contents: List[Any] = []
            page_infos: List[Dict[str, Any]] = []
            page_strategies: List[str] = []
            with self.jsonl_tmp_path.open("r", encoding="utf-8") as in_f:
                for line in in_f:
                    if not line.strip():
                        continue
                    rec = json.loads(line)
                    all_json_contents.append(rec["json_lines"])
                    page_infos.append(rec["page_info"])
                    page_strategies.append(rec["strategy"])
            pdf_path_obj = Path(pdf_path)
            pdf_json_obj = {
                "contents": all_json_contents,
                "pdfinfo": {
                    "pdf_path": str(pdf_path_obj),
                    "pdf_name": pdf_path_obj.name,
                    "page_count": len(page_infos),
                    "render_dpi": render_dpi,
                    "strategy_counts": dict(self.strategy_counts),
                    "page_strategies": page_strategies,
                },
                "pages": page_infos,
            }
            json_stage = self.staging_dir / "final.json"
            json_stage.write_text(
                json.dumps(pdf_json_obj, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(json_stage, target)
            written["json"] = target

        self.cleanup()
        return written

    def cleanup(self) -> None:
        self._close_handles()
        try:
            if self.staging_dir.exists():
                shutil.rmtree(self.staging_dir, ignore_errors=True)
        except OSError:
            pass
