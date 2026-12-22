"""Regression tests for Word layout bugs seen on real documents.

Each test runs the real code path from the page data (a synthetic scan / PDF, no OCR
models) through to the Word file, and checks the result in Word's own units (twips,
1pt = 20 twips), so a change anywhere along the way that brings a bug back fails here.

- Registry (登記簿) tables set off to the right (v0.3.18): the page margins were measured
  from the OCR text only, and a ruled table's frame lies outside the text in its cells --
  far outside on continuation pages whose label column is empty.
"""

from __future__ import annotations

import re
import tempfile
import unittest
import zipfile
from pathlib import Path

import numpy as np
from PIL import Image

from ndlocr_gpui_bridge.docx_writer import write_docx_document
from ndlocr_gpui_bridge.scan_preprocess import build_scanned_ruled_table_layout
from ndlocr_gpui_bridge.service import NdlOcrBackendService

try:
    import cv2
except ImportError:  # pragma: no cover - opencv ships with the bridge's venv
    cv2 = None

# A4 scanned at 300 dpi
A4_PX = (2480, 3508)
A4_PT = (595.28, 841.89)
TW_PER_PX = 20 * 72.0 / 300.0  # twips per pixel at 300 dpi = 4.8


def _glyph(img, x: int, y: int, seed: int) -> None:
    """A character-like blot (short strokes that differ from character to character), so
    rows of text do not line up into long vertical strokes a ruled-line detector would
    take for column rules."""
    ink = (20, 20, 20)
    dx = (seed * 7) % 13
    cv2.line(img, (x + 2, y + 6 + seed % 5), (x + 32, y + 6 + seed % 5), ink, 3)
    cv2.line(img, (x + 4 + dx, y + 10), (x + 14 + dx, y + 22), ink, 3)
    cv2.line(img, (x + 30 - dx, y + 14), (x + 8, y + 32 - seed % 4), ink, 3)
    cv2.circle(img, (x + 17, y + 24), 4 + seed % 3, ink, 2)


def _registry_scan(label_text: bool):
    """An A4 300-dpi registry page: one large ruled frame, a label column on the left
    (empty on continuation pages) and body lines in the content column. Returns
    (image, page_xml, frame box in px)."""
    w, h = A4_PX
    img = np.full((h, w, 3), 255, dtype=np.uint8)
    fx0, fy0, fx1, fy1, div = 300, 440, 2260, 3330, 680
    cv2.rectangle(img, (fx0, fy0), (fx1, fy1), (0, 0, 0), 4)
    cv2.line(img, (div, fy0), (div, fy1), (0, 0, 0), 3)
    lines = []
    for k in range(40):
        y = fy0 + 30 + k * 70
        n = 24 + (k % 5)  # ragged right ends, as in real registry text
        for g in range(n):
            _glyph(img, 760 + g * 46, y, k * 31 + g)
        lines.append(f'<LINE TYPE="本文" X="760" Y="{y}" WIDTH="{n * 46 - 12}" HEIGHT="38" STRING="本文の行{k:02d}です"/>')
        if label_text and k % 8 == 0:
            for g in range(4):
                _glyph(img, 330 + g * 46, y, k + g)
            lines.append(f'<LINE TYPE="本文" X="330" Y="{y}" WIDTH="{4 * 46 - 12}" HEIGHT="38" STRING="所在地番"/>')
    page_xml = f'<PAGE WIDTH="{w}" HEIGHT="{h}">' + "".join(lines) + "</PAGE>"
    return img, page_xml, (fx0, fy0, fx1, fy1)


def _word_page(page_result) -> str:
    """Build the Word file the way the service does and return its document.xml."""
    svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
    payload = svc._build_docx_page_payload("p1", page_result, [])
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "out.docx"
        write_docx_document(path, [payload], include_page_headers=False)
        with zipfile.ZipFile(path) as zf:
            return zf.read("word/document.xml").decode("utf-8")


def _section(doc: str):
    m = re.search(r'<w:pgSz w:w="(\d+)" w:h="(\d+)"', doc)
    g = re.search(r'<w:pgMar w:top="(\d+)" w:right="(\d+)" w:bottom="(\d+)" w:left="(\d+)"', doc)
    top, right, bottom, left = (int(v) for v in g.groups())
    return (int(m.group(1)), int(m.group(2))), (left, top, right, bottom)


