"""Digital PDF layout & vector table reconstruction for invoices, forms, and business documents.

Extracts structural layout information directly from embedded-text / hybrid PDFs
(such as Word/Excel exports signed with DocuSign) without running heavy OCR:
1. Vector tables (`FPDF_PAGEOBJ_PATH` stroked lines + thin filled rectangle rules)
   with exact `rowspan` / `colspan` merged cells, shaded header detection, and
   per-cell horizontal alignment (`left` / `center` / `right` for amounts/numbers).
2. Paragraph alignment (`left` / `center` / `right`) relative to page content margins.
3. Side-by-side two-column blocks (e.g. recipient on the left, date & issuer on the right)
   rendered as borderless 2-column tables in Word and aligned GFM tables in Markdown.
4. Font-size hierarchy for document titles and emphasized totals (`heading_level`).
"""

from __future__ import annotations

from ctypes import c_float, c_int, c_uint
from dataclasses import dataclass, field
from html import escape as html_escape
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .pdf_pipeline import (
    PageAnalysis,
    TextBlock,
    join_line_runs,
    merge_line_fragments,
    _AffineMatrix,
    _IDENTITY_MATRIX,
    _apply_mat,
    _mat_mul,
    _page_to_topdown_affine,
)


_NUMERIC_CELL_RE = re.compile(
    r"^\s*[¥￥$€£+\-▲△]?\s*[\d,]+(?:\.\d+)?\s*(?:円|%|％|個|式|名|件|時間|月|日|本|台|枚|セット)?\s*$"
)


@dataclass
class _RuleSeg:
    """An axis-aligned horizontal or vertical rule in top-down PDF pt coordinates."""

    coord: float  # y for horizontal, x for vertical
    start: float  # x0 for horizontal, y0 for vertical
    end: float  # x1 for horizontal, y1 for vertical


@dataclass
class _FillRect:
    x0: float
    y0: float
    x1: float
    y1: float


@dataclass
class VectorTable:
    x0: float
    y0: float
    x1: float
    y1: float
    html: str
    markdown: str
    plain_text: str
    row_count: int
    col_count: int


def _apply_affine(
    affine: Tuple[float, float, float, float, float, float], x: float, y: float
) -> Tuple[float, float]:
    x00, ax, bx, y00, ay, by = affine
    return (x00 + ax * x + bx * y, y00 + ay * x + by * y)


