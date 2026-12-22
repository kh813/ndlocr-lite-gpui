"""Measure a source page's typesetting so Word can be laid out like it.

From the page's text lines (OCR lines of a scan, or the text lines of a text PDF) this
derives, in points:
- the text area (page margins),
- the body type size (a full-width character advances one em, so a mostly-CJK line's
  width divided by its character count is the type size),
- the line pitch (distance between neighbouring lines of the same column).

The Word writer uses these as the page's margins, starting type size and line pitch, so a
source page fits one Word page at (about) its printed size instead of being shrunk.
"""

from __future__ import annotations

import statistics
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Sequence, Tuple

# Readable/plausible ranges; values outside fall back to the writer's defaults
_FONT_PT_RANGE = (5.0, 24.0)
_PITCH_RATIO_RANGE = (1.15, 2.5)
_MIN_MARGIN_PT = 14.0


def _is_fullwidth(ch: str) -> bool:
    o = ord(ch)
    return (
        0x3000 <= o <= 0x30FF  # CJK punctuation, kana
        or 0x3400 <= o <= 0x9FFF  # CJK ideographs
        or 0xF900 <= o <= 0xFAFF
        or 0xFF01 <= o <= 0xFF60  # full-width forms
    )


def _lines(page_xml: str) -> List[Tuple[float, float, float, float, str]]:
    try:
        root = ET.fromstring(page_xml)
    except ET.ParseError:
        return []
    out = []
    for el in root.iter("LINE"):
        text = str(el.get("STRING") or "").strip()
        try:
            x, y = float(el.get("X") or 0), float(el.get("Y") or 0)
            w, h = float(el.get("WIDTH") or 0), float(el.get("HEIGHT") or 0)
        except ValueError:
            continue
        if text and w > 0 and h > 0:
            out.append((x, y, x + w, y + h, text))
    return out


def _page_px_size(page_xml: str) -> Optional[Tuple[float, float]]:
    try:
        root = ET.fromstring(page_xml)
    except ET.ParseError:
        return None
    page = root if root.tag == "PAGE" else root.find(".//PAGE")
    if page is None:
        return None
    try:
        w, h = float(page.get("WIDTH") or 0), float(page.get("HEIGHT") or 0)
    except ValueError:
        return None
    return (w, h) if w > 0 and h > 0 else None


def table_frames(elements: Any) -> List[Tuple[float, float, float, float]]:
    """Printed table frames of a page's layout elements, as page fractions (x0, y0, x1, y1)."""
    out: List[Tuple[float, float, float, float]] = []
    for el in elements if isinstance(elements, list) else []:
        if not isinstance(el, dict) or el.get("type") != "table":
            continue
        try:
            x0, y0, x1, y1 = (float(v) for v in el.get("frame_ratio") or ())
        except (TypeError, ValueError):
            continue
        if 0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0:
            out.append((x0, y0, x1, y1))
    return out


