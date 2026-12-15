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


def _extract_embedded_text_blocks(
    textpage: Any, page_width_pt: float, page_height_pt: float
) -> Tuple[str, List[TextBlock]]:
    """Extract normalized page text and top-down coordinate TextBlocks from a PdfTextPage."""
    raw_full = ""
    try:
        raw_full = textpage.get_text_bounded() or ""
    except Exception:
        raw_full = ""
    full_text = _clean_text(raw_full)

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
        x0 = max(0.0, min(float(left), page_width_pt))
        x1 = max(x0, min(float(right), page_width_pt))
        # Convert PDF bottom-up Y to top-down Y
        y0 = max(0.0, min(page_height_pt - float(top), page_height_pt))
        y1 = max(y0, min(page_height_pt - float(bottom), page_height_pt))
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


def sort_blocks_reading_order(blocks: Sequence[TextBlock]) -> List[TextBlock]:
    """Sort text blocks in natural reading order (top-to-bottom bands, then left-to-right)."""
    if len(blocks) <= 1:
        return list(blocks)
    # Use a vertical tolerance derived from median block height so items on the same visual line stay ordered left-to-right.
    heights = sorted(max(b.y1 - b.y0, 4.0) for b in blocks)
    median_h = heights[len(heights) // 2]
    row_tol = max(4.0, median_h * 0.45)

    ordered = sorted(blocks, key=lambda b: (b.y0, b.x0))
    rows: List[List[TextBlock]] = []
    for blk in ordered:
        if rows and abs(blk.y0 - rows[-1][0].y0) <= row_tol:
            rows[-1].append(blk)
        else:
            rows.append([blk])

    result: List[TextBlock] = []
    for row in rows:
        row.sort(key=lambda b: b.x0)
        result.extend(row)
    return result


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
            textpage, page_w, page_h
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

    # Smart mode: inspect embedded image objects (including inside Form XObjects)
    import pypdfium2.raw as pdfium_c

    all_images: List[ImageRegion] = []
    candidate_images: List[ImageRegion] = []
    has_full_page_scan = False

    try:
        img_objects = list(page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE], max_depth=4))
    except Exception:
        img_objects = []

    for img_obj in img_objects:
        try:
            left, bottom, right, top = img_obj.get_pos()
            x0 = max(0.0, min(float(left), page_w))
            x1 = max(x0, min(float(right), page_w))
            y0 = max(0.0, min(page_h - float(top), page_h))
            y1 = max(y0, min(page_h - float(bottom), page_h))
            w_pt = x1 - x0
            h_pt = y1 - y0
            if w_pt < _MIN_IMAGE_PT_SIZE or h_pt < _MIN_IMAGE_PT_SIZE:
                continue

            try:
                px_w, px_h = img_obj.get_size()
                px_w, px_h = int(px_w), int(px_h)
            except Exception:
                px_w, px_h = int(w_pt * 2), int(h_pt * 2)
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
        finally:
            try:
                img_obj.close()
            except Exception:
                pass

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
) -> Dict[str, Any]:
    """Convert merged/extracted TextBlocks (in pixel coordinates) to upstream-compatible page_result."""
    ordered = sort_blocks_reading_order(blocks)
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
) -> Dict[str, Any]:
    """Combine embedded PDF text blocks with OCR'd image-region blocks in reading order."""
    embedded_scaled = [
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