def extract_page_vector_rules(
    page: Any,
    page_width_pt: float,
    page_height_pt: float,
    *,
    max_depth: int = 6,
) -> Tuple[List[_RuleSeg], List[_RuleSeg], List[_FillRect]]:
    """Extract horizontal rules, vertical rules, and shaded fill rects from a PDFium page."""
    affine = _page_to_topdown_affine(page, page_width_pt, page_height_pt)
    if affine is None:
        return ([], [], [])

    import pypdfium2.raw as pdfium_c

    h_rules: List[_RuleSeg] = []
    v_rules: List[_RuleSeg] = []
    fills: List[_FillRect] = []

    def _add_segment(p0: Tuple[float, float], p1: Tuple[float, float]) -> None:
        dx = abs(p1[0] - p0[0])
        dy = abs(p1[1] - p0[1])
        if dy <= 1.8 and dx >= 10.0:
            y = (p0[1] + p1[1]) * 0.5
            sx, ex = min(p0[0], p1[0]), max(p0[0], p1[0])
            if 0.0 <= y <= page_height_pt:
                h_rules.append(_RuleSeg(y, max(0.0, sx), min(page_width_pt, ex)))
        elif dx <= 1.8 and dy >= 8.0:
            x = (p0[0] + p1[0]) * 0.5
            sy, ey = min(p0[1], p1[1]), max(p0[1], p1[1])
            if 0.0 <= x <= page_width_pt:
                v_rules.append(_RuleSeg(x, max(0.0, sy), min(page_height_pt, ey)))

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
                ok = False
                try:
                    ok = bool(pdfium_c.FPDFPageObj_GetMatrix(obj, fm))
                except Exception:
                    ok = False
                child_mat = (
                    _mat_mul(
                        mat,
                        (
                            float(fm.a),
                            float(fm.b),
                            float(fm.c),
                            float(fm.d),
                            float(fm.e),
                            float(fm.f),
                        ),
                    )
                    if ok
                    else mat
                )
                _walk(False, obj, child_mat, depth + 1)
                continue

            if otype != pdfium_c.FPDF_PAGEOBJ_PATH:
                continue

            fill_mode = c_int()
            stroke = c_int()
            try:
                if not pdfium_c.FPDFPath_GetDrawMode(obj, fill_mode, stroke):
                    continue
            except Exception:
                continue
            has_fill = fill_mode.value != 0
            has_stroke = stroke.value != 0
            if not has_fill and not has_stroke:
                continue

            pm = pdfium_c.FS_MATRIX()
            try:
                has_pm = bool(pdfium_c.FPDFPageObj_GetMatrix(obj, pm))
            except Exception:
                has_pm = False
            obj_mat = (
                _mat_mul(
                    mat,
                    (
                        float(pm.a),
                        float(pm.b),
                        float(pm.c),
                        float(pm.d),
                        float(pm.e),
                        float(pm.f),
                    ),
                )
                if has_pm
                else mat
            )

            # Check bounding box for thin filled rules (common in Word/Excel PDF exports) & shaded cells
            if has_fill:
                l, b, r, t = c_float(), c_float(), c_float(), c_float()
                if pdfium_c.FPDFPageObj_GetBounds(obj, l, b, r, t):
                    corners = [
                        _apply_affine(affine, *_apply_mat(mat, float(l.value), float(b.value))),
                        _apply_affine(affine, *_apply_mat(mat, float(r.value), float(b.value))),
                        _apply_affine(affine, *_apply_mat(mat, float(l.value), float(t.value))),
                        _apply_affine(affine, *_apply_mat(mat, float(r.value), float(t.value))),
                    ]
                    bx0 = min(p[0] for p in corners)
                    bx1 = max(p[0] for p in corners)
                    by0 = min(p[1] for p in corners)
                    by1 = max(p[1] for p in corners)
                    bw = bx1 - bx0
                    bh = by1 - by0
                    if bh <= 4.0 and bw >= 12.0:
                        h_rules.append(
                            _RuleSeg(
                                (by0 + by1) * 0.5,
                                max(0.0, bx0),
                                min(page_width_pt, bx1),
                            )
                        )
                    elif bw <= 4.0 and bh >= 10.0:
                        v_rules.append(
                            _RuleSeg(
                                (bx0 + bx1) * 0.5,
                                max(0.0, by0),
                                min(page_height_pt, by1),
                            )
                        )
                    elif bw >= 20.0 and bh >= 10.0:
                        # Record non-white filled rectangle for table header shading detection
                        cr, cg, cb, ca = c_uint(), c_uint(), c_uint(), c_uint()
                        is_shaded = True
                        try:
                            if pdfium_c.FPDFPageObj_GetFillColor(obj, cr, cg, cb, ca):
                                if cr.value >= 250 and cg.value >= 250 and cb.value >= 250:
                                    is_shaded = False
                                if ca.value < 15:
                                    is_shaded = False
                        except Exception:
                            pass
                        if is_shaded:
                            fills.append(_FillRect(bx0, by0, bx1, by1))

            if has_stroke:
                seg_count = int(pdfium_c.FPDFPath_CountSegments(obj))
                sub_start: Optional[Tuple[float, float]] = None
                prev_pt: Optional[Tuple[float, float]] = None
                for si in range(seg_count):
                    seg = pdfium_c.FPDFPath_GetPathSegment(obj, si)
                    if not seg:
                        continue
                    stype = int(pdfium_c.FPDFPathSegment_GetType(seg))
                    sx, sy = c_float(), c_float()
                    if not pdfium_c.FPDFPathSegment_GetPoint(seg, sx, sy):
                        continue
                    ux, uy = _apply_mat(obj_mat, float(sx.value), float(sy.value))
                    pt = _apply_affine(affine, ux, uy)
                    if stype == pdfium_c.FPDF_SEGMENT_MOVETO:
                        sub_start = pt
                        prev_pt = pt
                    elif stype == pdfium_c.FPDF_SEGMENT_LINETO:
                        if prev_pt is not None:
                            _add_segment(prev_pt, pt)
                        prev_pt = pt
                    else:
                        prev_pt = pt
                    if pdfium_c.FPDFPathSegment_GetClose(seg):
                        if prev_pt is not None and sub_start is not None:
                            _add_segment(prev_pt, sub_start)
                        prev_pt = sub_start

    _walk(True, page, _IDENTITY_MATRIX, 0)
    return (h_rules, v_rules, fills)