def page_text_metrics(
    page_xml: str,
    page_size_pt: Optional[Sequence[float]],
    *,
    vertical: bool = False,
    frames: Sequence[Tuple[float, float, float, float]] = (),
) -> Optional[Dict[str, Any]]:
    """Typesetting of one source page in points, or None when it cannot be measured.

    `frames` are the page's printed table frames (page fractions): a ruled table's border
    lies outside the text in its cells, so the text area runs out to the frames.

    Returns {"margins_pt": (left, top, right, bottom), "font_pt": f, "pitch_pt": p} where
    `font_pt` / `pitch_pt` may be None when the page has too little text to tell."""
    px = _page_px_size(page_xml)
    if px is None or not page_size_pt:
        return None
    try:
        pw, ph = float(page_size_pt[0]), float(page_size_pt[1])
    except (TypeError, ValueError, IndexError):
        return None
    if pw <= 0 or ph <= 0:
        return None
    sx, sy = pw / px[0], ph / px[1]
    lines = [(x0 * sx, y0 * sy, x1 * sx, y1 * sy, t) for x0, y0, x1, y1, t in _lines(page_xml)]
    if not lines:
        return None

    # Text area. Its top/left edges show on every page; its right edge only where lines
    # run to the full width (several lines ending at the same x, at least half the page
    # wide), its bottom only on a
    # full page. Otherwise the right margin is taken as no larger than the left one and
    # the bottom as no larger than the top (symmetric margins, the common case).
    boxes = [(x0 * pw, y0 * ph, x1 * pw, y1 * ph) for x0, y0, x1, y1 in frames]
    left = min(max(min([l[0] for l in lines] + [b[0] for b in boxes]), _MIN_MARGIN_PT), pw * 0.3)
    top = min(max(min([l[1] for l in lines] + [b[1] for b in boxes]), _MIN_MARGIN_PT), ph * 0.3)
    max_x1 = max(l[2] for l in lines)
    full_lines = sum(1 for l in lines if max_x1 - l[2] <= pw * 0.02)
    right = max(pw - max_x1, _MIN_MARGIN_PT)
    if not (full_lines >= 3 and full_lines >= 0.3 * len(lines) and max_x1 - left >= 0.5 * pw):
        right = min(right, left)
    # A printed frame's right rule is a real edge of the text area
    wide = [b for b in boxes if b[2] - b[0] >= 0.5 * pw]
    if wide:
        right = min(right, max(pw - max(b[2] for b in wide), _MIN_MARGIN_PT))
    right = min(right, pw * 0.3)
    bottom_edge = max([l[3] for l in lines] + [b[3] for b in boxes])
    bottom = min(max(ph - bottom_edge, _MIN_MARGIN_PT), top)

    # Type size: the advance of full-width characters along the line
    ems: List[float] = []
    for x0, y0, x1, y1, t in lines:
        chars = [c for c in t if not c.isspace()]
        n = len(t)
        if len(chars) < 6 or sum(1 for c in chars if _is_fullwidth(c)) < 0.8 * len(chars):
            continue
        length = (y1 - y0) if vertical else (x1 - x0)
        ems.append(length / n)
    font_pt: Optional[float] = statistics.median(ems) if len(ems) >= 2 else None
    if font_pt is not None and not (_FONT_PT_RANGE[0] <= font_pt <= _FONT_PT_RANGE[1]):
        font_pt = None

    # Line pitch: distance between neighbouring lines that share a column
    pitches: List[float] = []
    if vertical:
        ordered = sorted(lines, key=lambda l: -(l[0] + l[2]))
        for a, b in zip(ordered, ordered[1:]):
            overlap = min(a[3], b[3]) - max(a[1], b[1])
            d = ((a[0] + a[2]) - (b[0] + b[2])) / 2.0
            th = min(a[2] - a[0], b[2] - b[0])
            if overlap > 0 and 0.8 * th <= d <= 3.0 * th:
                pitches.append(d)
    else:
        ordered = sorted(lines, key=lambda l: l[1] + l[3])
        for a, b in zip(ordered, ordered[1:]):
            overlap = min(a[2], b[2]) - max(a[0], b[0])
            d = ((b[1] + b[3]) - (a[1] + a[3])) / 2.0
            th = min(a[3] - a[1], b[3] - b[1])
            if overlap > 0 and 0.8 * th <= d <= 3.0 * th:
                pitches.append(d)
    pitch_pt: Optional[float] = statistics.median(pitches) if len(pitches) >= 3 else None
    if pitch_pt is not None and font_pt is not None:
        ratio = pitch_pt / font_pt
        if not (_PITCH_RATIO_RANGE[0] <= ratio <= _PITCH_RATIO_RANGE[1]):
            pitch_pt = None

    return {
        "margins_pt": (round(left, 2), round(top, 2), round(right, 2), round(bottom, 2)),
        "font_pt": round(font_pt, 2) if font_pt else None,
        "pitch_pt": round(pitch_pt, 2) if pitch_pt else None,
    }
