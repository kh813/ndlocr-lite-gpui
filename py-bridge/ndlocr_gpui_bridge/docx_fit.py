"""Keep each source page on one Word page.

Word lays text out itself, with its own fonts, so a source page's text can run past the end
of the Word page and push its last lines onto an extra page: a page break the source does
not have. Before writing, each page's body height is estimated from its OOXML (text width
per character, wrapped to the text area; table rows from their cells), and a page that
would overflow gets its font sizes, line pitch and paragraph spacing scaled down until it
fits. Line spacing is written as an exact pitch so the estimate does not depend on the
metrics of whichever Japanese font Word substitutes.

Only the size of the type changes: no text is added, dropped or moved to another page.
"""

from __future__ import annotations

import math
import re
from typing import Dict, List, Optional, Sequence, Tuple

# Line pitch as a multiple of the font size (exact spacing, see module doc)
LINE_PITCH = 1.35
# Extra height of a line carrying ruby, as a multiple of the base font size
RUBY_EXTRA = 0.75
# Never shrink type below this fraction of its size (10pt body -> 4.5pt)
MIN_SCALE = 0.45
# Leave headroom for kinsoku / proportional-width differences between estimate and Word
FILL_RATIO = 0.94

_STYLE_BASE_HPS = {"SectionHeading": 24, "PageHeading": 18}
# (before, after) paragraph spacing in twips implied by each style when not explicit
# Each printed line is its own Word paragraph, so ordinary paragraphs get no extra space
# (blank lines of the source are kept as empty paragraphs)
_STYLE_SPACING = {None: (0, 0), "SectionHeading": (140, 80), "PageHeading": (0, 140)}
_DEFAULT_HPS = 20

_TOP_RE = re.compile(r"<w:tbl>.*?</w:tbl>|<w:p>.*?</w:p>|<w:p/>", re.S)
_PARA_RE = re.compile(r"<w:p>.*?</w:p>|<w:p/>", re.S)
_ROW_RE = re.compile(r"<w:tr>.*?</w:tr>", re.S)
_CELL_RE = re.compile(r"<w:tc>.*?</w:tc>", re.S)
_RUN_RE = re.compile(r"<w:r>(.*?)</w:r>", re.S)
_RT_RE = re.compile(r"<w:rt>.*?</w:rt>", re.S)
_T_RE = re.compile(r"<w:t(?: [^>]*)?>(.*?)</w:t>", re.S)
_SZ_RE = re.compile(r'<w:sz w:val="(\d+)"/>')
_PSTYLE_RE = re.compile(r'<w:pStyle w:val="([^"]+)"/>')
_SPACING_RE = re.compile(r"<w:spacing ([^>]*)/>")
_JC_RE = re.compile(r'<w:jc w:val="[^"]+"/>')
_TCW_RE = re.compile(r'<w:tcW w:w="(\d+)"')
_SPAN_RE = re.compile(r'<w:gridSpan w:val="(\d+)"/>')


def _char_em(ch: str) -> float:
    """Advance width of a character in em (full-width CJK = 1)."""
    o = ord(ch)
    if o < 0x20:
        return 0.0
    if o < 0x7F:
        return 0.6 if ch.isupper() or ch.isdigit() else (0.33 if ch in " .,;:!|'il" else 0.55)
    if 0xFF61 <= o <= 0xFF9F:  # half-width katakana
        return 0.5
    if o < 0x1100:
        return 0.6
    return 1.0


def _xml_unescape(s: str) -> str:
    return s.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&amp;", "&")


def _para_style(p: str) -> Optional[str]:
    m = _PSTYLE_RE.search(p)
    return m.group(1) if m else None


def _scaled_hps(hps: int, scale: float) -> int:
    """Font size (half-points) actually written at `scale` (Word sizes are integers)."""
    return max(2, int(round(hps * scale)))


def _para_metrics(p: str, scale: float = 1.0) -> Tuple[float, int, bool]:
    """(text width in twips, largest font size in half-points, has ruby) at `scale`"""
    base = _STYLE_BASE_HPS.get(_para_style(p) or "", _DEFAULT_HPS)
    body = _RT_RE.sub("", p)
    width = 0.0
    max_hps = 0
    for run in _RUN_RE.findall(body):
        m = _SZ_RE.search(run)
        hps = _scaled_hps(int(m.group(1)) if m else base, scale)
        text = "".join(_xml_unescape(t) for t in _T_RE.findall(run))
        if not text:
            continue
        max_hps = max(max_hps, hps)
        width += sum(_char_em(c) for c in text) * hps * 10.0  # hps/2 pt * 20 twips/pt
    return width, max_hps or _scaled_hps(base, scale), "<w:ruby>" in p