def _merge_collinear_rules(rules: Sequence[_RuleSeg], tol: float = 2.5) -> List[_RuleSeg]:
    if not rules:
        return []
    ordered = sorted(rules, key=lambda r: (r.coord, r.start))
    clusters: List[List[_RuleSeg]] = [[ordered[0]]]
    for r in ordered[1:]:
        if abs(r.coord - clusters[-1][0].coord) <= tol:
            clusters[-1].append(r)
        else:
            clusters.append([r])

    merged: List[_RuleSeg] = []
    for cl in clusters:
        coord = sum(r.coord for r in cl) / len(cl)
        cl.sort(key=lambda r: r.start)
        cur_s, cur_e = cl[0].start, cl[0].end
        for r in cl[1:]:
            if r.start <= cur_e + tol:
                cur_e = max(cur_e, r.end)
            else:
                merged.append(_RuleSeg(coord, cur_s, cur_e))
                cur_s, cur_e = r.start, r.end
        merged.append(_RuleSeg(coord, cur_s, cur_e))
    return merged


def _cluster_coords(values: Sequence[float], tol: float = 3.0) -> List[float]:
    if not values:
        return []
    s = sorted(values)
    groups: List[List[float]] = [[s[0]]]
    for v in s[1:]:
        if abs(v - groups[-1][-1]) <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    return [sum(g) / len(g) for g in groups]


def _has_wall(
    rules: Sequence[_RuleSeg],
    coord: float,
    span_start: float,
    span_end: float,
    *,
    coord_tol: float = 3.5,
) -> bool:
    """Return True if rules cover >= 50% of `[span_start, span_end]` along `coord`."""
    span_len = max(span_end - span_start, 1.0)
    covered = 0.0
    for r in rules:
        if abs(r.coord - coord) > coord_tol:
            continue
        ov = max(0.0, min(r.end, span_end) - max(r.start, span_start))
        covered += ov
    return (covered / span_len) >= 0.50


def _detect_cell_align(
    cell_blocks: Sequence[TextBlock],
    cell_x0: float,
    cell_x1: float,
) -> str:
    if not cell_blocks:
        return "left"
    cell_w = max(cell_x1 - cell_x0, 1.0)
    txt_x0 = min(b.x0 for b in cell_blocks)
    txt_x1 = max(b.x1 for b in cell_blocks)
    txt_w = txt_x1 - txt_x0
    joined = join_line_runs(cell_blocks)

    left_pad = max(0.0, txt_x0 - cell_x0)
    right_pad = max(0.0, cell_x1 - txt_x1)

    if txt_w <= cell_w * 0.85:
        if right_pad <= max(10.0, cell_w * 0.16) and left_pad >= max(6.0, right_pad * 1.9):
            return "right"
        if left_pad >= 6.0 and right_pad >= 6.0 and abs(left_pad - right_pad) <= max(4.5, cell_w * 0.12):
            return "center"
    if _NUMERIC_CELL_RE.match(joined) and right_pad <= left_pad + 3.0:
        return "right"
    return "left"