def _tables(doc: str):
    """[(width, indent)] of each Word table, in twips."""
    out = []
    for pr in re.findall(r"<w:tblPr>(.*?)</w:tblPr>", doc):
        w = int(re.search(r'<w:tblW w:w="(\d+)"', pr).group(1))
        ind = re.search(r'<w:tblInd w:w="(\d+)"', pr)
        out.append((w, int(ind.group(1)) if ind else 0))
    return out


@unittest.skipIf(cv2 is None, "opencv not available")
class TestRegistryTablePlacement(unittest.TestCase):
    def _check(self, label_text: bool) -> None:
        img, page_xml, (fx0, _fy0, fx1, _fy1) = _registry_scan(label_text)
        res = build_scanned_ruled_table_layout(img, {"page_xml": page_xml, "text": ""})
        self.assertIsNotNone(res, "ruled frame not detected")
        elements = res[0]
        doc = _word_page({
            "page_xml": page_xml,
            "text": res[2],
            "layout_elements": elements,
            "page_size_pt": A4_PT,
        })
        (pw, ph), (left, _top, right, _bottom) = _section(doc)
        # The paper is A4 portrait
        self.assertEqual((pw, ph), (11906, 16838))
        # The left margin is the frame's left rule (300px = 1440tw), not the text in the
        # content column (760px = 3648tw); allow ~1mm
        self.assertAlmostEqual(left, fx0 * TW_PER_PX, delta=60)
        self.assertAlmostEqual(right, (A4_PX[0] - fx1) * TW_PER_PX, delta=60)
        # One table, as wide as the printed frame, starting at the margin
        (tbl_w, tbl_ind), = _tables(doc)
        self.assertAlmostEqual(tbl_w, (fx1 - fx0) * TW_PER_PX, delta=60)
        self.assertLessEqual(tbl_ind, 60)
        self.assertLessEqual(left + tbl_ind + tbl_w, pw - right + 1)

    def test_continuation_page_with_empty_label_column(self) -> None:
        self._check(label_text=False)

    def test_first_page_with_label_column_text(self) -> None:
        self._check(label_text=True)

    def test_first_and_continuation_pages_share_the_same_left_edge(self) -> None:
        edges = []
        for label_text in (True, False):
            img, page_xml, _ = _registry_scan(label_text)
            res = build_scanned_ruled_table_layout(img, {"page_xml": page_xml, "text": ""})
            doc = _word_page({"page_xml": page_xml, "text": res[2], "layout_elements": res[0], "page_size_pt": A4_PT})
            (_pw, _ph), (left, *_rest) = _section(doc)
            edges.append(left + _tables(doc)[0][1])
        self.assertLessEqual(abs(edges[0] - edges[1]), 20)


class TestRegistryPaperSize(unittest.TestCase):
    """Registries are A4: a 300-dpi scan is read as A4 with or without DPI metadata."""

    def test_a4_scan_is_a4_with_and_without_dpi(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            for dpi in (300, None):
                path = Path(tmpdir) / f"scan_{dpi}.png"
                im = Image.new("RGB", A4_PX, "white")
                im.save(path, dpi=(dpi, dpi)) if dpi else im.save(path)
                size = NdlOcrBackendService._image_page_size_pt(str(path), *A4_PX)
                self.assertIsNotNone(size, dpi)
                self.assertAlmostEqual(size[0], A4_PT[0], delta=2.0)
                self.assertAlmostEqual(size[1], A4_PT[1], delta=2.0)


class TestWordTableWithoutFrame(unittest.TestCase):
    def test_table_without_a_frame_keeps_the_full_text_width(self) -> None:
        """Tables with no printed-frame position (older results, detected tables) stay
        full width from the left margin."""
        html = "<table><tr><td>所在</td><td>千代田区</td></tr></table>"
        doc = _word_page({
            "page_xml": '<PAGE WIDTH="2480" HEIGHT="3508"><LINE X="300" Y="400" WIDTH="1800" HEIGHT="40" STRING="あああああああああ"/></PAGE>',
            "text": "",
            "layout_elements": [{"type": "table", "html": html}],
            "page_size_pt": A4_PT,
        })
        (pw, _ph), (left, _t, right, _b) = _section(doc)
        self.assertEqual(_tables(doc), [(pw - left - right, 0)])


if __name__ == "__main__":
    unittest.main()