def _spacing(p: str) -> Tuple[int, int]:
    style = _para_style(p)
    before, after = _STYLE_SPACING.get(style, _STYLE_SPACING[None])
    m = _SPACING_RE.search(p.split("</w:pPr>")[0]) if "<w:pPr>" in p else None
    if m:
        attrs = dict(re.findall(r'w:(\w+)="(\d+)"', m.group(1)))
        before = int(attrs.get("before", before))
        after = int(attrs.get("after", after))
    return before, after


def _para_height(p: str, line_len: float, scale: float, ratio: float = LINE_PITCH) -> float:
    width, hps, ruby = _para_metrics(p, scale)
    pitch = _line_pitch(hps, ruby, ratio)
    lines = max(1, math.ceil(width / max(line_len, 1.0) - 1e-9)) if width else 1
    before, after = _spacing(p)
    return lines * pitch + int(round(before * scale)) + int(round(after * scale))


def _line_pitch(hps: int, ruby: bool, ratio: float = LINE_PITCH) -> float:
    """Line pitch in twips for a line whose largest type is `hps` half-points (`ratio`
    times the type size: the source's own pitch when known); ruby lines also carry the
    ruby text above the base text."""
    pitch = max(40, int(round(hps * 10.0 * ratio)))
    return pitch + (hps * 10.0 * RUBY_EXTRA if ruby else 0.0)


def _table_height(tbl: str, scale: float, ratio: float = LINE_PITCH) -> float:
    rows: List[float] = []
    merges: Dict[int, Tuple[int, float]] = {}  # grid col -> (start row, cell height)
    groups: List[Tuple[int, int, float]] = []  # (start row, end row, height)
    for r_idx, row in enumerate(_ROW_RE.findall(tbl)):
        row_h = 0.0
        col = 0
        for cell in _CELL_RE.findall(row):
            span_m = _SPAN_RE.search(cell)
            span = int(span_m.group(1)) if span_m else 1
            w_m = _TCW_RE.search(cell)
            inner = (int(w_m.group(1)) if w_m else 2000) - 200  # cell margins 100 + 100
            h = sum(_para_height(p, inner, scale, ratio) for p in _PARA_RE.findall(cell)) + 130
            if '<w:vMerge w:val="restart"/>' in cell:
                if col in merges:
                    s, mh = merges.pop(col)
                    groups.append((s, r_idx - 1, mh))
                merges[col] = (r_idx, h)
            elif "<w:vMerge/>" in cell:
                pass  # continuation: height counted on its restart cell
            else:
                if col in merges:
                    s, mh = merges.pop(col)
                    groups.append((s, r_idx - 1, mh))
                row_h = max(row_h, h)
            col += span
        rows.append(row_h)
    for col, (s, mh) in merges.items():
        groups.append((s, len(rows) - 1, mh))
    for s, e, mh in groups:  # a merged cell taller than its rows stretches the last one
        e = max(s, min(e, len(rows) - 1))
        have = sum(rows[s : e + 1])
        if mh > have:
            rows[e] += mh - have
    return sum(rows)


def estimate_page_height(
    fragment: str, line_len: float, scale: float = 1.0, ratio: float = LINE_PITCH
) -> float:
    """Estimated height (twips) of one page's body OOXML, written at `scale` with a line
    pitch of `ratio` times the type size."""
    total = 0.0
    for m in _TOP_RE.finditer(fragment):
        el = m.group(0)
        total += (
            _table_height(el, scale, ratio)
            if el.startswith("<w:tbl>")
            else _para_height(el, line_len, scale, ratio)
        )
    return total