def _build_table_outputs(
    xs: List[float],
    ys: List[float],
    h_rules: Sequence[_RuleSeg],
    v_rules: Sequence[_RuleSeg],
    fills: Sequence[_FillRect],
    blocks: Sequence[TextBlock],
    *,
    has_vertical_walls: bool = True,
) -> Optional[Tuple[VectorTable, List[int]]]:
    num_rows = len(ys) - 1
    num_cols = len(xs) - 1
    if num_rows < 1 or num_cols < 2:
        return None
    if num_rows == 1 and num_cols < 2:
        return None

    tx0, ty0, tx1, ty1 = xs[0], ys[0], xs[-1], ys[-1]
    # Collect indices of TextBlocks whose centers lie inside this table bounding box
    inside_indices: List[int] = []
    for idx, b in enumerate(blocks):
        cx = (b.x0 + b.x1) * 0.5
        cy = (b.y0 + b.y1) * 0.5
        if (tx0 - 3.0) <= cx <= (tx1 + 3.0) and (ty0 - 3.0) <= cy <= (ty1 + 3.0):
            inside_indices.append(idx)

    if not inside_indices:
        return None

    # Resolve cell spans (rowspan / colspan) directly from presence/absence of interior walls
    visited = [[False] * num_cols for _ in range(num_rows)]
    # grid_cells[r] = list of (c, colspan, rowspan, cell_blocks, align, is_header)
    grid_rows: List[List[Tuple[int, int, int, List[TextBlock], str, bool]]] = [
        [] for _ in range(num_rows)
    ]

    # Check whether row 0 has shaded background fill
    row0_shaded = False
    for fl in fills:
        ov_x = max(0.0, min(fl.x1, tx1) - max(fl.x0, tx0))
        ov_y = max(0.0, min(fl.y1, ys[1]) - max(fl.y0, ys[0]))
        if ov_x >= (tx1 - tx0) * 0.5 and ov_y >= (ys[1] - ys[0]) * 0.5:
            row0_shaded = True
            break

    for r in range(num_rows):
        for c in range(num_cols):
            if visited[r][c]:
                continue
            # Expand colspan rightward if interior vertical wall is absent
            cs = 1
            if has_vertical_walls:
                while (c + cs) < num_cols and not visited[r][c + cs]:
                    if _has_wall(v_rules, xs[c + cs], ys[r], ys[r + 1]):
                        break
                    cs += 1
            # Expand rowspan downward if interior horizontal wall across full colspan is absent
            rs = 1
            while (r + rs) < num_rows:
                if any(visited[r + rs][cc] for cc in range(c, c + cs)):
                    break
                if _has_wall(h_rules, ys[r + rs], xs[c], xs[c + cs]):
                    break
                # Also verify vertical walls match on next row when has_vertical_walls
                if has_vertical_walls:
                    if c > 0 and not _has_wall(v_rules, xs[c], ys[r + rs], ys[r + rs + 1]):
                        break
                    if (c + cs) < num_cols and not _has_wall(
                        v_rules, xs[c + cs], ys[r + rs], ys[r + rs + 1]
                    ):
                        break
                rs += 1

            for rr in range(r, r + rs):
                for cc in range(c, c + cs):
                    visited[rr][cc] = True

            cx0, cx1 = xs[c], xs[c + cs]
            cy0, cy1 = ys[r], ys[r + rs]
            c_blocks = [
                blocks[idx]
                for idx in inside_indices
                if (cx0 - 2.0) <= ((blocks[idx].x0 + blocks[idx].x1) * 0.5) <= (cx1 + 2.0)
                and (cy0 - 2.0) <= ((blocks[idx].y0 + blocks[idx].y1) * 0.5) <= (cy1 + 2.0)
            ]
            c_blocks.sort(key=lambda b: (round(b.y0, 1), b.x0))
            align = _detect_cell_align(c_blocks, cx0, cx1)
            is_header = (r == 0 and num_rows >= 2) and (row0_shaded or rs == 1)
            grid_rows[r].append((c, cs, rs, c_blocks, align, is_header))

    # Reject degenerate boxes that only hold 1 populated cell (e.g. a single decorative border box)
    populated_cells = sum(
        1 for row in grid_rows for cell in row if any(b.text.strip() for b in cell[3])
    )
    if populated_cells < 2:
        return None

    # Build HTML table preserving rowspan, colspan, and per-cell alignment
    html_parts: List[str] = ["<table>"]
    md_matrix: List[List[str]] = [[""] * num_cols for _ in range(num_rows)]
    col_align_votes: List[Dict[str, int]] = [
        {"left": 0, "center": 0, "right": 0} for _ in range(num_cols)
    ]
    plain_rows: List[str] = []

    for r, row in enumerate(grid_rows):
        html_parts.append("<tr>")
        row_texts: List[str] = []
        for c, cs, rs, c_blocks, align, is_header in row:
            tag = "th" if is_header else "td"
            attrs: List[str] = []
            if cs > 1:
                attrs.append(f'colspan="{cs}"')
            if rs > 1:
                attrs.append(f'rowspan="{rs}"')
            if align in ("center", "right"):
                attrs.append(f'data-align="{align}"')
                attrs.append(f'style="text-align:{align}"')
            attr_str = (" " + " ".join(attrs)) if attrs else ""
            # one entry per printed line of the cell (its text runs joined)
            lines = [
                b.text.strip()
                for b in merge_line_fragments(c_blocks, writing_direction="horizontal")
                if b.text.strip()
            ]
            cell_html = "<br/>".join(html_escape(ln) for ln in lines)
            html_parts.append(f"<{tag}{attr_str}>{cell_html}</{tag}>")

            cell_md = " / ".join(lines).replace("|", "\\|")
            md_matrix[r][c] = cell_md
            if lines and not is_header:
                col_align_votes[c][align] += 1
            if lines:
                row_texts.append(" ".join(lines))
        html_parts.append("</tr>")
        if row_texts:
            plain_rows.append("\t".join(row_texts))
    html_parts.append("</table>")

    # Build GFM Markdown table with per-column alignment (:--- / :---: / ---:)
    md_lines: List[str] = []
    if md_matrix:
        header_cells = md_matrix[0]
        sep_cells: List[str] = []
        for ci in range(num_cols):
            votes = col_align_votes[ci]
            if votes["right"] > 0 and votes["right"] >= votes["left"] and votes["right"] >= votes["center"]:
                sep_cells.append("---:")
            elif votes["center"] > 0 and votes["center"] > votes["left"]:
                sep_cells.append(":---:")
            else:
                sep_cells.append(":---")
        md_lines.append("| " + " | ".join(header_cells) + " |")
        md_lines.append("| " + " | ".join(sep_cells) + " |")
        for row_cells in md_matrix[1:]:
            md_lines.append("| " + " | ".join(row_cells) + " |")

    vt = VectorTable(
        x0=tx0,
        y0=ty0,
        x1=tx1,
        y1=ty1,
        html="".join(html_parts),
        markdown="\n".join(md_lines),
        plain_text="\n".join(plain_rows),
        row_count=num_rows,
        col_count=num_cols,
    )
    return (vt, inside_indices)


