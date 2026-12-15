"""Japanese ruby (furigana / ふりがナ) detection and attachment for vertical and horizontal documents.

Supports both:
1. Explicit DEIMv2 `<BLOCK TYPE="ルビ">` regions detected by upstream `ndlocr-lite`
   (recognizing their cropped image via upstream PARSeq when image + recognizer are provided).
2. Small kana-only `<LINE>` annotations positioned tightly adjacent to a body line:
   - Vertical writing (縦書き): to the right of the base body line
   - Horizontal writing (横書き): above the base body line

Canonical inline representation:
- Markdown (`.md`) / XML `STRING`: `{親文字|ふりがな}` (EPUB / Pandoc / markdown-it-ruby standard)
- Word (`.docx`): converted by `docx_writer.py` into native OOXML `<w:ruby>`
- Plain text (`.txt`): `親文字（ふりがな）` (Kanji with full-width parenthesized furigana)
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import xml.etree.ElementTree as ET


VALID_RUBY_MODES = ("ruby", "strip", "off")

# Pure kana + iteration/middle-dot/prolonged-sound marks typical of furigana
_RUBY_TEXT_RE = re.compile(r"^[\u3041-\u3096\u309D-\u309F\u30A1-\u30FA\u30FC-\u30FF・\s]+$")
_HAS_KANA_RE = re.compile(r"[\u3041-\u3096\u30A1-\u30FA]")
_KANJI_RUN_RE = re.compile(r"[\u4E00-\u9FFF\u3400-\u4DBF々〆ヶヵ]+")
_RUBY_MARKUP_RE = re.compile(r"\{([^{}|]+)\|([^{}|]+)\}")
_ESCAPED_RUBY_MARKUP_RE = re.compile(r"\\\{([^{}|\\]+)\\\|([^{}|\\]+)\\\}")
_TRAILING_PUNCT = set("、。，．！？「」『』（）()・：；…―ー \t")


def normalize_ruby_mode(value: Any) -> str:
    val = str(value or "ruby").strip().lower()
    if val in VALID_RUBY_MODES:
        return val
    return "ruby"


def is_ruby_text(text: str) -> bool:
    """Return True if `text` looks like furigana (short pure-kana string)."""
    cleaned = text.strip()
    if not cleaned or len(cleaned) > 24:
        return False
    if not _HAS_KANA_RE.search(cleaned):
        return False
    return bool(_RUBY_TEXT_RE.match(cleaned))


_LEADING_BLOCK_SYNTAX_RE = re.compile(r"^(\s*)(?:\\(?=[#>\-+*])(?:\\-)+|\\(?=[#>\-+*])(?:\s|$))")


def _clean_markdown_line_escapes(line: str) -> str:
    """Remove unnecessary backslash escapes added by upstream `_escape_markdown_paragraph`.

    Upstream `ocr.py` escapes every ASCII symbol (`!`, `-`, `+`, `#`, `{`, `}`, `|`, `<`, `>`, etc.)
    in ordinary prose, which turns French/English/Japanese text like `« Ah ! »` or `Monte-Cristo`
    into `« Ah \\! »` and `Monte\\-Cristo`. This keeps only escapes that could actually trigger
    Markdown block/inline syntax (such as `\\![` image syntax, start-of-line `\\#`/`\\-`/`\\+`/`\\>`,
    or `\\|` inside pipe-table rows).
    """
    if "\\" not in line:
        return line

    # Restore `{base|ruby}` inline markup everywhere
    if "\\{" in line:
        line = _ESCAPED_RUBY_MARKUP_RE.sub(r"{\1|\2}", line)

    stripped = line.lstrip()
    # Inside Markdown pipe-table rows, preserve escaped pipes `\\|` so cells do not split
    is_table_row = stripped.startswith("|")

    # Preserve leading block-syntax escape (`\#`, `\>`, `\- `, `\+ `, `\* `, `\---`) if present
    prefix = ""
    body = line
    m_lead = re.match(r"^(\s*)(\\[#>\-+*](?:\\-)*(?=\s|$|#))(.*)$", line)
    if m_lead:
        prefix = m_lead.group(1) + m_lead.group(2)
        body = m_lead.group(3)

    # Unescape punctuation that cannot trigger Markdown syntax in normal prose
    body = re.sub(r"\\!(?!\[)", "!", body)
    body = body.replace("\\-", "-")
    body = body.replace("\\+", "+")
    body = body.replace("\\#", "#")
    body = body.replace("\\{", "{").replace("\\}", "}")
    body = body.replace("\\>", ">")
    body = re.sub(r"\\<(?![A-Za-z/!])", "<", body)
    if not is_table_row:
        body = body.replace("\\|", "|")
    # Unescape `[` / `]` when the line does not contain a Markdown link/image `](`
    if "](" not in body:
        body = body.replace("\\[", "[").replace("\\]", "]")
    return prefix + body


def unescape_ruby_markdown(text: str) -> str:
    """Restore `{base|ruby}` and clean unnecessary punctuation backslashes from upstream Markdown."""
    if "\\" not in text:
        return text
    return "\n".join(_clean_markdown_line_escapes(ln) for ln in text.split("\n"))


def ruby_markdown_to_plain_text(text: str) -> str:
    """Convert `{base|ruby}` inline markup into plain text `base（ruby）`."""
    if "{" not in text:
        return text
    return _RUBY_MARKUP_RE.sub(r"\1（\2）", text)


def strip_ruby_markup(text: str) -> str:
    """Convert `{base|ruby}` inline markup into plain base text `base` (for search/matching)."""
    if "{" not in text:
        return text
    return _RUBY_MARKUP_RE.sub(r"\1", text)


@dataclass
class _LineBox:
    elem: ET.Element
    x: float
    y: float
    w: float
    h: float
    text: str
    line_type: str
    is_vertical: bool

    @property
    def x1(self) -> float:
        return self.x + self.w

    @property
    def y1(self) -> float:
        return self.y + self.h

    @property
    def thickness(self) -> float:
        return self.w if self.is_vertical else self.h

    @property
    def length(self) -> float:
        return self.h if self.is_vertical else self.w

    @property
    def axis_start(self) -> float:
        return self.y if self.is_vertical else self.x

    @property
    def axis_end(self) -> float:
        return self.y1 if self.is_vertical else self.x1


@dataclass
class _RubyCandidate:
    elem: ET.Element
    is_block: bool  # True for <BLOCK TYPE="ルビ">, False for small adjacent <LINE>
    x: float
    y: float
    w: float
    h: float
    text: str

    @property
    def x1(self) -> float:
        return self.x + self.w

    @property
    def y1(self) -> float:
        return self.y + self.h


def _axis_overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def _match_ruby_to_base(
    cand: _RubyCandidate,
    bases: Sequence[_LineBox],
) -> Optional[Tuple[int, float, float]]:
    """Find the best base body line for a ruby candidate (vertical right-side or horizontal top-side).

    Returns `(base_index, ruby_axis_start, ruby_axis_end)` or None if no valid base matches.
    """
    best_idx: Optional[int] = None
    best_score = float("inf")
    best_span: Tuple[float, float] = (0.0, 0.0)

    for idx, base in enumerate(bases):
        if base.elem is cand.elem:
            continue
        if not base.text.strip():
            continue

        if base.is_vertical:
            # Ruby sits immediately to the RIGHT of a vertical base line
            ruby_thick = cand.w
            ruby_len = cand.h
            if not cand.is_block and ruby_thick > base.w * 0.72:
                continue
            if ruby_len > base.h * 1.18:
                continue
            overlap = _axis_overlap(cand.y, cand.y1, base.y, base.y1)
            min_len = max(min(ruby_len, base.h), 1.0)
            if (overlap / min_len) < 0.45:
                continue
            # Check right-side adjacency (allow tiny overlap or small gap up to 0.9 * base.w)
            gap = cand.x - base.x1
            if cand.x < base.x + base.w * 0.50:
                continue
            if gap > max(base.w * 0.95, 14.0):
                continue
            dist = abs(gap)
            if dist < best_score:
                best_score = dist
                best_idx = idx
                best_span = (cand.y, cand.y1)
        else:
            # Ruby sits immediately ABOVE a horizontal base line
            ruby_thick = cand.h
            ruby_len = cand.w
            if not cand.is_block and ruby_thick > base.h * 0.72:
                continue
            if ruby_len > base.w * 1.18:
                continue
            overlap = _axis_overlap(cand.x, cand.x1, base.x, base.x1)
            min_len = max(min(ruby_len, base.w), 1.0)
            if (overlap / min_len) < 0.45:
                continue
            # Check top-side adjacency (ruby bottom above base vertical center, gap <= 0.95 * base.h)
            gap = base.y - cand.y1
            if cand.y1 > base.y1 - base.h * 0.45:
                continue
            if gap > max(base.h * 0.95, 14.0):
                continue
            dist = abs(gap)
            if dist < best_score:
                best_score = dist
                best_idx = idx
                best_span = (cand.x, cand.x1)

    if best_idx is None:
        return None
    return (best_idx, best_span[0], best_span[1])


def attach_rubies_to_line_text(
    base_text: str,
    line_start: float,
    line_end: float,
    rubies: Sequence[Tuple[float, float, str]],
) -> str:
    """Insert `{base|ruby}` inline annotations at the geometrically matched character spans.

    Uses proportional coordinate mapping along the line axis plus smart Kanji-run
    snapping so a 4-kana furigana next to a 2-kanji compound cleanly targets the
    exact kanji compound without bleeding into neighboring hiragana particles.
    """
    if not base_text or not rubies:
        return base_text

    line_len = max(line_end - line_start, 1.0)
    n_chars = len(base_text)
    sorted_rubies = sorted(rubies, key=lambda r: (r[0], r[1]))

    kanji_runs = [(m.start(), m.end()) for m in _KANJI_RUN_RE.finditer(base_text)]

    out_parts: List[str] = []
    cursor = 0

    for r_start, r_end, r_text in sorted_rubies:
        rt = r_text.strip()
        if not rt or cursor >= n_chars:
            continue

        frac0 = max(0.0, min(1.0, (r_start - line_start) / line_len))
        frac1 = max(frac0, min(1.0, (r_end - line_start) / line_len))
        est0 = int(round(frac0 * n_chars))
        est1 = int(round(frac1 * n_chars))
        if est1 <= est0:
            est1 = min(n_chars, est0 + 1)
            est0 = max(0, est1 - 1)

        est0 = max(cursor, min(est0, n_chars - 1))
        est1 = max(est0 + 1, min(est1, n_chars))
        est_center = (est0 + est1) * 0.5

        # Snap to the best matching Kanji run overlapping [est0 - 1, est1 + 1]
        chosen_start, chosen_end = est0, est1
        best_kanji: Optional[Tuple[int, int]] = None
        best_kanji_score = float("inf")
        for k0, k1 in kanji_runs:
            if k1 <= cursor:
                continue
            adj_k0 = max(cursor, k0)
            if k1 >= est0 - 1 and adj_k0 <= est1 + 1:
                k_center = (adj_k0 + k1) * 0.5
                overlap = max(0, min(k1, est1) - max(adj_k0, est0))
                # Prefer runs with positive overlap and closest center
                dist = abs(k_center - est_center) - (overlap * 0.6)
                if dist < best_kanji_score:
                    best_kanji_score = dist
                    best_kanji = (adj_k0, k1)

        if best_kanji is not None:
            k0, k1 = best_kanji
            est_len = max(1, est1 - est0)
            if (k1 - k0) > est_len + 1 or (
                len(rt) == 1
                and est_len == 1
                and k0 <= est0 < k1
                and (k1 - k0) >= 2
            ):
                # Inside a multi-kanji run (e.g. 一番獰悪 with ruby on 獰悪, or その後猫 with
                # 1-kana ruby ご only on 後), clamp tightly to the geometric sub-span.
                sub0 = max(k0, min(est0, k1 - 1))
                sub1 = min(k1, max(est1, sub0 + 1))
                chosen_start, chosen_end = sub0, sub1
            else:
                chosen_start, chosen_end = k0, k1
        else:
            # Trim surrounding punctuation/spaces from fallback proportional span
            while chosen_start < chosen_end - 1 and base_text[chosen_start] in _TRAILING_PUNCT:
                chosen_start += 1
            while chosen_end > chosen_start + 1 and base_text[chosen_end - 1] in _TRAILING_PUNCT:
                chosen_end -= 1

        if chosen_start < cursor or chosen_start >= chosen_end:
            continue

        base_seg = base_text[chosen_start:chosen_end]
        if not base_seg.strip() or base_seg.strip() == rt:
            continue

        out_parts.append(base_text[cursor:chosen_start])
        out_parts.append(f"{{{base_seg}|{rt}}}")
        cursor = chosen_end

    if cursor < n_chars:
        out_parts.append(base_text[cursor:])
    return "".join(out_parts) if out_parts else base_text


def _split_ruby_block_segments(
    img: Any,
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    is_vertical: bool,
    np_mod: Any,
) -> List[Tuple[int, int]]:
    """Split a long `<BLOCK TYPE="ルビ">` strip into individual word segments via white-gap projection.

    Upstream DEIMv2 emits a single `<BLOCK TYPE="ルビ">` covering the entire ruby lane along a
    line (often spanning multiple furigana words separated by wide blank intervals). Splitting
    at blank gaps larger than ~0.95x the ruby cross-axis thickness isolates each word so PARSeq
    recognizes it cleanly and each word maps to its exact base kanji span.
    """
    if img is None or np_mod is None:
        return []
    img_h, img_w = img.shape[:2]
    x0 = max(0, min(x, img_w))
    y0 = max(0, min(y, img_h))
    x1 = max(x0, min(x + w, img_w))
    y1 = max(y0, min(y + h, img_h))
    cw, ch = x1 - x0, y1 - y0
    if cw < 3 or ch < 3:
        return []

    crop = img[y0:y1, x0:x1]
    gray = crop[:, :, :3].mean(axis=2) if crop.ndim == 3 else crop.astype(np_mod.float32)
    bg = float(np_mod.percentile(gray, 90))
    thr = max(40.0, min(225.0, bg - 28.0))
    ink = gray < thr
    if not bool(ink.any()):
        return []

    proj = ink.any(axis=1) if is_vertical else ink.any(axis=0)
    thick = max(4, cw if is_vertical else ch)
    max_intra_gap = max(5, int(round(thick * 0.95)))
    min_seg_len = max(4, int(round(thick * 0.35)))

    segs: List[Tuple[int, int]] = []
    n = len(proj)
    i = 0
    while i < n:
        while i < n and not proj[i]:
            i += 1
        if i >= n:
            break
        start = i
        last_ink = i
        while i < n:
            if proj[i]:
                last_ink = i
                i += 1
            else:
                gap_start = i
                while i < n and not proj[i]:
                    i += 1
                if i < n and (i - gap_start) <= max_intra_gap:
                    continue
                break
        end = last_ink + 1
        if (end - start) >= min_seg_len:
            segs.append((start, end))
    return segs


def _recognize_ruby_crop(
    img: Any,
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    is_vertical_hint: bool,
    recognizer: Any,
    np_mod: Any,
    text_transform: Optional[Callable[[str], str]] = None,
    base_box: Optional[_LineBox] = None,
) -> str:
    if img is None or recognizer is None or np_mod is None:
        return ""
    img_h, img_w = img.shape[:2]
    thick = max(4, w if is_vertical_hint else h)
    pad = max(2, int(round(thick * 0.15)))

    x0 = max(0, x - pad)
    y0 = max(0, y - pad)
    x1 = min(img_w, x + w + pad)
    y1 = min(img_h, y + h + pad)

    # Prevent padding from bleeding into the adjacent base kanji line
    if base_box is not None:
        if is_vertical_hint:
            min_x = int(round(base_box.x1)) + 1
            if min_x < x1 - 3:
                x0 = max(x0, min_x)
        else:
            max_y = int(round(base_box.y)) - 1
            if max_y > y0 + 3:
                y1 = min(y1, max_y)

    if (x1 - x0) < 3 or (y1 - y0) < 3:
        return ""
    crop = img[y0:y1, x0:x1]
    if crop.size == 0:
        return ""

    # Upscale tiny low-resolution ruby crops smoothly so PARSeq sees crisp kana strokes
    ch, cw = crop.shape[:2]
    cross_dim = cw if is_vertical_hint else ch
    if cross_dim < 26:
        try:
            import cv2

            scale = 30.0 / float(max(cross_dim, 1))
            crop = cv2.resize(
                crop,
                (max(4, int(round(cw * scale))), max(4, int(round(ch * scale)))),
                interpolation=cv2.INTER_CUBIC,
            )
            ch, cw = crop.shape[:2]
        except Exception:
            pass

    # Pad ambiguous near-square ruby crops so upstream PARSEQ.preprocess rotates consistently
    if is_vertical_hint and ch <= cw * 0.8:
        target_h = int(cw * 0.96) + 4
        pad_total = max(0, target_h - ch)
        pad_top = pad_total // 2
        pad_bot = pad_total - pad_top
        bg = int(np_mod.percentile(crop, 90))
        crop = np_mod.pad(
            crop,
            ((pad_top, pad_bot), (0, 0), (0, 0)),
            mode="constant",
            constant_values=bg,
        )
    elif not is_vertical_hint and ch > cw * 0.8:
        target_w = int(ch * 1.45) + 4
        pad_total = max(0, target_w - cw)
        pad_left = pad_total // 2
        pad_right = pad_total - pad_left
        bg = int(np_mod.percentile(crop, 90))
        crop = np_mod.pad(
            crop,
            ((0, 0), (pad_left, pad_right), (0, 0)),
            mode="constant",
            constant_values=bg,
        )

    try:
        txt = str(recognizer.read(crop) or "").strip()
    except Exception:
        return ""
    if text_transform is not None and txt:
        txt = text_transform(txt)
    return txt


def apply_ruby_to_page_result(
    page_result: Dict[str, Any],
    *,
    ruby_mode: str = "ruby",
    writing_direction: str = "auto",
    img: Any = None,
    recognizer: Any = None,
    np_mod: Any = None,
    text_transform: Optional[Callable[[str], str]] = None,
    markdown_builder: Optional[Callable[..., str]] = None,
) -> Dict[str, Any]:
    """Detect and attach (or strip) ruby annotations in a page_result dict.

    Works identically for vertical (縦書き) and horizontal (横書き) pages across both
    scanned OCR pages and embedded-text / hybrid PDF pages.
    """
    mode = normalize_ruby_mode(ruby_mode)
    if mode == "off":
        return page_result

    page_xml = str(page_result.get("page_xml") or "")
    if not page_xml:
        return page_result
    try:
        page_elem = ET.fromstring(page_xml)
    except ET.ParseError:
        return page_result

    parent_map = {child: parent for parent in page_elem.iter() for child in parent}

    # Protect lines inside table blocks from ever being treated as ruby
    table_lines = set()
    for blk in page_elem.findall(".//BLOCK"):
        if (blk.get("TYPE") or "") in ("表組", "表"):
            for ln in blk.findall(".//LINE"):
                table_lines.add(ln)

    # Build LineBox list for all non-table LINEs
    line_boxes: List[_LineBox] = []
    for ln in page_elem.findall(".//LINE"):
        if ln in table_lines:
            continue
        try:
            x = float(ln.get("X", "0"))
            y = float(ln.get("Y", "0"))
            w = max(1.0, float(ln.get("WIDTH", "1")))
            h = max(1.0, float(ln.get("HEIGHT", "1")))
        except ValueError:
            continue
        txt = (ln.get("STRING") or "").strip()
        ltype = ln.get("TYPE") or "本文"
        if writing_direction == "vertical":
            is_vert = h >= w * 0.7 or (w < h * 1.4)
        elif writing_direction == "horizontal":
            is_vert = False if w >= h * 0.7 else True
        else:
            is_vert = h > w
        line_boxes.append(
            _LineBox(
                elem=ln,
                x=x,
                y=y,
                w=w,
                h=h,
                text=txt,
                line_type=ltype,
                is_vertical=is_vert,
            )
        )

    # Base body lines eligible to receive ruby annotations
    base_boxes = [
        lb
        for lb in line_boxes
        if lb.line_type not in ("柱", "ノンブル", "ルビ") and lb.text
    ]

    # Collect ruby candidates:
    # (1) Explicit DEIMv2 <BLOCK TYPE="ルビ"> elements
    # (2) Small adjacent pure-kana <LINE> elements
    candidates: List[_RubyCandidate] = []
    for blk in list(page_elem.findall(".//BLOCK")):
        if (blk.get("TYPE") or "") != "ルビ":
            continue
        try:
            x = float(blk.get("X", "0"))
            y = float(blk.get("Y", "0"))
            w = max(1.0, float(blk.get("WIDTH", "1")))
            h = max(1.0, float(blk.get("HEIGHT", "1")))
        except ValueError:
            continue
        txt = (blk.get("STRING") or "").strip()
        candidates.append(_RubyCandidate(elem=blk, is_block=True, x=x, y=y, w=w, h=h, text=txt))

    for lb in line_boxes:
        if lb.line_type in ("柱", "ノンブル"):
            continue
        if lb.line_type == "ルビ" or is_ruby_text(lb.text):
            candidates.append(
                _RubyCandidate(
                    elem=lb.elem,
                    is_block=False,
                    x=lb.x,
                    y=lb.y,
                    w=lb.w,
                    h=lb.h,
                    text=lb.text,
                )
            )

    if not candidates or not base_boxes:
        return page_result

    # Match each ruby candidate to its base body line
    matched_by_base: Dict[int, List[Tuple[float, float, str]]] = {}
    consumed_elems = set()

    for cand in candidates:
        matched = _match_ruby_to_base(cand, base_boxes)
        if matched is None:
            # Explicit <BLOCK TYPE="ルビ"> is always removed in strip mode even if unmatched
            if cand.is_block and mode == "strip":
                consumed_elems.add(cand.elem)
            continue
        base_idx, span_start, span_end = matched
        base = base_boxes[base_idx]
        # Avoid pairing a line with another candidate that was already consumed as ruby
        if base.elem in consumed_elems:
            continue

        consumed_elems.add(cand.elem)
        if mode != "ruby":
            continue

        if cand.text:
            matched_by_base.setdefault(base_idx, []).append(
                (span_start, span_end, cand.text)
            )
            continue

        if cand.is_block and img is not None and recognizer is not None:
            bx = int(round(cand.x))
            by = int(round(cand.y))
            bw = int(round(cand.w))
            bh = int(round(cand.h))
            segs = _split_ruby_block_segments(
                img, bx, by, bw, bh, is_vertical=base.is_vertical, np_mod=np_mod
            )
            if segs:
                for s0, s1 in segs:
                    if base.is_vertical:
                        sub_x, sub_y, sub_w, sub_h = bx, by + s0, bw, s1 - s0
                        sub_span_start, sub_span_end = float(by + s0), float(by + s1)
                    else:
                        sub_x, sub_y, sub_w, sub_h = bx + s0, by, s1 - s0, bh
                        sub_span_start, sub_span_end = float(bx + s0), float(bx + s1)
                    word_txt = _recognize_ruby_crop(
                        img,
                        sub_x,
                        sub_y,
                        sub_w,
                        sub_h,
                        is_vertical_hint=base.is_vertical,
                        recognizer=recognizer,
                        np_mod=np_mod,
                        text_transform=text_transform,
                        base_box=base,
                    )
                    if word_txt and is_ruby_text(word_txt):
                        matched_by_base.setdefault(base_idx, []).append(
                            (sub_span_start, sub_span_end, word_txt)
                        )
            else:
                ruby_text = _recognize_ruby_crop(
                    img,
                    bx,
                    by,
                    bw,
                    bh,
                    is_vertical_hint=base.is_vertical,
                    recognizer=recognizer,
                    np_mod=np_mod,
                    text_transform=text_transform,
                    base_box=base,
                )
                if ruby_text and is_ruby_text(ruby_text):
                    matched_by_base.setdefault(base_idx, []).append(
                        (span_start, span_end, ruby_text)
                    )

    if not consumed_elems:
        return page_result

    # Remove consumed ruby <BLOCK>/<LINE> elements from XML
    for elem in consumed_elems:
        parent = parent_map.get(elem)
        if parent is not None:
            try:
                parent.remove(elem)
            except ValueError:
                pass

    # Attach `{base|ruby}` inline annotations to matched base <LINE> elements
    if mode == "ruby":
        for base_idx, ruby_list in matched_by_base.items():
            base = base_boxes[base_idx]
            annotated = attach_rubies_to_line_text(
                base.text,
                base.axis_start,
                base.axis_end,
                ruby_list,
            )
            base.elem.set("STRING", annotated)

    # Rebuild synchronized page_result fields
    final_lines = list(page_elem.findall(".//LINE"))
    md_lines: List[str] = []
    plain_lines: List[str] = []
    new_json_lines: List[Dict[str, Any]] = []
    new_text_layer: List[Dict[str, Any]] = []

    for idx, ln in enumerate(final_lines):
        raw_str = ln.get("STRING") or ""
        md_lines.append(raw_str)
        plain_str = ruby_markdown_to_plain_text(raw_str) if mode == "ruby" else strip_ruby_markup(raw_str)
        plain_lines.append(plain_str)
        clean_base = strip_ruby_markup(raw_str)
        x = int(float(ln.get("X", "0")))
        y = int(float(ln.get("Y", "0")))
        w = int(float(ln.get("WIDTH", "1")))
        h = int(float(ln.get("HEIGHT", "1")))
        is_vert = h > w
        try:
            conf = float(ln.get("CONF", "0.0"))
        except ValueError:
            conf = 0.0
        new_json_lines.append(
            {
                "boundingBox": [[x, y], [x, y + h], [x + w, y], [x + w, y + h]],
                "id": idx,
                "isVertical": "true" if is_vert else "false",
                "text": plain_str,
                "isTextline": "true",
                "confidence": conf,
            }
        )
        new_text_layer.append(
            {
                "x": x,
                "y": y,
                "width": w,
                "height": h,
                "text": clean_base,
                "is_vertical": is_vert,
            }
        )

    updated = dict(page_result)
    updated["page_xml"] = ET.tostring(page_elem, encoding="unicode")
    updated["text"] = "\n".join(plain_lines)
    updated["json_lines"] = new_json_lines
    updated["text_layer_lines"] = new_text_layer
    updated["ruby_count"] = sum(len(v) for v in matched_by_base.values())
    if markdown_builder is not None:
        try:
            updated["markdown_text"] = unescape_ruby_markdown(
                markdown_builder(
                    page_elem,
                    markdown_styles=updated.get("markdown_styles"),
                )
            )
        except Exception:
            updated["markdown_text"] = "\n".join(md_lines)
    else:
        updated["markdown_text"] = "\n".join(md_lines)
    return updated
