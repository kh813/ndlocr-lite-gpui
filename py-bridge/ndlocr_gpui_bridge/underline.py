"""Printed underline detection (e.g. 登記簿の抹消下線) and underline markup for Markdown / Word.

Principle: only what is printed on the source is reproduced. An underline printed under
(part of) an OCR'd line is recorded on that `<LINE>` as `UNDERLINE="start,end"` (fractions
of the line width). Plain-text outputs (TXT / JSON / searchable PDF) never carry it; the
Markdown (`<u>…</u>`) and Word (`<w:u w:val="single"/>`) writers reproduce it.

Inside the pipeline an underlined span is delimited by two private-use characters
(`UL_OPEN` / `UL_CLOSE`) that no OCR model emits and that Markdown/HTML escaping leaves
untouched; `to_html_underline()` / `strip_underline_marks()` convert or remove them.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple
import xml.etree.ElementTree as ET

UL_OPEN = "\ue000"
UL_CLOSE = "\ue001"


def strip_underline_marks(text: str) -> str:
    return str(text or "").replace(UL_OPEN, "").replace(UL_CLOSE, "")


def to_html_underline(text: str) -> str:
    return str(text or "").replace(UL_OPEN, "<u>").replace(UL_CLOSE, "</u>")


def parse_span(raw: Optional[str]) -> Optional[Tuple[float, float]]:
    if not raw:
        return None
    try:
        s, e = (float(v) for v in str(raw).split(",", 1))
    except (TypeError, ValueError):
        return None
    s, e = max(0.0, min(1.0, s)), max(0.0, min(1.0, e))
    return (s, e) if e - s > 0.0 else None


def mark_underlined(text: str, span: Optional[Tuple[float, float]]) -> str:
    """Wrap the characters of `text` covered by `span` (fractions of the line width)."""
    if not text or not span:
        return text
    n = len(text)
    s, e = span
    if s <= 0.06 and e >= 0.94:
        i, j = 0, n
    else:
        i, j = int(round(s * n)), int(round(e * n))
    # Keep surrounding spaces outside the underline
    while i < j and text[i].isspace():
        i += 1
    while j > i and text[j - 1].isspace():
        j -= 1
    if j <= i:
        return text
    return text[:i] + UL_OPEN + text[i:j] + UL_CLOSE + text[j:]


def marked_page_xml(page_xml: str) -> str:
    """`page_xml` with each underlined LINE's STRING carrying the underline marks."""
    if not page_xml or "UNDERLINE=" not in page_xml:
        return page_xml
    try:
        root = ET.fromstring(page_xml)
    except ET.ParseError:
        return page_xml
    for el in root.iter("LINE"):
        span = parse_span(el.get("UNDERLINE"))
        if span:
            el.set("STRING", mark_underlined(str(el.get("STRING") or ""), span))
    return ET.tostring(root, encoding="unicode")


def page_has_underlines(page_result: Dict[str, Any]) -> bool:
    return 'UNDERLINE="' in str(page_result.get("page_xml") or "")


def _runs(row: Any, np: Any):
    d = np.diff(np.concatenate([[0], row.astype(np.int8), [0]]))
    return zip(np.where(d == 1)[0], np.where(d == -1)[0])


def _grid_line_at(ink: Any, x: float, y: int, h: float) -> bool:
    """A table rule crosses `(x, y)`: ink continues both above and below the underline row
    (characters touching an underline only reach it from above)."""
    H, W = ink.shape
    xa, xb = max(0, int(x) - 3), min(W, int(x) + 4)
    below = ink[y : min(H, int(y + h)), xa:xb].any(axis=1)
    above = ink[max(0, int(y - h)) : y + 1, xa:xb].any(axis=1)
    return bool(below.size and below.all() and above.size and above.all())


def underline_span(ink: Any, x0: float, y0: float, x1: float, y1: float) -> Optional[Tuple[float, float]]:
    """Span (fractions of the line width) of a solid printed underline below a horizontal
    text line, or None. Rejects table/cell rules (joined to grid lines at both ends, or far
    longer than the text), dashed separators (`－－－－`) and fraction bars that stand alone."""
    import cv2
    import numpy as np

    h = float(y1 - y0)
    w = float(x1 - x0)
    if h < 8 or w < h * 0.8:
        return None
    H, W = ink.shape
    ya, yb = max(0, int(y1 - 0.30 * h)), min(H, int(y1 + 0.60 * h))
    if yb <= ya:
        return None
    pad = 2
    top = max(0, ya - pad)
    band = cv2.dilate(ink[top : min(H, yb + pad)], np.ones((5, 1), np.uint8))
    k = max(3, int(0.6 * h))
    closed = cv2.morphologyEx(band, cv2.MORPH_CLOSE, np.ones((1, k), np.uint8))
    need = min(max(2.5 * h, 0.2 * w), 0.6 * w)
    best: Optional[Tuple[int, int, float]] = None
    for r in range(ya, yb):
        raw = band[r - top]
        for a, b in _runs(closed[r - top], np):
            ov = min(b, x1) - max(a, x0)
            if ov < need:
                continue
            if raw[a:b].mean() < 0.85:  # dashed separator, not a solid underline
                continue
            if a < x0 - 1.5 * h or b > x1 + 1.5 * h:  # far longer than the text: a rule
                continue
            if _grid_line_at(ink, a, r, h) and _grid_line_at(ink, b - 1, r, h):
                continue  # cell border running from grid line to grid line
            if best is None or ov > best[2]:
                best = (int(a), int(b), float(ov))
    if best is None:
        return None
    s = max(0.0, (best[0] - x0) / w)
    e = min(1.0, (best[1] - x0) / w)
    return (s, e) if e - s >= 0.1 else None


def detect_underlines(page_result: Dict[str, Any], img_rgb: Any) -> Dict[str, Any]:
    """Record printed underlines on horizontal `<LINE>`s as `UNDERLINE="s,e"`."""
    page_xml = str(page_result.get("page_xml") or "")
    if not page_xml or img_rgb is None:
        return page_result
    try:
        import cv2
        import numpy as np

        root = ET.fromstring(page_xml)
        arr = np.asarray(img_rgb)
        gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY) if arr.ndim == 3 else arr
        ink = (gray < 140).astype(np.uint8)
    except Exception:
        return page_result
    found = False
    for el in root.iter("LINE"):
        try:
            x, y = float(el.get("X") or 0), float(el.get("Y") or 0)
            w, h = float(el.get("WIDTH") or 0), float(el.get("HEIGHT") or 0)
        except ValueError:
            continue
        if not str(el.get("STRING") or "").strip() or w <= 0 or h <= 0 or h > w * 1.2:
            continue  # vertical lines: side lines are not handled
        span = underline_span(ink, x, y, x + w, y + h)
        if span:
            el.set("UNDERLINE", f"{span[0]:.3f},{span[1]:.3f}")
            found = True
    if not found:
        return page_result
    out = dict(page_result)
    out["page_xml"] = ET.tostring(root, encoding="unicode")
    return out