def detect_vector_tables(
    page: Any,
    page_width_pt: float,
    page_height_pt: float,
    blocks: Sequence[TextBlock],
) -> Tuple[List[VectorTable], set]:
    """Detect ruled tables on a PDF page and return `(tables, consumed_block_indices)`."""
    h_raw, v_raw, fills = extract_page_vector_rules(page, page_width_pt, page_height_pt)
    h_rules = _merge_collinear_rules(h_raw, tol=2.5)
    v_rules = _merge_collinear_rules(v_raw, tol=2.5)

    if len(h_rules) < 2:
        return ([], set())

    # Group intersecting horizontal & vertical rules into connected grid components
    tol = 4.0
    n_h = len(h_rules)
    n_v = len(v_rules)
    adj: List[List[int]] = [[] for _ in range(n_h + n_v)]
    for hi, hr in enumerate(h_rules):
        for vi, vr in enumerate(v_rules):
            if (hr.start - tol) <= vr.coord <= (hr.end + tol) and (
                vr.start - tol
            ) <= hr.coord <= (vr.end + tol):
                adj[hi].append(n_h + vi)
                adj[n_h + vi].append(hi)

    seen = [False] * (n_h + n_v)
    tables: List[VectorTable] = []
    consumed_indices: set = set()

    for start in range(n_h + n_v):
        if seen[start] or not adj[start]:
            continue
        stack = [start]
        seen[start] = True
        comp_h: List[_RuleSeg] = []
        comp_v: List[_RuleSeg] = []
        while stack:
            node = stack.pop()
            if node < n_h:
                comp_h.append(h_rules[node])
            else:
                comp_v.append(v_rules[node - n_h])
            for nxt in adj[node]:
                if not seen[nxt]:
                    seen[nxt] = True
                    stack.append(nxt)

        ys = _cluster_coords([r.coord for r in comp_h], tol=3.5)
        xs = _cluster_coords([r.coord for r in comp_v], tol=3.5)
        if len(ys) < 2 or len(xs) < 2:
            continue

        built = _build_table_outputs(
            xs, ys, comp_h, comp_v, fills, blocks, has_vertical_walls=True
        )
        if built is not None:
            vt, used_idxs = built
            tables.append(vt)
            consumed_indices.update(used_idxs)

    # Also detect horizontal-rule-only tables (common in modern borderless-column invoices)
    unused_h = [h_rules[i] for i in range(n_h) if not adj[i] and (h_rules[i].end - h_rules[i].start) >= page_width_pt * 0.45]
    if len(unused_h) >= 3:
        # Group parallel horizontal rules with matching X span
        unused_h.sort(key=lambda r: r.coord)
        h_groups: List[List[_RuleSeg]] = [[unused_h[0]]]
        for hr in unused_h[1:]:
            prev = h_groups[-1][-1]
            if (
                abs(hr.start - prev.start) <= 18.0
                and abs(hr.end - prev.end) <= 18.0
                and (hr.coord - prev.coord) <= 65.0
            ):
                h_groups[-1].append(hr)
            else:
                h_groups.append([hr])

        for grp in h_groups:
            if len(grp) < 3:
                continue
            tx0 = min(r.start for r in grp)
            tx1 = max(r.end for r in grp)
            ys = _cluster_coords([r.coord for r in grp], tol=3.5)
            if len(ys) < 3:
                continue
            # Check remaining text blocks inside this horizontal band and infer column splits
            cand_blocks = [
                (idx, b)
                for idx, b in enumerate(blocks)
                if idx not in consumed_indices
                and (tx0 - 4.0) <= ((b.x0 + b.x1) * 0.5) <= (tx1 + 4.0)
                and (ys[0] - 4.0) <= ((b.y0 + b.y1) * 0.5) <= (ys[-1] + 4.0)
            ]
            if len(cand_blocks) < 4:
                continue
            # Infer column boundaries from multi-block rows
            row_col_xs: List[List[Tuple[float, float]]] = []
            for r_i in range(len(ys) - 1):
                r_blks = sorted(
                    [
                        b
                        for _, b in cand_blocks
                        if ys[r_i] - 2.0 <= ((b.y0 + b.y1) * 0.5) <= ys[r_i + 1] + 2.0
                    ],
                    key=lambda b: b.x0,
                )
                if len(r_blks) >= 2:
                    row_col_xs.append([(b.x0, b.x1) for b in r_blks])
            if len(row_col_xs) < 2:
                continue
            # Choose the most frequent column count across multi-column rows
            max_cols = max(len(r) for r in row_col_xs)
            if max_cols < 2 or max_cols > 10:
                continue
            # Build column boundaries from midpoints between adjacent columns of full rows
            full_rows = [r for r in row_col_xs if len(r) == max_cols]
            if not full_rows:
                continue
            col_edges = [tx0]
            for ci in range(max_cols - 1):
                mid = sum((row[ci][1] + row[ci + 1][0]) * 0.5 for row in full_rows) / len(full_rows)
                col_edges.append(mid)
            col_edges.append(tx1)
            if any(col_edges[k + 1] <= col_edges[k] + 4.0 for k in range(len(col_edges) - 1)):
                continue
            built = _build_table_outputs(
                col_edges, ys, grp, [], fills, blocks, has_vertical_walls=False
            )
            if built is not None:
                vt, used_idxs = built
                tables.append(vt)
                consumed_indices.update(used_idxs)

    tables.sort(key=lambda t: (t.y0, t.x0))
    return (tables, consumed_indices)


