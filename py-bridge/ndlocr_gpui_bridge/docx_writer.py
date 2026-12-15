"""Zero-dependency OOXML Word (.docx) exporter for NDLOCR-Lite Alt.

Generates standards-compliant `.docx` documents using only Python's standard
library (`zipfile` + `xml`), inserting real Word page breaks (`<w:br w:type="page"/>`)
between pages so multi-page PDFs and multi-image batches open cleanly in
Microsoft Word, Apple Pages, LibreOffice Writer, and Google Docs.
"""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from xml.sax.saxutils import escape as xml_escape
import zipfile


_CONTENT_TYPES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
  <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
</Types>
"""

_ROOT_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>
"""

_DOCUMENT_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>
"""

_STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:docDefaults>
    <w:rPrDefault>
      <w:rPr>
        <w:rFonts w:ascii="Yu Gothic" w:hAnsi="Yu Gothic" w:eastAsia="Yu Gothic" w:cs="Yu Gothic"/>
        <w:sz w:val="21"/>
        <w:szCs w:val="21"/>
      </w:rPr>
    </w:rPrDefault>
    <w:pPrDefault>
      <w:pPr>
        <w:spacing w:after="100" w:line="276" w:lineRule="auto"/>
      </w:pPr>
    </w:pPrDefault>
  </w:docDefaults>
  <w:style w:type="paragraph" w:default="1" w:styleId="Normal">
    <w:name w:val="Normal"/>
  </w:style>
  <w:style w:type="paragraph" w:styleId="PageHeading">
    <w:name w:val="PageHeading"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:spacing w:before="0" w:after="160"/>
      <w:pBdr>
        <w:bottom w:val="single" w:sz="4" w:space="4" w:color="CBD5E1"/>
      </w:pBdr>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:color w:val="475569"/>
      <w:sz w:val="18"/>
    </w:rPr>
  </w:style>
</w:styles>
"""


def _sanitize_xml_text(text: str) -> str:
    """Remove XML 1.0 illegal control characters while keeping tabs/newlines."""
    out: List[str] = []
    for ch in text:
        cp = ord(ch)
        if cp in (0x09, 0x0A, 0x0D) or (0x20 <= cp <= 0xD7FF) or (0xE000 <= cp <= 0xFFFD) or (0x10000 <= cp <= 0x10FFFF):
            out.append(ch)
    return "".join(out)


def _w_paragraph(text: str, *, style: Optional[str] = None) -> str:
    safe = xml_escape(_sanitize_xml_text(text))
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    if not safe:
        return f"<w:p>{ppr}</w:p>"
    return f'<w:p>{ppr}<w:r><w:t xml:space="preserve">{safe}</w:t></w:r></w:p>'


def _w_page_break() -> str:
    return '<w:p><w:r><w:br w:type="page"/></w:r></w:p>'


class _SimpleHtmlTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.rows: List[List[str]] = []
        self._in_row = False
        self._in_cell = False
        self._current_row: List[str] = []
        self._cell_parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        t = tag.lower()
        if t == "tr":
            self._in_row = True
            self._current_row = []
        elif t in ("td", "th") and self._in_row:
            self._in_cell = True
            self._cell_parts = []
        elif t == "br" and self._in_cell:
            self._cell_parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            self._current_row.append("".join(self._cell_parts).strip())
            self._in_cell = False
            self._cell_parts = []
        elif t == "tr" and self._in_row:
            if self._current_row:
                self.rows.append(self._current_row)
            self._in_row = False

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cell_parts.append(data)


def _w_table_from_html(table_html: str) -> str:
    parser = _SimpleHtmlTableParser()
    try:
        parser.feed(table_html)
    except Exception:
        return ""
    if not parser.rows:
        return ""

    max_cols = max(len(r) for r in parser.rows)
    if max_cols <= 0:
        return ""

    rows_xml: List[str] = []
    for row in parser.rows:
        padded = list(row) + [""] * (max_cols - len(row))
        cells_xml = "".join(
            f"<w:tc><w:tcPr><w:tcW w:w=\"0\" w:type=\"auto\"/></w:tcPr>{_w_paragraph(cell)}</w:tc>"
            for cell in padded
        )
        rows_xml.append(f"<w:tr>{cells_xml}</w:tr>")

    return (
        "<w:tbl>"
        "<w:tblPr>"
        "<w:tblBorders>"
        '<w:top w:val="single" w:sz="4" w:space="0" w:color="94A3B8"/>'
        '<w:left w:val="single" w:sz="4" w:space="0" w:color="94A3B8"/>'
        '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="94A3B8"/>'
        '<w:right w:val="single" w:sz="4" w:space="0" w:color="94A3B8"/>'
        '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
        '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
        "</w:tblBorders>"
        "</w:tblPr>"
        + "".join(rows_xml)
        + "</w:tbl>"
    )


def write_docx_document(
    output_path: str | Path,
    pages: Sequence[Dict[str, Any]],
    *,
    include_page_headers: bool = True,
) -> Path:
    """Write one or more OCR/extracted pages into a `.docx` file with Word page breaks.

    Each element of `pages` should contain:
      - `text`: plain text string
      - `label` (optional): page title / filename displayed when `len(pages) > 1`
      - `table_htmls` (optional): list of HTML table strings to render as native Word tables
    """
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    body_parts: List[str] = []
    multi = len(pages) > 1

    for idx, page in enumerate(pages):
        if idx > 0:
            body_parts.append(_w_page_break())

        if multi and include_page_headers:
            label = str(page.get("label") or f"Page {idx + 1}")
            body_parts.append(_w_paragraph(label, style="PageHeading"))

        text = str(page.get("text") or "").replace("\r\n", "\n").replace("\r", "\n")
        lines = text.split("\n")
        for line in lines:
            body_parts.append(_w_paragraph(line))

        for table_html in page.get("table_htmls") or []:
            tbl_xml = _w_table_from_html(str(table_html))
            if tbl_xml:
                body_parts.append(tbl_xml)
                body_parts.append(_w_paragraph(""))

    if not body_parts:
        body_parts.append(_w_paragraph(""))

    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        + "".join(body_parts)
        + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/></w:sectPr>'
        "</w:body>"
        "</w:document>"
    )

    tmp_target = target.with_name(f".{target.name}.tmp")
    try:
        with zipfile.ZipFile(tmp_target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", _CONTENT_TYPES_XML)
            zf.writestr("_rels/.rels", _ROOT_RELS_XML)
            zf.writestr("word/_rels/document.xml.rels", _DOCUMENT_RELS_XML)
            zf.writestr("word/styles.xml", _STYLES_XML)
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
