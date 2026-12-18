"""Header, footer, and page-number detection and body separation for multi-page documents.

Combines two complementary signals:
1. Upstream NDLOCR-Lite DEIMv2 layout categories in `page_xml`:
   - `TYPE="柱"` (running header / pillar)
   - `TYPE="ノンブル"` (page number / folio)
2. Geometric margin & cross-page repetition analysis (for both OCR'd and embedded-text PDFs):
   - Standalone page-number patterns in top/bottom 12% page margins (e.g. `1`, `- 3 -`, `2 / 10`, `P.4`, `3頁`)
   - Repeating running header/footer strings appearing across >= 50% of pages (at least 2 pages)

Table blocks (`<BLOCK TYPE="表組">`) are never stripped so tabular data stays intact.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import math
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
import xml.etree.ElementTree as ET

from .ruby_processor import ruby_markdown_to_plain_text, strip_ruby_markup


_TOP_MARGIN_RATIO = 0.12
_BOTTOM_MARGIN_RATIO = 0.88

_PAGE_NUMBER_PATTERNS = [
    # Plain or decorated page numbers: "1", "- 3 -", "― 12 ―", "・4・"
    re.compile(r"^\s*[-–—―‐・·•~〜]?\s*\d{1,4}\s*[-–—―‐・·•~〜]?\s*$"),
    # Fraction page numbers: "1/5", "3 / 12", "(2/10)"
    re.compile(r"^\s*[\(\[（]?\s*\d{1,4}\s*/\s*\d{1,4}\s*[\)\]）]?\s*$"),
    # Prefixed / suffixed page numbers: "Page 2", "P. 3", "p.3/10", "第3頁", "3ページ"
    re.compile(
        r"^\s*(?:p\.?|page|pg\.?|第)\s*\d{1,4}(?:\s*(?:/|of)\s*\d{1,4})?\s*(?:ページ|頁)?\s*$",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*\d{1,4}\s*(?:ページ|頁)\s*$"),
]

# Trailing or parenthesized page number attached to a running header/footer line
_EMBEDDED_PAGE_NUM_RE = re.compile(
    r"(?:\s*[-–—―|｜]?\s*(?:p\.?|page)?\s*\d{1,4}\s*/\s*\d{1,4}\s*$"
    r"|\s+[-–—―]\s*\d{1,4}\s*[-–—―]?\s*$"
    r"|\s*\(\s*\d{1,4}\s*(?:/\s*\d{1,4})?\s*\)\s*$)",
    re.IGNORECASE,
)

_DIGITS_RE = re.compile(r"\d+")
_WS_RE = re.compile(r"\s+")


def is_page_number_text(text: str) -> bool:
    s = str(text or "").strip()
    if not s or len(s) > 24:
        return False
    return any(pat.match(s) for pat in _PAGE_NUMBER_PATTERNS)


def _normalize_for_repetition(text: str) -> str:
    s = _WS_RE.sub(" ", str(text or "").strip())
    s = _DIGITS_RE.sub("#", s)
    return s


def _strip_embedded_page_number(text: str) -> Tuple[str, bool]:
    s = str(text or "").strip()
    cleaned = _EMBEDDED_PAGE_NUM_RE.sub("", s).strip(" -–—―|｜/・")
    if cleaned != s and cleaned:
        return cleaned, True
    return s, False


@dataclass
class HeaderFooterAnalysis:
    header_text: str = ""
    footer_text: str = ""
    has_page_numbers: bool = False
    page_number_position: str = "footer"  # "footer" | "header"
    cleaned_page_results: List[Dict[str, Any]] = field(default_factory=list)
    removed_line_count: int = 0


def _collect_line_entries(page_result: Dict[str, Any]) -> Tuple[Optional[ET.Element], List[Dict[str, Any]]]:
    """Extract positioned line records from `page_xml` (or fallback `json_lines`)."""
    img_h = max(float(page_result.get("img_height") or 0), 1.0)
    page_xml = str(page_result.get("page_xml") or "").strip()
    root: Optional[ET.Element] = None
    entries: List[Dict[str, Any]] = []

    if page_xml:
        try:
            root = ET.fromstring(page_xml)
        except ET.ParseError:
            root = None

    if root is not None:
        if root.get("HEIGHT"):
            try:
                img_h = max(float(root.get("HEIGHT") or img_h), 1.0)
            except ValueError:
                pass
        # Map every <LINE> to whether it resides inside a table <BLOCK TYPE="表組">
        table_lines: Set[int] = set()
        for blk in root.findall(".//BLOCK"):
            btype = str(blk.get("TYPE") or "")
            if btype in ("表組", "表"):
                for ln in blk.findall(".//LINE"):
                    table_lines.add(id(ln))

        for idx, elem in enumerate(root.findall(".//LINE")):
            txt = str(elem.get("STRING") or "").strip()
            if not txt:
                continue
            in_table = id(elem) in table_lines
            try:
                y = float(elem.get("Y") or 0)
                h = float(elem.get("HEIGHT") or 0)
            except ValueError:
                y, h = 0.0, 0.0
            y_center_ratio = (y + h * 0.5) / img_h
            entries.append(
                {
                    "index": idx,
                    "elem": elem,
                    "text": txt,
                    "type": str(elem.get("TYPE") or ""),
                    "y_ratio": y_center_ratio,
                    "in_table": in_table,
                }
            )
        return root, entries

    # Fallback: use json_lines when page_xml is absent
    for idx, line in enumerate(page_result.get("json_lines") or []):
        txt = str(line.get("text") or "").strip()
        if not txt:
            continue
        bbox = line.get("boundingBox") or []
        ys = [float(pt[1]) for pt in bbox if isinstance(pt, (list, tuple)) and len(pt) >= 2]
        y_ratio = ((min(ys) + max(ys)) * 0.5 / img_h) if ys else 0.5
        entries.append(
            {
                "index": idx,
                "elem": None,
                "text": txt,
                "type": "",
                "y_ratio": y_ratio,
                "in_table": False,
            }
        )
    return None, entries


def _remove_xml_elements(root: ET.Element, target_ids: Set[int]) -> None:
    for parent in list(root.iter()):
        for child in list(parent):
            if id(child) in target_ids:
                parent.remove(child)
    # Remove empty TEXTBLOCK wrappers left behind after stripping header/footer lines
    for parent in list(root.iter()):
        for child in list(parent):
            if str(child.tag).upper() == "TEXTBLOCK" and not list(child.findall(".//LINE")):
                parent.remove(child)


def _pick_running_text(candidates: Counter[str]) -> str:
    """The document-wide header/footer text, never a bare folio.

    One page's folio (`8/82`) is not a running header/footer: the DOCX footer adds its
    own `PAGE / NUMPAGES` field, so reproducing it on every page would print
    `8/82   12 / 161` (an invented page number) under each page.
    """
    for text, _count in candidates.most_common():
        if is_page_number_text(text) or not _DIGITS_RE.sub("", text).strip(" /-–—―|｜・"):
            continue
        return text
    return ""


def extract_headers_footers(
    page_results: Sequence[Dict[str, Any]],
) -> HeaderFooterAnalysis:
    """Detect headers, footers, and page numbers across pages and return cleaned page copies."""
    if not page_results:
        return HeaderFooterAnalysis()

    num_pages = len(page_results)
    parsed_pages: List[Tuple[Optional[ET.Element], List[Dict[str, Any]]]] = [
        _collect_line_entries(pr) for pr in page_results
    ]

    # Count normalized top-margin and bottom-margin texts across distinct pages
    top_page_counts: Counter[str] = Counter()
    bottom_page_counts: Counter[str] = Counter()
    for _, entries in parsed_pages:
        seen_top: Set[str] = set()
        seen_bottom: Set[str] = set()
        for entry in entries:
            if entry["in_table"]:
                continue
            norm = _normalize_for_repetition(entry["text"])
            if not norm or is_page_number_text(entry["text"]):
                continue
            if entry["y_ratio"] <= _TOP_MARGIN_RATIO:
                seen_top.add(norm)
            elif entry["y_ratio"] >= _BOTTOM_MARGIN_RATIO:
                seen_bottom.add(norm)
        for norm in seen_top:
            top_page_counts[norm] += 1
        for norm in seen_bottom:
            bottom_page_counts[norm] += 1

    min_repeat = max(2, math.ceil(num_pages * 0.5)) if num_pages >= 2 else num_pages + 1
    repeated_top = {k for k, v in top_page_counts.items() if v >= min_repeat}
    repeated_bottom = {k for k, v in bottom_page_counts.items() if v >= min_repeat}

    header_candidates: Counter[str] = Counter()
    footer_candidates: Counter[str] = Counter()
    page_num_positions: Counter[str] = Counter()
    has_page_numbers = False
    removed_total = 0
    cleaned_pages: List[Dict[str, Any]] = []

    for pr, (root, entries) in zip(page_results, parsed_pages):
        removed_elem_ids: Set[int] = set()
        removed_texts_order: List[str] = []

        for entry in entries:
            if entry["in_table"]:
                continue
            txt = entry["text"]
            ltype = entry["type"]
            y_ratio = entry["y_ratio"]
            norm = _normalize_for_repetition(txt)

            role: Optional[str] = None
            if is_page_number_text(txt) and (
                ltype in ("柱", "ノンブル")
                or y_ratio <= _TOP_MARGIN_RATIO
                or y_ratio >= _BOTTOM_MARGIN_RATIO
            ):
                # DEIMv2 sometimes labels a folio such as `8/82` as `柱` (running head);
                # it is still a page number, never the document's header/footer text.
                role = "page_number"
            elif ltype == "柱":
                role = "footer" if y_ratio >= 0.5 else "header"
            elif ltype == "ノンブル":
                role = "page_number"
            elif (y_ratio <= _TOP_MARGIN_RATIO or y_ratio >= _BOTTOM_MARGIN_RATIO) and is_page_number_text(txt):
                role = "page_number"
            elif y_ratio <= _TOP_MARGIN_RATIO and norm in repeated_top:
                role = "header"
            elif y_ratio >= _BOTTOM_MARGIN_RATIO and norm in repeated_bottom:
                role = "footer"

            if role is None:
                continue

            if entry["elem"] is not None:
                removed_elem_ids.add(id(entry["elem"]))
            removed_texts_order.append(txt)
            removed_total += 1

            if role == "page_number":
                has_page_numbers = True
                pos = "header" if y_ratio <= 0.5 else "footer"
                page_num_positions[pos] += 1
            elif role == "header":
                base_hdr, had_num = _strip_embedded_page_number(strip_ruby_markup(txt))
                if base_hdr:
                    header_candidates[base_hdr] += 1
                if had_num:
                    has_page_numbers = True
                    page_num_positions["header"] += 1
            elif role == "footer":
                base_ftr, had_num = _strip_embedded_page_number(strip_ruby_markup(txt))
                if base_ftr:
                    footer_candidates[base_ftr] += 1
                if had_num:
                    has_page_numbers = True
                    page_num_positions["footer"] += 1

        new_pr = dict(pr)
        if removed_texts_order:
            if root is not None and removed_elem_ids:
                _remove_xml_elements(root, removed_elem_ids)
                new_pr["page_xml"] = ET.tostring(root, encoding="unicode")
                remaining_lines = [
                    str(el.get("STRING") or "").strip()
                    for el in root.findall(".//LINE")
                    if str(el.get("STRING") or "").strip()
                ]
                new_pr["markdown_text"] = "\n".join(remaining_lines)
                new_pr["text"] = "\n".join(
                    ruby_markdown_to_plain_text(ln) for ln in remaining_lines
                )
            else:
                # Filter removed lines from plain text in order
                to_drop = Counter(removed_texts_order)
                kept_lines: List[str] = []
                for ln in str(pr.get("text") or "").split("\n"):
                    key = ln.strip()
                    if key and to_drop.get(key, 0) > 0:
                        to_drop[key] -= 1
                        continue
                    kept_lines.append(ln)
                new_pr["text"] = "\n".join(kept_lines).strip()

            # Keep structured digital-PDF layout_elements & layout_markdown in sync
            if isinstance(new_pr.get("layout_elements"), list):
                drop_set = Counter(t.strip() for t in removed_texts_order if t.strip())
                filtered_elems: List[Dict[str, Any]] = []
                for el in new_pr["layout_elements"]:
                    if el.get("type") == "paragraph":
                        et = str(el.get("text") or "").strip()
                        if et and drop_set.get(et, 0) > 0:
                            drop_set[et] -= 1
                            continue
                    filtered_elems.append(el)
                new_pr["layout_elements"] = filtered_elems
            if new_pr.get("layout_markdown"):
                drop_md = Counter(t.strip() for t in removed_texts_order if t.strip())
                kept_md_lines: List[str] = []
                for ln in str(new_pr["layout_markdown"]).split("\n"):
                    plain_ln = re.sub(r"<[^>]+>", "", ln).strip().lstrip("# ").strip()
                    if plain_ln and drop_md.get(plain_ln, 0) > 0:
                        drop_md[plain_ln] -= 1
                        continue
                    kept_md_lines.append(ln)
                new_pr["layout_markdown"] = "\n".join(kept_md_lines).strip()
        cleaned_pages.append(new_pr)

    header_text = _pick_running_text(header_candidates)
    footer_text = _pick_running_text(footer_candidates)
    page_num_pos = (
        page_num_positions.most_common(1)[0][0] if page_num_positions else "footer"
    )

    return HeaderFooterAnalysis(
        header_text=header_text,
        footer_text=footer_text,
        has_page_numbers=has_page_numbers,
        page_number_position=page_num_pos,
        cleaned_page_results=cleaned_pages,
        removed_line_count=removed_total,
    )


def build_markdown_frontmatter(
    *,
    header_text: str = "",
    footer_text: str = "",
    has_page_numbers: bool = False,
) -> str:
    """Build clean YAML frontmatter when headers/footers/page numbers were extracted."""
    lines: List[str] = []
    if header_text:
        escaped = header_text.replace('"', '\\"')
        lines.append(f'header: "{escaped}"')
    if footer_text:
        escaped = footer_text.replace('"', '\\"')
        lines.append(f'footer: "{escaped}"')
    if has_page_numbers:
        lines.append("page_numbers: true")
    if not lines:
        return ""
    return "---\n" + "\n".join(lines) + "\n---\n\n"