def fit_scale(
    fragment: str, line_len: float, avail: float, *, start: float = 1.0, ratio: float = LINE_PITCH
) -> float:
    """Largest scale (<= `start`, the source's own type size when known) at which the
    page is estimated to fit in `avail` twips."""
    target = avail * FILL_RATIO
    if estimate_page_height(fragment, line_len, start, ratio) <= target:
        return start
    lo, hi = min(MIN_SCALE, start), start
    if estimate_page_height(fragment, line_len, lo, ratio) > target:
        return lo
    for _ in range(18):
        mid = (lo + hi) / 2.0
        if estimate_page_height(fragment, line_len, mid, ratio) <= target:
            lo = mid
        else:
            hi = mid
    return math.floor(lo * 100) / 100.0


def _scale_val(m: "re.Match[str]", scale: float) -> str:
    return f'{m.group(1)}"{max(2, int(round(int(m.group(2)) * scale)))}"'


_SIZED_ATTR_RE = re.compile(r'(<w:(?:sz|szCs|hps|hpsRaise|hpsBaseText) w:val=)"(\d+)"')
_RPR_IN_RUN_RE = re.compile(r"<w:r><w:rPr>(.*?)</w:rPr>", re.S)


def _apply_to_paragraph(p: str, scale: float, ratio: float = LINE_PITCH) -> str:
    if p == "<w:p/>":
        p = "<w:p></w:p>"
    _w, hps_scaled, ruby = _para_metrics(p, scale)
    before, after = _spacing(p)
    style = _para_style(p)
    base = _STYLE_BASE_HPS.get(style or "", _DEFAULT_HPS)
    sz_tag = (
        f'<w:sz w:val="{max(2, int(round(base * scale)))}"/>'
        f'<w:szCs w:val="{max(2, int(round(base * scale)))}"/>'
    )
    # Explicit sizes (runs, ruby) scale; runs relying on the style's size get one
    p = _SIZED_ATTR_RE.sub(lambda m: _scale_val(m, scale), p)

    def _add_sz(m: "re.Match[str]") -> str:
        inner = m.group(1)
        if "<w:sz " in inner:
            return m.group(0)
        if "<w:u " in inner:  # CT_RPr order: ... sz, szCs, ..., u
            inner = inner.replace("<w:u ", sz_tag + "<w:u ", 1)
        else:
            inner += sz_tag
        return f"<w:r><w:rPr>{inner}</w:rPr>"

    p = _RPR_IN_RUN_RE.sub(_add_sz, p)
    p = p.replace("<w:r><w:t", f"<w:r><w:rPr>{sz_tag}</w:rPr><w:t")

    # Exact line pitch (with room for ruby) and scaled paragraph spacing
    pitch = int(round(_line_pitch(hps_scaled, ruby, ratio)))
    rule = "exact"
    spacing = (
        f'<w:spacing w:before="{int(round(before * scale))}" w:after="{int(round(after * scale))}" '
        f'w:line="{max(40, pitch)}" w:lineRule="{rule}"/>'
    )
    if "<w:pPr>" in p:
        head, _sep, rest = p.partition("<w:pPr>")
        ppr, _sep2, tail = rest.partition("</w:pPr>")
        pstyle = _PSTYLE_RE.search(ppr)
        jc = _JC_RE.search(ppr)
        # CT_PPr order: pStyle, ..., spacing, ..., jc
        ppr = (pstyle.group(0) if pstyle else "") + spacing + (jc.group(0) if jc else "")
        return f"{head}<w:pPr>{ppr}</w:pPr>{tail}"
    return p.replace("<w:p>", f"<w:p><w:pPr>{spacing}</w:pPr>", 1)


def apply_scale(fragment: str, scale: float, ratio: float = LINE_PITCH) -> str:
    """Rewrite one page's body OOXML with type, line pitch and spacing scaled."""
    return _PARA_RE.sub(lambda m: _apply_to_paragraph(m.group(0), scale, ratio), fragment)


def fit_page(
    fragment: str,
    *,
    line_len: float,
    avail: float,
    start_scale: float = 1.0,
    pitch_ratio: float = LINE_PITCH,
) -> Tuple[str, float]:
    """Return the page's OOXML written to fit `avail` twips, and the scale used.

    `start_scale` / `pitch_ratio` set the page in the source's own type size and line
    pitch (relative to the writer's 10pt default); smaller type is used only if needed."""
    scale = fit_scale(fragment, line_len, avail, start=start_scale, ratio=pitch_ratio)
    return apply_scale(fragment, scale, pitch_ratio), scale
