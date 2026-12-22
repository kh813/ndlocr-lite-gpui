"""Zero-dependency OOXML Word (.docx) exporter for NDLOCR-Lite Alt.

Generates standards-compliant `.docx` documents using only Python's standard
library (`zipfile` + `xml`), supporting:
- Real Word page breaks (`<w:br w:type="page"/>`) between pages
- Native Word tables (`<w:tbl>`) with full `colspan` (`<w:gridSpan>`) and
  `rowspan` (`<w:vMerge>`) merged-cell reproduction for complex documents
  such as Japanese real-estate/corporate registries (登記簿)
- Inline table placement via placeholder tokens so tables appear in their
  exact reading-order position without duplicating cell text
"""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape as xml_escape
import zipfile

from .docx_fit import LINE_PITCH as docx_fit_LINE_PITCH
from .docx_fit import fit_page


# A4 portrait page width (11906 twips) minus 1 inch left/right margins (2 * 1440)
_A4_CONTENT_WIDTH_TWIPS = 9026

def _build_content_types_xml(
    *, has_header: bool, has_footer: bool, extra_parts: Sequence[str] = ()
) -> str:
    overrides = [
        '  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>',
        '  <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>',
    ]
    if has_header:
        overrides.append(
            '  <Override PartName="/word/header1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>'
        )
    if has_footer:
        overrides.append(
            '  <Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>'
        )
    for part in extra_parts:
        kind = "header" if part.startswith("header") else "footer"
        overrides.append(
            f'  <Override PartName="/word/{part}" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.{kind}+xml"/>'
        )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        '  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        '  <Default Extension="xml" ContentType="application/xml"/>\n'
        + "\n".join(overrides)
        + "\n</Types>\n"
    )


def _build_document_rels_xml(
    *, has_header: bool, has_footer: bool, extra_parts: Sequence[Tuple[str, str]] = ()
) -> str:
    rels = [
        '  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    ]
    if has_header:
        rels.append(
            '  <Relationship Id="rIdHeader1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/>'
        )
    if has_footer:
        rels.append(
            '  <Relationship Id="rIdFooter1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>'
        )
    for rid, part in extra_parts:
        kind = "header" if part.startswith("header") else "footer"
        rels.append(
            f'  <Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/{kind}" Target="{part}"/>'
        )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        + "\n".join(rels)
        + "\n</Relationships>\n"
    )


def _build_header_footer_xml(
    tag_name: str,
    text: str,
    *,
    include_page_numbers: bool,
    align: str = "center",
) -> str:
    """Build native Word `word/header1.xml` (`w:hdr`) or `word/footer1.xml` (`w:ftr`)."""
    rpr = '<w:rPr><w:color w:val="475569"/><w:sz w:val="18"/><w:szCs w:val="18"/></w:rPr>'
    runs: List[str] = []
    cleaned = _sanitize_xml_text(text.strip())
    if cleaned:
        runs.append(f'<w:r>{rpr}<w:t xml:space="preserve">{xml_escape(cleaned)}</w:t></w:r>')
    if include_page_numbers:
        if cleaned:
            runs.append(f'<w:r>{rpr}<w:t xml:space="preserve">   </w:t></w:r>')
        runs.append(f'<w:fldSimple w:instr="PAGE"><w:r>{rpr}<w:t>1</w:t></w:r></w:fldSimple>')
        runs.append(f'<w:r>{rpr}<w:t xml:space="preserve"> / </w:t></w:r>')
        runs.append(f'<w:fldSimple w:instr="NUMPAGES"><w:r>{rpr}<w:t>1</w:t></w:r></w:fldSimple>')
    if not runs:
        runs.append(f"<w:r>{rpr}<w:t></w:t></w:r>")

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:{tag_name} xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:p><w:pPr><w:jc w:val="{align}"/></w:pPr>'
        + "".join(runs)
        + f"</w:p></w:{tag_name}>"
    )

_A4_W_TWIPS, _A4_H_TWIPS = 11906, 16838


@dataclass
class _SectionGeometry:
    """Word section layout reproducing one source page: paper size, orientation, writing
    direction (縦書き = `tbRl`), the source's text area (margins) and, when measured, its
    type size and line pitch."""

    width: int = _A4_W_TWIPS
    height: int = _A4_H_TWIPS
    left: int = 1440
    top: int = 1440
    right: int = 1440
    bottom: int = 1440
    header: int = 720  # distance of the header / footer text from the page edge
    footer: int = 720
    vertical: bool = False
    font_pt: Optional[float] = None  # source body type size
    pitch_ratio: Optional[float] = None  # source line pitch / type size

    @property
    def content_width(self) -> int:
        return max(1440, self.width - self.left - self.right)

    @property
    def content_height(self) -> int:
        return max(1440, self.height - self.top - self.bottom)

    @property
    def text_line_length(self) -> int:
        """Length of one line of text (縦書き lines run down the page)."""
        return self.content_height if self.vertical else self.content_width

    @property
    def text_block_extent(self) -> int:
        """Room for successive lines (縦書き lines advance right to left across the page)."""
        return self.content_width if self.vertical else self.content_height

    def reserve_header_footer(self, header_rows: int, footer_rows: int) -> None:
        """Word moves the body down (up) when the header (footer) runs into it; make room
        for the printed header/footer rows explicitly so the page-fit estimate holds."""
        if header_rows:
            need = self.header + header_rows * _HF_LINE_TWIPS + 60
            self.top = max(self.top, need)
        if footer_rows:
            need = self.footer + footer_rows * _HF_LINE_TWIPS + 60
            self.bottom = max(self.bottom, need)

    def xml(self) -> str:
        orient = ' w:orient="landscape"' if self.width > self.height else ""
        out = (
            f'<w:pgSz w:w="{self.width}" w:h="{self.height}"{orient}/>'
            f'<w:pgMar w:top="{self.top}" w:right="{self.right}" w:bottom="{self.bottom}" '
            f'w:left="{self.left}" w:header="{self.header}" w:footer="{self.footer}" w:gutter="0"/>'
        )
        if self.vertical:
            out += '<w:textDirection w:val="tbRl"/>'
        return out