def build_digital_pdf_layout(
    page: Any,
    analysis: PageAnalysis,
    *,
    writing_direction: str = "auto",
) -> Optional[Dict[str, Any]]:
    """Analyze a horizontal digital/hybrid PDF page for tables, alignment, 2-column blocks & headings.

    Returns None for vertical documents (e.g. vertical novels) or pages without clear
    business-document layout structure so plain prose output stays clean.
    """
    blocks = analysis.embedded_blocks
    if not blocks or writing_direction == "vertical":
        return None

    # Skip vertical pages even in auto mode
    vert_count = sum(1 for b in blocks if b.is_vertical)
    if vert_count > len(blocks) * 0.45:
        return None

    pw = max(analysis.page_width_pt, 1.0)
    ph = max(analysis.page_height_pt, 1.0)

    tables, consumed_idxs = detect_vector_tables(page, pw, ph, blocks)

    # Determine dominant font size & page content horizontal bounds
    font_sizes = [b.font_size for b in blocks if b.font_size > 0]
    if font_sizes:
        font_sizes_sorted = sorted(font_sizes)
        dom_fs = font_sizes_sorted[len(font_sizes_sorted) // 2]
    else:
        dom_fs = 10.5

    all_x0 = [b.x0 for b in blocks] + [t.x0 for t in tables]
    all_x1 = [b.x1 for b in blocks] + [t.x1 for t in tables]
    content_left = min(all_x0) if all_x0 else pw * 0.08
    content_right = max(all_x1) if all_x1 else pw * 0.92
    content_w = max(content_right - content_left, pw * 0.5)

    # Group remaining non-table blocks into horizontal Y-bands
    free_blocks = [b for idx, b in enumerate(blocks) if idx not in consumed_idxs]
    free_blocks.sort(key=lambda b: (b.y0, b.x0))

    y_bands: List[List[TextBlock]] = []
    for blk in free_blocks:
        cy = (blk.y0 + blk.y1) * 0.5
        tol = max((blk.font_size or dom_fs) * 0.65, 5.0)
        if y_bands:
            prev_cy = sum((b.y0 + b.y1) * 0.5 for b in y_bands[-1]) / len(y_bands[-1])
            if abs(cy - prev_cy) <= tol:
                y_bands[-1].append(blk)
                continue
        y_bands.append([blk])

    # Build raw positioned elements (tables + paragraphs + 2-column bands)
    positioned: List[Tuple[float, Dict[str, Any]]] = []
    for vt in tables:
        positioned.append(
            (
                vt.y0,
                {
                    "type": "table",
                    "y0": vt.y0,
                    "y1": vt.y1,
                    # printed frame as a fraction of the page (see scan_preprocess)
                    "frame_ratio": (
                        round(vt.x0 / pw, 5),
                        round(vt.y0 / max(analysis.page_height_pt, 1.0), 5),
                        round(vt.x1 / pw, 5),
                        round(vt.y1 / max(analysis.page_height_pt, 1.0), 5),
                    ),
                    "html": vt.html,
                    "markdown": vt.markdown,
                    "plain_text": vt.plain_text,
                },
            )
        )

    def _classify_single_block(blk: TextBlock) -> Dict[str, Any]:
        bw = blk.x1 - blk.x0
        left_gap = max(0.0, blk.x0 - content_left)
        right_gap = max(0.0, content_right - blk.x1)
        align = "left"
        if bw < content_w * 0.82:
            if abs(left_gap - right_gap) <= max(16.0, content_w * 0.07) and left_gap >= content_w * 0.08:
                align = "center"
            elif left_gap >= content_w * 0.28 and right_gap <= max(24.0, content_w * 0.12):
                align = "right"
        fs = blk.font_size or dom_fs
        heading_level = 0
        if fs >= dom_fs * 1.45:
            heading_level = 1
        elif fs >= dom_fs * 1.20:
            heading_level = 2
        return {
            "type": "paragraph",
            "y0": blk.y0,
            "y1": blk.y1,
            "text": blk.text.strip(),
            "align": align,
            "heading_level": heading_level,
            "font_size_pt": round(fs, 1),
        }

    for band in y_bands:
        band.sort(key=lambda b: b.x0)
        if len(band) == 1:
            elem = _classify_single_block(band[0])
            positioned.append((band[0].y0, elem))
            continue

        # Check if band splits cleanly into left half + right half (e.g. invoice recipient vs issuer/date)
        gaps = [(band[i + 1].x0 - band[i].x1, i) for i in range(len(band) - 1)]
        max_gap, split_i = max(gaps, key=lambda g: g[0])
        if max_gap >= max(content_w * 0.14, 36.0):
            left_text = join_line_runs(band[: split_i + 1])
            right_text = join_line_runs(band[split_i + 1 :])
            positioned.append(
                (
                    min(b.y0 for b in band),
                    {
                        "type": "two_column",
                        "y0": min(b.y0 for b in band),
                        "y1": max(b.y1 for b in band),
                        "left_lines": [left_text] if left_text else [],
                        "right_lines": [right_text] if right_text else [],
                    },
                )
            )
        else:
            # Merge closely spaced horizontal pieces on the same line
            merged_blk = TextBlock(
                x0=min(b.x0 for b in band),
                y0=min(b.y0 for b in band),
                x1=max(b.x1 for b in band),
                y1=max(b.y1 for b in band),
                text=join_line_runs(band),
                source="embedded",
                is_vertical=False,
                font_size=max(b.font_size for b in band),
            )
            positioned.append((merged_blk.y0, _classify_single_block(merged_blk)))

    positioned.sort(key=lambda item: item[0])

    # Coalesce adjacent `two_column` rows (and closely following right/left-only header lines)
    # into a single clean borderless 2-column layout block (e.g. recipient block + issuer block).
    elements: List[Dict[str, Any]] = []
    for _, elem in positioned:
        if (
            elements
            and elements[-1]["type"] == "two_column"
            and elem["type"] == "two_column"
            and (elem["y0"] - elements[-1]["y1"]) <= max(dom_fs * 2.2, 24.0)
        ):
            elements[-1]["left_lines"].extend(elem["left_lines"])
            elements[-1]["right_lines"].extend(elem["right_lines"])
            elements[-1]["y1"] = max(elements[-1]["y1"], elem["y1"])
        elif (
            elements
            and elements[-1]["type"] == "two_column"
            and elem["type"] == "paragraph"
            and elem["align"] == "right"
            and elem["heading_level"] == 0
            and (elem["y0"] - elements[-1]["y1"]) <= max(dom_fs * 1.8, 20.0)
        ):
            elements[-1]["right_lines"].append(elem["text"])
            elements[-1]["y1"] = max(elements[-1]["y1"], elem["y1"])
        else:
            elements.append(elem)

    # Only activate rich layout mode if the page actually has meaningful layout features
    # (a vector table, a 2-column row, centered/right-aligned lines, or clear headings)
    has_rich_layout = any(
        e["type"] in ("table", "two_column")
        or (e["type"] == "paragraph" and (e["align"] != "left" or e["heading_level"] > 0))
        for e in elements
    )
    if not has_rich_layout:
        return None

    # Render Markdown & plain text from the structured layout elements
    md_chunks: List[str] = []
    txt_chunks: List[str] = []
    for elem in elements:
        etype = elem["type"]
        if etype == "table":
            md_chunks.append(elem["markdown"])
            txt_chunks.append(elem["plain_text"])
        elif etype == "two_column":
            left_lns = elem["left_lines"]
            right_lns = elem["right_lines"]
            max_len = max(len(left_lns), len(right_lns), 1)
            # Use clean borderless-feeling HTML/GFM representation for Markdown preview
            left_html = "<br/>".join(html_escape(s) for s in left_lns)
            right_html = "<br/>".join(html_escape(s) for s in right_lns)
            md_chunks.append(
                '<table><tr>'
                f'<td align="left" valign="top">{left_html}</td>'
                f'<td align="right" valign="top">{right_html}</td>'
                "</tr></table>"
            )
            for idx in range(max_len):
                lv = left_lns[idx] if idx < len(left_lns) else ""
                rv = right_lns[idx] if idx < len(right_lns) else ""
                if lv and rv:
                    txt_chunks.append(f"{lv}\t{rv}")
                elif lv:
                    txt_chunks.append(lv)
                elif rv:
                    txt_chunks.append(rv)
        else:
            txt = elem["text"]
            align = elem["align"]
            hl = elem["heading_level"]
            txt_chunks.append(txt)
            if hl == 1:
                if align == "center":
                    md_chunks.append(f'<h1 align="center">{html_escape(txt)}</h1>')
                elif align == "right":
                    md_chunks.append(f'<h1 align="right">{html_escape(txt)}</h1>')
                else:
                    md_chunks.append(f"# {txt}")
            elif hl == 2:
                if align == "center":
                    md_chunks.append(f'<h2 align="center">{html_escape(txt)}</h2>')
                elif align == "right":
                    md_chunks.append(f'<h2 align="right">{html_escape(txt)}</h2>')
                else:
                    md_chunks.append(f"## {txt}")
            else:
                if align == "center":
                    md_chunks.append(f'<div align="center">{html_escape(txt)}</div>')
                elif align == "right":
                    md_chunks.append(f'<div align="right">{html_escape(txt)}</div>')
                else:
                    md_chunks.append(txt)

    return {
        "elements": elements,
        "markdown": "\n\n".join(ch for ch in md_chunks if ch),
        "plain_text": "\n".join(ch for ch in txt_chunks if ch),
        "table_count": len(tables),
    }
