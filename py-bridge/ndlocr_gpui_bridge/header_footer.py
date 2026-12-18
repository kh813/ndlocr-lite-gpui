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


_LOOSE_KEEP_RE = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\u30fc\u3400-\u4dbf\u4e00-\u9fff]")


def _loose_repetition_key(text: str) -> str:
    """Kana/kanji-only key, so OCR variants of one running footer
    (`整理番号ア123456 *下線…` / `整理番号,ア12・3456□※下線…  17/8`) compare equal."""
    key = "".join(_LOOSE_KEEP_RE.findall(str(text or "")))
    return key if len(key) >= 6 else ""


def _is_latin_junk(text: str) -> bool:
    chars = [c for c in str(text or "") if not c.isspace()]
    return (
        len(chars) >= 4
        and all(c.isascii() for c in chars)
        and sum(1 for c in chars if c.isalpha()) >= 3
    )


def _matches_running_key(text: str, keys: Set[str]) -> bool:
    """Same running header/footer despite a few misread kanji (`下線`→`下黒`, `抹消`→`採消`)."""
    key = _loose_repetition_key(text)
    if not key or not keys:
        return False
    if key in keys:
        return True
    from difflib import SequenceMatcher

    return any(SequenceMatcher(None, key, k).ratio() >= 0.8 for k in keys)


_TRAILING_FOLIO_RE = re.compile(r"^(.*\S)\s{2,}(\S(?:.*\S)?)$")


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
    # Per source page: the header / footer lines exactly as printed on that page
    # (`{"header": [{"text", "x_ratio", "y_ratio"}], "footer": [...]}`), so outputs can
    # reproduce them on that page only, at the same position, and nowhere else.
    page_regions: List[Dict[str, List[Dict[str, Any]]]] = field(default_factory=list)