def _table_placement(elem: Dict[str, Any], geo: _SectionGeometry) -> Tuple[int, int]:
    """(width, indent from the left margin) in twips for a table: where and as wide as its
    printed frame when known, otherwise the full text width."""
    full = geo.content_width
    try:
        x0, _y0, x1, _y1 = (float(v) for v in elem.get("frame_ratio") or ())
    except (TypeError, ValueError):
        return full, 0
    if geo.vertical or not (0.0 <= x0 < x1 <= 1.0):
        return full, 0
    indent = int(round(x0 * geo.width)) - geo.left
    indent = max(0, min(indent, full - 1440))
    width = int(round((x1 - x0) * geo.width))
    width = max(1440, min(width, full - indent))
    # Within ~1 mm of the full text width: just use it
    if indent <= 60 and full - width <= 60:
        return full, 0
    return width, indent


# Header/footer lines: 9pt type at an exact 11pt pitch
_HF_LINE_TWIPS = 220


def _section_geometry(page: Dict[str, Any]) -> _SectionGeometry:
    """Paper size of the source page (PDF points, or image pixels at its DPI), whether it is
    written vertically, and -- when measured from the source -- its margins, type size and
    line pitch. Falls back to A4 portrait with 1-inch-ish margins when unknown."""
    geo = _SectionGeometry(vertical=bool(page.get("vertical")))
    size = page.get("page_size_pt")
    try:
        w_pt, h_pt = float(size[0]), float(size[1])  # type: ignore[index]
    except (TypeError, ValueError, IndexError):
        return geo
    if w_pt <= 0 or h_pt <= 0:
        return geo
    # Word accepts 0.1–22 inch paper (144–31680 twips)
    geo.width = int(min(31680, max(1440, round(w_pt * 20))))
    geo.height = int(min(31680, max(1440, round(h_pt * 20))))
    m = int(min(1440, max(360, round(min(geo.width, geo.height) * 0.12))))
    geo.left = geo.top = geo.right = geo.bottom = m
    geo.header = geo.footer = min(720, m // 2)

    metrics = page.get("text_metrics")
    if isinstance(metrics, dict):
        margins = metrics.get("margins_pt")
        try:
            l, t, r, b = (int(round(float(v) * 20)) for v in margins)  # type: ignore[union-attr]
        except (TypeError, ValueError):
            l = t = r = b = -1
        if min(l, t, r, b) >= 0 and geo.width - l - r >= 1440 and geo.height - t - b >= 1440:
            geo.left, geo.top, geo.right, geo.bottom = l, t, r, b
            geo.header = max(200, min(720, t // 3))
            geo.footer = max(200, min(720, b // 3))
        font = metrics.get("font_pt")
        pitch = metrics.get("pitch_pt")
        if isinstance(font, (int, float)) and font > 0:
            geo.font_pt = float(font)
            if isinstance(pitch, (int, float)) and pitch > 0:
                geo.pitch_ratio = float(pitch) / float(font)
    return geo


def _build_page_region_xml(
    tag_name: str, lines: Sequence[Dict[str, Any]], content_width: int = _A4_CONTENT_WIDTH_TWIPS
) -> str:
    """Header/footer part reproducing one source page's lines at their printed position.

    Lines printed on the same row become one paragraph; each line goes to the left,
    centre or right tab stop according to where it sits on the page (e.g. a registry
    footer `整理番号…` at the left and the folio `22/82` at the right). Only the
    printed text is written: no Word page-number field is added.
    """
    rpr = '<w:rPr><w:color w:val="475569"/><w:sz w:val="18"/><w:szCs w:val="18"/></w:rPr>'
    tabs = (
        f'<w:tabs><w:tab w:val="center" w:pos="{content_width // 2}"/>'
        f'<w:tab w:val="right" w:pos="{content_width}"/></w:tabs>'
    )
    def _slot(ln: Dict[str, Any]) -> str:
        """left / center / right from the printed line's edges (and centre)."""
        cx = float(ln.get("x_ratio", 0.5))
        x0 = float(ln.get("x0_ratio", cx))
        x1 = float(ln.get("x1_ratio", cx))
        if abs(cx - 0.5) <= 0.08 and abs(x0 - (1.0 - x1)) <= 0.2:
            return "center"
        return "left" if x0 <= (1.0 - x1) else "right"

    items = sorted(
        (
            (float(ln.get("y_ratio", 0.0)), float(ln.get("x_ratio", 0.5)), str(ln.get("text") or "").strip(), _slot(ln))
            for ln in lines
        ),
        key=lambda t: (t[0], t[1]),
    )
    rows: List[List[Tuple[float, float, str, str]]] = []
    for it in items:
        if not it[2]:
            continue
        if rows and abs(it[0] - rows[-1][0][0]) <= 0.012:
            rows[-1].append(it)
        else:
            rows.append([it])
    paras: List[str] = []
    for row in rows:
        slots: Dict[str, List[str]] = {"left": [], "center": [], "right": []}
        for _y, _x, text, slot in sorted(row, key=lambda t: t[1]):
            slots[slot].append(text)
        runs: List[str] = []

        def _t(text: str) -> None:
            cleaned = _sanitize_xml_text(text)
            runs.append(f'<w:r>{rpr}<w:t xml:space="preserve">{xml_escape(cleaned)}</w:t></w:r>')

        if slots["left"]:
            _t("  ".join(slots["left"]))
        if slots["center"] or slots["right"]:
            runs.append(f"<w:r>{rpr}<w:tab/></w:r>")
            if slots["center"]:
                _t("  ".join(slots["center"]))
        if slots["right"]:
            runs.append(f"<w:r>{rpr}<w:tab/></w:r>")
            _t("  ".join(slots["right"]))
        paras.append(
            f"<w:p><w:pPr>{tabs}"
            f'<w:spacing w:before="0" w:after="0" w:line="{_HF_LINE_TWIPS}" w:lineRule="exact"/>'
            f"</w:pPr>{''.join(runs)}</w:p>"
        )
    if not paras:
        paras.append("<w:p/>")
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:{tag_name} xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        + "".join(paras)
        + f"</w:{tag_name}>"
    )


_ROOT_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>
"""

_STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:docDefaults>
    <w:rPrDefault>
      <w:rPr>
        <w:rFonts w:ascii="Yu Gothic" w:hAnsi="Yu Gothic" w:eastAsia="Yu Gothic" w:cs="Yu Gothic"/>
        <w:sz w:val="20"/>
        <w:szCs w:val="20"/>
        <w:lang w:val="ja-JP" w:eastAsia="ja-JP" w:bidi="ar-SA"/>
      </w:rPr>
    </w:rPrDefault>
    <w:pPrDefault>
      <w:pPr>
        <w:spacing w:after="0" w:line="264" w:lineRule="auto"/>
      </w:pPr>
    </w:pPrDefault>
  </w:docDefaults>
  <w:style w:type="paragraph" w:default="1" w:styleId="Normal">
    <w:name w:val="Normal"/>
  </w:style>
  <w:style w:type="paragraph" w:styleId="SectionHeading">
    <w:name w:val="SectionHeading"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:spacing w:before="140" w:after="80"/>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:sz w:val="24"/>
      <w:szCs w:val="24"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="PageHeading">
    <w:name w:val="PageHeading"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:spacing w:before="0" w:after="140"/>
      <w:pBdr>
        <w:bottom w:val="single" w:sz="4" w:space="4" w:color="CBD5E1"/>
      </w:pBdr>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:color w:val="475569"/>
      <w:sz w:val="18"/>
      <w:szCs w:val="18"/>
    </w:rPr>
  </w:style>
</w:styles>
"""

_MD_ESCAPED_PUNCT_RE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|>~])")
# Supports `{base|ruby}` (EPUB/Pandoc), `[base]{ruby}` (VS Code), and `<ruby>base<rt>ruby</rt></ruby>`
_INLINE_RUBY_RE = re.compile(
    r"\{([^{}|]+)\|([^{}|]+)\}"
    r"|\[([^\[\]{}]+)\]\{([^{}]+)\}"
    r"|<ruby>([^<>]+)<rt>([^<>]+)</rt></ruby>"
)


def _sanitize_xml_text(text: str) -> str:
    """Remove XML 1.0 illegal control characters while keeping tabs/newlines."""
    out: List[str] = []
    for ch in text:
        cp = ord(ch)
        if cp in (0xE000, 0xE001):
            continue  # pipeline underline marks: never printed as characters
        if (
            cp in (0x09, 0x0A, 0x0D)
            or (0x20 <= cp <= 0xD7FF)
            or (0xE000 <= cp <= 0xFFFD)
            or (0x10000 <= cp <= 0x10FFFF)
        ):
            out.append(ch)
    return "".join(out)


def _unescape_markdown_inline(text: str) -> str:
    return _MD_ESCAPED_PUNCT_RE.sub(r"\1", text)


def _w_ruby_xml(
    base_text: str,
    ruby_text: str,
    *,
    base_hps: int = 20,
    bold: bool = False,
    underline: bool = False,
) -> str:
    """Build native Microsoft Word OOXML `<w:ruby>` element."""
    ruby_hps = max(8, base_hps // 2)
    b_tag = "<w:b/>" if bold else ""
    rt_rpr = f"<w:rPr>{b_tag}<w:sz w:val=\"{ruby_hps}\"/><w:szCs w:val=\"{ruby_hps}\"/></w:rPr>"
    u_tag = '<w:u w:val="single"/>' if underline else ""
    base_sz = f'<w:sz w:val="{base_hps}"/><w:szCs w:val="{base_hps}"/>'
    base_rpr = f"<w:rPr>{b_tag}{base_sz}{u_tag}</w:rPr>"
    safe_base = xml_escape(_sanitize_xml_text(base_text))
    safe_ruby = xml_escape(_sanitize_xml_text(ruby_text))
    return (
        "<w:ruby>"
        "<w:rubyPr>"
        '<w:rubyAlign w:val="distributeSpace"/>'
        f'<w:hps w:val="{ruby_hps}"/>'
        f'<w:hpsRaise w:val="{base_hps}"/>'
        f'<w:hpsBaseText w:val="{base_hps}"/>'
        '<w:lid w:val="ja-JP"/>'
        "</w:rubyPr>"
        f'<w:rt><w:r>{rt_rpr}<w:t xml:space="preserve">{safe_ruby}</w:t></w:r></w:rt>'
        f'<w:rubyBase><w:r>{base_rpr}<w:t xml:space="preserve">{safe_base}</w:t></w:r></w:rubyBase>'
        "</w:ruby>"
    )


_UL_OPEN, _UL_CLOSE = "\ue000", "\ue001"
_UL_SPLIT_RE = re.compile(r"(\ue000.*?\ue001)", re.S)


def _w_runs_xml(
    text: str,
    *,
    style: Optional[str] = None,
    bold: bool = False,
    font_size_hps: Optional[int] = None,
    underline: bool = False,
) -> str:
    """Emit `<w:r>` and native `<w:ruby>` XML fragments for a paragraph string.

    `<u>…</u>` (Markdown/HTML) or the pipeline's underline marks become Word underlines,
    reproducing printed underlines such as 登記簿の抹消下線."""
    if not underline:
        marked = str(text or "").replace("<u>", _UL_OPEN).replace("</u>", _UL_CLOSE)
        if _UL_OPEN in marked:
            out: List[str] = []
            for seg in _UL_SPLIT_RE.split(marked):
                if not seg:
                    continue
                is_ul = seg.startswith(_UL_OPEN) and seg.endswith(_UL_CLOSE)
                body = seg[1:-1] if is_ul else seg
                body = body.replace(_UL_OPEN, "").replace(_UL_CLOSE, "")
                out.append(
                    _w_runs_xml(
                        body, style=style, bold=bold, font_size_hps=font_size_hps, underline=is_ul
                    )
                )
            return "".join(out)
        text = marked.replace(_UL_CLOSE, "")
    cleaned = _sanitize_xml_text(text)
    if not cleaned:
        return ""
    rpr_inner = ""
    if bold:
        rpr_inner += "<w:b/>"
    if font_size_hps is not None and font_size_hps > 0:
        rpr_inner += f'<w:sz w:val="{font_size_hps}"/><w:szCs w:val="{font_size_hps}"/>'
    if underline:  # CT_RPr element order: b, ..., sz, szCs, ..., u
        rpr_inner += '<w:u w:val="single"/>'
    rpr = f"<w:rPr>{rpr_inner}</w:rPr>" if rpr_inner else ""
    if "{" not in cleaned and "<ruby>" not in cleaned:
        return f'<w:r>{rpr}<w:t xml:space="preserve">{xml_escape(cleaned)}</w:t></w:r>'

    base_hps = (
        font_size_hps
        if font_size_hps is not None and font_size_hps > 0
        else (24 if style == "SectionHeading" else (18 if style == "PageHeading" else 20))
    )
    parts: List[str] = []
    pos = 0
    for m in _INLINE_RUBY_RE.finditer(cleaned):
        if m.start() > pos:
            seg = cleaned[pos : m.start()]
            parts.append(f'<w:r>{rpr}<w:t xml:space="preserve">{xml_escape(seg)}</w:t></w:r>')
        base_txt = m.group(1) or m.group(3) or m.group(5) or ""
        ruby_txt = m.group(2) or m.group(4) or m.group(6) or ""
        parts.append(
            _w_ruby_xml(base_txt, ruby_txt, base_hps=base_hps, bold=bold, underline=underline)
        )
        pos = m.end()
    if pos < len(cleaned):
        seg = cleaned[pos:]
        parts.append(f'<w:r>{rpr}<w:t xml:space="preserve">{xml_escape(seg)}</w:t></w:r>')
    return "".join(parts)


def _w_paragraph(
    text: str,
    *,
    style: Optional[str] = None,
    bold: bool = False,
    compact: bool = False,
    align: Optional[str] = None,
    font_size_hps: Optional[int] = None,
) -> str:
    ppr_inner = ""
    if style:
        ppr_inner += f'<w:pStyle w:val="{style}"/>'
    if align in ("left", "center", "right"):
        ppr_inner += f'<w:jc w:val="{align}"/>'
    if compact:
        ppr_inner += '<w:spacing w:before="0" w:after="20" w:line="240" w:lineRule="auto"/>'
    ppr = f"<w:pPr>{ppr_inner}</w:pPr>" if ppr_inner else ""
    runs_xml = _w_runs_xml(text, style=style, bold=bold, font_size_hps=font_size_hps)
    if not runs_xml:
        return f"<w:p>{ppr}</w:p>"
    return f"<w:p>{ppr}{runs_xml}</w:p>"


def _w_two_column_xml(left_lines: Sequence[str], right_lines: Sequence[str]) -> str:
    """Render a borderless 2-column layout table (left-aligned left cell, right-aligned right cell)."""
    half_w = _A4_CONTENT_WIDTH_TWIPS // 2
    left_xml = "".join(
        _w_paragraph(ln, compact=True, align="left") for ln in (left_lines or [""])
    )
    right_xml = "".join(
        _w_paragraph(ln, compact=True, align="right") for ln in (right_lines or [""])
    )
    return (
        "<w:tbl>"
        "<w:tblPr>"
        f'<w:tblW w:w="{half_w * 2}" w:type="dxa"/>'
        '<w:tblLayout w:type="fixed"/>'
        "<w:tblBorders>"
        '<w:top w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:bottom w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:insideH w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:insideV w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        "</w:tblBorders>"
        "</w:tblPr>"
        f'<w:tblGrid><w:gridCol w:w="{half_w}"/><w:gridCol w:w="{half_w}"/></w:tblGrid>'
        "<w:tr>"
        f'<w:tc><w:tcPr><w:tcW w:w="{half_w}" w:type="dxa"/><w:vAlign w:val="top"/></w:tcPr>{left_xml}</w:tc>'
        f'<w:tc><w:tcPr><w:tcW w:w="{half_w}" w:type="dxa"/><w:vAlign w:val="top"/></w:tcPr>{right_xml}</w:tc>'
        "</w:tr>"
        "</w:tbl>"
    )


def _w_page_break() -> str:
    return '<w:p><w:r><w:br w:type="page"/></w:r></w:p>'


@dataclass
class _ParsedCell:
    lines: List[str]
    rowspan: int
    colspan: int
    is_header: bool
    align: Optional[str] = None


class _HtmlTableGridParser(HTMLParser):
    """Parse HTML `<table>` preserving `rowspan`, `colspan`, `<th>`, alignment, and `<br>` lines."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: List[List[_ParsedCell]] = []
        self.col_widths: List[float] = []  # from <col style="width:N%"> (printed rule positions)
        self._in_row = False
        self._in_cell = False
        self._cell_is_header = False
        self._cell_rowspan = 1
        self._cell_colspan = 1
        self._cell_align: Optional[str] = None
        self._current_row: List[_ParsedCell] = []
        self._cell_lines: List[str] = []
        self._current_line_parts: List[str] = []

    @staticmethod
    def _parse_align(attr_map: Dict[str, Optional[str]]) -> Optional[str]:
        raw = (attr_map.get("data-align") or attr_map.get("align") or "").strip().lower()
        if raw in ("left", "center", "right"):
            return raw
        style = (attr_map.get("style") or "").lower()
        m = re.search(r"text-align\s*:\s*(left|center|right)", style)
        if m:
            return m.group(1)
        return None

    @staticmethod
    def _parse_span(raw: Optional[str]) -> int:
        if not raw:
            return 1
        try:
            return max(1, min(256, int(raw.strip())))
        except (TypeError, ValueError):
            return 1

    def _flush_cell_line(self) -> None:
        line = "".join(self._current_line_parts).strip()
        self._current_line_parts = []
        if line or self._cell_lines:
            self._cell_lines.append(line)

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t == "tr":
            self._in_row = True
            self._current_row = []
        elif t in ("td", "th") and self._in_row:
            attr_map = {k.lower(): v for k, v in attrs}
            self._in_cell = True
            self._cell_is_header = t == "th"
            self._cell_rowspan = self._parse_span(attr_map.get("rowspan"))
            self._cell_colspan = self._parse_span(attr_map.get("colspan"))
            self._cell_align = self._parse_align(attr_map)
            self._cell_lines = []
            self._current_line_parts = []
        elif t == "br" and self._in_cell:
            self._flush_cell_line()
        elif t == "u" and self._in_cell:
            self._current_line_parts.append(_UL_OPEN)
        elif t == "col":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            m = re.search(r"width\s*:\s*([0-9.]+)\s*%", attr_map.get("style", "")) or re.match(
                r"\s*([0-9.]+)\s*%", attr_map.get("width", "")
            )
            if m:
                try:
                    self.col_widths.append(max(0.0, float(m.group(1))))
                except ValueError:
                    pass

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "u" and self._in_cell:
            self._current_line_parts.append(_UL_CLOSE)
            return
        if t in ("td", "th") and self._in_cell:
            self._flush_cell_line()
            # Drop trailing empty lines while keeping intentional internal breaks
            while self._cell_lines and not self._cell_lines[-1]:
                self._cell_lines.pop()
            self._current_row.append(
                _ParsedCell(
                    lines=self._cell_lines if self._cell_lines else [""],
                    rowspan=self._cell_rowspan,
                    colspan=self._cell_colspan,
                    is_header=self._cell_is_header,
                    align=self._cell_align,
                )
            )
            self._in_cell = False
            self._cell_lines = []
            self._current_line_parts = []
        elif t == "tr" and self._in_row:
            if self._current_row:
                self.rows.append(self._current_row)
            self._in_row = False

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            # Normalize embedded newlines inside HTML source without collapsing intentional spaces
            cleaned = data.replace("\r\n", "\n").replace("\r", "\n")
            if "\n" in cleaned:
                parts = cleaned.split("\n")
                for idx, part in enumerate(parts):
                    if idx > 0:
                        self._flush_cell_line()
                    self._current_line_parts.append(part)
            else:
                self._current_line_parts.append(cleaned)


def html_table_to_ooxml(
    table_html: str, content_width: int = _A4_CONTENT_WIDTH_TWIPS, indent: int = 0
) -> str:
    """Convert an HTML table (with optional rowspan/colspan) into an OOXML `<w:tbl>` string,
    `content_width` wide and `indent` twips in from the left margin."""
    parser = _HtmlTableGridParser()
    try:
        parser.feed(table_html)
    except Exception:
        return ""
    if not parser.rows:
        return ""

    # Build a 2D logical grid resolving all rowspan & colspan placements cleanly.
    # Each entry in `slots[(r, c)]` is one of:
    #   ("start", colspan, has_vmerge, lines, is_header)
    #   ("vmerge_cont", colspan, True, [], is_header)
    #   ("covered", 0, False, [], False)  -- horizontal continuation covered by gridSpan
    slots: Dict[Tuple[int, int], Tuple[str, int, bool, List[str], bool, Optional[str]]] = {}
    num_rows = len(parser.rows)
    max_col = 0

    for r_idx, row in enumerate(parser.rows):
        c_idx = 0
        for cell in row:
            while (r_idx, c_idx) in slots:
                c_idx += 1

            # Clamp rowspan so it never exceeds actual rows (avoid dangling vMerge beyond table)
            rspan = min(cell.rowspan, max(1, num_rows - r_idx))
            cspan = cell.colspan
            has_vmerge = rspan > 1

            for dr in range(rspan):
                rr = r_idx + dr
                if dr == 0:
                    slots[(rr, c_idx)] = (
                        "start",
                        cspan,
                        has_vmerge,
                        cell.lines,
                        cell.is_header,
                        cell.align,
                    )
                else:
                    slots[(rr, c_idx)] = ("vmerge_cont", cspan, True, [], cell.is_header, None)
                for dc in range(1, cspan):
                    slots[(rr, c_idx + dc)] = ("covered", 0, False, [], False, None)

            max_col = max(max_col, c_idx + cspan)
            c_idx += cspan

    if max_col <= 0:
        return ""

    col_width = max(400, content_width // max_col)
    # Column widths in proportion to the printed rules when known (e.g. a registry's narrow
    # label column and wide content column), otherwise equal widths.
    widths = [col_width] * max_col
    if len(parser.col_widths) == max_col and sum(parser.col_widths) > 0:
        total = sum(parser.col_widths)
        widths = [max(300, int(round(content_width * w / total))) for w in parser.col_widths]
    grid_cols_xml = "".join(f'<w:gridCol w:w="{w}"/>' for w in widths)

    rows_xml: List[str] = []
    for r_idx in range(num_rows):
        cells_xml: List[str] = []
        c_idx = 0
        while c_idx < max_col:
            slot = slots.get((r_idx, c_idx))
            if slot is None:
                # Unfilled trailing slot in a ragged row
                cells_xml.append(
                    f'<w:tc><w:tcPr><w:tcW w:w="{widths[c_idx]}" w:type="dxa"/></w:tcPr>'
                    f"{_w_paragraph('', compact=True)}</w:tc>"
                )
                c_idx += 1
                continue

            kind, cspan, has_vmerge, lines, is_header, cell_align = slot
            if kind == "covered":
                c_idx += 1
                continue

            cell_w = sum(widths[c_idx : c_idx + max(1, cspan)])
            tcpr_parts = [f'<w:tcW w:w="{cell_w}" w:type="dxa"/>']
            if cspan > 1:
                tcpr_parts.append(f'<w:gridSpan w:val="{cspan}"/>')
            if kind == "start" and has_vmerge:
                tcpr_parts.append('<w:vMerge w:val="restart"/>')
            elif kind == "vmerge_cont":
                tcpr_parts.append("<w:vMerge/>")
            if is_header:
                tcpr_parts.append('<w:shd w:val="clear" w:color="auto" w:fill="F1F5F9"/>')
            tcpr_parts.append('<w:vAlign w:val="top"/>')
            tcpr = f"<w:tcPr>{''.join(tcpr_parts)}</w:tcPr>"

            if kind == "vmerge_cont":
                content_xml = _w_paragraph("", compact=True)
            else:
                content_xml = "".join(
                    _w_paragraph(ln, bold=is_header, compact=True, align=cell_align)
                    for ln in (lines or [""])
                )

            cells_xml.append(f"<w:tc>{tcpr}{content_xml}</w:tc>")
            c_idx += max(1, cspan)

        rows_xml.append(f"<w:tr>{''.join(cells_xml)}</w:tr>")

    return (
        "<w:tbl>"
        "<w:tblPr>"
        f'<w:tblW w:w="{sum(widths)}" w:type="dxa"/>'
        + (f'<w:tblInd w:w="{indent}" w:type="dxa"/>' if indent > 0 else "")
        # Printed ruled lines are reproduced as plain black single rules
        + "<w:tblBorders>"
        '<w:top w:val="single" w:sz="6" w:space="0" w:color="000000"/>'
        '<w:left w:val="single" w:sz="6" w:space="0" w:color="000000"/>'
        '<w:bottom w:val="single" w:sz="6" w:space="0" w:color="000000"/>'
        '<w:right w:val="single" w:sz="6" w:space="0" w:color="000000"/>'
        '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        "</w:tblBorders>"
        '<w:tblLayout w:type="fixed"/>'
        "<w:tblCellMar>"
        '<w:top w:w="60" w:type="dxa"/>'
        '<w:left w:w="100" w:type="dxa"/>'
        '<w:bottom w:w="60" w:type="dxa"/>'
        '<w:right w:w="100" w:type="dxa"/>'
        "</w:tblCellMar>"
        "</w:tblPr>"
        f"<w:tblGrid>{grid_cols_xml}</w:tblGrid>"
        + "".join(rows_xml)
        + "</w:tbl>"
    )


def _render_text_block_to_ooxml(
    text: str,
    *,
    table_tokens: Optional[Dict[str, str]] = None,
    markdown_source: bool = False,
    content_width: int = _A4_CONTENT_WIDTH_TWIPS,
) -> List[str]:
    """Render plain or token-annotated Markdown text into OOXML paragraphs and inline `<w:tbl>`."""
    parts: List[str] = []
    tokens = table_tokens or {}
    used_tokens: set[str] = set()

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    for raw_line in normalized.split("\n"):
        stripped = raw_line.strip()
        if stripped in tokens:
            tbl_xml = html_table_to_ooxml(tokens[stripped], content_width)
            if tbl_xml:
                parts.append(tbl_xml)
                parts.append(_w_paragraph("", compact=True))
            used_tokens.add(stripped)
            continue

        # Check if a token appears embedded inside a line
        matched_inline = None
        for tok in tokens:
            if tok in raw_line:
                matched_inline = tok
                break
        if matched_inline is not None:
            before, _, after = raw_line.partition(matched_inline)
            if before.strip():
                clean_b = _unescape_markdown_inline(before.strip()) if markdown_source else before.strip()
                parts.append(_w_paragraph(clean_b))
            tbl_xml = html_table_to_ooxml(tokens[matched_inline], content_width)
            if tbl_xml:
                parts.append(tbl_xml)
                parts.append(_w_paragraph("", compact=True))
            used_tokens.add(matched_inline)
            if after.strip():
                clean_a = _unescape_markdown_inline(after.strip()) if markdown_source else after.strip()
                parts.append(_w_paragraph(clean_a))
            continue

        if markdown_source and stripped.startswith("#"):
            heading_match = re.match(r"^(#{1,6})\s+(.*)$", stripped)
            if heading_match:
                heading_text = _unescape_markdown_inline(heading_match.group(2).strip())
                parts.append(_w_paragraph(heading_text, style="SectionHeading"))
                continue

        line_out = _unescape_markdown_inline(raw_line) if markdown_source else raw_line
        parts.append(_w_paragraph(line_out))

    # Append any table tokens that were not matched inline so no recognized table is ever lost
    for tok, tbl_html in tokens.items():
        if tok not in used_tokens:
            tbl_xml = html_table_to_ooxml(tbl_html, content_width)
            if tbl_xml:
                parts.append(tbl_xml)
                parts.append(_w_paragraph("", compact=True))

    return parts


def write_docx_document(
    output_path: str | Path,
    pages: Sequence[Dict[str, Any]],
    *,
    include_page_headers: bool = True,
    header_text: str = "",
    footer_text: str = "",
    include_page_numbers: bool = False,
    page_number_position: str = "footer",
    page_regions: Optional[Sequence[Dict[str, Sequence[Dict[str, Any]]]]] = None,
    fit_pages_to_source: bool = True,
) -> Path:
    """Write one or more OCR/extracted pages into a `.docx` file with Word page breaks.

    When `header_text`, `footer_text`, or `include_page_numbers` is set, native OOXML
    `word/header1.xml` and/or `word/footer1.xml` (with dynamic `PAGE` / `NUMPAGES`
    fields) are written so Word manages running headers, footers, and page numbers
    natively instead of injecting them into body paragraphs.

    Each element of `pages` may contain:
      - `text`: plain text string (or token-annotated structured text when `table_tokens` is set)
      - `label` (optional): page title / filename displayed when `len(pages) > 1`
      - `table_tokens` (optional): mapping `{placeholder_token: html_table_str}` for inline tables
      - `markdown_source` (optional): True when `text` came from `build_markdown_text_from_xml`
      - `table_htmls` (optional): fallback list of HTML table strings appended at the end of the page

    `page_regions` (one entry per page, from header/footer separation) reproduces each
    source page's own header/footer lines in its own Word section, at the printed
    position; pages whose source has none get an empty header/footer. When given, the
    document-wide `header_text` / `footer_text` / page-number field are not used.

    `fit_pages_to_source` (default on): each source page is kept on
    one Word page by setting its type smaller when its text would otherwise overflow, so
    Word page breaks occur only at the source's page boundaries.
    """
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    per_page = bool(
        page_regions
        and len(page_regions) == len(pages)
        and any(r.get("header") or r.get("footer") for r in page_regions)
    )
    if per_page:
        header_text, footer_text, include_page_numbers = "", "", False
    header_has_num = include_page_numbers and page_number_position == "header"
    footer_has_num = include_page_numbers and page_number_position != "header"
    has_header = bool(header_text.strip()) or header_has_num
    has_footer = bool(footer_text.strip()) or footer_has_num

    # Suppress inline synthetic page headings when native Word headers/footers/page numbers are used
    emit_inline_page_headers = include_page_headers and not (has_header or has_footer or per_page)

    # One Word section per source page reproduces its paper size / orientation / 縦書き
    geometries = [_section_geometry(pg) for pg in pages] or [_SectionGeometry()]
    per_page_sections = per_page or any(
        pg.get("page_size_pt") or pg.get("vertical") for pg in pages
    )

    # Per-page header/footer parts (deduplicated by content)
    region_parts: Dict[str, Tuple[str, str]] = {}  # xml -> (rid, part name)
    page_refs: List[str] = []
    if per_page:
        for p_idx, region in enumerate(page_regions or []):
            refs = ""
            geo_p = geometries[min(p_idx, len(geometries) - 1)]
            parts_xml = {}
            for kind, tag in (("header", "hdr"), ("footer", "ftr")):
                parts_xml[kind] = _build_page_region_xml(tag, list(region.get(kind) or []), geo_p.content_width)
            # one exact-pitch paragraph per printed header/footer row
            geo_p.reserve_header_footer(
                parts_xml["header"].count('w:lineRule="exact"'),
                parts_xml["footer"].count('w:lineRule="exact"'),
            )
            for kind, ref_tag in (("header", "headerReference"), ("footer", "footerReference")):
                xml = parts_xml[kind]
                if xml not in region_parts:
                    n = 1 + sum(1 for _r, part in region_parts.values() if part.startswith(kind))
                    region_parts[xml] = (f"rIdP{kind.capitalize()}{n}", f"{kind}{n}.xml")
                refs += f'<w:{ref_tag} w:type="default" r:id="{region_parts[xml][0]}"/>'
            page_refs.append(refs)
    legacy_refs = ""
    if has_header:
        legacy_refs += '<w:headerReference w:type="default" r:id="rIdHeader1"/>'
    if has_footer:
        legacy_refs += '<w:footerReference w:type="default" r:id="rIdFooter1"/>'

    def _refs_for(i: int) -> str:
        return page_refs[i] if per_page and i < len(page_refs) else legacy_refs

    body_parts: List[str] = []
    multi = len(pages) > 1
    page_scales: List[float] = []

    for idx, page in enumerate(pages):
        content_width = geometries[idx].content_width if idx < len(geometries) else _A4_CONTENT_WIDTH_TWIPS
        if idx > 0:
            if per_page_sections:
                # End the previous source page's section (starts a new Word page). The
                # paragraph carrying the break takes (almost) no height of its own.
                body_parts.append(
                    '<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="20" w:lineRule="exact"/>'
                    '<w:rPr><w:sz w:val="2"/><w:szCs w:val="2"/></w:rPr>'
                    f"<w:sectPr>{_refs_for(idx - 1)}{geometries[idx - 1].xml()}"
                    "</w:sectPr></w:pPr></w:p>"
                )
            else:
                body_parts.append(_w_page_break())
        page_start = len(body_parts)

        if multi and emit_inline_page_headers:
            label = str(page.get("label") or f"Page {idx + 1}")
            body_parts.append(_w_paragraph(label, style="PageHeading"))

        layout_elements = page.get("layout_elements")
        if isinstance(layout_elements, list) and layout_elements:
            for elem in layout_elements:
                if not isinstance(elem, dict):
                    continue
                etype = elem.get("type")
                if etype == "table":
                    tbl_w, tbl_ind = _table_placement(elem, geometries[min(idx, len(geometries) - 1)])
                    tbl_xml = html_table_to_ooxml(str(elem.get("html") or ""), tbl_w, tbl_ind)
                    if tbl_xml:
                        body_parts.append(tbl_xml)
                        body_parts.append(_w_paragraph("", compact=True))
                elif etype == "two_column":
                    left_lns = [str(s) for s in (elem.get("left_lines") or [])]
                    right_lns = [str(s) for s in (elem.get("right_lines") or [])]
                    body_parts.append(_w_two_column_xml(left_lns, right_lns))
                    body_parts.append(_w_paragraph("", compact=True))
                else:
                    txt = str(elem.get("text") or "")
                    align = elem.get("align")
                    hl = int(elem.get("heading_level") or 0)
                    if hl == 1:
                        body_parts.append(
                            _w_paragraph(
                                txt,
                                style="SectionHeading",
                                bold=True,
                                align=align,
                                font_size_hps=32,
                            )
                        )
                    elif hl == 2:
                        body_parts.append(
                            _w_paragraph(
                                txt,
                                style="SectionHeading",
                                bold=True,
                                align=align,
                                font_size_hps=26,
                            )
                        )
                    else:
                        body_parts.append(_w_paragraph(txt, align=align))
        else:
            text = str(page.get("text") or "")
            table_tokens = page.get("table_tokens")
            markdown_source = bool(page.get("markdown_source", False))

            body_parts.extend(
                _render_text_block_to_ooxml(
                    text,
                    table_tokens=table_tokens if isinstance(table_tokens, dict) else None,
                    markdown_source=markdown_source,
                    content_width=content_width,
                )
            )

            for table_html in page.get("table_htmls") or []:
                tbl_xml = html_table_to_ooxml(str(table_html), content_width)
                if tbl_xml:
                    body_parts.append(tbl_xml)
                    body_parts.append(_w_paragraph("", compact=True))

        if fit_pages_to_source:
            # A source page never spills onto a second Word page: if its text would not
            # fit, its type is set smaller (see docx_fit). Word page breaks then fall
            # only where the source's pages end.
            geo = geometries[idx] if idx < len(geometries) else _SectionGeometry()
            fragment = "".join(body_parts[page_start:])
            # Start from the source's own type size and line pitch when they were measured
            start = (geo.font_pt * 2.0 / 20.0) if geo.font_pt else 1.0
            ratio = geo.pitch_ratio if geo.pitch_ratio else docx_fit_LINE_PITCH
            fitted, scale = fit_page(
                fragment,
                line_len=geo.text_line_length,
                avail=geo.text_block_extent,
                start_scale=max(0.25, min(2.4, start)),
                pitch_ratio=max(1.15, min(2.5, ratio)),
            )
            page_scales.append(scale)
            body_parts[page_start:] = [fitted]

    if not body_parts:
        body_parts.append(_w_paragraph(""))

    sect_refs = _refs_for(len(pages) - 1) if pages else legacy_refs
    last_geometry = geometries[-1] if per_page_sections else _SectionGeometry()

    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<w:body>"
        + "".join(body_parts)
        + f"<w:sectPr>{sect_refs}{last_geometry.xml()}</w:sectPr>"
        "</w:body>"
        "</w:document>"
    )

    tmp_target = target.with_name(f".{target.name}.tmp")
    try:
        with zipfile.ZipFile(tmp_target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "[Content_Types].xml",
                _build_content_types_xml(
                    has_header=has_header,
                    has_footer=has_footer,
                    extra_parts=[part for _rid, part in region_parts.values()],
                ),
            )
            zf.writestr("_rels/.rels", _ROOT_RELS_XML)
            zf.writestr(
                "word/_rels/document.xml.rels",
                _build_document_rels_xml(
                    has_header=has_header,
                    has_footer=has_footer,
                    extra_parts=list(region_parts.values()),
                ),
            )
            zf.writestr("word/styles.xml", _STYLES_XML)
            if has_header:
                zf.writestr(
                    "word/header1.xml",
                    _build_header_footer_xml(
                        "hdr",
                        header_text,
                        include_page_numbers=header_has_num,
                        align="right",
                    ).encode("utf-8"),
                )
            if has_footer:
                zf.writestr(
                    "word/footer1.xml",
                    _build_header_footer_xml(
                        "ftr",
                        footer_text,
                        include_page_numbers=footer_has_num,
                        align="center",
                    ).encode("utf-8"),
                )
            for xml, (_rid, part) in region_parts.items():
                zf.writestr(f"word/{part}", xml.encode("utf-8"))
            zf.writestr("word/document.xml", document_xml.encode("utf-8"))
        tmp_target.replace(target)
    except Exception:
        try:
            if tmp_target.exists():
                tmp_target.unlink()
        except OSError:
            pass
        raise

    return target