def _collect_line_entries(page_result: Dict[str, Any]) -> Tuple[Optional[ET.Element], List[Dict[str, Any]]]:
    """Extract positioned line records from `page_xml` (or fallback `json_lines`)."""
    img_h = max(float(page_result.get("img_height") or 0), 1.0)
    img_w = max(float(page_result.get("img_width") or 0), 1.0)
    page_xml = str(page_result.get("page_xml") or "").strip()
    root: Optional[ET.Element] = None
    entries: List[Dict[str, Any]] = []

    if page_xml:
        try:
            root = ET.fromstring(page_xml)
        except ET.ParseError:
            root = None

    if root is not None:
        page_el = root if str(root.tag).upper() == "PAGE" else root.find(".//PAGE")
        for el in (root, page_el):
            if el is None:
                continue
            try:
                if el.get("HEIGHT"):
                    img_h = max(float(el.get("HEIGHT") or img_h), 1.0)
                if el.get("WIDTH"):
                    img_w = max(float(el.get("WIDTH") or img_w), 1.0)
            except ValueError:
                pass
        if img_w <= 1.0:
            img_w = max(
                [
                    float(ln.get("X") or 0) + float(ln.get("WIDTH") or 0)
                    for ln in root.findall(".//LINE")
                ]
                or [1.0]
            )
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
                x = float(elem.get("X") or 0)
                w = float(elem.get("WIDTH") or 0)
            except ValueError:
                y, h, x, w = 0.0, 0.0, 0.0, 0.0
            y_center_ratio = (y + h * 0.5) / img_h
            entries.append(
                {
                    "index": idx,
                    "elem": elem,
                    "text": txt,
                    "type": str(elem.get("TYPE") or ""),
                    "y_ratio": y_center_ratio,
                    "x_ratio": min(max((x + w * 0.5) / img_w, 0.0), 1.0),
                    "x0_ratio": min(max(x / img_w, 0.0), 1.0),
                    "x1_ratio": min(max((x + w) / img_w, 0.0), 1.0),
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
        xs = [float(pt[0]) for pt in bbox if isinstance(pt, (list, tuple)) and len(pt) >= 2]
        y_ratio = ((min(ys) + max(ys)) * 0.5 / img_h) if ys else 0.5
        x_ratio = ((min(xs) + max(xs)) * 0.5 / img_w) if xs and img_w > 1.0 else 0.5
        entries.append(
            {
                "index": idx,
                "elem": None,
                "text": txt,
                "type": "",
                "y_ratio": y_ratio,
                "x_ratio": min(max(x_ratio, 0.0), 1.0),
                "x0_ratio": min(max((min(xs) / img_w) if xs and img_w > 1.0 else 0.0, 0.0), 1.0),
                "x1_ratio": min(max((max(xs) / img_w) if xs and img_w > 1.0 else 1.0, 0.0), 1.0),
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
    top_loose_counts: Counter[str] = Counter()
    bottom_loose_counts: Counter[str] = Counter()
    for _, entries in parsed_pages:
        seen_top: Set[str] = set()
        seen_bottom: Set[str] = set()
        seen_top_loose: Set[str] = set()
        seen_bottom_loose: Set[str] = set()
        for entry in entries:
            if entry["in_table"]:
                continue
            norm = _normalize_for_repetition(entry["text"])
            if not norm or is_page_number_text(entry["text"]):
                continue
            loose = _loose_repetition_key(entry["text"])
            if entry["y_ratio"] <= _TOP_MARGIN_RATIO:
                seen_top.add(norm)
                if loose:
                    seen_top_loose.add(loose)
            elif entry["y_ratio"] >= _BOTTOM_MARGIN_RATIO:
                seen_bottom.add(norm)
                if loose:
                    seen_bottom_loose.add(loose)
        for norm in seen_top:
            top_page_counts[norm] += 1
        for norm in seen_bottom:
            bottom_page_counts[norm] += 1
        for loose in seen_top_loose:
            top_loose_counts[loose] += 1
        for loose in seen_bottom_loose:
            bottom_loose_counts[loose] += 1

    min_repeat = max(2, math.ceil(num_pages * 0.5)) if num_pages >= 2 else num_pages + 1
    repeated_top = {k for k, v in top_page_counts.items() if v >= min_repeat}
    repeated_bottom = {k for k, v in bottom_page_counts.items() if v >= min_repeat}
    repeated_top_loose = {k for k, v in top_loose_counts.items() if v >= min_repeat}
    repeated_bottom_loose = {k for k, v in bottom_loose_counts.items() if v >= min_repeat}

    header_candidates: Counter[str] = Counter()
    footer_candidates: Counter[str] = Counter()
    page_num_positions: Counter[str] = Counter()
    has_page_numbers = False
    removed_total = 0
    cleaned_pages: List[Dict[str, Any]] = []
    page_regions: List[Dict[str, List[Dict[str, Any]]]] = []

    for pr, (root, entries) in zip(page_results, parsed_pages):
        removed_elem_ids: Set[int] = set()
        removed_texts_order: List[str] = []
        region: Dict[str, List[Dict[str, Any]]] = {"header": [], "footer": []}
        page_regions.append(region)

        for entry in entries:
            if entry["in_table"]:
                continue
            txt = entry["text"]
            ltype = entry["type"]
            y_ratio = entry["y_ratio"]
            norm = _normalize_for_repetition(txt)

            role: Optional[str] = None
            if ltype == "ノンブル" and not is_page_number_text(txt) and _is_latin_junk(txt):
                # A "folio" that is not a page number but Latin gibberish: what the OCR
                # read from the paper's ground pattern. Not printed text: drop it.
                role = "junk"
            elif is_page_number_text(txt) and (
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
            elif y_ratio <= _TOP_MARGIN_RATIO and (
                norm in repeated_top or _matches_running_key(txt, repeated_top_loose)
            ):
                role = "header"
            elif y_ratio >= _BOTTOM_MARGIN_RATIO and (
                norm in repeated_bottom or _matches_running_key(txt, repeated_bottom_loose)
            ):
                role = "footer"

            if role is None:
                continue

            if entry["elem"] is not None:
                removed_elem_ids.add(id(entry["elem"]))
            removed_texts_order.append(txt)
            removed_total += 1
            if role == "junk":
                continue
            if role == "header":
                slot = "header"
            elif role == "footer":
                slot = "footer"
            else:
                slot = "header" if y_ratio <= 0.5 else "footer"
            plain = ruby_markdown_to_plain_text(txt).strip() or txt
            x0r = float(entry.get("x0_ratio", 0.0))
            x1r = float(entry.get("x1_ratio", 1.0))
            item = {
                "text": plain,
                "x_ratio": float(entry.get("x_ratio", 0.5)),
                "x0_ratio": x0r,
                "x1_ratio": x1r,
                "y_ratio": float(y_ratio),
            }
            m = _TRAILING_FOLIO_RE.match(plain) if role in ("header", "footer") else None
            if m and is_page_number_text(m.group(2)) and x1r - x0r > 0.3:
                # One OCR line holding the left running text and the right-hand folio
                # (`整理番号…示す。  17/82`): keep them at their printed sides.
                region[slot].append({**item, "text": m.group(1), "x_ratio": (x0r + x1r) / 2})
                region[slot].append(
                    {**item, "text": m.group(2), "x0_ratio": max(x0r, x1r - 0.06), "x_ratio": x1r - 0.03}
                )
            else:
                region[slot].append(item)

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
                        from .underline import strip_underline_marks

                        et = strip_underline_marks(str(el.get("text") or "")).strip()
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
        page_regions=page_regions,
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


def wrap_markdown_page_with_regions(
    md_body: str, region: Optional[Dict[str, Sequence[Dict[str, Any]]]]
) -> str:
    """Keep one source page's own header/footer text in Markdown as invisible comments
    (`<!-- header: … -->` before, `<!-- footer: … -->` after the page body), exactly as
    printed on that page and only when that page has them."""
    if not region:
        return md_body

    def _comments(kind: str) -> List[str]:
        out: List[str] = []
        for ln in sorted(
            region.get(kind) or [], key=lambda d: (float(d.get("y_ratio", 0)), float(d.get("x_ratio", 0)))
        ):
            text = str(ln.get("text") or "").strip().replace("--", "‐‐")
            if text:
                out.append(f"<!-- {kind}: {text} -->")
        return out

    top, bottom = _comments("header"), _comments("footer")
    parts = (["\n".join(top)] if top else []) + [md_body] + (["\n".join(bottom)] if bottom else [])
    return "\n\n".join(p for p in parts if p)
