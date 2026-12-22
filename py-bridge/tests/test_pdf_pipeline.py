"""Comprehensive unit and E2E tests for v0.2.0 Smart PDF pipeline.

Covers:
- Page range parser
- Embedded-text PDF classification and instant extraction without loading ONNX models
- Hybrid PDF (embedded text + non-overlapping embedded image) selective region OCR & reading-order merge
- Already-searchable OCR PDF deduplication (must not re-OCR background image)
- Multi-page scanned PDF sequential temp-file append & atomic finalization
- pdf_mode overrides (smart / ocr_only / text_only)
- Real ONNX mixed 3-page PDF E2E (embedded + hybrid + scanned) when NDLOCR_RUN_MODEL_TESTS=1
"""

from __future__ import annotations

import io
import json
import os
import re
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile

from PIL import Image, ImageDraw
import pypdfium2 as pdfium
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from ndlocr_gpui_bridge.docx_writer import _section_geometry, write_docx_document
from ndlocr_gpui_bridge.header_footer import extract_headers_footers
from ndlocr_gpui_bridge.pdf_pipeline import (
    StreamingPdfOutputWriter,
    analyze_pdf_page,
    normalize_pdf_mode,
    parse_page_selection,
)
from ndlocr_gpui_bridge.service import NdlOcrBackendService


def _make_sample_png(path: Path, size: tuple[int, int] = (240, 140), label: str = "FIG") -> Path:
    img = Image.new("RGB", size, color=(245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle([8, 8, size[0] - 9, size[1] - 9], outline=(20, 20, 20), width=3)
    draw.text((24, 50), label, fill=(10, 10, 10))
    img.save(path)
    return path


class TestPdfPipeline(unittest.TestCase):
    def test_parse_page_selection_and_mode_normalization(self) -> None:
        self.assertEqual(parse_page_selection(None, 5), [0, 1, 2, 3, 4])
        self.assertEqual(parse_page_selection("1-3,5", 5), [0, 1, 2, 4])
        self.assertEqual(parse_page_selection("2-4, 3, 10", 5), [1, 2, 3])
        self.assertEqual(parse_page_selection("3-", 5), [2, 3, 4])
        with self.assertRaises(ValueError):
            parse_page_selection("0", 5)
        with self.assertRaises(ValueError):
            parse_page_selection("4-2", 5)
        with self.assertRaises(ValueError):
            parse_page_selection("99", 5)

        self.assertEqual(normalize_pdf_mode("SMART"), "smart")
        self.assertEqual(normalize_pdf_mode("ocr_only"), "ocr_only")
        self.assertEqual(normalize_pdf_mode("text_only"), "text_only")
        self.assertEqual(normalize_pdf_mode("unknown"), "smart")

    def test_embedded_text_multipage_pdf_extracts_without_loading_models(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pdf_path = root / "word_export.pdf"
            out_dir = root / "out"

            c = canvas.Canvas(str(pdf_path), pagesize=(400, 300))
            for i in range(1, 4):
                c.drawString(40, 240, f"Document Title Page {i}")
                c.drawString(40, 200, f"Embedded paragraph body number {i}.")
                c.showPage()
            c.save()

            events: list[tuple[str, dict]] = []
            svc = NdlOcrBackendService(emit_event=lambda t, p: events.append((t, p)))
            try:
                svc.initialize([])
                svc.prepare_input_file(str(pdf_path))
                # Models are NOT loaded; auto_load_models=True must still NOT load ONNX for pure text PDFs
                res = svc.run_ocr(
                    output_dir=str(out_dir),
                    config_override={
                        "pdf_input_mode": "smart",
                        "pdf_page_output": False,
                        "txt": True,
                        "markdown": True,
                        "docx": True,
                        "json": True,
                        "xml": True,
                        "tei": False,
                        "pdf": False,
                        "visualize": False,
                    },
                    auto_load_models=True,
                )
                self.assertFalse(svc._models_ready, "Pure embedded-text PDF must not load ONNX models")
                self.assertEqual(res["completed"], 3)
                self.assertEqual(
                    res["pdf_summary"],
                    {"embedded_text": 3, "hybrid": 0, "full_ocr": 0},
                )

                # Multi-page PDF automatically creates:
                #   <out_dir>/<stem>/        -> final merged outputs (.txt, .md, .docx)
                #   <out_dir>/<stem>/pages/  -> structured/intermediate files (.json, .xml, per-page files)
                eff_dir = out_dir / "word_export"
                pages_dir = eff_dir / "pages"
                self.assertEqual(Path(res["effective_output_dir"]), eff_dir)
                combined_txt = (eff_dir / "word_export.txt").read_text(encoding="utf-8")
                self.assertIn("Document Title Page 1", combined_txt)
                self.assertIn("Document Title Page 2", combined_txt)
                self.assertIn("Document Title Page 3", combined_txt)
                self.assertLess(
                    combined_txt.index("Document Title Page 1"),
                    combined_txt.index("Document Title Page 2"),
                )
                self.assertLess(
                    combined_txt.index("Document Title Page 2"),
                    combined_txt.index("Document Title Page 3"),
                )

                # Intermediate/technical files live in pages/, NOT mixed into top-level eff_dir
                self.assertFalse((eff_dir / "word_export.json").exists())
                self.assertFalse((eff_dir / "word_export.xml").exists())
                combined_json = json.loads((pages_dir / "word_export.json").read_text(encoding="utf-8"))
                self.assertEqual(combined_json["pdfinfo"]["page_count"], 3)
                self.assertEqual(
                    combined_json["pdfinfo"]["strategy_counts"],
                    {"embedded_text": 3, "hybrid": 0, "full_ocr": 0},
                )
                self.assertTrue((eff_dir / "word_export.md").is_file())
                self.assertTrue((pages_dir / "word_export.xml").is_file())
                docx_path = eff_dir / "word_export.docx"
                self.assertTrue(docx_path.is_file())
                with zipfile.ZipFile(docx_path, "r") as zf:
                    doc_xml = zf.read("word/document.xml").decode("utf-8")
                    self.assertIn("Document Title Page 1", doc_xml)
                    self.assertIn("Document Title Page 3", doc_xml)
                    # 3 source pages -> exactly 2 page boundaries, all section breaks
                    # (no forced page breaks inside a source page)
                    self.assertEqual(doc_xml.count("</w:sectPr></w:pPr>"), 2)
                    self.assertNotIn('w:type="page"', doc_xml)
                    # The app's Word output is laid out for page fitting: exact line
                    # pitch on every body paragraph, each source page sized to its paper
                    body_ps = [p for p in re.findall(r"<w:p>.*?</w:p>", doc_xml) if "<w:sectPr>" not in p]
                    self.assertTrue(body_ps)
                    for p in body_ps:
                        self.assertIn('w:lineRule="exact"', p)
                    self.assertEqual(doc_xml.count('<w:pgSz w:w="8000" w:h="6000" w:orient="landscape"/>'), 3)

                # Ensure temporary streaming folder was completely cleaned up
                self.assertEqual(list(eff_dir.glob(".ndlocr_tmp_*")), [])
                self.assertEqual(list(pages_dir.glob(".ndlocr_tmp_*")), [])

                # Page subset selection ("1,3") -> 2 pages -> subfolder word_export
                sub_out = root / "out_subset"
                sub_res = svc.run_ocr(
                    output_dir=str(sub_out),
                    pages="1,3",
                    config_override={
                        "pdf_input_mode": "smart",
                        "pdf_page_output": False,
                        "txt": True,
                        "tei": False,
                        "pdf": False,
                        "visualize": False,
                    },
                    auto_load_models=True,
                )
                self.assertEqual(sub_res["completed"], 2)
                sub_txt = (sub_out / "word_export" / "word_export.txt").read_text(encoding="utf-8")
                self.assertIn("Page 1", sub_txt)
                self.assertNotIn("Page 2", sub_txt)
                self.assertIn("Page 3", sub_txt)

                # Single-page selection ("2") -> 1 page -> outputs directly to sub1_out (NO subfolder!)
                sub1_out = root / "out_single"
                sub1_res = svc.run_ocr(
                    output_dir=str(sub1_out),
                    pages="2",
                    config_override={
                        "pdf_input_mode": "smart",
                        "pdf_page_output": False,
                        "txt": True,
                        "docx": True,
                        "tei": False,
                        "pdf": False,
                        "visualize": False,
                    },
                    auto_load_models=True,
                )
                self.assertEqual(sub1_res["completed"], 1)
                self.assertEqual(Path(sub1_res["effective_output_dir"]), sub1_out)
                self.assertTrue((sub1_out / "word_export.txt").is_file())
                self.assertTrue((sub1_out / "word_export.docx").is_file())
                self.assertFalse((sub1_out / "word_export").is_dir())
            finally:
                svc.cleanup()

    def test_hybrid_searchable_and_scanned_classification_and_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            fig_png = _make_sample_png(root / "fig.png", (240, 140), "CHART")
            scan_png = _make_sample_png(root / "scan.png", (400, 500), "SCAN")

            pdf_path = root / "mixed_cases.pdf"
            c = canvas.Canvas(str(pdf_path), pagesize=(400, 500))

            # Page 0: Pure embedded text
            c.drawString(40, 440, "Page 1 Pure Embedded Text Document")
            c.showPage()

            # Page 1: Hybrid (top text + middle non-overlapping figure image + bottom text)
            c.drawString(40, 440, "Hybrid Top Heading Text")
            c.drawImage(ImageReader(str(fig_png)), 80, 200, width=220, height=130)
            c.drawString(40, 80, "Hybrid Bottom Footer Text")
            c.showPage()

            # Page 2: Already-searchable OCR PDF (full-page scan image + overlapping embedded text)
            c.drawImage(ImageReader(str(scan_png)), 0, 0, width=400, height=500)
            c.drawString(40, 300, "Already embedded searchable text layer over full scan image.")
            c.showPage()

            # Page 3: Pure scanned image page (zero embedded text)
            c.drawImage(ImageReader(str(scan_png)), 0, 0, width=400, height=500)
            c.showPage()

            c.save()

            doc = pdfium.PdfDocument(pdf_path.read_bytes())
            try:
                p0 = analyze_pdf_page(doc[0], 0, pdf_mode="smart")
                p1 = analyze_pdf_page(doc[1], 1, pdf_mode="smart")
                p2 = analyze_pdf_page(doc[2], 2, pdf_mode="smart")
                p3 = analyze_pdf_page(doc[3], 3, pdf_mode="smart")

                self.assertEqual(p0.strategy, "embedded_text")
                self.assertEqual(p1.strategy, "hybrid")
                self.assertEqual(len(p1.candidate_image_regions), 1)
                self.assertEqual(p2.strategy, "embedded_text")
                self.assertEqual(p3.strategy, "full_ocr")

                # Mode overrides
                self.assertEqual(analyze_pdf_page(doc[0], 0, pdf_mode="ocr_only").strategy, "full_ocr")
                self.assertEqual(analyze_pdf_page(doc[1], 1, pdf_mode="text_only").strategy, "embedded_text")
                self.assertEqual(analyze_pdf_page(doc[3], 3, pdf_mode="text_only").strategy, "embedded_text")
            finally:
                doc.close()

    def test_hybrid_merge_and_sequential_temp_streaming_without_onnx_weights(self) -> None:
        """Exercises hybrid crop-only OCR merging and multi-page sequential temp appending
        using a deterministic fake OCR backend so it runs fast on both macOS and Windows CI."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            fig_png = _make_sample_png(root / "fig.png", (240, 140), "FIG")
            scan_png = _make_sample_png(root / "scan.png", (400, 500), "SCAN")
            pdf_path = root / "hybrid_and_scan.pdf"
            out_dir = root / "out"

            c = canvas.Canvas(str(pdf_path), pagesize=(400, 500))
            # Page 1: Hybrid (top text, middle figure, bottom text)
            c.drawString(40, 440, "TOP_EMBEDDED_HEADER")
            c.drawImage(ImageReader(str(fig_png)), 80, 200, width=220, height=130)
            c.drawString(40, 80, "BOTTOM_EMBEDDED_FOOTER")
            c.showPage()
            # Page 2: Pure scanned page
            c.drawImage(ImageReader(str(scan_png)), 0, 0, width=400, height=500)
            c.showPage()
            c.save()

            ocr_calls: list[tuple[str, tuple[int, int]]] = []

            from unittest import mock

            def _fake_run_ocr(inputname, img, **kwargs):
                h, w = img.shape[:2]
                ocr_calls.append((inputname, (w, h)))
                if "_img" in inputname:
                    text = "MIDDLE_FIGURE_OCR_TEXT"
                else:
                    text = "SCANNED_PAGE_2_OCR_TEXT"
                y_box = max(10, int(h * 0.30))
                h_box = max(30, int(h * 0.28))
                return {
                    "img_name": inputname,
                    "img_width": w,
                    "img_height": h,
                    "text": text,
                    "markdown": text,
                    "markdown_text": text,
                    "markdown_styles": {},
                    "text_layer_lines": [
                        {
                            "x": 10,
                            "y": y_box,
                            "width": max(1, w - 20),
                            "height": h_box,
                            "text": text,
                            "is_vertical": False,
                        }
                    ],
                    "json_lines": [
                        {
                            "boundingBox": [[10, y_box], [10, y_box + h_box], [w - 10, y_box], [w - 10, y_box + h_box]],
                            "id": 0,
                            "isVertical": "false",
                            "text": text,
                            "isTextline": "true",
                            "confidence": 0.99,
                        }
                    ],
                    "page_xml": (
                        f'<PAGE IMAGENAME="{inputname}" WIDTH="{w}" HEIGHT="{h}">'
                        f'<LINE TYPE="本文" X="10" Y="{y_box}" WIDTH="{max(1, w - 20)}" HEIGHT="{h_box}" '
                        f'CONF="0.99" STRING="{text}"/></PAGE>'
                    ),
                }

            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                svc._load_runtime_modules()
                svc._models_ready = True
                svc._table_ready = False

                svc.prepare_input_file(str(pdf_path))
                with mock.patch.object(svc._ocr, "_run_ocr_on_image_array", side_effect=_fake_run_ocr):
                    res = svc.run_ocr(
                        output_dir=str(out_dir),
                        config_override={
                            "pdf_input_mode": "smart",
                            "pdf_page_output": False,
                            "pdf_resolution": 150,
                            "txt": True,
                            "markdown": True,
                            "docx": True,
                            "json": True,
                            "xml": True,
                            "tei": False,
                            "pdf": True,
                            "visualize": False,
                        },
                    )
                eff_dir = out_dir / "hybrid_and_scan"
                self.assertEqual(Path(res["effective_output_dir"]), eff_dir)
                self.assertTrue((eff_dir / "hybrid_and_scan_text.pdf").is_file())
                self.assertTrue((eff_dir / "hybrid_and_scan.docx").is_file())
                self.assertEqual(res["completed"], 2)
                self.assertEqual(
                    res["pdf_summary"],
                    {"embedded_text": 0, "hybrid": 1, "full_ocr": 1},
                )
                # Confirm page 1 OCR'd ONLY the cropped figure (smaller than full page 400x500pt @150dpi)
                self.assertEqual(len(ocr_calls), 2)
                crop_name, (cw, ch) = ocr_calls[0]
                full_name, (fw, fh) = ocr_calls[1]
                self.assertIn("_img01", crop_name)
                self.assertLess(cw, fw)
                self.assertLess(ch, fh)
                self.assertNotIn("_img", full_name)

                # Confirm reading-order merge on Page 1 + sequential Page 2 append
                p1_text = res["results"][0]["plain_text"]
                self.assertIn("TOP_EMBEDDED_HEADER", p1_text)
                self.assertIn("MIDDLE_FIGURE_OCR_TEXT", p1_text)
                self.assertIn("BOTTOM_EMBEDDED_FOOTER", p1_text)
                self.assertLess(
                    p1_text.index("TOP_EMBEDDED_HEADER"),
                    p1_text.index("MIDDLE_FIGURE_OCR_TEXT"),
                )
                self.assertLess(
                    p1_text.index("MIDDLE_FIGURE_OCR_TEXT"),
                    p1_text.index("BOTTOM_EMBEDDED_FOOTER"),
                )

                combined_txt = (eff_dir / "hybrid_and_scan.txt").read_text(encoding="utf-8")
                self.assertLess(
                    combined_txt.index("BOTTOM_EMBEDDED_FOOTER"),
                    combined_txt.index("SCANNED_PAGE_2_OCR_TEXT"),
                )
                self.assertEqual(list(eff_dir.glob(".ndlocr_tmp_*")), [])
            finally:
                svc.cleanup()

    def test_docx_writer_ooxml_validity_page_breaks_and_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "report.docx"
            write_docx_document(
                target,
                [
                    {
                        "label": "Page 1",
                        "text": "第1ページの本文\n2行目 <test> & 'quote'",
                        "table_htmls": ["<table><tr><th>項目</th><th>値</th></tr><tr><td>A</td><td>100</td></tr></table>"],
                    },
                    {
                        "label": "Page 2",
                        "text": "第2ページの本文",
                        "table_htmls": [],
                    },
                ],
            )
            self.assertTrue(target.is_file())
            with zipfile.ZipFile(target, "r") as zf:
                names = set(zf.namelist())
                self.assertTrue(
                    {"[Content_Types].xml", "_rels/.rels", "word/document.xml", "word/styles.xml"}.issubset(names)
                )
                xml_bytes = zf.read("word/document.xml")
                # Must parse cleanly as well-formed XML
                ET.fromstring(xml_bytes)
                xml_str = xml_bytes.decode("utf-8")
                self.assertIn("第1ページの本文", xml_str)
                self.assertIn("第2ページの本文", xml_str)
                self.assertIn("<w:tbl>", xml_str)
                self.assertIn("100", xml_str)
                self.assertEqual(xml_str.count('w:type="page"'), 1)
                # Japanese-first language tag so Word / LibreOffice / Google Docs pick Japanese
                # (not Chinese) glyph variants for kanji even when Yu Gothic is unavailable.
                styles_xml = zf.read("word/styles.xml").decode("utf-8")
                ET.fromstring(styles_xml.encode("utf-8"))
                self.assertIn('w:eastAsia="ja-JP"', styles_xml)
                self.assertLess(styles_xml.index("<w:szCs"), styles_xml.index("<w:lang"))

    def test_docx_writer_registry_style_rowspan_colspan_and_inline_placement(self) -> None:
        """Verify complex Japanese registry (登記簿) tables with rowspan, colspan,
        multi-line <br> cells, and inline placement produce strictly valid OOXML."""
        w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        registry_html = """
        <table class="tablecenternet">
          <tbody>
            <tr>
              <th colspan="3">表題部（土地の表示）</th>
            </tr>
            <tr>
              <td rowspan="2">所在</td>
              <td>東京都千代田区<br>永田町一丁目</td>
              <td>地番 1番</td>
            </tr>
            <tr>
              <td colspan="2">地目 宅地 / 地積 123.45㎡</td>
            </tr>
            <tr>
              <td rowspan="2" colspan="2">甲区（所有権に関する事項）<br>順位番号 1</td>
              <td>所有権移転</td>
            </tr>
            <tr>
              <td>所有者 山田太郎</td>
            </tr>
          </tbody>
        </table>
        """
        token = "NDLOCRDOCXTABLE_REGISTRY_1"
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "tokibo.docx"
            write_docx_document(
                target,
                [
                    {
                        "label": "Page 1",
                        "text": f"# 全部事項証明書\n\n{token}\n\n以上",
                        "table_tokens": {token: registry_html},
                        "markdown_source": True,
                    }
                ],
                include_page_headers=False,
            )
            with zipfile.ZipFile(target, "r") as zf:
                xml_bytes = zf.read("word/document.xml")
                root = ET.fromstring(xml_bytes)
                xml_str = xml_bytes.decode("utf-8")

                # Verify inline placement order & no leaked tokens or markdown markers
                self.assertNotIn(token, xml_str)
                self.assertNotIn("# 全部事項証明書", xml_str)
                self.assertLess(xml_str.index("全部事項証明書"), xml_str.index("<w:tbl>"))
                self.assertLess(xml_str.index("</w:tbl>"), xml_str.index("以上"))

                # Verify gridSpan (colspan) and vMerge (rowspan) elements
                self.assertIn('<w:gridSpan w:val="3"/>', xml_str)
                self.assertIn('<w:gridSpan w:val="2"/>', xml_str)
                self.assertIn('<w:vMerge w:val="restart"/>', xml_str)
                self.assertIn("<w:vMerge/>", xml_str)
                self.assertIn("東京都千代田区", xml_str)
                self.assertIn("永田町一丁目", xml_str)
                self.assertIn("所有者 山田太郎", xml_str)

                # Strict OOXML invariant: every <w:tr> must sum to the exact grid column count (3)
                tbl = root.find(f".//{w_ns}tbl")
                assert tbl is not None
                grid_cols = tbl.findall(f"{w_ns}tblGrid/{w_ns}gridCol")
                self.assertEqual(len(grid_cols), 3)
                for row_idx, tr in enumerate(tbl.findall(f"{w_ns}tr")):
                    col_sum = 0
                    for tc in tr.findall(f"{w_ns}tc"):
                        gs = tc.find(f"{w_ns}tcPr/{w_ns}gridSpan")
                        col_sum += int(gs.attrib[f"{w_ns}val"]) if gs is not None else 1
                        # Every cell must contain at least one <w:p> per OOXML spec
                        self.assertGreaterEqual(len(tc.findall(f"{w_ns}p")), 1)
                    self.assertEqual(col_sum, 3, f"Row {row_idx} column width mismatch")

    def test_service_builds_docx_with_inline_tablecenternet_tables_without_duplication(self) -> None:
        """Verify NdlOcrBackendService wires TableCenterNet cells/HTML inline into .docx
        without duplicating cell text in surrounding paragraphs."""
        with tempfile.TemporaryDirectory() as tmpdir:
            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                svc._load_runtime_modules()

                page_xml = (
                    '<PAGE IMAGENAME="reg.png" WIDTH="800" HEIGHT="1000">'
                    '<LINE TYPE="本文" ORDER="0" X="50" Y="40" WIDTH="300" HEIGHT="30" CONF="0.99" STRING="登記簿見出し"/>'
                    '<BLOCK TYPE="表組" X="40" Y="100" WIDTH="700" HEIGHT="300">'
                    '<LINE TYPE="本文" ORDER="1" X="60" Y="120" WIDTH="100" HEIGHT="25" CONF="0.99" STRING="所在"/>'
                    '<LINE TYPE="本文" ORDER="2" X="220" Y="120" WIDTH="200" HEIGHT="25" CONF="0.99" STRING="千代田区1-1"/>'
                    "</BLOCK>"
                    '<LINE TYPE="本文" ORDER="3" X="50" Y="460" WIDTH="200" HEIGHT="30" CONF="0.99" STRING="末尾注記"/>'
                    "</PAGE>"
                )
                page_result = {
                    "page_xml": page_xml,
                    "text": "登記簿見出し\n所在\n千代田区1-1\n末尾注記",
                    "json_lines": [
                        {"id": 1, "boundingBox": [[60, 120], [60, 145], [160, 120], [160, 145]], "text": "所在"},
                        {"id": 2, "boundingBox": [[220, 120], [220, 145], [420, 120], [420, 145]], "text": "千代田区1-1"},
                    ],
                }
                # Pass a TableCenterNet-style table dict with `cells` ONLY (no prebuilt `html` key)
                page_tables = [
                    {
                        "table_index": 1,
                        "layout_bbox": [40, 100, 740, 400],
                        "cells": [
                            {
                                "score": 0.98,
                                "bbox": [50, 110, 180, 260],
                                "logic_axis_0based": [0, 0, 0, 1],
                                "_ocr_lines": [{"id": 1, "boundingBox": [[60, 120], [60, 145], [160, 120], [160, 145]], "text": "所在"}],
                            },
                            {
                                "score": 0.97,
                                "bbox": [190, 110, 720, 180],
                                "logic_axis_0based": [1, 2, 0, 0],
                                "_ocr_lines": [{"id": 2, "boundingBox": [[220, 120], [220, 145], [420, 120], [420, 145]], "text": "千代田区1-1"}],
                            },
                            {
                                "score": 0.96,
                                "bbox": [190, 190, 720, 260],
                                "logic_axis_0based": [1, 2, 1, 1],
                                "_ocr_lines": [{"id": 3, "boundingBox": [[220, 200], [220, 225], [420, 200], [420, 225]], "text": "宅地"}],
                            },
                        ],
                    }
                ]
                payload = svc._build_docx_page_payload("reg.png", page_result, page_tables)
                out_docx = Path(tmpdir) / "reg.docx"
                write_docx_document(out_docx, [payload], include_page_headers=False)

                with zipfile.ZipFile(out_docx, "r") as zf:
                    xml_str = zf.read("word/document.xml").decode("utf-8")
                    ET.fromstring(xml_str.encode("utf-8"))
                    self.assertIn("<w:tbl>", xml_str)
                    self.assertIn('<w:vMerge w:val="restart"/>', xml_str)
                    self.assertIn('<w:gridSpan w:val="2"/>', xml_str)
                    self.assertLess(xml_str.index("登記簿見出し"), xml_str.index("<w:tbl>"))
                    self.assertLess(xml_str.index("</w:tbl>"), xml_str.index("末尾注記"))
                    # Table text must appear ONLY inside <w:tbl>, not duplicated outside
                    before_tbl = xml_str.split("<w:tbl>")[0]
                    after_tbl = xml_str.split("</w:tbl>")[-1]
                    self.assertNotIn("千代田区1-1", before_tbl)
                    self.assertNotIn("千代田区1-1", after_tbl)
            finally:
                svc.cleanup()

    def test_folio_labelled_as_running_head_is_not_used_as_footer_text(self) -> None:
        """DEIMv2 labels some scanned folios (`8/82`) as `柱`. That one page's folio must
        not become the document footer (DOCX showed `8/82   12 / 161` on every page)."""
        from ndlocr_gpui_bridge.header_footer import extract_headers_footers

        def page(n: int, folio_type: str) -> Dict[str, Any]:
            return {
                "img_height": 1000,
                "page_xml": (
                    '<OCRDATASET><PAGE HEIGHT="1000">'
                    f'<LINE TYPE="柱" X="10" Y="20" WIDTH="300" HEIGHT="20" STRING="東京都千代田区丸の内一丁目1番1号"/>'
                    f'<LINE TYPE="本文" X="10" Y="400" WIDTH="300" HEIGHT="20" STRING="本文{n}"/>'
                    f'<LINE TYPE="本文" X="10" Y="980" WIDTH="300" HEIGHT="20" STRING="整理番号ア123456*下線のあるものは抹消事項であることを示す。"/>'
                    f'<LINE TYPE="{folio_type}" X="800" Y="980" WIDTH="60" HEIGHT="20" STRING="{n}/82"/>'
                    "</PAGE></OCRDATASET>"
                ),
            }

        pages = [page(n, "柱" if n % 2 else "ノンブル") for n in range(1, 9)]
        info = extract_headers_footers(pages)
        self.assertEqual(info.footer_text, "整理番号ア123456*下線のあるものは抹消事項であることを示す。")
        self.assertEqual(info.header_text, "東京都千代田区丸の内一丁目1番1号")
        self.assertTrue(info.has_page_numbers)
        self.assertEqual(info.page_number_position, "footer")
        for pr in info.cleaned_page_results:
            self.assertNotIn("/82", pr["markdown_text"])
            self.assertIn("本文", pr["markdown_text"])

        # A folio-only footer never becomes the footer text.
        only_folios = extract_headers_footers(
            [
                {
                    "img_height": 1000,
                    "page_xml": (
                        '<OCRDATASET><PAGE HEIGHT="1000">'
                        f'<LINE TYPE="本文" X="10" Y="400" WIDTH="300" HEIGHT="20" STRING="本文{n}"/>'
                        f'<LINE TYPE="柱" X="800" Y="980" WIDTH="60" HEIGHT="20" STRING="{n}/82"/>'
                        "</PAGE></OCRDATASET>"
                    ),
                }
                for n in range(1, 6)
            ]
        )
        self.assertEqual(only_folios.footer_text, "")
        self.assertTrue(only_folios.has_page_numbers)

    @staticmethod
    def _docx_sections_header_footer(docx_path) -> List[Dict[str, List[str]]]:
        """Per Word section (= per source page): its header/footer rows as shown, with
        `\t` for the centre/right tab stops; also fails on any PAGE/NUMPAGES field."""
        import re

        with zipfile.ZipFile(docx_path) as zf:
            doc = zf.read("word/document.xml").decode("utf-8")
            rels = zf.read("word/_rels/document.xml.rels").decode("utf-8")
            targets = dict(re.findall(r'Id="([^"]+)"[^>]*Target="([^"]+)"', rels))
            parts = {
                rid: zf.read(f"word/{t}").decode("utf-8")
                for rid, t in targets.items()
                if t.startswith(("header", "footer"))
            }
        for xml in parts.values():
            if 'w:instr="PAGE"' in xml or 'w:instr="NUMPAGES"' in xml:
                raise AssertionError("Word page-number field found in header/footer")

        def rows(xml: str) -> List[str]:
            out = []
            for para in re.findall(r"<w:p[ >].*?</w:p>|<w:p/>", xml):
                text = "".join(
                    "\t" if tok == "<w:tab/>" else re.sub(r"<[^>]+>", "", tok)
                    for tok in re.findall(r"<w:tab/>|<w:t[ >][^<]*</w:t>", para)
                )
                if text.strip():
                    out.append(text)
            return out

        sections = []
        for sect in re.findall(r"<w:sectPr>(.*?)</w:sectPr>", doc):
            hdr = re.search(r'headerReference w:type="default" r:id="([^"]+)"', sect)
            ftr = re.search(r'footerReference w:type="default" r:id="([^"]+)"', sect)
            sections.append(
                {
                    "header": rows(parts[hdr.group(1)]) if hdr else [],
                    "footer": rows(parts[ftr.group(1)]) if ftr else [],
                }
            )
        return sections

    def test_running_footer_found_despite_ocr_variants_and_junk_folio_dropped(self) -> None:
        """Observed on a real 82-page registry: the printed footer row `整理番号… *下線の
        あるものは抹消事項であることを示す。  N/82` is OCR'd with per-page variants
        (misread kanji, punctuation, the folio merged into the same line or truncated).
        Each page's footer is still recognised and kept per page, left text and right folio
        split; a `ノンブル` that is Latin gibberish from the ground pattern is dropped."""
        variants = [
            "整理番号ア123456 *下線のあるものは抹消事項であることを示す。",
            "整理番号ア123456□※下線のあるものは抹消事項であることを示す。",
            "整理番号,ア12.3456」*下黒のあるものは抹消事項であることを示す。",
            "整理番号ア123456 *下線のあるものは採消事項であることを示す。  4/6",
            "整理番号ア1・23456※下県のあるものは抹消事項であることを示す。",
            "整理番号ア123456*下線のあるものは抹消事項であることを示す.",
        ]
        pages = []
        for i, footer in enumerate(variants, start=1):
            lines = [
                f'<LINE TYPE="本文" X="100" Y="300" WIDTH="600" HEIGHT="20" STRING="本文{i}行目"/>',
                f'<LINE TYPE="本文" X="120" Y="985" WIDTH="560" HEIGHT="14" STRING="{footer}"/>',
            ]
            if i != 4:
                lines.append(f'<LINE TYPE="ノンブル" X="730" Y="985" WIDTH="40" HEIGHT="14" STRING="{i}/6"/>')
            if i == 2:
                lines.append('<LINE TYPE="ノンブル" X="720" Y="996" WIDTH="60" HEIGHT="4" STRING="for ationd anter mented of of"/>')
            pages.append(
                {
                    "img_height": 1000,
                    "img_width": 800,
                    "page_xml": '<PAGE WIDTH="800" HEIGHT="1000">' + "".join(lines) + "</PAGE>",
                }
            )
        info = extract_headers_footers(pages)
        for i, (region, cleaned) in enumerate(zip(info.page_regions, info.cleaned_page_results), 1):
            texts = [d["text"] for d in region["footer"]]
            self.assertIn(f"{i}/6", texts, texts)
            self.assertTrue(any("整理番号" in t for t in texts), texts)
            self.assertNotIn("整理番号", cleaned["markdown_text"])
            self.assertIn(f"本文{i}行目", cleaned["markdown_text"])
            self.assertFalse(any("ationd" in t for t in texts))
            self.assertNotIn("ationd", cleaned["markdown_text"])
        # The merged line's folio is split off to the right-hand side
        merged = info.page_regions[3]["footer"]
        self.assertEqual(
            [d["text"] for d in merged],
            ["整理番号ア123456 *下線のあるものは採消事項であることを示す。", "4/6"],
        )
        self.assertGreater(merged[1]["x0_ratio"], 0.7)

        with tempfile.TemporaryDirectory() as tmpdir:
            out = Path(tmpdir) / "f.docx"
            write_docx_document(
                out,
                [{"text": p["markdown_text"]} for p in info.cleaned_page_results],
                page_regions=info.page_regions,
            )
            sections = self._docx_sections_header_footer(out)
            self.assertEqual(sections[3]["footer"], [
                "\t整理番号ア123456 *下線のあるものは採消事項であることを示す。\t4/6"
            ])
            self.assertTrue(all(s["footer"][-1].endswith(f"\t{i}/6") for i, s in enumerate(sections, 1)))

    def test_printed_underlines_detected_and_reproduced_only_in_markdown_and_word(self) -> None:
        """Printed underlines (登記簿の抹消下線) are detected under the text they mark and
        reproduced as `<u>` / Word `<w:u>`; table cell borders below a label, a dashed
        separator and non-underlined lines are not taken for underlines; plain text never
        carries the marks."""
        import cv2
        import numpy as np
        from ndlocr_gpui_bridge.underline import (
            UL_CLOSE,
            UL_OPEN,
            detect_underlines,
            mark_underlined,
            marked_page_xml,
            strip_underline_marks,
            to_html_underline,
        )

        img = np.full((700, 1400, 3), 255, dtype=np.uint8)

        def text_row(x0, y0, n, h=30):
            # kanji-like glyphs: strokes reaching down to the baseline, each glyph separate
            for k in range(n):
                gx = x0 + k * 34
                cv2.line(img, (gx, y0 + 4), (gx + 26, y0 + 4), (20, 20, 20), 2)
                cv2.line(img, (gx + 3, y0 + 14), (gx + 23, y0 + 14), (20, 20, 20), 2)
                cv2.line(img, (gx + 13, y0), (gx + 13, y0 + h), (20, 20, 20), 2)
                cv2.line(img, (gx + 4, y0 + h), (gx + 22, y0 + h - 8), (20, 20, 20), 2)

        # 1. underlined line (whole), 2. half underlined, 3. plain, 4. dashed below,
        # 5. label inside a ruled cell (border runs grid line to grid line)
        text_row(100, 40, 20)
        cv2.line(img, (100, 76), (100 + 20 * 34 - 8, 76), (0, 0, 0), 2)
        text_row(100, 140, 20)
        cv2.line(img, (100 + 10 * 34, 176), (100 + 20 * 34 - 8, 176), (0, 0, 0), 2)
        text_row(100, 240, 20)
        text_row(100, 340, 20)
        for x in range(100, 100 + 20 * 34, 24):
            cv2.line(img, (x, 378), (x + 12, 378), (0, 0, 0), 2)
        cv2.rectangle(img, (80, 430), (420, 520), (0, 0, 0), 2)  # cell with its own borders
        text_row(95, 470, 8)
        boxes = [(100, 40, 680, 30), (100, 140, 680, 30), (100, 240, 680, 30), (100, 340, 680, 30), (95, 470, 270, 30)]
        texts = ["抹消された目的の記載事項です", "前半は現在で後半は抹消済みです", "下線の無い現在の事項です", "破線の上の行です", "会社法人等番号"]
        lines = "".join(
            f'<LINE TYPE="本文" X="{x}" Y="{y}" WIDTH="{w}" HEIGHT="{h}" STRING="{t}"/>'
            for (x, y, w, h), t in zip(boxes, texts)
        )
        page = {"page_xml": f'<PAGE WIDTH="1400" HEIGHT="700">{lines}</PAGE>', "text": "\n".join(texts)}
        out = detect_underlines(page, img)
        spans = [el.get("UNDERLINE") for el in ET.fromstring(out["page_xml"]).iter("LINE")]
        self.assertIsNotNone(spans[0])
        s0, e0 = (float(v) for v in spans[0].split(","))
        self.assertLess(s0, 0.06)
        self.assertGreater(e0, 0.94)
        s1, e1 = (float(v) for v in spans[1].split(","))
        self.assertAlmostEqual(s1, 0.5, delta=0.08)
        self.assertEqual(spans[2:], [None, None, None])
        self.assertEqual(out["text"], page["text"])  # plain text untouched

        marked = marked_page_xml(out["page_xml"])
        self.assertIn(f"{UL_OPEN}抹消された目的の記載事項です{UL_CLOSE}", marked)
        self.assertEqual(
            to_html_underline(mark_underlined("前半は現在で後半は抹消済み", (0.5, 1.0))),
            "前半は現在で<u>後半は抹消済み</u>",
        )
        self.assertEqual(strip_underline_marks(marked), ET.tostring(ET.fromstring(out["page_xml"]), encoding="unicode"))

        # Word: underline marks / <u> become <w:u>, never visible characters
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "u.docx"
            write_docx_document(
                path,
                [
                    {
                        "text": "現在の事項\n<u>抹消事項</u>\n前半" + UL_OPEN + "後半" + UL_CLOSE,
                        "table_htmls": [
                            '<table><colgroup><col style="width:20%"/><col style="width:80%"/></colgroup>'
                            "<tr><td>目的</td><td><u>1.太陽光発電</u><br/>2.風力発電</td></tr></table>"
                        ],
                    }
                ],
            )
            with zipfile.ZipFile(path) as zf:
                doc = zf.read("word/document.xml").decode("utf-8")
        self.assertNotIn(UL_OPEN, doc)
        self.assertNotIn("&lt;u&gt;", doc)
        for underlined in ("抹消事項", "後半", "1.太陽光発電"):
            self.assertRegex(doc, r'<w:u w:val="single"/></w:rPr><w:t[^>]*>' + re.escape(underlined) + "<")
        for plain in ("現在の事項", "前半", "2.風力発電", "目的"):
            self.assertRegex(doc, r"(?<!<w:u w:val=\"single\"/></w:rPr>)<w:t[^>]*>" + re.escape(plain) + "<")
        # Printed column proportions (20% / 80%) and black rules
        widths = [int(w) for w in re.findall(r'<w:gridCol w:w="(\d+)"/>', doc)]
        self.assertEqual(len(widths), 2)
        self.assertAlmostEqual(widths[0] / sum(widths), 0.2, delta=0.01)
        self.assertIn('w:color="000000"', doc)

    def test_registry_continuation_page_frame_with_faint_divider_becomes_two_column_table(self) -> None:
        """A registry continuation page: one large ruled frame whose label/content divider
        is printed faintly (broken into dots on a 1-bit scan) and whose label column is
        empty. It is still reproduced as a 2-column table, with column widths in proportion
        to the printed rules and the underlined (抹消) lines marked only in Markdown/HTML;
        a column of left-aligned text is not mistaken for a divider."""
        import cv2
        import numpy as np
        from ndlocr_gpui_bridge.scan_preprocess import build_scanned_ruled_table_layout

        w, h = 2480, 3508
        img = np.full((h, w, 3), 255, dtype=np.uint8)
        fx0, fy0, fx1, fy1, div = 300, 440, 2260, 3330, 680
        cv2.rectangle(img, (fx0, fy0), (fx1, fy1), (0, 0, 0), 4)
        for y in range(fy0, fy1, 9):  # faint dotted divider (~1/3 ink)
            cv2.line(img, (div, y), (div, y + 2), (0, 0, 0), 3)
        lines_xml = []
        for k in range(50):
            y = fy0 + 30 + k * 56
            # left-aligned text column: glyph strokes starting at the same x on every row
            for g in range(30):
                gx = 760 + g * 46
                cv2.line(img, (gx, y), (gx, y + 36), (20, 20, 20), 3)
                cv2.line(img, (gx, y + 18), (gx + 34, y + 18), (20, 20, 20), 3)
            if k < 6:  # first six lines are cancelled (underlined)
                cv2.line(img, (760, y + 44), (760 + 30 * 46 - 12, y + 44), (0, 0, 0), 3)
            lines_xml.append(
                f'<LINE TYPE="本文" X="760" Y="{y}" WIDTH="{30 * 46 - 12}" HEIGHT="38" STRING="本文の行{k:02d}です"/>'
            )
        page_xml = f'<PAGE WIDTH="{w}" HEIGHT="{h}">' + "".join(lines_xml) + "</PAGE>"
        from ndlocr_gpui_bridge.underline import detect_underlines

        page_result = detect_underlines({"page_xml": page_xml, "text": ""}, img)
        res = build_scanned_ruled_table_layout(img, page_result)
        self.assertIsNotNone(res)
        elements, md, plain, n_tables = res
        self.assertEqual(n_tables, 1)
        tbl = [e for e in elements if e["type"] == "table"][0]
        self.assertEqual(tbl["col_count"], 2)
        widths = [float(v) for v in re.findall(r'<col style="width:([0-9.]+)%"/>', tbl["html"])]
        self.assertEqual(len(widths), 2)
        self.assertAlmostEqual(widths[0], 100.0 * (div - fx0) / (fx1 - fx0), delta=1.5)
        # The printed frame's position is kept, and it -- not the text in the (empty-left)
        # frame -- sets the Word page's left margin (it was ~220pt from the text alone)
        fr = tbl["frame_ratio"]
        self.assertAlmostEqual(fr[0], fx0 / w, delta=0.005)
        self.assertAlmostEqual(fr[2], fx1 / w, delta=0.005)
        from ndlocr_gpui_bridge.source_metrics import page_text_metrics, table_frames

        a4 = (595.0, 842.0)
        self.assertGreater(page_text_metrics(page_xml, a4)["margins_pt"][0], 150.0)
        left = page_text_metrics(page_xml, a4, frames=table_frames(elements))["margins_pt"][0]
        self.assertAlmostEqual(left, fx0 * 595.0 / w, delta=2.0)
        self.assertIn("<u>本文の行00です</u>", tbl["html"])
        self.assertIn("<u>本文の行05です</u>", md)
        self.assertNotIn("<u>本文の行06です</u>", md)
        self.assertNotIn("<u>", plain)
        self.assertIn("本文の行00です", plain)

    def test_text_pdf_line_split_into_runs_is_output_as_one_line_in_reading_order(self) -> None:
        """A text PDF (e.g. exported from Word) often stores one printed line as several
        runs: numbering, text, and punctuation whose box sits low in the line. Those runs
        must come out as that one line, in order -- not one run per line with 「、」 and
        「。」 pushed to lines of their own. Blank space printed in a line is kept (wide gaps
        as a full-width space); OCR lines and vertical pages are left as they are."""
        from ndlocr_gpui_bridge.pdf_pipeline import TextBlock, _blocks_to_page_result

        def tb(x0, y0, x1, y1, text, source="embedded"):
            return TextBlock(x0=x0, y0=y0, x1=x1, y1=y1, text=text, source=source, font_size=10.0)

        # Line 1 (y 53-63): "(1)" + text + 「、」(box low: y 60-63) + text
        # Line 2 (y 66-74): text + 「。」 (box low)
        # Line 3: 「甲」 + wide printed space + 「：住所」 (signature block)
        # Line 4: a full-width-wide numbering "2．" right before its text
        blocks = [
            tb(114, 53, 124, 63, "(1)"),
            tb(133, 53, 298, 63, "本書の内容を第三者に開示する場合"),
            tb(300, 60, 302, 63, "、"),
            tb(310, 54, 484, 63, "あらかじめ書面により承諾を得るものと"),
            tb(133, 66, 288, 74, "し、その範囲は必要最小限とする"),
            tb(291, 71, 293, 74, "。"),
            tb(110, 90, 120, 100, "甲"),
            tb(150, 90, 330, 100, "：東京都千代田区一丁目1番1号"),
            tb(93, 110, 98, 120, "2"),
            tb(99, 117, 102, 120, "．"),
            tb(113, 110, 300, 120, "当事者は、本書の定めに従い"),
        ]
        res = _blocks_to_page_result(
            blocks, page_name="p", img_width=600, img_height=850, strategy="embedded_text"
        )
        self.assertEqual(
            res["text"].split("\n"),
            [
                "(1)\u3000本書の内容を第三者に開示する場合、あらかじめ書面により承諾を得るものと",
                "し、その範囲は必要最小限とする。",
                "甲\u3000：東京都千代田区一丁目1番1号",
                "2．当事者は、本書の定めに従い",
            ],
        )
        self.assertEqual(res["page_xml"].count("<LINE "), 4)

        # OCR lines on one baseline (e.g. separate table cells) are not joined
        ocr = [tb(100, 10, 200, 30, "会社法人等番号", "ocr"), tb(220, 10, 400, 30, "0100-01-123456", "ocr")]
        res = _blocks_to_page_result(ocr, page_name="p", img_width=600, img_height=850, strategy="full_ocr")
        self.assertEqual(res["text"].split("\n"), ["会社法人等番号", "0100-01-123456"])

        # Vertical pages keep their column handling
        vert = [
            TextBlock(x0=500, y0=100, x1=512, y1=400, text="縦書きの一行目です", is_vertical=True, font_size=12.0),
            TextBlock(x0=480, y0=100, x1=492, y1=300, text="二行目です", is_vertical=True, font_size=12.0),
        ]
        res = _blocks_to_page_result(
            vert, page_name="p", img_width=600, img_height=850, strategy="embedded_text", writing_direction="vertical"
        )
        self.assertEqual(res["text"].split("\n"), ["縦書きの一行目です", "二行目です"])

    def test_text_pdf_runs_and_punctuation_are_joined_without_invented_spaces(self) -> None:
        """A line written as several runs (「第１条（目的）」「本契約は、」…) in a text PDF is
        read back exactly as printed: no space after 「、」「）」 or before 「（」, whose
        character boxes cover only their ink, and none between runs that touch -- also on
        pages that go through the layout builder (centred title)."""
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from ndlocr_gpui_bridge.pdf_layout import build_digital_pdf_layout
        from ndlocr_gpui_bridge.pdf_pipeline import TextBlock, join_line_runs
        import pypdfium2 as pdfium

        pdfmetrics.registerFont(UnicodeCIDFont("HeiseiMin-W3"))
        runs = ["第１条（目的）", "本契約は、", "甲が乙に委託する業務", "の内容を定める。"]
        line = "".join(runs)
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = Path(tmpdir) / "runs.pdf"
            c = canvas.Canvas(str(pdf_path), pagesize=(595.28, 841.89))
            c.setFont("HeiseiMin-W3", 16)
            c.drawCentredString(297, 780, "業務委託契約書")
            c.setFont("HeiseiMin-W3", 10)
            for i in range(20):
                x = 72.0
                for run in runs:
                    c.drawString(x, 740 - 15 * i, run)
                    x += pdfmetrics.stringWidth(run, "HeiseiMin-W3", 10)
            c.save()
            doc = pdfium.PdfDocument(str(pdf_path))
            try:
                analysis = analyze_pdf_page(doc[0], 0, pdf_mode="smart")
                self.assertEqual([b.text for b in analysis.embedded_blocks[:2]], ["業務委託契約書", line])
                layout = build_digital_pdf_layout(doc[0], analysis)
            finally:
                doc.close()
        self.assertIsNotNone(layout)
        self.assertEqual(layout["plain_text"].split("\n")[:2], ["業務委託契約書", line])

        # Joining runs of one line: touching runs join directly, blank space stays a space
        tb = lambda x0, x1, t: TextBlock(x0=x0, y0=0, x1=x1, y1=10, text=t, font_size=10.0)
        self.assertEqual(join_line_runs([tb(0, 50, "本契約は、"), tb(52, 150, "甲が乙に委託する")]), "本契約は、甲が乙に委託する")
        self.assertEqual(join_line_runs([tb(0, 40, "Total"), tb(44, 80, "amount")]), "Total amount")
        self.assertEqual(join_line_runs([tb(0, 10, "甲"), tb(40, 140, "：東京都")]), "甲\u3000：東京都")

    def test_source_typesetting_is_measured_from_the_page_lines(self) -> None:
        """Margins, type size and line pitch of a source page, in points, from its text
        lines (here a 2x-resolution scan of an A4 page: 10pt type on a 15pt pitch)."""
        from ndlocr_gpui_bridge.source_metrics import page_text_metrics

        def page(lines, vertical=False):
            body = "".join(
                f'<LINE X="{x * 2}" Y="{y * 2}" WIDTH="{w * 2}" HEIGHT="{h * 2}" STRING="{t}"/>'
                for x, y, w, h, t in lines
            )
            return f'<PAGE WIDTH="1190" HEIGHT="1684">{body}</PAGE>'

        a4 = (595.0, 842.0)
        full = [(70, 80 + 15 * i, 400, 11, "あ" * 40) for i in range(48)]  # 40 chars x 10pt
        m = page_text_metrics(page(full), a4)
        self.assertAlmostEqual(m["font_pt"], 10.0, delta=0.05)
        self.assertAlmostEqual(m["pitch_pt"], 15.0, delta=0.05)
        left, top, right, bottom = m["margins_pt"]
        self.assertEqual((left, top), (70.0, 80.0))
        self.assertAlmostEqual(right, 595 - 470, delta=0.01)
        self.assertAlmostEqual(bottom, min(842 - (80 + 15 * 47 + 11), 80), delta=0.01)

        # A partly filled page: bottom/right margins are not taken from the empty space
        sparse = [(70, 80 + 15 * i, 200, 11, "あ" * 20) for i in range(5)]
        m = page_text_metrics(page(sparse), a4)
        self.assertEqual(m["margins_pt"], (70.0, 80.0, 70.0, 80.0))
        self.assertAlmostEqual(m["font_pt"], 10.0, delta=0.05)

        # Latin-only text: type size is not guessed from line width
        latin = [(70, 80 + 15 * i, 400, 11, "The quick brown fox jumps") for i in range(10)]
        self.assertIsNone(page_text_metrics(page(latin), a4)["font_pt"])

        # 縦書き: columns run down the page and advance right to left
        cols = [(500 - 18 * i, 80, 11, 400, "あ" * 40) for i in range(20)]
        m = page_text_metrics(page(cols, vertical=True), a4, vertical=True)
        self.assertAlmostEqual(m["font_pt"], 10.0, delta=0.05)
        self.assertAlmostEqual(m["pitch_pt"], 18.0, delta=0.05)

    def test_registry_table_frame_sets_the_text_area_and_the_word_table_position(self) -> None:
        """A registry (登記簿) page is one large ruled table on A4. Its text sits inside the
        cells, a little in from the printed rules, so measuring the text area from the text
        alone made the left margin too wide and set the Word table off to the right. The
        table's printed frame now bounds the text area, and the Word table is placed at the
        frame's own position and width."""
        from ndlocr_gpui_bridge.source_metrics import page_text_metrics, table_frames

        a4 = (595.0, 842.0)
        # 2x-resolution scan; frame x 40..555pt, y 100..780pt; label column text at x=50,
        # content text from x=140 with ragged right ends
        frame = (40 / 595, 100 / 842, 555 / 595, 780 / 842)
        lines = [(50, 110 + 30 * i, 70, 11, "所在地番") for i in range(20)]
        lines += [(140, 110 + 30 * i, 300 + (i % 5) * 20, 11, "あ" * 30) for i in range(20)]
        body = "".join(
            f'<LINE X="{x * 2}" Y="{y * 2}" WIDTH="{w * 2}" HEIGHT="{h * 2}" STRING="{t}"/>'
            for x, y, w, h, t in lines
        )
        page_xml = f'<PAGE WIDTH="1190" HEIGHT="1684">{body}</PAGE>'
        elements = [{"type": "table", "html": "<table></table>", "frame_ratio": frame}]
        self.assertEqual(len(table_frames(elements)), 1)

        # text alone: left margin at the text (50pt), right mirrored from it
        self.assertEqual(page_text_metrics(page_xml, a4)["margins_pt"][0], 50.0)
        m = page_text_metrics(page_xml, a4, frames=table_frames(elements))
        left, top, right, _bottom = m["margins_pt"]
        self.assertAlmostEqual(left, 40.0, delta=0.05)
        self.assertAlmostEqual(top, 100.0, delta=0.05)
        self.assertAlmostEqual(right, 40.0, delta=0.05)

        html = (
            '<table><colgroup><col style="width:20%"/><col style="width:80%"/></colgroup>'
            "<tr><td>所在</td><td>千代田区</td></tr></table>"
        )

        def word_tables(frame_ratio):
            with tempfile.TemporaryDirectory() as tmpdir:
                path = Path(tmpdir) / "r.docx"
                write_docx_document(
                    path,
                    [{
                        "text": "",
                        "layout_elements": [{"type": "table", "html": html, "frame_ratio": frame_ratio}],
                        "page_size_pt": a4,
                        "text_metrics": m,
                    }],
                    include_page_headers=False,
                )
                with zipfile.ZipFile(path) as zf:
                    doc = zf.read("word/document.xml").decode("utf-8")
            return re.findall(r"<w:tblPr>(.*?)</w:tblPr>", doc), doc

        # the frame fills the text area: full width from the left margin, no indent
        (tblpr,), doc = word_tables(frame)
        self.assertIn('<w:pgMar w:top="2000" w:right="800" w:bottom="1240" w:left="800"', doc)
        self.assertIn('<w:tblW w:w="10300" w:type="dxa"/>', tblpr)  # 595pt = 11900tw, - 2 * 800
        self.assertNotIn("tblInd", tblpr)
        # a narrower frame further in keeps its printed position and width
        (tblpr,), _ = word_tables((100 / 595, 0.2, 400 / 595, 0.5))
        self.assertIn('<w:tblInd w:w="1200" w:type="dxa"/>', tblpr)  # (100 - 40) pt
        self.assertIn('<w:tblW w:w="6000" w:type="dxa"/>', tblpr)  # 300 pt
        # CT_TblPr element order (Word rejects out-of-order properties)
        order = [t for t in re.findall(r"<w:(\w+)", tblpr) if t in ("tblW", "tblInd", "tblBorders", "tblLayout", "tblCellMar")]
        self.assertEqual(order, ["tblW", "tblInd", "tblBorders", "tblLayout", "tblCellMar"])
        # without a frame (older results, detected-table tokens): full text width as before
        (tblpr,), _ = word_tables(None)
        self.assertIn('<w:tblW w:w="10300" w:type="dxa"/>', tblpr)

    def test_word_page_set_in_source_margins_type_size_and_line_pitch(self) -> None:
        """With the source's typesetting measured, the Word section takes the source's
        margins, its type size and its line pitch (exact), and only shrinks the type when
        the page would still overflow; room is kept for the printed header."""
        metrics = {"margins_pt": (93.0, 59.0, 89.0, 54.0), "font_pt": 9.6, "pitch_pt": 11.4}
        lines = "\n".join("あ" * 40 for _ in range(55))
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "m.docx"
            write_docx_document(
                path,
                [
                    # a page whose text starts 20pt from the top, under a printed header
                    {"text": lines, "page_size_pt": (595.0, 842.0), "text_metrics": {**metrics, "margins_pt": (93.0, 20.0, 89.0, 54.0)}},
                    {"text": lines + "\n" + lines, "page_size_pt": (595.0, 842.0), "text_metrics": metrics},
                ],
                include_page_headers=False,
                page_regions=[
                    {"header": [{"text": "株式会社サンプル", "x_ratio": 0.2, "x0_ratio": 0.1, "x1_ratio": 0.3, "y_ratio": 0.03}], "footer": []},
                    {"header": [], "footer": []},
                ],
            )
            with zipfile.ZipFile(path) as zf:
                doc = zf.read("word/document.xml").decode("utf-8")
        sects = re.findall(r"<w:sectPr>(.*?)</w:sectPr>", doc)
        margins = [re.search(r'<w:pgMar w:top="(\d+)" w:right="(\d+)" w:bottom="(\d+)" w:left="(\d+)"', x).groups() for x in sects]
        # page 2: the source's margins exactly; page 1: top grows to fit its printed header
        self.assertEqual(margins[1], ("1180", "1780", "1080", "1860"))
        # header 200tw from the edge + one 220tw header row + 60tw gap = 480tw (> 400tw)
        self.assertEqual(margins[0][0], "480")
        bodies = re.split(r"<w:sectPr>.*?</w:sectPr>", doc)[:2]
        size = lambda b: sorted({int(v) for v in re.findall(r'<w:sz w:val="(\d+)"/>', b)} - {2})
        self.assertEqual(size(bodies[0]), [19])  # 9.6pt -> 9.5pt: fits as printed
        self.assertLess(max(size(bodies[1])), 19)  # 110 lines cannot: set smaller
        pitch = re.search(r'w:line="(\d+)" w:lineRule="exact"', bodies[0]).group(1)
        self.assertAlmostEqual(int(pitch), 19 * 10 * 11.4 / 9.6, delta=2)

    def test_word_keeps_each_source_page_on_one_word_page_by_setting_smaller_type(self) -> None:
        """Word page breaks only where the source's pages end: a page whose text would run
        past the Word page is set in smaller type (with exact line pitch) instead of
        spilling onto an extra page; pages that fit keep their size; no text changes.
        (The estimate was checked against Microsoft Word: within 1% on A4/B5/A3 pages
        with prose, ruby and registry tables, all kept to one page each.)"""
        from ndlocr_gpui_bridge import docx_fit

        long_page = "\n".join(
            f"第{i:02d}行 これは原本の一ページに印刷されている本文の行で、Word では溢れてしまう例です。"
            for i in range(60)
        )
        rows = "".join(
            f"<tr><td>項目{i}</td><td><u>抹消された記載{i}</u><br/>現在の記載{i}が長く続く場合の例文です。" + "文" * 60 + "</td></tr>"
            for i in range(18)
        )
        pages = [
            {"text": "短いページ", "page_size_pt": (595.28, 841.89)},
            {"text": long_page, "page_size_pt": (595.28, 841.89)},
            {
                "text": "表のページ",
                "table_htmls": [f'<table><colgroup><col style="width:20%"/><col style="width:80%"/></colgroup>{rows}</table>'],
                "page_size_pt": (515.91, 728.5),
            },
            {"text": "{吾輩|わがはい}は猫である。\n" * 45, "markdown_source": True, "page_size_pt": (595.28, 841.89)},
            # 縦書き: lines run down the page and advance right to left
            {"text": "\n".join(long_page.split("\n")[:36]), "page_size_pt": (595.28, 841.89), "vertical": True},
        ]

        def build(fit: bool) -> str:
            with tempfile.TemporaryDirectory() as tmpdir:
                path = Path(tmpdir) / "fit.docx"
                write_docx_document(path, pages, include_page_headers=False, fit_pages_to_source=fit)
                with zipfile.ZipFile(path) as zf:
                    doc = zf.read("word/document.xml").decode("utf-8")
            ET.fromstring(doc)
            return doc

        fitted, plain = build(True), build(False)
        # Same characters in the same order: only the type size changes
        texts = lambda d: "".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", d))
        self.assertEqual(texts(fitted), texts(plain))
        self.assertNotIn('w:type="page"', fitted)

        sections = re.split(r"<w:sectPr>.*?</w:sectPr>", fitted)[:5]
        sizes = [  # base text sizes (ruby text above it is half size by design)
            sorted({int(v) for v in re.findall(r'<w:sz w:val="(\d+)"/>', re.sub(r"<w:rt>.*?</w:rt>", "", sec))} - {2})
            for sec in sections
        ]
        self.assertEqual(sizes[0], [20])  # fits: unchanged 10pt
        for i in (1, 2, 3, 4):
            self.assertLess(max(sizes[i]), 20, f"page {i + 1} must be set smaller")
            self.assertGreaterEqual(min(sizes[i]), int(20 * docx_fit.MIN_SCALE) - 1)
        # Every body paragraph has an exact line pitch, so Word's layout follows the estimate
        for p in re.findall(r"<w:p>.*?</w:p>", fitted):
            if "<w:sectPr>" not in p:
                self.assertRegex(p, r'w:lineRule="exact"')
        # Schema order Word requires: sz before u in run properties; spacing before jc
        self.assertNotRegex(fitted, r"<w:u [^>]*/><w:sz ")
        self.assertNotRegex(fitted, r"<w:jc [^>]*/><w:spacing ")

        # The estimate of each written page fits its text area
        geos = [_section_geometry(pg) for pg in pages]
        unfitted_sections = re.split(r"<w:p><w:pPr><w:spacing [^>]*/><w:rPr>.*?</w:sectPr></w:pPr></w:p>", plain)
        for i, geo in enumerate(geos):
            frag = unfitted_sections[i].split("<w:body>")[-1].split("<w:sectPr>")[0]
            scale = docx_fit.fit_scale(frag, geo.text_line_length, geo.text_block_extent)
            if i == 0:
                self.assertEqual(scale, 1.0)
            else:
                self.assertLess(scale, 1.0)
                self.assertLessEqual(
                    docx_fit.estimate_page_height(frag, geo.text_line_length, scale),
                    geo.text_block_extent * docx_fit.FILL_RATIO,
                )
        # Without fitting, the long page is kept at full size (Word would spill it)
        self.assertGreater(
            docx_fit.estimate_page_height(
                unfitted_sections[1].split("<w:sectPr>")[0], geos[1].text_line_length, 1.0
            ),
            geos[1].text_block_extent,
        )

    def test_page_fit_estimate_counts_wrapped_lines_like_word(self) -> None:
        """Line-wrap arithmetic of the page-fit estimate: full-width characters are 1em,
        a paragraph wraps to ceil(width / line length) lines at an exact pitch."""
        from ndlocr_gpui_bridge import docx_fit

        line_len = 9026  # A4 text width in twips
        per_line = line_len // 200  # 10pt full-width characters per line = 45
        para = lambda n: f'<w:p><w:r><w:t>{"字" * n}</w:t></w:r></w:p>'
        pitch = round(20 * 10 * docx_fit.LINE_PITCH)
        after = 0  # each printed line is its own paragraph: no space after it
        self.assertEqual(docx_fit.estimate_page_height(para(per_line), line_len), pitch + after)
        self.assertEqual(docx_fit.estimate_page_height(para(per_line + 1), line_len), 2 * pitch + after)
        self.assertEqual(docx_fit.estimate_page_height(para(3 * per_line), line_len), 3 * pitch + after)
        # Half the size: twice the characters per line, half the pitch
        half = docx_fit.estimate_page_height(para(2 * per_line), line_len, 0.5)
        self.assertEqual(half, round(10 * 10 * docx_fit.LINE_PITCH) + after // 2)
        # Sizes are whole half-points in Word: at scale 0.48, 10pt is written as 5pt
        # (sz 10), and the estimate must use that written size, not 4.8pt
        self.assertEqual(
            docx_fit.estimate_page_height(para(1), line_len, 0.48),
            round(10 * 10 * docx_fit.LINE_PITCH) + round(after * 0.48),
        )
        # Type is never set below the legibility floor, even for an impossible page
        huge = para(per_line) * 400
        self.assertEqual(docx_fit.fit_scale(huge, line_len, 12958), docx_fit.MIN_SCALE)

    def test_word_sections_reproduce_paper_size_orientation_and_vertical_writing(self) -> None:
        """Each source page's paper size (A4 / A3 landscape / B5 …) and 縦書き are reproduced
        as that page's Word section (pgSz, orient, textDirection tbRl)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "sizes.docx"
            write_docx_document(
                path,
                [
                    {"text": "A4縦の横書き", "page_size_pt": (595.28, 841.89)},
                    {"text": "A3横", "page_size_pt": (1190.55, 841.89)},
                    {"text": "B5縦の縦書き", "page_size_pt": (515.91, 728.5), "vertical": True},
                    {"text": "サイズ不明"},
                ],
            )
            with zipfile.ZipFile(path) as zf:
                doc = zf.read("word/document.xml").decode("utf-8")
            ET.fromstring(doc)
        sects = re.findall(r"<w:sectPr>(.*?)</w:sectPr>", doc)
        self.assertEqual(len(sects), 4)
        sizes = [re.search(r'<w:pgSz w:w="(\d+)" w:h="(\d+)"( w:orient="landscape")?/>', s).groups() for s in sects]
        self.assertEqual(sizes[0], ("11906", "16838", None))
        self.assertEqual(sizes[1], ("23811", "16838", ' w:orient="landscape"'))
        self.assertEqual(sizes[2], ("10318", "14570", None))
        self.assertEqual(sizes[3], ("11906", "16838", None))  # unknown -> A4
        self.assertEqual(['textDirection w:val="tbRl"' in s for s in sects], [False, False, True, False])
        # Text stays in its own page/section, in order
        for t in ("A4縦の横書き", "A3横", "B5縦の縦書き", "サイズ不明"):
            self.assertIn(t, doc)

    def test_service_reports_source_paper_size_and_writing_direction(self) -> None:
        """PDF page size (rotation applied), image DPI / standard-paper guess, and the
        縦書き judgement used for the Word section of each page."""
        import pypdfium2 as pdfium

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pdf_path = root / "sizes.pdf"
            c = canvas.Canvas(str(pdf_path), pagesize=(595.28, 841.89))
            c.showPage()
            c.setPageSize((1190.55, 841.89))
            c.showPage()
            c.save()
            doc = pdfium.PdfDocument(str(pdf_path))
            try:
                self.assertEqual(
                    tuple(round(v) for v in NdlOcrBackendService._pdf_page_size_pt(doc, 0)), (595, 842)
                )
                self.assertEqual(
                    tuple(round(v) for v in NdlOcrBackendService._pdf_page_size_pt(doc, 1)), (1191, 842)
                )
            finally:
                doc.close()

            with_dpi = root / "dpi.png"
            Image.new("RGB", (1654, 2339), "white").save(with_dpi, dpi=(200, 200))  # A4 @200dpi
            size = NdlOcrBackendService._image_page_size_pt(str(with_dpi), 1654, 2339)
            self.assertAlmostEqual(size[0], 595.4, delta=1.0)
            no_dpi = root / "nodpi.jpg"
            Image.new("RGB", (2480, 3508), "white").save(no_dpi)  # A4 @300dpi, no DPI tag
            size = NdlOcrBackendService._image_page_size_pt(str(no_dpi), 2480, 3508)
            self.assertAlmostEqual(size[1], 841.9, delta=1.5)
            odd = root / "odd.png"
            Image.new("RGB", (1000, 1000), "white").save(odd)
            self.assertIsNone(NdlOcrBackendService._image_page_size_pt(str(odd), 1000, 1000))

        vertical = {
            "page_xml": '<PAGE WIDTH="1000" HEIGHT="1400">'
            + "".join(
                f'<LINE X="{900 - i * 40}" Y="100" WIDTH="30" HEIGHT="900" STRING="縦書きの本文が続く行です"/>'
                for i in range(5)
            )
            + '<LINE X="100" Y="1300" WIDTH="200" HEIGHT="30" STRING="12"/></PAGE>'
        }
        horizontal = {
            "page_xml": '<PAGE WIDTH="1000" HEIGHT="1400">'
            + "".join(
                f'<LINE X="100" Y="{100 + i * 40}" WIDTH="800" HEIGHT="30" STRING="横書きの本文が続く行です"/>'
                for i in range(5)
            )
            + "</PAGE>"
        }
        self.assertTrue(NdlOcrBackendService._page_is_vertical(vertical))
        self.assertFalse(NdlOcrBackendService._page_is_vertical(horizontal))

    def test_docx_reproduces_each_pages_own_header_footer_at_printed_position(self) -> None:
        """Word output: a page whose source has no header/footer gets none (no inheritance
        from the previous section); a registry footer with `整理番号…` at the left and the
        folio at the right on one printed row is reproduced as one row, left + right."""
        with tempfile.TemporaryDirectory() as tmpdir:
            out = Path(tmpdir) / "regions.docx"
            regions = [
                {
                    "header": [],
                    "footer": [
                        {"text": "整理番号ア123456 *下線のあるものは抹消事項であることを示す。", "x_ratio": 0.3, "x0_ratio": 0.05, "x1_ratio": 0.55, "y_ratio": 0.975},
                        {"text": "1/3", "x_ratio": 0.92, "x0_ratio": 0.9, "x1_ratio": 0.95, "y_ratio": 0.976},
                    ],
                },
                {"header": [], "footer": []},
                {
                    "header": [
                        {"text": "第三章", "x_ratio": 0.5, "x0_ratio": 0.46, "x1_ratio": 0.54, "y_ratio": 0.03},
                    ],
                    "footer": [
                        {"text": "- 3 -", "x_ratio": 0.5, "x0_ratio": 0.47, "x1_ratio": 0.53, "y_ratio": 0.97},
                    ],
                },
            ]
            write_docx_document(
                out,
                [{"text": "一ページ目"}, {"text": "二ページ目"}, {"text": "三ページ目"}],
                header_text="第三章",  # ignored when per-page regions are given
                include_page_numbers=True,  # ditto: never a Word PAGE field
                page_regions=regions,
            )
            self.assertEqual(
                self._docx_sections_header_footer(out),
                [
                    {
                        "header": [],
                        "footer": ["整理番号ア123456 *下線のあるものは抹消事項であることを示す。\t\t1/3"],
                    },
                    {"header": [], "footer": []},
                    {"header": ["\t第三章"], "footer": ["\t- 3 -"]},
                ],
            )
            with zipfile.ZipFile(out) as zf:
                doc = zf.read("word/document.xml").decode("utf-8")
                for part in zf.namelist():
                    if part.endswith((".xml", ".rels")):
                        ET.fromstring(zf.read(part))
            # Every section names its own header AND footer, so Word never carries a
            # previous page's header/footer onto a page that has none
            self.assertEqual(doc.count("<w:sectPr>"), 3)
            self.assertEqual(doc.count("headerReference"), 3)
            self.assertEqual(doc.count("footerReference"), 3)
            self.assertNotIn('w:type="page"', doc)  # section breaks start each page
            for body_text in ("一ページ目", "二ページ目", "三ページ目"):
                self.assertIn(body_text, doc)

    def test_scanned_pdf_outputs_never_print_a_pages_folio_as_footer_end_to_end(self) -> None:
        """Regression (v0.3.11): a scanned 82-page registry whose folios (`8/82`) DEIMv2
        labelled `柱` produced `footer: "22/82"` in Markdown and `22/82   12 / 161` in the
        Word footer. Runs the real `run_ocr` scanned-PDF path (deskew, filters, header/footer
        separation, Markdown/DOCX/TXT writers) with only the upstream OCR engine faked."""
        import re
        from unittest import mock

        n_pages = 6
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pdf_path = root / "scan_registry.pdf"
            c = canvas.Canvas(str(pdf_path), pagesize=(595, 842))
            for i in range(n_pages):
                png = root / f"p{i}.png"
                img = Image.new("RGB", (1240, 1754), "white")
                ImageDraw.Draw(img).rectangle((100, 300 + i * 10, 400, 330 + i * 10), fill="black")
                img.save(png)
                c.drawImage(str(png), 0, 0, width=595, height=842)
                c.showPage()
            c.save()

            calls = {"n": 0}

            def fake_upstream_ocr(*, img, inputname, **_kw):
                calls["n"] += 1
                page_no = calls["n"]
                h, w = img.shape[:2]
                folio_type = "柱" if page_no % 2 else "ノンブル"
                rows = [
                    ("柱", 0.03, "東京都千代田区丸の内一丁目1番1号"),
                    ("本文", 0.30, f"本文の内容その{page_no}"),
                    ("本文", 0.50, f"発行可能株式総数 {page_no}00株"),
                    (folio_type, 0.985, f"{page_no}/82"),
                ]
                xml_lines = []
                for k, (ltype, yr, text) in enumerate(rows):
                    x = int(w * 0.85) if text.endswith("/82") else int(w * 0.1)
                    lw = int(w * 0.08) if text.endswith("/82") else int(w * 0.6)
                    xml_lines.append(
                        f'<LINE TYPE="{ltype}" ORDER="{k}" X="{x}" Y="{int(h * yr)}" '
                        f'WIDTH="{lw}" HEIGHT="{int(h * 0.015)}" CONF="0.95" STRING="{text}"/>'
                    )
                page_xml = (
                    f'<OCRDATASET><PAGE IMAGENAME="{inputname}" WIDTH="{w}" HEIGHT="{h}">'
                    + "".join(xml_lines)
                    + "</PAGE></OCRDATASET>"
                )
                text = "\n".join(t for _, _, t in rows)
                return {
                    "page_xml": page_xml,
                    "text": text,
                    "markdown_text": text,
                    "markdown_styles": {},
                    "json_lines": [],
                    "text_layer_lines": [],
                    "img_width": w,
                    "img_height": h,
                    "img_name": inputname,
                    "line_count": len(rows),
                    "vertical_line_count": 0,
                }

            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                svc.ensure_runtime_modules_loaded()
                svc._models_ready = True
                svc.prepare_input_file(str(pdf_path))
                import ndlocr_gpui_bridge.service as service_mod

                with mock.patch.object(
                    svc._ocr, "_run_ocr_on_image_array", side_effect=fake_upstream_ocr
                ), mock.patch.object(
                    service_mod,
                    "filter_background_pattern_lines",
                    wraps=service_mod.filter_background_pattern_lines,
                ) as pattern_filter:
                    res = svc.run_ocr(
                        output_dir=str(root / "out"),
                        config_override={
                            "pdf_input_mode": "ocr",
                            "strip_headers_footers": True,
                            "table_structure": False,
                            "txt": True,
                            "markdown": True,
                            "docx": True,
                            "tei": False,
                            "pdf": False,
                            "visualize": False,
                        },
                        auto_load_models=False,
                    )
            finally:
                svc.cleanup()

            self.assertEqual(calls["n"], n_pages)
            # Every OCR'd page goes through the paper-pattern line filter (v0.3.11)
            self.assertEqual(pattern_filter.call_count, n_pages)
            out = Path(res["effective_output_dir"])
            md = (out / "scan_registry.md").read_text(encoding="utf-8")
            self.assertTrue(md.startswith("---\n"), md[:200])
            front, body = md.split("\n---\n", 1)
            self.assertIn('header: "東京都千代田区丸の内一丁目1番1号"', front)
            self.assertIn("page_numbers: true", front)
            self.assertNotIn("footer:", front)
            # Each page keeps exactly its own folio (as an invisible comment), once
            visible = re.sub(r"<!--.*?-->", "", body)
            self.assertNotRegex(visible, r"\d+/82")
            self.assertEqual(
                re.findall(r"<!-- footer: (\d+/82) -->", body),
                [f"{p}/82" for p in range(1, n_pages + 1)],
            )
            for p in range(1, n_pages + 1):
                self.assertIn(f"本文の内容その{p}", body)
            txt = (out / "scan_registry.txt").read_text(encoding="utf-8")
            self.assertNotRegex(txt, r"\d+/82")
            self.assertIn("本文の内容その1", txt)

            with zipfile.ZipFile(out / "scan_registry.docx") as zf:
                doc = zf.read("word/document.xml").decode("utf-8")
            self.assertNotRegex(doc.split("<w:sectPr>")[0], r"\d+/82")
            # One Word section per source page, each with that page's own folio at the
            # right (as printed) and no Word page-number field
            self.assertEqual(
                self._docx_sections_header_footer(out / "scan_registry.docx"),
                [
                    {"header": ["東京都千代田区丸の内一丁目1番1号"], "footer": [f"\t\t{p}/82"]}
                    for p in range(1, n_pages + 1)
                ],
            )
            self.assertIn("本文の内容その3", doc)

    def test_document_without_printed_page_numbers_gets_none_in_any_output(self) -> None:
        """Only text printed on the source pages is transcribed: a multi-page scan with no
        page numbers must not gain a Word `PAGE / NUMPAGES` footer, a `page_numbers`
        frontmatter, or synthetic `file — Page N` headings (header/footer separation ON
        and OFF)."""
        import re
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pdf_path = root / "no_folio.pdf"
            c = canvas.Canvas(str(pdf_path), pagesize=(595, 842))
            for i in range(3):
                png = root / f"p{i}.png"
                img = Image.new("RGB", (1240, 1754), "white")
                ImageDraw.Draw(img).rectangle((100, 1300, 600, 1330), fill="black")
                img.save(png)
                c.drawImage(str(png), 0, 0, width=595, height=842)
                c.showPage()
            c.save()

            def fake_upstream_ocr(*, img, inputname, **_kw):
                fake_upstream_ocr.n += 1
                h, w = img.shape[:2]
                rows = [f"第{fake_upstream_ocr.n}章の見出し", f"本文その{fake_upstream_ocr.n}です。"]
                xml = "".join(
                    f'<LINE TYPE="本文" ORDER="{k}" X="{int(w * 0.1)}" Y="{int(h * (0.3 + 0.1 * k))}" '
                    f'WIDTH="{int(w * 0.6)}" HEIGHT="{int(h * 0.015)}" CONF="0.95" STRING="{t}"/>'
                    for k, t in enumerate(rows)
                )
                text = "\n".join(rows)
                return {
                    "page_xml": f'<OCRDATASET><PAGE IMAGENAME="{inputname}" WIDTH="{w}" HEIGHT="{h}">{xml}</PAGE></OCRDATASET>',
                    "text": text,
                    "markdown_text": text,
                    "markdown_styles": {},
                    "json_lines": [],
                    "text_layer_lines": [],
                    "img_width": w,
                    "img_height": h,
                    "img_name": inputname,
                    "line_count": len(rows),
                    "vertical_line_count": 0,
                }

            for strip in (True, False):
                with self.subTest(strip_headers_footers=strip):
                    fake_upstream_ocr.n = 0
                    svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
                    try:
                        svc.initialize([])
                        svc.ensure_runtime_modules_loaded()
                        svc._models_ready = True
                        svc.prepare_input_file(str(pdf_path))
                        with mock.patch.object(
                            svc._ocr, "_run_ocr_on_image_array", side_effect=fake_upstream_ocr
                        ):
                            res = svc.run_ocr(
                                output_dir=str(root / f"out_{strip}"),
                                config_override={
                                    "pdf_input_mode": "ocr",
                                    "strip_headers_footers": strip,
                                    "table_structure": False,
                                    "txt": True,
                                    "markdown": True,
                                    "docx": True,
                                    "tei": False,
                                    "pdf": False,
                                    "visualize": False,
                                },
                                auto_load_models=False,
                            )
                    finally:
                        svc.cleanup()

                    out = Path(res["effective_output_dir"])
                    md = (out / "no_folio.md").read_text(encoding="utf-8")
                    txt = (out / "no_folio.txt").read_text(encoding="utf-8")
                    self.assertNotIn("page_numbers", md)
                    self.assertNotIn("footer:", md)
                    with zipfile.ZipFile(out / "no_folio.docx") as zf:
                        names = set(zf.namelist())
                        doc = zf.read("word/document.xml").decode("utf-8")
                        hf_parts = "".join(
                            zf.read(n).decode("utf-8")
                            for n in ("word/header1.xml", "word/footer1.xml")
                            if n in names
                        )
                    self.assertNotIn('w:instr="PAGE"', hf_parts)
                    self.assertNotIn('w:instr="NUMPAGES"', hf_parts)
                    doc_text = "".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", doc))
                    expected = "".join(
                        f"第{p}章の見出し本文その{p}です。" for p in range(1, 4)
                    )
                    # The Word body holds exactly the transcribed text, nothing added
                    self.assertEqual(doc_text, expected)
                    # page boundaries kept (one Word section per source page)
                    self.assertEqual(doc.count("</w:sectPr></w:pPr>"), 2)
                    for out_text in (md, txt):
                        self.assertNotRegex(out_text, r"(?i)page\s*\d|no_folio\.pdf|\d\s*/\s*3")
                        for p in range(1, 4):
                            self.assertIn(f"第{p}章の見出し", out_text)
                            self.assertIn(f"本文その{p}です。", out_text)

    def test_header_footer_and_page_number_separation_word_and_markdown(self) -> None:
        """Verify repeated headers, footers, and page numbers are stripped from body
        and mapped to native Word header1.xml / footer1.xml (PAGE/NUMPAGES) + Markdown frontmatter."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pdf_path = root / "report_with_hf.pdf"
            c = canvas.Canvas(str(pdf_path), pagesize=(500, 700))
            for i in range(1, 4):
                # Top margin (y=670 -> y_ratio ~ 0.04 <= 0.12)
                c.drawString(40, 670, "Sample Corp Registry Report")
                # Main body
                c.drawString(40, 420, f"Unique Body Paragraph For Section {i}")
                # Bottom margin (y=40 and y=20 -> y_ratio ~ 0.94..0.97 >= 0.88)
                c.drawString(40, 40, "Legal Affairs Bureau")
                c.drawString(230, 20, f"{i} / 3")
                c.showPage()
            c.save()

            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                svc.prepare_input_file(str(pdf_path))

                # 1. With strip_headers_footers=True (default)
                out_clean = root / "out_clean"
                res = svc.run_ocr(
                    output_dir=str(out_clean),
                    config_override={
                        "pdf_input_mode": "smart",
                        "strip_headers_footers": True,
                        "txt": True,
                        "markdown": True,
                        "docx": True,
                        "tei": False,
                        "pdf": False,
                        "visualize": False,
                    },
                    auto_load_models=True,
                )
                eff_dir = Path(res["effective_output_dir"])
                md_text = (eff_dir / "report_with_hf.md").read_text(encoding="utf-8")
                self.assertIn('header: "Sample Corp Registry Report"', md_text)
                self.assertIn('footer: "Legal Affairs Bureau"', md_text)
                self.assertIn("page_numbers: true", md_text)
                # Visible body must NOT repeat header/footer/page numbers; each page keeps
                # its own header/footer as printed in invisible comments
                import re

                md_body = md_text.split("---\n\n", 1)[1]
                visible = re.sub(r"<!--.*?-->", "", md_body)
                self.assertIn("Unique Body Paragraph For Section 1", visible)
                self.assertIn("Unique Body Paragraph For Section 3", visible)
                self.assertNotIn("Sample Corp Registry Report", visible)
                self.assertNotIn("Legal Affairs Bureau", visible)
                self.assertNotIn("1 / 3", visible)
                self.assertEqual(
                    re.findall(r"<!-- footer: (\d / 3) -->", md_body), ["1 / 3", "2 / 3", "3 / 3"]
                )

                docx_path = eff_dir / "report_with_hf.docx"
                with zipfile.ZipFile(docx_path, "r") as zf:
                    names = set(zf.namelist())
                    doc_xml = zf.read("word/document.xml").decode("utf-8")
                    # All XML parts must be well-formed
                    for part in names:
                        if part.endswith((".xml", ".rels")):
                            ET.fromstring(zf.read(part))
                    ctypes = zf.read("[Content_Types].xml").decode("utf-8")
                    for part in names:
                        if part.startswith(("word/header", "word/footer")):
                            self.assertIn(f'PartName="/{part}"', ctypes)

                # Each source page's header (left) and footer rows reproduced in its own
                # section: "Legal Affairs Bureau" at the left, the printed "i / 3" centred
                self.assertEqual(
                    self._docx_sections_header_footer(docx_path),
                    [
                        {
                            "header": ["Sample Corp Registry Report"],
                            "footer": ["Legal Affairs Bureau", f"\t{i} / 3"],
                        }
                        for i in range(1, 4)
                    ],
                )
                body_xml = doc_xml
                self.assertIn("Unique Body Paragraph For Section 2", body_xml)
                self.assertNotIn("Sample Corp Registry Report", body_xml)
                self.assertNotIn("Legal Affairs Bureau", body_xml)

                # 2. With strip_headers_footers=False: raw headers/footers remain in body
                out_raw = root / "out_raw"
                res_raw = svc.run_ocr(
                    output_dir=str(out_raw),
                    config_override={
                        "pdf_input_mode": "smart",
                        "strip_headers_footers": False,
                        "txt": True,
                        "markdown": True,
                        "docx": True,
                        "tei": False,
                        "pdf": False,
                        "visualize": False,
                    },
                    auto_load_models=True,
                )
                raw_txt = (Path(res_raw["effective_output_dir"]) / "report_with_hf.txt").read_text(
                    encoding="utf-8"
                )
                self.assertIn("Sample Corp Registry Report", raw_txt)
                self.assertIn("1 / 3", raw_txt)
            finally:
                svc.cleanup()

    def test_deimv2_pillar_and_folio_separated_without_touching_table_cells(self) -> None:
        """DEIMv2 TYPE='柱' and TYPE='ノンブル' are extracted while numeric cells inside
        <BLOCK TYPE='表組'> are never stripped."""
        pages = [
            {
                "img_height": 1000,
                "page_xml": (
                    '<PAGE IMAGENAME="p1.png" WIDTH="800" HEIGHT="1000">'
                    '<LINE TYPE="柱" X="40" Y="20" WIDTH="300" HEIGHT="24" STRING="全部事項証明書"/>'
                    '<LINE TYPE="本文" X="40" Y="200" WIDTH="400" HEIGHT="30" STRING="本文1ページ目"/>'
                    '<BLOCK TYPE="表組" X="40" Y="860" WIDTH="700" HEIGHT="120">'
                    '<LINE TYPE="本文" X="50" Y="910" WIDTH="40" HEIGHT="20" STRING="1"/>'
                    "</BLOCK>"
                    '<LINE TYPE="ノンブル" X="380" Y="960" WIDTH="40" HEIGHT="20" STRING="1"/>'
                    "</PAGE>"
                ),
                "text": "全部事項証明書\n本文1ページ目\n1\n1",
            }
        ]
        hf = extract_headers_footers(pages)
        self.assertEqual(hf.header_text, "全部事項証明書")
        self.assertTrue(hf.has_page_numbers)
        self.assertEqual(hf.page_number_position, "footer")
        self.assertEqual(hf.removed_line_count, 2)
        cleaned_xml = hf.cleaned_page_results[0]["page_xml"]
        self.assertNotIn("全部事項証明書", cleaned_xml)
        self.assertNotIn('TYPE="ノンブル"', cleaned_xml)
        # The "1" inside the table block must remain untouched
        self.assertIn('<BLOCK TYPE="表組"', cleaned_xml)
        self.assertIn('STRING="1"', cleaned_xml)

    def test_multi_image_directory_creates_subfolder_and_merged_docx_md_txt(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            src_dir = root / "スキャン束"
            src_dir.mkdir()
            _make_sample_png(src_dir / "p01.png", (160, 120), "P1")
            _make_sample_png(src_dir / "p02.png", (160, 120), "P2")
            out_dir = root / "out"

            def _fake_ocr(inputname, img, **kwargs):
                h, w = img.shape[:2]
                txt = f"OCR_OF_{inputname}"
                return {
                    "img_name": inputname,
                    "img_width": w,
                    "img_height": h,
                    "text": txt,
                    "markdown": txt,
                    "markdown_text": txt,
                    "markdown_styles": {},
                    "text_layer_lines": [],
                    "json_lines": [],
                    "page_xml": f'<PAGE IMAGENAME="{inputname}" WIDTH="{w}" HEIGHT="{h}"></PAGE>',
                }

            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                svc._load_runtime_modules()
                svc._models_ready = True
                svc._table_ready = False
                svc.prepare_input_directory(str(src_dir))
                with mock.patch.object(svc._ocr, "_run_ocr_on_image_array", side_effect=_fake_ocr):
                    res = svc.run_ocr(
                        output_dir=str(out_dir),
                        config_override={
                            "txt": True,
                            "markdown": True,
                            "docx": True,
                            "tei": False,
                            "pdf": False,
                            "visualize": False,
                        },
                    )
                eff_dir = out_dir / "スキャン束"
                pages_dir = eff_dir / "pages"
                self.assertEqual(Path(res["effective_output_dir"]), eff_dir)
                # Final merged files live in eff_dir; per-image outputs live in eff_dir/pages/
                merged_txt = (eff_dir / "スキャン束.txt").read_text(encoding="utf-8")
                self.assertIn("OCR_OF_p01.png", merged_txt)
                self.assertIn("OCR_OF_p02.png", merged_txt)
                self.assertTrue((eff_dir / "スキャン束.md").is_file())
                self.assertFalse((eff_dir / "p01.txt").exists())
                self.assertTrue((pages_dir / "p01.txt").is_file())
                self.assertTrue((pages_dir / "p02.txt").is_file())
                docx_path = eff_dir / "スキャン束.docx"
                self.assertTrue(docx_path.is_file())
                with zipfile.ZipFile(docx_path, "r") as zf:
                    xml_str = zf.read("word/document.xml").decode("utf-8")
                    self.assertIn("OCR_OF_p01.png", xml_str)
                    self.assertIn("OCR_OF_p02.png", xml_str)
                    self.assertEqual(xml_str.count('w:type="page"'), 1)
            finally:
                svc.cleanup()

    def test_streaming_pdf_writer_appends_incrementally_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir)
            writer = StreamingPdfOutputWriter(out_dir, "book")
            self.assertTrue(writer.staging_dir.is_dir())

            writer.append_page(
                page_index=0,
                text="First page",
                markdown="First page",
                page_xml='<PAGE IMAGENAME="p1" WIDTH="100" HEIGHT="100"></PAGE>',
                json_lines=[],
                page_info={"page_index": 0, "strategy": "full_ocr"},
                strategy="full_ocr",
            )
            self.assertEqual(writer.txt_tmp_path.read_text(encoding="utf-8"), "First page")

            writer.append_page(
                page_index=1,
                text="Second page",
                markdown="Second page",
                page_xml='<PAGE IMAGENAME="p2" WIDTH="100" HEIGHT="100"></PAGE>',
                json_lines=[],
                page_info={"page_index": 1, "strategy": "embedded_text"},
                strategy="embedded_text",
            )
            self.assertEqual(
                writer.txt_tmp_path.read_text(encoding="utf-8"),
                "First page\n\nSecond page",
            )

            writer.finalize(
                write_txt=True,
                write_markdown=True,
                write_xml=True,
                write_json=True,
                pdf_path=str(out_dir / "book.pdf"),
                render_dpi=300.0,
            )
            self.assertFalse(writer.staging_dir.exists())
            self.assertEqual((out_dir / "book.txt").read_text(encoding="utf-8"), "First page\n\nSecond page")
            self.assertEqual((out_dir / "book.md").read_text(encoding="utf-8"), "First page\n\n---\n\nSecond page")
            self.assertIn("<OCRDATASET>", (out_dir / "book.xml").read_text(encoding="utf-8"))
            js = json.loads((out_dir / "book.json").read_text(encoding="utf-8"))
            self.assertEqual(js["pdfinfo"]["page_strategies"], ["full_ocr", "embedded_text"])

    def test_pdf_coordinates_exact_for_rotated_and_shifted_cropbox_pages(self) -> None:
        """Embedded text & image coordinates must match rendered pixels across all rotations & CropBox offsets."""
        import numpy as np
        from pypdf import PdfReader, PdfWriter

        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(600, 800))
        c.setFont("Helvetica", 24)
        c.drawString(100, 700, "ALIGN_TEXT_BOX")
        c.save()
        base_bytes = buf.getvalue()

        for rot in (0, 90, 180, 270):
            for crop in (None, (50, 80, 550, 750), (-20, -30, 580, 770)):
                reader = PdfReader(io.BytesIO(base_bytes))
                writer = PdfWriter()
                pg = reader.pages[0]
                if crop is not None:
                    pg.cropbox.lower_left = (crop[0], crop[1])
                    pg.cropbox.upper_right = (crop[2], crop[3])
                if rot:
                    pg.rotate(rot)
                writer.add_page(pg)
                out_buf = io.BytesIO()
                writer.write(out_buf)

                doc = pdfium.PdfDocument(out_buf.getvalue())
                try:
                    page = doc[0]
                    try:
                        analysis = analyze_pdf_page(page, 0, pdf_mode="smart")
                        self.assertEqual(len(analysis.embedded_blocks), 1)
                        blk = analysis.embedded_blocks[0]
                        pil = page.render(scale=150.0 / 72.0).to_pil()
                    finally:
                        page.close()
                finally:
                    doc.close()

                arr = np.asarray(pil.convert("L"))
                ys, xs = np.where(arr < 200)
                actual = (int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max()))
                sx = pil.width / analysis.page_width_pt
                sy = pil.height / analysis.page_height_pt
                pred = (
                    int(round(blk.x0 * sx)),
                    int(round(blk.y0 * sy)),
                    int(round(blk.x1 * sx)),
                    int(round(blk.y1 * sy)),
                )
                max_err = max(abs(a - b) for a, b in zip(actual, pred))
                self.assertLessEqual(
                    max_err,
                    4,
                    f"Coordinate mismatch for rot={rot}, crop={crop}: actual={actual}, pred={pred}",
                )

    def test_form_xobject_nested_and_y_flipped_image_coordinates(self) -> None:
        """Images inside nested or Y-flipped (Quartz/Skia) Form XObjects must use accumulated CTM."""
        import numpy as np

        solid_img = Image.new("RGB", (120, 60), (0, 0, 0))

        # Case 1: Nested Form XObjects with translate + scale
        buf1 = io.BytesIO()
        c1 = canvas.Canvas(buf1, pagesize=(600, 800))
        c1.setFont("Helvetica", 14)
        c1.drawString(40, 740, "Header text outside form")
        c1.beginForm("inner_img")
        c1.drawImage(ImageReader(solid_img), 10, 20, width=100, height=50)
        c1.endForm()
        c1.beginForm("outer_form")
        c1.saveState()
        c1.translate(50, 100)
        c1.doForm("inner_img")
        c1.restoreState()
        c1.endForm()
        c1.saveState()
        c1.translate(200, 300)
        c1.scale(2.0, 2.0)
        c1.doForm("outer_form")
        c1.restoreState()
        c1.save()

        # Case 2: macOS Quartz / Chrome Skia Y-flipped Form XObject (translate(0, H) + scale(1, -1))
        buf2 = io.BytesIO()
        c2 = canvas.Canvas(buf2, pagesize=(600, 800))
        c2.setFont("Helvetica", 14)
        c2.drawString(40, 740, "Header text above flipped form")
        c2.beginForm("quartz_flip")
        c2.drawImage(ImageReader(solid_img), 80, 220, width=140, height=70)
        c2.endForm()
        c2.saveState()
        c2.translate(0, 800)
        c2.scale(1.0, -1.0)
        c2.doForm("quartz_flip")
        c2.restoreState()
        c2.save()

        for label, pdf_bytes, expected_box in (
            ("nested_form", buf1.getvalue(), (320, 160, 520, 260)),
            ("quartz_y_flip", buf2.getvalue(), (80, 220, 220, 290)),
        ):
            doc = pdfium.PdfDocument(pdf_bytes)
            try:
                page = doc[0]
                try:
                    analysis = analyze_pdf_page(page, 0, pdf_mode="smart")
                    pil = page.render(scale=1.0).to_pil()
                finally:
                    page.close()
            finally:
                doc.close()

            self.assertEqual(analysis.strategy, "hybrid", f"{label} should be hybrid")
            self.assertEqual(len(analysis.candidate_image_regions), 1, label)
            reg = analysis.candidate_image_regions[0]
            got = (round(reg.x0), round(reg.y0), round(reg.x1), round(reg.y1))
            for g, e in zip(got, expected_box):
                self.assertLessEqual(
                    abs(g - e), 2, f"{label} image bbox mismatch: got={got}, expected={expected_box}"
                )
            # Confirm the predicted region actually contains the black rendered image pixels
            arr = np.asarray(pil.convert("L"))
            patch = arr[got[1] : got[3], got[0] : got[2]]
            dark_ratio = float((patch < 50).mean()) if patch.size else 0.0
            self.assertGreater(
                dark_ratio,
                0.9,
                f"{label} predicted crop {got} missed actual image (dark_ratio={dark_ratio:.2f})",
            )

    def test_hybrid_viz_red_boxes_align_with_text_on_shifted_cropbox_and_rotated_pdf(self) -> None:
        """Regression test: viz_*.png red boxes must align with rendered text on shifted/rotated/form PDFs."""
        import xml.etree.ElementTree as ET
        import numpy as np
        from PIL import ImageDraw
        from pypdf import PdfReader, PdfWriter

        class _VizDetector:
            colorlist = [(0, 0, 0), (255, 0, 0)] + [(0, 0, 200)] * 20

            def drawxml_detections(self, npimg, xmlstr, categories, outputimgpath):
                root = ET.fromstring(xmlstr)
                pil_image = Image.fromarray(npimg)
                draw = ImageDraw.Draw(pil_image)
                for child in root.iter():
                    if child.tag != "LINE":
                        continue
                    class_id = categories[child.get("TYPE")]["id"]
                    x1 = int(child.get("X"))
                    y1 = int(child.get("Y"))
                    x2 = x1 + int(child.get("WIDTH"))
                    y2 = y1 + int(child.get("HEIGHT"))
                    draw.rectangle([x1, y1, x2, y2], outline=self.colorlist[class_id], width=4)
                pil_image.save(outputimgpath)

        fig_img = Image.new("RGB", (240, 80), (255, 255, 255))
        d = ImageDraw.Draw(fig_img)
        d.rectangle([20, 20, 220, 60], fill=(0, 0, 0))

        base_buf = io.BytesIO()
        c = canvas.Canvas(base_buf, pagesize=(595, 842))
        c.setFont("Helvetica", 18)
        c.drawString(80, 740, "TOP_EMBEDDED_HEADING")
        c.drawImage(ImageReader(fig_img), 80, 420, width=220, height=74)
        c.save()
        base_bytes = base_buf.getvalue()

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            # 1) Shifted CropBox PDF
            r1 = PdfReader(io.BytesIO(base_bytes))
            w1 = PdfWriter()
            p1 = r1.pages[0]
            p1.cropbox.lower_left = (45, 70)
            p1.cropbox.upper_right = (550, 800)
            w1.add_page(p1)
            shifted_pdf = root / "shifted.pdf"
            with shifted_pdf.open("wb") as f:
                w1.write(f)

            # 2) 90-degree rotated PDF
            r2 = PdfReader(io.BytesIO(base_bytes))
            w2 = PdfWriter()
            p2 = r2.pages[0]
            p2.rotate(90)
            w2.add_page(p2)
            rotated_pdf = root / "rotated90.pdf"
            with rotated_pdf.open("wb") as f:
                w2.write(f)

            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            orig_run_ocr = None
            try:
                svc.initialize([])
                svc._load_runtime_modules()
                svc._models_ready = True
                svc._detector = _VizDetector()
                orig_run_ocr = svc._ocr._run_ocr_on_image_array

                def fake_crop_ocr(*, img, inputname, **_kwargs):
                    h, w = img.shape[:2]
                    # Locate actual dark bar inside crop to simulate accurate OCR detection
                    gray = np.asarray(Image.fromarray(img).convert("L"))
                    ys, xs = np.where(gray < 80)
                    if len(xs) > 0:
                        x0, y0, x1, y1 = int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())
                    else:
                        x0, y0, x1, y1 = 10, 10, max(20, w - 10), max(20, h - 10)
                    return {
                        "img_name": inputname,
                        "img_width": w,
                        "img_height": h,
                        "text": "OCR_FIGURE_TEXT",
                        "json_lines": [
                            {
                                "boundingBox": [[x0, y0], [x0, y1], [x1, y0], [x1, y1]],
                                "id": 0,
                                "isVertical": "false",
                                "text": "OCR_FIGURE_TEXT",
                                "isTextline": "true",
                                "confidence": 0.99,
                            }
                        ],
                        "page_xml": "",
                    }

                svc._ocr._run_ocr_on_image_array = fake_crop_ocr

                for label, pdf_path in (("shifted", shifted_pdf), ("rotated90", rotated_pdf)):
                    out_dir = root / f"out_{label}"
                    svc.prepare_input_file(str(pdf_path))
                    res = svc.run_ocr(
                        output_dir=str(out_dir),
                        config_override={
                            "pdf_input_mode": "smart",
                            "pdf_resolution": 150,
                            "visualize": True,
                            "txt": True,
                            "markdown": False,
                            "docx": False,
                            "json": False,
                            "xml": False,
                            "tei": False,
                            "pdf": False,
                        },
                    )
                    viz_path = Path(res["results"][0]["image_path"])
                    self.assertTrue(viz_path.is_file(), f"{label} viz image missing")
                    im = np.asarray(Image.open(viz_path).convert("RGB"))
                    red_mask = (im[:, :, 0] > 200) & (im[:, :, 1] < 50) & (im[:, :, 2] < 50)
                    dark_mask = (im[:, :, 0] < 80) & (im[:, :, 1] < 80) & (im[:, :, 2] < 80)
                    ry, rx = np.where(red_mask)
                    dy, dx = np.where(dark_mask)
                    self.assertGreater(len(rx), 0, f"{label} had no red overlay boxes")
                    self.assertGreater(len(dx), 0, f"{label} had no dark text pixels")
                    # Red bounding box span must align tightly with rendered dark content span (4px stroke tolerance)
                    self.assertLessEqual(abs(int(rx.min()) - int(dx.min())), 10, label)
                    self.assertLessEqual(abs(int(rx.max()) - int(dx.max())), 10, label)
                    self.assertLessEqual(abs(int(ry.min()) - int(dy.min())), 10, label)
                    self.assertLessEqual(abs(int(ry.max()) - int(dy.max())), 10, label)
            finally:
                if orig_run_ocr is not None and svc._ocr is not None:
                    svc._ocr._run_ocr_on_image_array = orig_run_ocr
                svc.cleanup()

    def test_vertical_novel_pdf_auto_scan_and_right_to_left_extraction(self) -> None:
        """Vertical Japanese novel PDFs (line-based & glyph-placed) must auto-detect vertical & read R->L."""
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont

        pdfmetrics.registerFont(UnicodeCIDFont("HeiseiMin-W3", isVertical=True))
        pdfmetrics.registerFont(UnicodeCIDFont("HeiseiKakuGo-W5"))

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pdf_path = root / "vertical_novel.pdf"
            out_dir = root / "out"

            c = canvas.Canvas(str(pdf_path), pagesize=(500, 700))
            # Page 1: Vertical CID font columns placed right-to-left
            c.setFont("HeiseiMin-W3", 18)
            c.drawString(440, 620, "吾輩は猫である。名前はまだ無い。")
            c.drawString(400, 620, "どこで生れたかとんと見当がつかぬ。")
            c.drawString(360, 620, "何でも薄暗いじめじめした所で泣いていた。")
            c.showPage()
            # Page 2: Glyph-by-glyph vertical placement (each character is an individual square rect)
            c.setFont("HeiseiKakuGo-W5", 16)
            glyph_cols = [
                "山路を登りながら",
                "こう考えた。",
                "智に働けば角が立つ。",
            ]
            for ci, col_text in enumerate(glyph_cols):
                x = 420 - ci * 28
                for ri, ch in enumerate(col_text):
                    c.drawString(x, 620 - ri * 22, ch)
            c.showPage()
            c.save()

            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                prep = svc.prepare_input_file(str(pdf_path))
                doc_analysis = prep.get("document_analysis") or {}
                self.assertEqual(doc_analysis.get("detected_direction"), "vertical")
                self.assertEqual(doc_analysis.get("recommended_writing_direction"), "vertical")
                self.assertIn("縦書き", doc_analysis.get("summary_ja", ""))

                res = svc.run_ocr(
                    output_dir=str(out_dir),
                    config_override={
                        "pdf_input_mode": "smart",
                        "writing_direction": "auto",
                        "strip_headers_footers": False,
                        "txt": True,
                        "markdown": True,
                        "docx": False,
                        "json": False,
                        "xml": False,
                        "tei": False,
                        "pdf": False,
                        "visualize": False,
                    },
                    auto_load_models=True,
                )
                self.assertFalse(svc._models_ready)
                p1_text = res["results"][0]["plain_text"]
                p2_text = res["results"][1]["plain_text"]
                # Page 1 must be right-to-left: 吾輩は猫である -> どこで生れたか -> 何でも薄暗い
                self.assertLess(p1_text.index("吾輩は猫である"), p1_text.index("どこで生れたか"))
                self.assertLess(p1_text.index("どこで生れたか"), p1_text.index("何でも薄暗い"))
                # Page 2 glyph-placed columns must merge vertically & stay right-to-left
                self.assertIn("山路を登りながら", p2_text)
                self.assertIn("こう考えた。", p2_text)
                self.assertIn("智に働けば角が立つ。", p2_text)
                self.assertLess(p2_text.index("山路を登りながら"), p2_text.index("こう考えた。"))
                self.assertLess(p2_text.index("こう考えた。"), p2_text.index("智に働けば角が立つ。"))
            finally:
                svc.cleanup()

    def test_scanned_vertical_and_horizontal_document_analyzer_and_ocr_reordering(self) -> None:
        """Scanned PDFs auto-detect vertical vs horizontal via projection profiles & enforce OCR line order."""
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont

        pdfmetrics.registerFont(UnicodeCIDFont("HeiseiMin-W3", isVertical=True))
        pdfmetrics.registerFont(UnicodeCIDFont("HeiseiKakuGo-W5"))

        def _rasterize_pdf_to_scanned_pdf(src_bytes: bytes, dest_path: Path) -> None:
            src_doc = pdfium.PdfDocument(src_bytes)
            try:
                c = canvas.Canvas(str(dest_path), pagesize=(500, 700))
                for idx in range(len(src_doc)):
                    pg = src_doc[idx]
                    try:
                        pil = pg.render(scale=120.0 / 72.0).to_pil().convert("RGB")
                    finally:
                        pg.close()
                    c.drawImage(ImageReader(pil), 0, 0, width=500, height=700)
                    c.showPage()
                c.save()
            finally:
                src_doc.close()

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            # Build rasterized vertical novel scan PDF (zero embedded text)
            vbuf = io.BytesIO()
            vc = canvas.Canvas(vbuf, pagesize=(500, 700))
            vc.setFont("HeiseiMin-W3", 18)
            for idx, line in enumerate(
                [
                    "吾輩は猫である。名前はまだ無い。",
                    "どこで生れたかとんと見当がつかぬ。",
                    "何でも薄暗いじめじめした所で泣いていた。",
                    "吾輩はここで始めて人間というものを見た。",
                    "しかもあとで聞くとそれは書生であった。",
                ]
            ):
                vc.drawString(440 - idx * 42, 630, line)
            vc.showPage()
            vc.save()
            vert_scan_pdf = root / "vert_scan.pdf"
            _rasterize_pdf_to_scanned_pdf(vbuf.getvalue(), vert_scan_pdf)

            # Build rasterized horizontal doc scan PDF (zero embedded text)
            hbuf = io.BytesIO()
            hc = canvas.Canvas(hbuf, pagesize=(500, 700))
            hc.setFont("HeiseiKakuGo-W5", 16)
            for idx, line in enumerate(
                [
                    "吾輩は猫である。名前はまだ無い。",
                    "どこで生れたかとんと見当がつかぬ。",
                    "何でも薄暗いじめじめした所で泣いていた。",
                    "吾輩はここで始めて人間というものを見た。",
                    "しかもあとで聞くとそれは書生であった。",
                ]
            ):
                hc.drawString(50, 620 - idx * 36, line)
            hc.showPage()
            hc.save()
            horiz_scan_pdf = root / "horiz_scan.pdf"
            _rasterize_pdf_to_scanned_pdf(hbuf.getvalue(), horiz_scan_pdf)

            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                v_prep = svc.prepare_input_file(str(vert_scan_pdf))
                self.assertEqual(
                    v_prep["document_analysis"]["detected_direction"],
                    "vertical",
                )
                self.assertEqual(
                    v_prep["document_analysis"]["recommended_writing_direction"],
                    "vertical",
                )

                h_prep = svc.prepare_input_file(str(horiz_scan_pdf))
                self.assertEqual(
                    h_prep["document_analysis"]["detected_direction"],
                    "horizontal",
                )
                self.assertEqual(
                    h_prep["document_analysis"]["recommended_writing_direction"],
                    "horizontal",
                )

                # Verify _apply_writing_direction_to_ocr_page fixes backwards left-to-right XML lines
                backwards_xml = (
                    '<PAGE IMAGENAME="p1.png" WIDTH="1000" HEIGHT="1400">'
                    '<TEXTBLOCK CONF="0.99">'
                    '<LINE TYPE="本文" X="200" Y="100" WIDTH="36" HEIGHT="800" CONF="0.98" ORDER="0" STRING="三行目（左）"/>'
                    '<LINE TYPE="本文" X="500" Y="100" WIDTH="36" HEIGHT="800" CONF="0.98" ORDER="1" STRING="二行目（中央）"/>'
                    '<LINE TYPE="本文" X="800" Y="100" WIDTH="36" HEIGHT="800" CONF="0.98" ORDER="2" STRING="一行目（右）"/>'
                    "</TEXTBLOCK></PAGE>"
                )
                reordered = svc._apply_writing_direction_to_ocr_page(
                    {
                        "page_xml": backwards_xml,
                        "text": "三行目（左）\n二行目（中央）\n一行目（右）",
                        "json_lines": [],
                        "text_layer_lines": [],
                        "markdown_styles": {},
                    },
                    img=None,
                    effective_direction="vertical",
                )
                self.assertEqual(
                    reordered["text"],
                    "一行目（右）\n二行目（中央）\n三行目（左）",
                )
                self.assertEqual(
                    [ln["text"] for ln in reordered["json_lines"]],
                    ["一行目（右）", "二行目（中央）", "三行目（左）"],
                )
            finally:
                svc.cleanup()

    def test_ruby_attachment_vertical_and_horizontal_word_markdown_txt_and_strip(self) -> None:
        """Verify vertical & horizontal ruby (both <BLOCK TYPE='ルビ'> and small adjacent <LINE>) renders to Word <w:ruby>, Markdown {base|ruby}, and TXT base（ruby）."""
        import numpy as np
        from ndlocr_gpui_bridge.docx_writer import write_docx_document
        from ndlocr_gpui_bridge.ruby_processor import apply_ruby_to_page_result

        # 1. Vertical page: right-side small kana <LINE> AND explicit DEIMv2 <BLOCK TYPE="ルビ">
        vert_xml = (
            '<PAGE IMAGENAME="v.png" WIDTH="1000" HEIGHT="1400">'
            '<TEXTBLOCK CONF="0.99">'
            '<LINE TYPE="本文" X="600" Y="100" WIDTH="36" HEIGHT="320" CONF="0.98" ORDER="0" STRING="吾輩は猫である。"/>'
            '<LINE TYPE="本文" X="640" Y="100" WIDTH="16" HEIGHT="85" CONF="0.95" ORDER="1" STRING="わがはい"/>'
            "</TEXTBLOCK>"
            '<BLOCK TYPE="ルビ" X="640" Y="220" WIDTH="16" HEIGHT="45" CONF="0.92"/>'
            "</PAGE>"
        )

        class _FakeRubyRec:
            def read(self, _crop):
                return "ねこ"

        fake_img = np.full((1400, 1000, 3), 255, dtype=np.uint8)
        vert_res = apply_ruby_to_page_result(
            {
                "page_xml": vert_xml,
                "text": "吾輩は猫である。\nわがはい",
                "json_lines": [],
                "text_layer_lines": [],
                "markdown_styles": {},
            },
            ruby_mode="ruby",
            writing_direction="vertical",
            img=fake_img,
            recognizer=_FakeRubyRec(),
            np_mod=np,
        )
        self.assertEqual(vert_res["markdown_text"], "{吾輩|わがはい}は{猫|ねこ}である。")
        self.assertEqual(vert_res["text"], "吾輩（わがはい）は猫（ねこ）である。")
        self.assertEqual(vert_res["text_layer_lines"][0]["text"], "吾輩は猫である。")
        self.assertEqual(vert_res["ruby_count"], 2)

        # Strip mode removes both rubies cleanly without polluting body text
        vert_stripped = apply_ruby_to_page_result(
            {
                "page_xml": vert_xml,
                "text": "吾輩は猫である。\nわがはい",
                "json_lines": [],
                "text_layer_lines": [],
                "markdown_styles": {},
            },
            ruby_mode="strip",
            writing_direction="vertical",
        )
        self.assertEqual(vert_stripped["markdown_text"], "吾輩は猫である。")
        self.assertEqual(vert_stripped["text"], "吾輩は猫である。")

        # 2. Horizontal page: top-adjacent small kana <LINE> above kanji + table protection
        horiz_xml = (
            '<PAGE IMAGENAME="h.png" WIDTH="1000" HEIGHT="1400">'
            '<TEXTBLOCK CONF="0.99">'
            '<LINE TYPE="本文" X="100" Y="220" WIDTH="400" HEIGHT="36" CONF="0.98" ORDER="0" STRING="吾輩は猫である。"/>'
            '<LINE TYPE="本文" X="100" Y="196" WIDTH="100" HEIGHT="16" CONF="0.95" ORDER="1" STRING="わがはい"/>'
            '<LINE TYPE="本文" X="245" Y="196" WIDTH="55" HEIGHT="16" CONF="0.95" ORDER="2" STRING="ねこ"/>'
            "</TEXTBLOCK>"
            '<BLOCK TYPE="表組" X="100" Y="500" WIDTH="400" HEIGHT="200">'
            '<LINE TYPE="本文" X="120" Y="520" WIDTH="80" HEIGHT="14" CONF="0.95" ORDER="3" STRING="かな"/>'
            '<LINE TYPE="本文" X="120" Y="540" WIDTH="200" HEIGHT="30" CONF="0.95" ORDER="4" STRING="漢字項目"/>'
            "</BLOCK>"
            "</PAGE>"
        )
        horiz_res = apply_ruby_to_page_result(
            {
                "page_xml": horiz_xml,
                "text": "",
                "json_lines": [],
                "text_layer_lines": [],
                "markdown_styles": {},
            },
            ruby_mode="ruby",
            writing_direction="horizontal",
        )
        self.assertIn("{吾輩|わがはい}は{猫|ねこ}である。", horiz_res["markdown_text"])
        self.assertIn("吾輩（わがはい）は猫（ねこ）である。", horiz_res["text"])
        # Table cell text must NOT be consumed as ruby
        self.assertIn("かな", horiz_res["markdown_text"])
        self.assertIn("漢字項目", horiz_res["markdown_text"])

        # 3. Verify Word (.docx) emits valid native OOXML <w:ruby> for {base|ruby} & [base]{ruby}
        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = Path(tmpdir) / "ruby_novel.docx"
            write_docx_document(
                docx_path,
                [
                    {
                        "label": "Page 1",
                        "text": "{吾輩|わがはい}は{猫|ねこ}である。\n[薔薇]{ばら}が咲いた。",
                        "markdown_source": True,
                    }
                ],
                include_page_headers=False,
            )
            with zipfile.ZipFile(docx_path, "r") as zf:
                doc_xml = zf.read("word/document.xml").decode("utf-8")
            root = ET.fromstring(doc_xml)
            ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
            rubies = root.findall(".//w:ruby", ns)
            self.assertEqual(len(rubies), 3)
            pairs = []
            for rb in rubies:
                rt = "".join(t.text or "" for t in rb.findall(".//w:rt//w:t", ns))
                base = "".join(t.text or "" for t in rb.findall(".//w:rubyBase//w:t", ns))
                pairs.append((base, rt))
            self.assertEqual(pairs, [("吾輩", "わがはい"), ("猫", "ねこ"), ("薔薇", "ばら")])
            # Raw markup braces must not leak into Word XML text
            self.assertNotIn("{吾輩|わがはい}", doc_xml)
            self.assertNotIn("[薔薇]{ばら}", doc_xml)

    def test_ruby_block_multiword_strip_splitting_and_long_kanji_subspan(self) -> None:
        """Long DEIMv2 <BLOCK TYPE='ルビ'> strips with multiple words split by white-gap projection and attach accurately."""
        import numpy as np
        from ndlocr_gpui_bridge.ruby_processor import (
            apply_ruby_to_page_result,
            unescape_ruby_markdown,
        )

        # Create a 1000x1400 white page with ONE long vertical <BLOCK TYPE="ルビ"> at X=640..666, Y=100..540
        # containing 3 distinct ink segments separated by wide white gaps:
        #   seg 1: Y=100..180 (over 吾輩 in 吾輩は猫である。名前はまだ無い。, 16 chars over Y=100..740 -> 40px/char)
        #   seg 2: Y=220..260 (over 猫)
        #   seg 3: Y=420..500 (over 名前)
        img = np.full((1400, 1000, 3), 255, dtype=np.uint8)
        img[105:175, 644:662] = 0
        img[225:255, 644:662] = 0
        img[425:495, 644:662] = 0

        # Line 2: 一番獰悪な (5 chars over Y=100..300 -> 40px/char; 獰悪 is indices 2..4 = Y=180..260)
        img[185:255, 504:522] = 0

        xml = (
            '<PAGE IMAGENAME="multi_ruby.png" WIDTH="1000" HEIGHT="1400">'
            '<TEXTBLOCK CONF="0.99">'
            '<LINE TYPE="本文" X="600" Y="100" WIDTH="36" HEIGHT="640" CONF="0.98" ORDER="0" STRING="吾輩は猫である。名前はまだ無い。"/>'
            '<LINE TYPE="本文" X="460" Y="100" WIDTH="36" HEIGHT="200" CONF="0.98" ORDER="1" STRING="一番獰悪な"/>'
            "</TEXTBLOCK>"
            '<BLOCK TYPE="ルビ" X="640" Y="100" WIDTH="26" HEIGHT="405" CONF="0.88"/>'
            '<BLOCK TYPE="ルビ" X="500" Y="180" WIDTH="26" HEIGHT="80" CONF="0.85"/>'
            "</PAGE>"
        )

        # Return expected kana reading in call order for the 3 split segments + 1 segment on line 2
        expected_reads = iter(["わがはい", "ねこ", "なまえ", "どうあく"])

        class _SeqRec:
            def read(self, _crop):
                return next(expected_reads)

        res = apply_ruby_to_page_result(
            {
                "page_xml": xml,
                "text": "",
                "json_lines": [],
                "text_layer_lines": [],
                "markdown_styles": {},
            },
            ruby_mode="ruby",
            writing_direction="vertical",
            img=img,
            recognizer=_SeqRec(),
            np_mod=np,
            markdown_builder=lambda page_el, **_kw: "\n".join(
                (ln.get("STRING") or "").replace("{", "\\{").replace("|", "\\|").replace("}", "\\}")
                for ln in page_el.findall(".//LINE")
            ),
        )
        self.assertEqual(res["ruby_count"], 4)
        self.assertEqual(
            res["markdown_text"],
            "{吾輩|わがはい}は{猫|ねこ}である。{名前|なまえ}はまだ無い。\n一番{獰悪|どうあく}な",
        )
        self.assertEqual(
            res["text"],
            "吾輩（わがはい）は猫（ねこ）である。名前（なまえ）はまだ無い。\n一番獰悪（どうあく）な",
        )
        self.assertEqual(unescape_ruby_markdown(r"\{吾輩\|わがはい\}テスト"), "{吾輩|わがはい}テスト")

    def test_vertical_embedded_pdf_with_ruby_header_and_scrambled_stream_order(self) -> None:
        """Regression test for digital vertical novel PDFs (like wagahaiwa_nekodearu.pdf) where PDFium get_rect merges ruby/body/header across columns."""
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont

        pdfmetrics.registerFont(UnicodeCIDFont("HeiseiKakuGo-W5"))

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pdf_path = root / "wagahai_sample.pdf"
            out_dir = root / "out"

            c = canvas.Canvas(str(pdf_path), pagesize=(248, 330))
            for page_i in range(2):
                # Horizontal 7pt running header at top margin (y_top ~ 10pt -> pdf_y = 320)
                c.setFont("HeiseiKakuGo-W5", 7.0)
                for idx, ch in enumerate("吾輩は猫である"):
                    c.drawString(24 + idx * 7.2, 318, ch)

                # Vertical 10.6pt body column 1 written intentionally OUT OF STREAM ORDER + 5.3pt ruby わがはい
                c.setFont("HeiseiKakuGo-W5", 10.6)
                c.drawString(190, 290, "吾")
                c.drawString(190, 279, "輩")
                # 5.3pt ruby immediately to the right of 吾輩 (x=201)
                c.setFont("HeiseiKakuGo-W5", 5.3)
                for r_i, r_ch in enumerate("わがはい"):
                    c.drawString(201, 295 - r_i * 5.3, r_ch)
                # Remaining chars of column 1 in scrambled stream order
                c.setFont("HeiseiKakuGo-W5", 10.6)
                for offset, ch in ((6, "。"), (5, "る"), (4, "あ"), (3, "で"), (2, "猫"), (1, "は")):
                    c.drawString(190, 279 - offset * 11, ch)

                # Vertical 10.6pt body column 2: その後猫にも + 1-kana ruby ご strictly beside 後
                col2_text = "その後猫にも"
                for ci, ch in enumerate(col2_text):
                    c.drawString(172, 290 - ci * 11, ch)
                c.setFont("HeiseiKakuGo-W5", 5.3)
                c.drawString(183, 290 - 2 * 11 + 2, "ご")
                c.showPage()
            c.save()

            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                svc.prepare_input_file(str(pdf_path))
                res = svc.run_ocr(
                    output_dir=str(out_dir),
                    config_override={
                        "pdf_input_mode": "smart",
                        "writing_direction": "auto",
                        "ruby_mode": "ruby",
                        "strip_headers_footers": True,
                        "txt": True,
                        "markdown": True,
                        "docx": True,
                        "json": False,
                        "xml": False,
                        "tei": False,
                        "pdf": False,
                        "visualize": False,
                    },
                    auto_load_models=True,
                )
                eff = Path(res["effective_output_dir"])
                md = (eff / "wagahai_sample.md").read_text(encoding="utf-8")
                txt = (eff / "wagahai_sample.txt").read_text(encoding="utf-8")
                self.assertIn('header: "吾輩は猫である"', md)
                self.assertIn("{吾輩|わがはい}は猫である。", md)
                self.assertIn("その{後|ご}猫にも", md)
                self.assertIn("吾輩（わがはい）は猫である。", txt)
                self.assertIn("その後（ご）猫にも", txt)
                self.assertNotIn("わがはいは猫である", txt)
            finally:
                svc.cleanup()

    def test_digital_invoice_pdf_reproduces_alignment_two_column_and_vector_table(self) -> None:
        """Verify Word/DocuSign-style invoice PDF reproduces center/right alignment, 2-column header, colspan & right-aligned amounts in Word & Markdown."""
        from reportlab.lib import colors
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from reportlab.platypus import Table, TableStyle

        pdfmetrics.registerFont(UnicodeCIDFont("HeiseiKakuGo-W5"))

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pdf_path = root / "invoice_docusign.pdf"
            out_dir = root / "out"

            c = canvas.Canvas(str(pdf_path), pagesize=(595, 842))
            # Centered large title
            c.setFont("HeiseiKakuGo-W5", 20)
            c.drawCentredString(297.5, 780, "御請求書")

            # Two-column header: recipient (left) vs date & issuer (right)
            c.setFont("HeiseiKakuGo-W5", 10)
            c.drawString(50, 725, "株式会社サンプル 御中")
            c.drawRightString(545, 725, "発行日: 2026年12月15日")
            c.drawString(50, 708, "経理部 ご担当者様")
            c.drawRightString(545, 708, "請求番号: INV-2026-001")
            c.drawRightString(545, 691, "株式会社テスト商事")

            # Vector-ruled invoice detail table with shaded header, colspan=3 on total, right-aligned prices
            data = [
                ["品目", "数量", "単価", "金額"],
                ["OCRソフトウェア利用料", "2", "50,000", "100,000"],
                ["保守サポート費", "1", "20,000", "20,000"],
                ["合計金額", "", "", "120,000"],
            ]
            tbl = Table(data, colWidths=[240, 60, 95, 100], rowHeights=[24, 22, 22, 24])
            tbl.setStyle(
                TableStyle(
                    [
                        ("FONTNAME", (0, 0), (-1, -1), "HeiseiKakuGo-W5"),
                        ("FONTSIZE", (0, 0), (-1, -1), 10),
                        ("GRID", (0, 0), (-1, -1), 0.7, colors.black),
                        ("SPAN", (0, 3), (2, 3)),
                        ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                        ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                    ]
                )
            )
            tbl.wrapOn(c, 500, 400)
            tbl.drawOn(c, 50, 520)

            # Right-aligned closing note
            c.setFont("HeiseiKakuGo-W5", 10)
            c.drawRightString(545, 480, "以上")
            c.showPage()
            c.save()

            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                svc.prepare_input_file(str(pdf_path))
                res = svc.run_ocr(
                    output_dir=str(out_dir),
                    config_override={
                        "pdf_input_mode": "smart",
                        "preserve_layout": True,
                        "strip_headers_footers": False,
                        "txt": True,
                        "markdown": True,
                        "docx": True,
                        "json": False,
                        "xml": False,
                        "tei": False,
                        "pdf": False,
                        "visualize": False,
                    },
                    auto_load_models=True,
                )
                self.assertFalse(svc._models_ready)
                eff = Path(res["effective_output_dir"])
                md = (eff / "invoice_docusign.md").read_text(encoding="utf-8")
                docx_path = eff / "invoice_docusign.docx"
                self.assertTrue(docx_path.is_file())

                # Markdown preview fidelity checks
                self.assertIn('<h1 align="center">御請求書</h1>', md)
                self.assertIn("株式会社サンプル 御中", md)
                self.assertIn("発行日: 2026年12月15日", md)
                self.assertIn("| 品目 | 数量 | 単価 | 金額 |", md)
                self.assertIn("---:", md)  # right-aligned numeric columns
                self.assertIn("100,000", md)
                self.assertIn("120,000", md)
                self.assertIn('<div align="right">以上</div>', md)

                # Word (.docx) OOXML fidelity checks
                with zipfile.ZipFile(docx_path, "r") as zf:
                    doc_xml = zf.read("word/document.xml").decode("utf-8")
                root_el = ET.fromstring(doc_xml)
                ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}

                # Centered title + right-aligned closing note
                self.assertIn('<w:jc w:val="center"/>', doc_xml)
                self.assertIn('<w:jc w:val="right"/>', doc_xml)
                # At least 2 tables: borderless 2-column header + ruled detail table
                tables = root_el.findall(".//w:tbl", ns)
                self.assertGreaterEqual(len(tables), 2)
                # Detail table has colspan=3 on Total row (<w:gridSpan w:val="3"/>)
                grid_spans = [
                    gs.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val")
                    for gs in root_el.findall(".//w:gridSpan", ns)
                ]
                self.assertIn("3", grid_spans)
                # Right-aligned amount cell inside table
                self.assertIn("120,000", doc_xml)
            finally:
                svc.cleanup()

    def test_tight_leading_french_pdf_no_line_interleaving_and_clean_markdown_punctuation(self) -> None:
        """Regression test for French/Latin novels (like Monte-Cristo):
        1. Tightly-leaded lines with descenders ('p','q') above accented capitals ('É','À')
           must never merge and interleave characters.
        2. Markdown output must not leak over-escaped `\\!` or mid-line `\\-` from upstream
           `_escape_markdown_paragraph`, while preserving genuine Markdown syntax escapes.
        """
        from reportlab.pdfgen import canvas as rl_canvas
        from ndlocr_gpui_bridge.ruby_processor import unescape_ruby_markdown

        # Direct unit check of Markdown unescaping edge cases
        self.assertEqual(
            unescape_ruby_markdown(
                "« Ah \\! c’est vous, Dantès \\! » dit\\-il\\.\n"
                "\\- bullet\\-safe\n"
                "\\![alt](img.png)\n"
                "| col1 | a \\| b |\n"
                "{吾輩|わがはい}は猫である \\!"
            ),
            "« Ah ! c’est vous, Dantès ! » dit-il\\.\n"
            "\\- bullet-safe\n"
            "\\![alt](img.png)\n"
            "| col1 | a \\| b |\n"
            "{吾輩|わがはい}は猫である !",
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            pdf_path = tmp_dir / "monte_cristo_sample.pdf"
            out_dir = tmp_dir / "out"
            out_dir.mkdir()

            c = rl_canvas.Canvas(str(pdf_path), pagesize=(520, 504))
            # Tight leading (~1.12x font size) with descenders 'p'/'q' directly above 'É'
            c.setFont("Helvetica", 18)
            c.drawString(28, 408, "Le Comte de Monte-Cristo est presente ici en")
            c.drawString(28, 387, "six volumes. Edition de reference : Monte-Cristo")
            c.drawString(28, 366, "« Ah ! c'est vous, Dantes ! » dit-il, est-il vrai ?")
            c.showPage()
            c.save()

            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                svc.prepare_input_file(str(pdf_path))
                res = svc.run_ocr(
                    output_dir=str(out_dir),
                    config_override={
                        "pdf_input_mode": "smart",
                        "preserve_layout": True,
                        "strip_headers_footers": False,
                        "txt": True,
                        "markdown": True,
                        "docx": True,
                        "json": False,
                        "xml": False,
                        "tei": False,
                        "pdf": False,
                        "visualize": False,
                    },
                    auto_load_models=True,
                )
                eff = Path(res["effective_output_dir"])
                md = (eff / "monte_cristo_sample.md").read_text(encoding="utf-8")
                txt = (eff / "monte_cristo_sample.txt").read_text(encoding="utf-8")

                # Each line must stay completely separated (no interleaving)
                self.assertIn("Le Comte de Monte-Cristo est presente ici en", txt)
                self.assertIn("six volumes. Edition de reference : Monte-Cristo", txt)
                self.assertIn("Ah ! c'est vous, Dantes !", txt)
                # Markdown must not contain over-escaped \! or mid-line \-
                self.assertNotIn("\\!", md)
                self.assertNotIn("Monte\\-Cristo", md)
                self.assertNotIn("dit\\-il", md)
                self.assertIn("Ah ! c'est vous, Dantes !", md)
                self.assertIn("Monte-Cristo", md)
                self.assertIn("dit-il", md)
            finally:
                svc.cleanup()

    def test_scanned_corporate_registry_watermark_removal_and_ruled_table_with_cancellation_underline(
        self,
    ) -> None:
        """Verify 履歴事項全部証明書 (scanned corporate registry certificate):
        1. `clean_scan_watermark` strips pale green security watermarks, pale gray copy-guard
           patterns, and overlapping red official seals while keeping black text & rules crisp.
        2. `build_scanned_ruled_table_layout` reconstructs the full-page ruled grid with exact
           `rowspan` for multi-row left-column headers AND ignores cancellation underlines
           (抹消下線) floating inside cells without falsely splitting rows.
        3. Word (.docx) receives native `<w:vMerge>` merged cells and Markdown gets clean tables.
        """
        import cv2
        import numpy as np
        from ndlocr_gpui_bridge.scan_preprocess import (
            build_scanned_ruled_table_layout,
            clean_scan_watermark,
        )

        h, w = 1500, 1100
        img = np.full((h, w, 3), 255, dtype=np.uint8)

        # 1. Draw pale green 法務局 security watermark stripes & diagonal text-like marks
        for y in range(40, h - 40, 60):
            cv2.line(img, (40, y), (w - 40, y + 18), (158, 204, 168), 3)
        for x in range(80, w - 80, 110):
            cv2.circle(img, (x, 300), 22, (162, 206, 172), 2)
            cv2.circle(img, (x, 900), 22, (194, 194, 194), 2)  # pale gray copy-guard mark

        # 2. Draw red official seal overlapping the bottom-right region
        cv2.rectangle(img, (760, 1260), (960, 1420), (212, 62, 58), 4)
        cv2.line(img, (780, 1340), (940, 1340), (212, 62, 58), 3)

        # 3. Draw 履歴事項全部証明書 ruled grid:
        # Outer box: x=[80..1020], y=[180..1180]
        # Vertical column divider: x=300
        # Horizontal dividers:
        #   y=180 (top outer, full width)
        #   y=280 (row 0 -> row 1, full width)
        #   y=400 (interior right-column-only divider! x=[300..1020] -> left col 商号 spans rows 1-2)
        #   y=520 (row 2 -> row 3, full width)
        #   y=1180 (bottom outer, full width)
        black = (20, 20, 20)
        cv2.line(img, (80, 180), (1020, 180), black, 3)
        cv2.line(img, (80, 280), (1020, 280), black, 3)
        cv2.line(img, (300, 400), (1020, 400), black, 3)  # right column only -> rowspan=2 on left!
        cv2.line(img, (80, 520), (1020, 520), black, 3)
        cv2.line(img, (80, 1180), (1020, 1180), black, 3)
        cv2.line(img, (80, 180), (80, 1180), black, 3)
        cv2.line(img, (300, 180), (300, 1180), black, 3)
        cv2.line(img, (1020, 180), (1020, 1180), black, 3)

        # 4. Draw cancellation underlines (抹消下線) floating inside cells (NOT touching V-lines!)
        cv2.line(img, (340, 365), (760, 365), black, 2)  # underline under old company name
        cv2.line(img, (340, 680), (820, 680), black, 2)  # underline under former officer

        # 5. Draw sample black text stroke overlapped by the red seal to verify black ink survives
        cv2.rectangle(img, (820, 1310), (850, 1370), (30, 22, 22), -1)

        cleaned = clean_scan_watermark(img)
        self.assertEqual(cleaned.shape, img.shape)

        # Green watermark sample point (no black rule nearby) must be whitened
        self.assertGreaterEqual(int(cleaned[300, 80 + 22, 0]), 240)
        # Gray copy-guard circle sample point must be whitened
        self.assertGreaterEqual(int(cleaned[900, 80 + 22, 0]), 240)
        # Red seal border (where no black ink overlaps) must be whitened
        self.assertGreaterEqual(int(cleaned[1260, 800, 0]), 240)
        # Black text overlapped by red seal must stay dark
        self.assertLess(int(cleaned[1340, 835, 0]), 110)
        # Black table rules must stay dark
        self.assertLess(int(cleaned[180, 500, 0]), 100)
        self.assertLess(int(cleaned[600, 300, 0]), 100)

        # Build mock OCR XML representing upstream DEIMv2+PARSeq output on the cleaned image
        page_xml = (
            f'<PAGE IMAGENAME="registry_scan.png" WIDTH="{w}" HEIGHT="{h}">'
            '<LINE TYPE="本文" ORDER="0" X="380" Y="80" WIDTH="340" HEIGHT="42" CONF="0.99" STRING="履歴事項全部証明書"/>'
            '<LINE TYPE="本文" ORDER="1" X="100" Y="215" WIDTH="180" HEIGHT="30" CONF="0.99" STRING="会社法人等番号"/>'
            '<LINE TYPE="本文" ORDER="2" X="340" Y="215" WIDTH="260" HEIGHT="30" CONF="0.99" STRING="0100-01-123456"/>'
            '<LINE TYPE="本文" ORDER="3" X="140" Y="380" WIDTH="90" HEIGHT="30" CONF="0.99" STRING="商号"/>'
            '<LINE TYPE="本文" ORDER="4" X="340" Y="325" WIDTH="320" HEIGHT="30" CONF="0.99" STRING="株式会社旧サンプル"/>'
            '<LINE TYPE="本文" ORDER="5" X="340" Y="445" WIDTH="320" HEIGHT="30" CONF="0.99" STRING="株式会社新サンプル"/>'
            '<LINE TYPE="本文" ORDER="6" X="100" Y="780" WIDTH="180" HEIGHT="30" CONF="0.99" STRING="役員に関する事項"/>'
            '<LINE TYPE="本文" ORDER="7" X="340" Y="635" WIDTH="340" HEIGHT="30" CONF="0.99" STRING="取締役 山田太郎"/>'
            '<LINE TYPE="本文" ORDER="8" X="340" Y="740" WIDTH="340" HEIGHT="30" CONF="0.99" STRING="代表取締役 佐藤花子"/>'
            '<LINE TYPE="本文" ORDER="9" X="340" Y="840" WIDTH="340" HEIGHT="30" CONF="0.99" STRING="監査役 鈴木一郎"/>'
            '<LINE TYPE="本文" ORDER="10" X="100" Y="1230" WIDTH="520" HEIGHT="28" CONF="0.99" STRING="これは登記簿に記録されている事項の全部を証明した書面である。"/>'
            "</PAGE>"
        )
        page_result = {"page_xml": page_xml, "text": ""}

        res = build_scanned_ruled_table_layout(cleaned, page_result)
        self.assertIsNotNone(res)
        elements, md, _plain, tbl_count = res
        self.assertEqual(tbl_count, 1)

        # Must preserve centered title above table + table + certification line below
        self.assertIn('<h1 align="center">履歴事項全部証明書</h1>', md)
        self.assertIn("これは登記簿に記録されている事項の全部を証明した書面である。", md)

        tbl_elems = [e for e in elements if e["type"] == "table"]
        self.assertEqual(len(tbl_elems), 1)
        tbl = tbl_elems[0]
        # Exactly 4 rows (NOT 6 rows from the 2 cancellation underlines!) and 2 columns
        self.assertEqual(tbl["row_count"], 4)
        self.assertEqual(tbl["col_count"], 2)
        # Left column "商号" must have rowspan="2" (and centered alignment!)
        self.assertIn('rowspan="2"', tbl["html"])
        self.assertIn(">商号<", tbl["html"])
        # All 3 officers must stay together inside the single multi-line cell (not split by 抹消下線)
        self.assertIn("取締役 山田太郎<br/>代表取締役 佐藤花子<br/>監査役 鈴木一郎", tbl["html"])

        # Verify Word (.docx) generation produces valid OOXML with <w:vMerge>
        with tempfile.TemporaryDirectory() as tmp:
            docx_path = Path(tmp) / "registry_scan.docx"
            write_docx_document(
                docx_path,
                [{"label": "Page 1", "text": md, "layout_elements": elements}],
                include_page_numbers=False,
            )
            with zipfile.ZipFile(docx_path, "r") as zf:
                doc_xml = zf.read("word/document.xml").decode("utf-8")
            self.assertIn('<w:vMerge w:val="restart"/>', doc_xml)
            self.assertIn("<w:vMerge/>", doc_xml)
            self.assertIn("株式会社新サンプル", doc_xml)
            self.assertIn("代表取締役 佐藤花子", doc_xml)

    def test_filter_pseudo_separator_lines_drops_dashed_and_tilted_rules_keeps_real_text(
        self,
    ) -> None:
        """Verify pixel-based separator filter drops `ーーーーーーーー` / tilted underline
        hallucinations (e.g. 'TO TO TO...') while strictly preserving genuine text lines
        (dates, real 'TO TO TO', and short kanji '一')."""
        import cv2
        import numpy as np
        from PIL import Image, ImageDraw, ImageFont
        from ndlocr_gpui_bridge.scan_preprocess import filter_pseudo_separator_lines

        pil_img = Image.new("RGB", (900, 560), (255, 255, 255))
        draw = ImageDraw.Draw(pil_img)
        font = ImageFont.load_default(size=28)

        # 1. Real text line 1 (top)
        draw.text((60, 40), "Heisei 10-10-01", fill=(15, 15, 15), font=font)
        # 2. Pseudo-separator made of horizontal dashes `ーーーーーーーー` (3px thick, 340px wide)
        for sx in range(60, 390, 28):
            draw.rectangle((sx, 118, sx + 20, 121), fill=(15, 15, 15))
        # 3. Real text line 2
        draw.text((60, 165), "Reiwa 01-10-01", fill=(15, 15, 15), font=font)
        # 4. Slightly tilted (2-deg) solid underline rule (360px wide, 2px thick)
        img_np = np.array(pil_img)
        cv2.line(img_np, (60, 248), (420, 260), (15, 15, 15), 2)
        pil_img = Image.fromarray(img_np)
        draw = ImageDraw.Draw(pil_img)
        # 5. Real printed "TO TO TO TO" (must NOT be removed!)
        draw.text((60, 305), "TO TO TO TO", fill=(15, 15, 15), font=font)
        # 6. Short horizontal stroke simulating single kanji `一` (24px wide — must NOT be removed!)
        draw.rectangle((60, 395, 84, 399), fill=(15, 15, 15))

        img_arr = np.array(pil_img)
        page_xml = (
            '<PAGE IMAGENAME="sep.png" WIDTH="900" HEIGHT="560">'
            '<LINE TYPE="本文" ORDER="0" X="55" Y="35" WIDTH="320" HEIGHT="36" CONF="0.99" STRING="平成10年10月1日"/>'
            '<LINE TYPE="本文" ORDER="1" X="55" Y="106" WIDTH="350" HEIGHT="26" CONF="0.62" STRING="TO TO TO TO TO"/>'
            '<LINE TYPE="本文" ORDER="2" X="55" Y="160" WIDTH="320" HEIGHT="36" CONF="0.99" STRING="令和1年10月1日"/>'
            '<LINE TYPE="本文" ORDER="3" X="55" Y="240" WIDTH="370" HEIGHT="28" CONF="0.55" STRING="LLLLLL"/>'
            '<LINE TYPE="本文" ORDER="4" X="55" Y="300" WIDTH="280" HEIGHT="36" CONF="0.98" STRING="TO TO TO TO"/>'
            '<LINE TYPE="本文" ORDER="5" X="55" Y="385" WIDTH="34" HEIGHT="24" CONF="0.95" STRING="一"/>'
            "</PAGE>"
        )
        page_result = {
            "page_xml": page_xml,
            "text": "平成10年10月1日\nTO TO TO TO TO\n令和1年10月1日\nLLLLLL\nTO TO TO TO\n一",
            "json_lines": [],
            "text_layer_lines": [],
        }

        filtered = filter_pseudo_separator_lines(page_result, img_arr)
        kept_lines = [ln for ln in filtered["text"].splitlines() if ln.strip()]
        self.assertEqual(
            kept_lines,
            ["平成10年10月1日", "令和1年10月1日", "TO TO TO TO", "一"],
        )
        self.assertNotIn("TO TO TO TO TO", filtered["page_xml"])
        self.assertNotIn("LLLLLL", filtered["page_xml"])
        self.assertEqual(len(filtered["json_lines"]), 4)

    def test_remove_dither_dot_pattern_erases_binary_ground_pattern_keeps_text(self) -> None:
        """1-bit B&W scans of 登記簿 paper turn the printed 地紋 into a page-wide field of
        isolated 1-2 px black dots. They must be erased (so DEIMv2/PARSeq stop reading
        `0,000000…` from empty cells and dashed separators get detected again), while text,
        periods and dashes stay pixel-identical — and clean pages are never touched."""
        import cv2
        import numpy as np
        from ndlocr_gpui_bridge.scan_preprocess import (
            filter_pseudo_separator_lines,
            remove_dither_dot_pattern,
        )

        h, w = 3508, 2480  # A4 @ 300 dpi
        clean = np.full((h, w, 3), 255, dtype=np.uint8)
        # Text-like strokes, a 7 px period and a dashed `－－－－` separator
        for i in range(12):
            cv2.rectangle(clean, (300 + i * 60, 600), (340 + i * 60, 650), (10, 10, 10), 4)
        cv2.rectangle(clean, (1100, 640), (1102, 642), (10, 10, 10), -1)  # 3x3 period
        for sx in range(1690, 2230, 36):
            cv2.rectangle(clean, (sx, 1150), (sx + 26, 1153), (10, 10, 10), -1)

        out_clean, n_clean = remove_dither_dot_pattern(clean)
        self.assertEqual(n_clean, 0)
        self.assertIs(out_clean, clean)

        rng = np.random.default_rng(7)
        noisy = clean.copy()
        ys = rng.integers(0, h, 60000)
        xs = rng.integers(0, w, 60000)
        noisy[ys, xs] = 30  # isolated 1 px dither dots everywhere (incl. behind the dashes)
        out, n = remove_dither_dot_pattern(noisy)
        self.assertGreater(n, 50000)
        ink_clean = clean[:, :, 0] < 128
        ink_out = out[:, :, 0] < 128
        # Every genuine ink pixel survives (dots touching strokes merge into them and stay)
        self.assertTrue(bool(np.all(ink_out[ink_clean])))
        # Almost no stray dots remain
        self.assertLess(int((ink_out & ~ink_clean).sum()), 600)

        # The dashed separator is recognised as a pseudo-separator again after cleaning
        page_xml = (
            '<PAGE IMAGENAME="d.png" WIDTH="2480" HEIGHT="3508">'
            '<LINE TYPE="本文" ORDER="0" X="280" Y="590" WIDTH="760" HEIGHT="70" CONF="0.9" STRING="平成30年12月17日変更"/>'
            '<LINE TYPE="本文" ORDER="1" X="1688" Y="1131" WIDTH="554" HEIGHT="51" CONF="0.5" STRING="01,000,,,000000000000000000019.11"/>'
            "</PAGE>"
        )
        res = filter_pseudo_separator_lines(
            {"page_xml": page_xml, "text": "", "json_lines": [], "text_layer_lines": []}, out
        )
        self.assertNotIn("0000000", res["page_xml"])
        self.assertIn("平成30年12月17日変更", res["page_xml"])


        # Integrated into the default scan preprocessing (before OCR)
        from ndlocr_gpui_bridge.scan_preprocess import preprocess_scan_image

        pre = preprocess_scan_image(noisy.copy(), auto_deskew=False, exclude_qr_and_stamps=False)
        self.assertLess(int((pre < 128).any(axis=2).sum()), int((noisy < 128).any(axis=2).sum()))
        self.assertEqual(
            int((preprocess_scan_image(noisy.copy(), auto_deskew=False, exclude_qr_and_stamps=False, remove_dot_pattern=False) < 128).any(axis=2).sum()),
            int((noisy < 128).any(axis=2).sum()),
        )
    def test_filter_background_pattern_lines_drops_faint_and_low_confidence_pattern_lines(
        self,
    ) -> None:
        """Lines read from paper patterns are dropped: faint 「複写」 copy-guard rows, and
        repetitive low-confidence strings from decorative borders. Real lines — including a
        moderately gray label, a short low-confidence word and a repetitive *confident*
        number — are kept."""
        import numpy as np
        from PIL import Image, ImageDraw
        from ndlocr_gpui_bridge.scan_preprocess import filter_background_pattern_lines

        img = Image.new("RGB", (1200, 700), (255, 255, 255))
        d = ImageDraw.Draw(img)
        boxes = {
            "real": (60, 40, 700, 80, 15),
            "gray_label": (60, 120, 400, 160, 130),
            "fukusha": (60, 200, 900, 240, 200),
            "border": (60, 300, 1100, 340, 90),
            "number": (60, 400, 600, 440, 15),
            "short": (60, 500, 140, 540, 15),
        }
        for x0, y0, x1, y1, g in boxes.values():
            for x in range(x0 + 4, x1 - 20, 34):
                d.rectangle((x, y0 + 6, x + 22, y1 - 6), outline=(g, g, g), width=3)
        arr = np.array(img)

        texts = {
            "real": "東京都千代田区丸の内一丁目",
            "gray_label": "（フリガナ）",
            "fukusha": "複写  複写  複写  複写",
            "border": "●いひの●ゆのひ●●ゆゆひ●いわ○わいの○○○",
            "number": "0100-01-123456000",
            "short": "角",
        }
        lines = []
        for i, (k, (x0, y0, x1, y1, _)) in enumerate(boxes.items()):
            lines.append(
                f'<LINE TYPE="本文" ORDER="{i}" X="{x0}" Y="{y0}" WIDTH="{x1 - x0}" '
                f'HEIGHT="{y1 - y0}" CONF="0.9" STRING="{texts[k]}"/>'
            )
        page_xml = '<PAGE IMAGENAME="p.png" WIDTH="1200" HEIGHT="700">' + "".join(lines) + "</PAGE>"

        class _StubRecognizer:
            """PARSeq stand-in: low confidence for the border crop, high otherwise."""

            def __init__(self) -> None:
                self.output_names = ["out"]
                self.input_names = ["in"]
                self.session = self
                self._crop_gray = 0

            def preprocess(self, crop):
                self._crop_gray = int(np.percentile(crop, 2))
                return crop

            def run(self, _names, _feeds):
                vocab = 8
                p_top = 0.55 if 60 <= self._crop_gray <= 110 else 0.99
                steps = []
                for t in range(6):
                    row = np.full(vocab, (1.0 - p_top) / (vocab - 1))
                    row[0 if t == 5 else 1 + t % 3] = p_top
                    steps.append(np.log(row))
                return [np.array([steps])]

        rec = _StubRecognizer()
        res = filter_background_pattern_lines(
            {"page_xml": page_xml, "text": "", "json_lines": [], "text_layer_lines": []},
            arr,
            recognizer30=rec,
            recognizer50=rec,
            recognizer100=rec,
        )
        kept = [ln for ln in res["text"].splitlines() if ln.strip()]
        self.assertEqual(
            kept,
            [texts["real"], texts["gray_label"], texts["number"], texts["short"]],
        )

    def test_pattern_residue_text_helpers_on_real_registry_outputs(self) -> None:
        """Strings observed on a real 1-bit scanned 履歴事項全部証明書 (82 pages): residue that
        PARSeq produced from the paper's 地紋 is stripped, genuine content is untouched."""
        import numpy as np
        from ndlocr_gpui_bridge.scan_preprocess import (
            _is_latin_gibberish,
            _looks_like_recognition_loop,
            _strip_degenerate_runs,
            _trim_low_confidence_ascii_tail,
        )

        cleaned = {
            "24. 前各号に附帯関連する一切の事業  0,0000000000000000000000000000": "24. 前各号に附帯関連する一切の事業",
            "6.強制転換  11,000000000000000000000000000": "6.強制転換",
            "11,000,,,0000000000000222222222222222222222222200000": "",
            "--------------------------------": "",
            "111111111-------------1": "",
            "1万2000個  ------------------------------": "1万2000個",
            "調整後の転換価額=調整前の転換価額X-------------------------------------------------": "調整後の転換価額=調整前の転換価額X",
            "調整後行使価額=調整前行使価額 X IIIIIIIIIIIIIIIIIIIIIIIIII": "調整後行使価額=調整前行使価額 X",
            "整理番号今123-456-00000000000000000000000000000000000": "整理番号今123-456",
        }
        for src, want in cleaned.items():
            self.assertEqual(_strip_degenerate_runs(src), want, src)
        for keep in (
            "0100-01-123456",
            "10,000,000,000円",
            "金100000000000円",
            "12,300,000,000円×(1+0.12) (12)",
            "令和 1年 7月25日登記",
            "整理番号今123456*下線のあるものは抹消事項であることを示す。  82/82",
        ):
            self.assertEqual(_strip_degenerate_runs(keep), keep)

        self.assertTrue(_looks_like_recognition_loop("当社は、当社は、当社は、当社は、"))
        self.assertTrue(
            _looks_like_recognition_loop("7. 長期電力価格、長期電力価格、長期電力価勢、長期電力価格、")
        )
        for ok in (
            "当社は、以下の各号に基づき本新株予約権を取得することができる。当社は、",
            "10,000,000,000円",
            "0100-01-123456",
        ):
            self.assertFalse(_looks_like_recognition_loop(ok))

        for junk in ("CON CON CONTER", "MARE TON 196 19", "on RS 10M ander --"):
            self.assertTrue(_is_latin_gibberish(junk))
        for not_junk in ("0100-01-123456", "1/82", "東京 CON"):
            self.assertFalse(_is_latin_gibberish(not_junk))

        class _CharConfRecognizer:
            """Decodes `text` with high confidence on the Japanese part and `tail_p` on ASCII."""

            def __init__(self, text: str, tail_p: float) -> None:
                self.charlist = sorted(set(text))
                self.output_names, self.input_names = ["o"], ["i"]
                self.session = self
                self._text, self._tail_p = text, tail_p

            def preprocess(self, crop):
                return crop

            def run(self, _n, _f):
                vocab = len(self.charlist) + 1
                rows = []
                for ch in self._text + "\0":
                    k = 0 if ch == "\0" else self.charlist.index(ch) + 1
                    p = self._tail_p if ch.isascii() and ch != "\0" else 0.99
                    row = np.full(vocab, (1.0 - p) / (vocab - 1))
                    row[k] = p
                    rows.append(np.log(row))
                return [np.array([rows])]

        line = "当会社は、株式にかかる株券を発行する。 Mar-L Brither 2912, 195"
        crop = np.zeros((10, 10, 3), dtype=np.uint8)
        self.assertEqual(
            _trim_low_confidence_ascii_tail(line, _CharConfRecognizer(line, 0.45), crop),
            "当会社は、株式にかかる株券を発行する。",
        )
        confident = "本店 東京都千代田区 Shizen Energy Inc."
        self.assertEqual(
            _trim_low_confidence_ascii_tail(confident, _CharConfRecognizer(confident, 0.97), crop),
            confident,
        )

    @staticmethod
    def _fixed_reading_recognizer(read_fn, conf: float):
        """PARSeq stand-in: `read()` returns `read_fn(crop)`; logits give `conf` per step."""
        import numpy as np

        class _Rec:
            output_names = ["out"]
            input_names = ["in"]

            def __init__(self) -> None:
                self.session = self

            def read(self, crop):
                return read_fn(crop)

            def preprocess(self, crop):
                return crop

            def run(self, _names, _feeds):
                vocab = 8
                steps = []
                for t in range(6):
                    row = np.full(vocab, (1.0 - conf) / (vocab - 1))
                    row[0 if t == 5 else 1 + t % 3] = conf
                    steps.append(np.log(row))
                return [np.array([steps])]

        return _Rec()

    def test_pattern_piece_verdicts_for_wide_gap_and_cell_recovery_pieces(self) -> None:
        """Regression (v0.3.11) for `_is_pattern_piece`: fragments read from the faint halo
        left after 地紋 removal, dash-only and Latin-gibberish pieces are rejected; a dark,
        confidently read Japanese piece is kept."""
        import numpy as np
        from ndlocr_gpui_bridge.scan_preprocess import _is_pattern_piece

        dark = np.full((32, 200, 3), 255, dtype=np.uint8)
        dark[8:24, 10:190] = 20
        faint = np.full((32, 200, 3), 255, dtype=np.uint8)
        faint[8:24, 10:190] = 200
        sure = self._fixed_reading_recognizer(lambda _c: "", 0.99)
        unsure = self._fixed_reading_recognizer(lambda _c: "", 0.70)

        self.assertFalse(_is_pattern_piece("本店所在地", sure, dark))
        self.assertTrue(_is_pattern_piece("本店所在地", sure, faint))  # halo only
        self.assertTrue(_is_pattern_piece("ミュニュー", sure, faint))
        self.assertTrue(_is_pattern_piece("--------", sure, dark))
        self.assertTrue(_is_pattern_piece("0,000000000000000000000", sure, dark))
        self.assertTrue(_is_pattern_piece("CON CON CONTER", unsure, dark))
        self.assertFalse(_is_pattern_piece("CON CON CONTER", unsure, dark, cjk_page=False))
        self.assertTrue(_is_pattern_piece("発行可能株式", unsure, dark, min_conf=0.9))
        self.assertFalse(_is_pattern_piece("発行可能株式", sure, dark, min_conf=0.9))

    def test_missed_cell_recovery_rejects_pattern_bands_and_keeps_real_text(self) -> None:
        """Regression (v0.3.11): table-cell recovery OCR'd hatch / 地紋 bands in empty cells
        into `"`, `………`, `ミュニュー`, `月1年1月1日本研究所得られる。`. A real printed
        line in an empty cell must still be recovered."""
        import cv2
        import numpy as np
        from ndlocr_gpui_bridge.scan_preprocess import _recover_missed_cell_lines

        def cell_with_band(band_h: int, ink: int) -> np.ndarray:
            img = np.full((200, 700, 3), 255, dtype=np.uint8)
            y0 = 100 - band_h // 2
            for x in range(60, 560, 30):
                img[y0 : y0 + band_h, x : x + 24] = ink
            return img

        def recover(img: np.ndarray, text: str, conf: float):
            rec = self._fixed_reading_recognizer(lambda _c: text, conf)
            gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
            got = _recover_missed_cell_lines(
                img, gray, 0.0, 0.0, 700.0, 200.0, [],
                recognizer30=rec, recognizer50=rec, recognizer100=rec, ref_line_h=30.0,
            )
            return [ln.text for ln in got]

        normal_dark = cell_with_band(30, 20)
        self.assertEqual(recover(normal_dark, "発行可能株式総数", 0.95), ["発行可能株式総数"])
        # Punctuation / single-symbol readings are never a recovered line
        self.assertEqual(recover(normal_dark, '"', 0.95), [])
        self.assertEqual(recover(normal_dark, "………", 0.95), [])
        self.assertEqual(recover(normal_dark, "1 '", 0.95), [])
        # Only faint halo ink (what remains of a removed dot 地紋) -> not text
        self.assertEqual(recover(cell_with_band(30, 160), "ミュニュー", 0.95), [])
        # A band far taller than a text line must be read with high confidence
        tall = cell_with_band(80, 20)
        self.assertEqual(recover(tall, "月1年1月1日本研究所得られる。", 0.80), [])
        self.assertEqual(recover(tall, "資本金の額", 0.97), ["資本金の額"])

    def test_background_filter_repairs_recognition_loops_and_drops_separator_gibberish(
        self,
    ) -> None:
        """Regression (v0.3.11): after 地紋 removal PARSeq looped on a clean line
        (`当社は、当社は、…`) – it must be re-read, not dropped; a dashed separator split
        into `CON COND PROND …` is dropped even at high confidence because the whole box
        reads as `-----`."""
        import numpy as np
        from ndlocr_gpui_bridge.scan_preprocess import filter_background_pattern_lines

        img = np.full((400, 1400, 3), 255, dtype=np.uint8)
        boxes = {"loop": (60, 40, 660, 80), "real": (60, 140, 560, 180), "sep": (60, 260, 1340, 300)}
        for x0, y0, x1, y1 in boxes.values():
            for x in range(x0 + 4, x1 - 20, 34):
                img[y0 + 6 : y1 - 6, x : x + 22] = 15

        def page(texts):
            lines = "".join(
                f'<LINE TYPE="本文" ORDER="{i}" X="{x0}" Y="{y0}" WIDTH="{x1 - x0}" '
                f'HEIGHT="{y1 - y0}" CONF="0.9" STRING="{texts[k]}"/>'
                for i, (k, (x0, y0, x1, y1)) in enumerate(boxes.items())
            )
            xml = f'<PAGE IMAGENAME="p.png" WIDTH="1400" HEIGHT="400">{lines}</PAGE>'
            return {"page_xml": xml, "text": "", "json_lines": [], "text_layer_lines": []}

        fixed = "当社は、本新株予約権を取得することができる。"
        looping = self._fixed_reading_recognizer(lambda _c: "当社は、当社は、当社は、当社は、", 0.95)

        def by_width(crop):
            w = crop.shape[1]
            return "------------------------------" if w > 1000 else fixed

        reader = self._fixed_reading_recognizer(by_width, 0.96)
        res = filter_background_pattern_lines(
            page(
                {
                    "loop": "当社は、当社は、当社は、当社は、",
                    "real": "東京都千代田区丸の内一丁目",
                    "sep": "CON COND PROND PRONT PREND PREND PRENTE",
                }
            ),
            img,
            recognizer30=looping,
            recognizer50=reader,
            recognizer100=reader,
        )
        kept = [ln for ln in res["text"].splitlines() if ln.strip()]
        self.assertEqual(kept, [fixed, "東京都千代田区丸の内一丁目"])

    def test_analyzer_recommends_watermark_removal_for_gray_monochrome_ground_pattern(
        self,
    ) -> None:
        """Regression (v0.3.11): gray guilloche / tiled 「複写」 copy-guard patterns were not
        detected (only pastel colours were); gray-printed text alone must not trigger it."""
        import cv2
        import numpy as np
        from ndlocr_gpui_bridge.document_analyzer import detect_watermark_from_rgb_array

        rng = np.random.default_rng(3)
        h, w = 1400, 1000

        def text_rows(img, ink):
            for y in range(120, h - 120, 60):
                for x in range(80, w - 80, 26):
                    if rng.random() < 0.85:
                        cv2.rectangle(img, (x, y), (x + 18, y + 20), (ink,) * 3, 2)

        guilloche = np.full((h, w, 3), 255, dtype=np.uint8)
        for k in range(0, h + w, 14):
            pts = np.array(
                [[x, int(k - x * 0.6 + 12 * np.sin(x / 25.0))] for x in range(0, w, 6)], np.int32
            )
            cv2.polylines(guilloche, [pts], False, (185, 185, 185), 1)
        text_rows(guilloche, 20)
        self.assertTrue(detect_watermark_from_rgb_array(guilloche, np)[0])

        gray_text_only = np.full((h, w, 3), 255, dtype=np.uint8)
        text_rows(gray_text_only, 120)
        self.assertFalse(detect_watermark_from_rgb_array(gray_text_only, np)[0])

    def test_light_pattern_layer_detection_and_removal_spares_gray_text_and_shading(
        self,
    ) -> None:
        """Gray monochrome 地紋 (guilloche waves) is detected and removed by
        `clean_scan_watermark` (previously it swamped Otsu and stayed visible), while genuine
        gray-printed text, gray table shading and photos are never flagged."""
        import math

        import cv2
        import numpy as np
        from ndlocr_gpui_bridge.scan_preprocess import (
            clean_scan_watermark,
            detect_light_pattern_layer,
        )

        h, w = 1800, 1300
        base = np.full((h, w, 3), 255, dtype=np.uint8)
        for r in range(10):
            for i in range(14):
                x = 150 + i * 60
                cv2.rectangle(base, (x, 300 + r * 110), (x + 40, 340 + r * 110), (15, 15, 15), 4)

        pattern = base.copy()
        layer = np.full_like(base, 255)
        for k in range(0, h + 60, 26):
            pts = np.array(
                [(x, int(k + 14 * math.sin(x / 37.0) + 8 * math.sin(x / 11.0 + k))) for x in range(0, w, 3)],
                np.int32,
            )
            cv2.polylines(layer, [pts], False, (175, 175, 175), 2, cv2.LINE_AA)
        pattern = np.minimum(pattern, layer)

        gray_text = base.copy()
        for r in range(0, 10, 3):
            for i in range(14):
                x = 150 + i * 60
                cv2.rectangle(gray_text, (x, 300 + r * 110), (x + 40, 340 + r * 110), (140, 140, 140), 4)

        shaded = base.copy()
        for r in range(0, 10, 2):
            sub = shaded[290 + r * 110 : 350 + r * 110, 120:1180]
            sub[sub > 200] = 215

        self.assertTrue(detect_light_pattern_layer(pattern)[0])
        for neg in (base, gray_text, shaded):
            self.assertFalse(detect_light_pattern_layer(neg)[0])

        cleaned = clean_scan_watermark(pattern)
        gap = cleaned[360:400, 100:1200]  # between text rows: pattern only
        self.assertGreater(float(gap.mean()), 250.0)
        text_box = cleaned[300:342, 150:192]
        self.assertLess(int(text_box.min()), 80)

    def test_deskew_ignores_hough_evidence_from_a_single_row(self) -> None:
        """Hough segments that all come from one printed row (e.g. a certificate's last
        sentence, a wavy 地紋 band) must not rotate an otherwise straight page."""
        import cv2
        import numpy as np
        from ndlocr_gpui_bridge.scan_preprocess import estimate_scan_skew_angle

        h, w = 1400, 1000
        img = np.full((h, w, 3), 255, dtype=np.uint8)
        # Straight body text rows (short vertical glyph strokes: no long Hough segments)
        for r in range(8):
            for i in range(22):
                x = 150 + i * 31
                cv2.line(img, (x, 150 + r * 90), (x, 178 + r * 90), (20, 20, 20), 3)
                cv2.line(img, (x + 14, 150 + r * 90), (x + 14, 178 + r * 90), (20, 20, 20), 3)
        # One band near the bottom whose edges look like slightly tilted (~0.9 deg) lines
        # (previously estimated as a +0.6 deg skew and rotated the whole page)
        for k, (x0, x1) in enumerate([(150, 850), (170, 600), (300, 830), (150, 500), (420, 850)]):
            y = 1100 + k * 7
            cv2.line(img, (x0, y), (x1, y + int((x1 - x0) * 0.0157)), (20, 20, 20), 3)
        self.assertEqual(estimate_scan_skew_angle(img), 0.0)

    def test_mask_qr_and_stamps_removes_qr_red_and_grayscale_seals_preserving_text(
        self,
    ) -> None:
        """Verify QR codes, vermilion/crimson red stamps, and grayscale square/round seals
        are masked out before OCR while preserving normal black text (including black text
        overlapped by a red stamp)."""
        import cv2
        import numpy as np
        from PIL import Image, ImageDraw, ImageFont
        from ndlocr_gpui_bridge.scan_preprocess import (
            mask_qr_and_stamps,
            preprocess_scan_image,
        )

        h, w = 1400, 1000
        img = np.full((h, w, 3), 255, dtype=np.uint8)

        # 1. Draw real black text at top-left (must stay completely intact!)
        pil = Image.fromarray(img)
        draw = ImageDraw.Draw(pil)
        font = ImageFont.load_default(size=30)
        draw.text((80, 100), "Tokyo Legal Affairs Bureau", fill=(15, 15, 15), font=font)
        img = np.array(pil)

        # 2. Draw a realistic 21x21-module QR code (module=6px -> 126x126px) at (100, 980)
        mod = 6
        qx, qy = 100, 980

        def _draw_finder(fx: int, fy: int) -> None:
            cv2.rectangle(img, (fx, fy), (fx + 7 * mod - 1, fy + 7 * mod - 1), (15, 15, 15), -1)
            cv2.rectangle(
                img,
                (fx + mod, fy + mod),
                (fx + 6 * mod - 1, fy + 6 * mod - 1),
                (255, 255, 255),
                -1,
            )
            cv2.rectangle(
                img,
                (fx + 2 * mod, fy + 2 * mod),
                (fx + 5 * mod - 1, fy + 5 * mod - 1),
                (15, 15, 15),
                -1,
            )

        _draw_finder(qx, qy)
        _draw_finder(qx + 14 * mod, qy)
        _draw_finder(qx, qy + 14 * mod)
        # Checkerboard QR data modules
        for mr in range(21):
            for mc in range(21):
                if (mr < 8 and mc < 8) or (mr < 8 and mc >= 13) or (mr >= 13 and mc < 8):
                    continue
                if (mr * 7 + mc * 13) % 2 == 0:
                    px0, py0 = qx + mc * mod, qy + mr * mod
                    cv2.rectangle(img, (px0, py0), (px0 + mod - 1, py0 + mod - 1), (15, 15, 15), -1)

        # 3. Draw a deep crimson/vermilion square 登記官印 at (720, 960..1120) WITH black text overlap
        crimson = (155, 26, 24)
        cv2.rectangle(img, (720, 960), (880, 1120), crimson, 6)
        for sx in range(740, 865, 20):
            cv2.line(img, (sx, 978), (sx, 1102), crimson, 4)
        for sy in range(990, 1100, 26):
            cv2.line(img, (735, sy), (865, sy), crimson, 4)
        # Black character stroke directly overlapping the left side of the red seal
        cv2.rectangle(img, (730, 1020), (750, 1065), (18, 18, 18), -1)

        # 4. Draw a grayscale/monochrome square seal (角印) at (420, 980..1100)
        cv2.rectangle(img, (420, 980), (540, 1100), (25, 25, 25), 5)
        for sx in range(436, 528, 14):
            cv2.line(img, (sx, 994), (sx, 1086), (30, 30, 30), 3)
        for sy in range(1004, 1082, 18):
            cv2.line(img, (434, sy), (526, sy), (30, 30, 30), 3)

        # 5. Draw a grayscale/monochrome circular seal (丸印) at center (480, 740), r=55
        cv2.circle(img, (480, 740), 55, (25, 25, 25), 5)
        for sy in range(704, 780, 16):
            cv2.line(img, (446, sy), (514, sy), (30, 30, 30), 3)
        cv2.line(img, (480, 695), (480, 785), (30, 30, 30), 3)

        masked, info = mask_qr_and_stamps(img)
        self.assertGreaterEqual(info["qr_count"], 1)
        self.assertGreaterEqual(info["red_stamp_count"], 1)
        self.assertGreaterEqual(info["gray_stamp_count"], 2)

        # QR region must be completely whitened
        self.assertGreater(float(np.mean(masked[qy : qy + 21 * mod, qx : qx + 21 * mod])), 250.0)
        # Red seal standalone interior must be whitened
        self.assertGreater(float(np.mean(masked[975:1105, 780:865])), 250.0)
        # Black text overlapped by the red seal must remain dark!
        self.assertLess(int(masked[1040, 740, 0]), 80)
        # Grayscale square seal & round seal must be completely whitened
        self.assertGreater(float(np.mean(masked[980:1100, 420:540])), 250.0)
        self.assertGreater(float(np.mean(masked[690:790, 430:530])), 250.0)
        # Normal top-left black text must remain untouched!
        orig_text_dark = int(np.sum(img[95:145, 75:520, 0] < 100))
        after_text_dark = int(np.sum(masked[95:145, 75:520, 0] < 100))
        self.assertEqual(orig_text_dark, after_text_dark)
        self.assertGreater(after_text_dark, 200)

        # Combined preprocess_scan_image (with watermark removal also enabled) must also stay clean
        cleaned = preprocess_scan_image(
            img, remove_watermark=True, exclude_qr_and_stamps=True
        )
        self.assertGreater(float(np.mean(cleaned[qy : qy + 21 * mod, qx : qx + 21 * mod])), 250.0)
        self.assertLess(int(cleaned[1040, 740, 0]), 90)

        # Regression guard: OpenCV QRCodeDetector must NEVER falsely mask Japanese kanji text
        # (e.g. `御請求書` / `株式会社テスト商事 御中` which have nested box radicals like 日/口/田).
        import pypdfium2 as pdfium
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont

        pdfmetrics.registerFont(UnicodeCIDFont("HeiseiKakuGo-W5"))
        with tempfile.TemporaryDirectory() as tmp_qr:
            kanji_pdf = Path(tmp_qr) / "kanji_no_qr.pdf"
            ck = canvas.Canvas(str(kanji_pdf), pagesize=(420, 220))
            ck.setFont("HeiseiKakuGo-W5", 18)
            ck.drawString(50, 140, "御請求書")
            ck.setFont("HeiseiKakuGo-W5", 13)
            ck.drawString(50, 90, "株式会社テスト商事 御中")
            ck.showPage()
            ck.save()
            kdoc = pdfium.PdfDocument(kanji_pdf.read_bytes())
            try:
                kpg = kdoc[0]
                try:
                    k_arr = np.asarray(kpg.render(scale=2.5).to_pil().convert("RGB"))
                finally:
                    kpg.close()
            finally:
                kdoc.close()
            k_masked, k_info = mask_qr_and_stamps(k_arr)
            self.assertEqual(k_info["qr_count"], 0)
            self.assertEqual(k_info["gray_stamp_count"], 0)
            self.assertEqual(int(np.sum(k_arr[:, :, 0] < 100)), int(np.sum(k_masked[:, :, 0] < 100)))

    def test_wide_spaced_footer_and_cjk_tracking_re_recognition_unit(self) -> None:
        """Verify wide-gap splitting (corporate registry footer) and CJK wide-tracking
        compaction (`御　請　求　書`, `商　号`) while strictly leaving normal CJK kerning
        and English/Latin prose untouched."""
        import numpy as np
        from PIL import Image, ImageDraw, ImageFont
        from ndlocr_gpui_bridge.scan_preprocess import (
            _prepare_wide_spaced_line_crops,
            re_recognize_wide_spaced_lines,
        )

        h, w = 520, 1400
        img = np.full((h, w, 3), 255, dtype=np.uint8)

        def _draw_cjk_glyph(x: int, y: int, gw: int = 24, gh: int = 26) -> None:
            # Draw a kanji-like hollow square with cross strokes
            img[y : y + gh, x : x + 3] = 20
            img[y : y + gh, x + gw - 3 : x + gw] = 20
            img[y : y + 3, x : x + gw] = 20
            img[y + gh - 3 : y + gh, x : x + gw] = 20
            img[y + gh // 2 - 1 : y + gh // 2 + 2, x : x + gw] = 20

        # Line 1 (Y=30..76): 3-column registry footer:
        #   seg1 (X=40..250): normal kerning (6 glyphs)
        #   wide gap (~130px)
        #   seg2 (X=380..910): 12 wide-tracked CJK glyphs (gap=18px)
        #   wide gap (~150px)
        #   seg3 (X=1060..1150): 3 glyphs (page num 1/3)
        for i in range(6):
            _draw_cjk_glyph(40 + i * 28, 40, gw=24, gh=26)
        for i in range(12):
            _draw_cjk_glyph(380 + i * 42, 40, gw=24, gh=26)
        for i in range(3):
            _draw_cjk_glyph(1060 + i * 28, 40, gw=20, gh=26)

        # Line 2 (Y=120..166): Uniformly wide-tracked 4-char CJK title (`御　請　求　書`, gap=34px)
        for i in range(4):
            _draw_cjk_glyph(80 + i * 58, 130, gw=24, gh=26)

        # Line 3 (Y=210..256): 2-char wide-spaced CJK label (`商　号`, gap=32px)
        _draw_cjk_glyph(80, 220, gw=24, gh=26)
        _draw_cjk_glyph(80 + 24 + 32, 220, gw=24, gh=26)

        # Line 4 (Y=300..346): Normal CJK kerning (6 glyphs, 4px gap) — MUST NOT re-OCR!
        for i in range(6):
            _draw_cjk_glyph(80 + i * 28, 310, gw=24, gh=26)

        # Line 5 (Y=390..440): Normal English prose — MUST NOT re-OCR!
        pil = Image.fromarray(img)
        draw = ImageDraw.Draw(pil)
        font = ImageFont.load_default(size=26)
        draw.text((80, 400), "Hello world this is a normal English sentence", fill=(15, 15, 15), font=font)
        img = np.array(pil)

        # Direct helper checks on English & normal CJK crops
        import cv2

        gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
        self.assertIsNone(
            _prepare_wide_spaced_line_crops(img[300:346, 70:270], gray[300:346, 70:270])
        )
        self.assertIsNone(
            _prepare_wide_spaced_line_crops(img[390:440, 70:780], gray[390:440, 70:780])
        )

        # Check Line 1 splits into 3 segments and compacts seg2
        prep_footer = _prepare_wide_spaced_line_crops(
            img[30:76, 30:1170], gray[30:76, 30:1170]
        )
        self.assertIsNotNone(prep_footer)
        assert prep_footer is not None
        self.assertEqual(len(prep_footer), 3)
        # Middle segment originally ~500px wide; compacted must be significantly narrower
        self.assertLess(prep_footer[1][0].shape[1], 390)

        # Check Line 2 compacts into 1 narrow crop
        prep_title = _prepare_wide_spaced_line_crops(
            img[120:166, 70:320], gray[120:166, 70:320]
        )
        self.assertIsNotNone(prep_title)
        assert prep_title is not None
        self.assertEqual(len(prep_title), 1)
        self.assertLess(prep_title[0][0].shape[1], 160)

        # Full page_result synchronization test with mock recognizers
        page_xml = (
            f'<PAGE IMAGENAME="wide.png" WIDTH="{w}" HEIGHT="{h}">'
            '<LINE TYPE="本文" ORDER="0" X="30" Y="30" WIDTH="1140" HEIGHT="46" CONF="0.80" STRING="機能率率 誤読"/>'
            '<LINE TYPE="本文" ORDER="1" X="70" Y="120" WIDTH="250" HEIGHT="46" CONF="0.70" STRING="(12) (19)"/>'
            '<LINE TYPE="本文" ORDER="2" X="70" Y="210" WIDTH="110" HEIGHT="46" CONF="0.75" STRING="商 号"/>'
            '<LINE TYPE="本文" ORDER="3" X="70" Y="300" WIDTH="200" HEIGHT="46" CONF="0.99" STRING="通常文字列"/>'
            '<LINE TYPE="本文" ORDER="4" X="70" Y="390" WIDTH="710" HEIGHT="50" CONF="0.99" STRING="Hello world this is a normal English sentence"/>'
            "</PAGE>"
        )
        page_result = {
            "page_xml": page_xml,
            "text": "",
            "json_lines": [],
            "text_layer_lines": [],
        }

        calls: List[Tuple[int, int]] = []
        outputs = iter(
            [
                "整理番号 今12345",
                "*下線のあるものは抹消事項であることを示す",
                "1/3",
                "御請求書",
                "商号",
            ]
        )

        class _MockRec:
            def read(self, crop):
                calls.append((crop.shape[0], crop.shape[1]))
                return next(outputs)

        mock_rec = _MockRec()
        updated = re_recognize_wide_spaced_lines(
            page_result,
            img,
            recognizer30=mock_rec,
            recognizer50=mock_rec,
            recognizer100=mock_rec,
        )
        # Exactly 5 sub-crop calls (3 for footer + 1 for title + 1 for 2-char label; 0 for normal CJK & English!)
        self.assertEqual(len(calls), 5)
        # Every sub-crop passed to PARSeq must stay wide enough (w >= h * 1.45) to prevent
        # upstream PARSEQ.preprocess (`h > w * 0.8`) from rotating short horizontal segments like `1/3`!
        for ch_h, ch_w in calls:
            self.assertGreaterEqual(ch_w, int(ch_h * 1.45))
        lines = updated["text"].splitlines()
        self.assertEqual(
            lines,
            [
                "整理番号 今12345  *下線のあるものは抹消事項であることを示す  1/3",
                "御請求書",
                "商号",
                "通常文字列",
                "Hello world this is a normal English sentence",
            ],
        )
        self.assertEqual(len(updated["text_layer_lines"]), 5)
        self.assertIn("width", updated["text_layer_lines"][0])
        self.assertIn("height", updated["text_layer_lines"][0])

    @unittest.skipUnless(
        os.environ.get("NDLOCR_RUN_MODEL_TESTS") == "1",
        "Set NDLOCR_RUN_MODEL_TESTS=1 to run full real-ONNX wide-spaced re-recognition test",
    )
    def test_real_onnx_wide_spaced_registry_footer_and_invoice_title(self) -> None:
        """End-to-end real PARSeq ONNX verification on wide corporate registry footer and
        full-width-spaced invoice title (`御　請　求　書`)."""
        import numpy as np
        import pypdfium2 as pdfium
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from ndlocr_gpui_bridge.scan_preprocess import re_recognize_wide_spaced_lines

        pdfmetrics.registerFont(UnicodeCIDFont("HeiseiKakuGo-W5"))

        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = Path(tmpdir) / "wide_real.pdf"
            c = canvas.Canvas(str(pdf_path), pagesize=(640, 260))
            # 1. Corporate registry footer (wide multi-column line with wide tracking on middle note)
            c.setFont("HeiseiKakuGo-W5", 10.5)
            c.drawString(24, 210, "整理番号 今12345")
            note = "*下線のあるものは抹消事項であることを示す"
            x_cur = 185.0
            for ch in note:
                c.drawString(x_cur, 210, ch)
                x_cur += 14.5  # noticeably wide inter-character tracking
            c.drawString(565, 210, "1/3")

            # 2. Full-width-spaced invoice title (`御　請　求　書`)
            c.setFont("HeiseiKakuGo-W5", 15.0)
            for idx, ch in enumerate("御請求書"):
                c.drawString(40 + idx * 34, 140, ch)

            # 3. 2-char wide-spaced registry label (`商　号`)
            c.setFont("HeiseiKakuGo-W5", 13.0)
            c.drawString(40, 80, "商")
            c.drawString(72, 80, "号")
            c.showPage()
            c.save()

            doc = pdfium.PdfDocument(pdf_path.read_bytes())
            try:
                page = doc[0]
                try:
                    img = np.asarray(page.render(scale=3.0).to_pil().convert("RGB"))
                finally:
                    page.close()
            finally:
                doc.close()

            img_h, img_w = img.shape[:2]
            # PDF Y=210 (from bottom, page H=260) -> top pixel Y ~ (260-222)*3 = 114
            # PDF Y=140 -> top pixel Y ~ (260-158)*3 = 306
            # PDF Y=80  -> top pixel Y ~ (260-96)*3  = 492
            page_xml = (
                f'<PAGE IMAGENAME="wide_real.png" WIDTH="{img_w}" HEIGHT="{img_h}">'
                f'<LINE TYPE="本文" ORDER="0" X="55" Y="100" WIDTH="{img_w - 110}" HEIGHT="54" CONF="0.80" STRING="garbled_footer"/>'
                '<LINE TYPE="本文" ORDER="1" X="100" Y="295" WIDTH="430" HEIGHT="66" CONF="0.80" STRING="garbled_title"/>'
                '<LINE TYPE="本文" ORDER="2" X="100" Y="480" WIDTH="175" HEIGHT="60" CONF="0.80" STRING="garbled_label"/>'
                "</PAGE>"
            )

            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                svc.load_models()
                updated = re_recognize_wide_spaced_lines(
                    {
                        "page_xml": page_xml,
                        "text": "garbled_footer\ngarbled_title\ngarbled_label",
                        "json_lines": [],
                        "text_layer_lines": [],
                    },
                    img,
                    recognizer30=svc._recognizer30,
                    recognizer50=svc._recognizer50,
                    recognizer100=svc._recognizer100,
                )
                lines = updated["text"].splitlines()
                self.assertEqual(len(lines), 3)
                self.assertIn("整理番号", lines[0])
                self.assertIn("12345", lines[0])
                self.assertIn("下線のあるものは抹消事項であることを示す", lines[0])
                self.assertIn("1/3", lines[0])
                self.assertEqual(lines[1], "御請求書")
                self.assertEqual(lines[2], "商号")
            finally:
                svc.cleanup()

    def test_exif_orientation_auto_transpose_preview_and_loading(self) -> None:
        """Verify EXIF-rotated JPEGs (e.g. iPhone portrait photos with Orientation=6) are
        auto-transposed upright for preview, document_analysis, and OCR loading, while
        normal images without rotation keep their original path untouched."""
        from PIL import Image, ImageDraw

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)

            # Create an upright portrait document (500x760) with clear horizontal text bars
            upright = Image.new("RGB", (500, 760), (255, 255, 255))
            draw = ImageDraw.Draw(upright)
            for row_y in range(80, 680, 48):
                draw.rectangle((60, row_y, 440, row_y + 18), fill=(20, 20, 20))

            # Store rotated 90 deg CCW pixels (760x500) + EXIF Orientation=6 (rotate 90 CW on display)
            rotated_pixels = upright.rotate(90, expand=True)
            self.assertEqual(rotated_pixels.size, (760, 500))
            exif = rotated_pixels.getexif()
            exif[274] = 6  # Orientation: Rotate 90 CW
            exif_jpg = root / "iphone_portrait.jpg"
            rotated_pixels.save(str(exif_jpg), format="JPEG", exif=exif.tobytes())

            # Normal PNG without EXIF rotation
            normal_png = root / "normal.png"
            upright.save(str(normal_png), format="PNG")

            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                prep_exif = svc.prepare_input_file(str(exif_jpg))
                # Preview must be a normalized upright JPEG copy (W=500, H=760)
                self.assertEqual(len(prep_exif["preview_paths"]), 1)
                self.assertNotEqual(prep_exif["preview_paths"][0], str(exif_jpg.resolve()))
                with Image.open(prep_exif["preview_paths"][0]) as pv:
                    self.assertEqual(pv.size, (500, 760))
                # Loaded RGB array for OCR must also be upright (H=760, W=500)
                arr = svc._load_rgb_image_array(str(exif_jpg))
                self.assertEqual(arr.shape[:2], (760, 500))
                # Document analyzer must detect horizontal text (NOT misclassify as vertical!)
                self.assertEqual(
                    prep_exif["document_analysis"]["detected_direction"],
                    "horizontal",
                )

                # Normal image without EXIF rotation must keep exact original path
                prep_norm = svc.prepare_input_file(str(normal_png))
                self.assertEqual(prep_norm["preview_paths"], [str(normal_png.resolve())])
            finally:
                svc.cleanup()

    def test_auto_deskew_straightens_tilted_ruled_table_and_plain_text_preserves_straight(
        self,
    ) -> None:
        """Verify auto-deskew corrects both tilted ruled tables (Hough signal) and tilted
        plain-text scans (projection-variance signal), while leaving straight 0-deg scans untouched."""
        import cv2
        import numpy as np
        from ndlocr_gpui_bridge.scan_preprocess import (
            build_scanned_ruled_table_layout,
            deskew_scan_image,
            estimate_scan_skew_angle,
        )

        h, w = 1200, 900
        # 1. Straight ruled table (must stay untouched with angle == 0.0)
        straight_tbl = np.full((h, w, 3), 255, dtype=np.uint8)
        for y in (160, 260, 420, 580, 960):
            cv2.line(straight_tbl, (80, y), (820, y), (20, 20, 20), 3)
        for x in (80, 280, 820):
            cv2.line(straight_tbl, (x, 160), (x, 960), (20, 20, 20), 3)

        out_same, ang0 = deskew_scan_image(straight_tbl)
        self.assertEqual(ang0, 0.0)
        self.assertIs(out_same, straight_tbl)

        # 2. Tilt the ruled table by +2.8 deg clockwise (OpenCV angle=-2.8 rotates CW)
        mat_cw = cv2.getRotationMatrix2D((w * 0.5, h * 0.5), -2.8, 1.0)
        tilted_tbl = cv2.warpAffine(
            straight_tbl,
            mat_cw,
            (w, h),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(255, 255, 255),
        )
        detected_deg = estimate_scan_skew_angle(tilted_tbl)
        self.assertGreaterEqual(detected_deg, 2.2)
        self.assertLessEqual(detected_deg, 3.4)

        deskewed_tbl, applied_deg = deskew_scan_image(tilted_tbl)
        self.assertGreaterEqual(applied_deg, 2.2)
        self.assertEqual(deskewed_tbl.shape, tilted_tbl.shape)
        # Residual angle after deskew must be < 0.4 deg
        self.assertLess(abs(estimate_scan_skew_angle(deskewed_tbl)), 0.4)

        # Verify OpenCV ruled-table reconstruction succeeds cleanly on the deskewed image!
        page_xml = (
            f'<PAGE IMAGENAME="deskew.png" WIDTH="{w}" HEIGHT="{h}">'
            '<LINE TYPE="本文" ORDER="0" X="110" Y="195" WIDTH="120" HEIGHT="28" CONF="0.99" STRING="項目"/>'
            '<LINE TYPE="本文" ORDER="1" X="320" Y="195" WIDTH="200" HEIGHT="28" CONF="0.99" STRING="内容"/>'
            '<LINE TYPE="本文" ORDER="2" X="110" Y="320" WIDTH="100" HEIGHT="28" CONF="0.99" STRING="商号"/>'
            '<LINE TYPE="本文" ORDER="3" X="320" Y="320" WIDTH="240" HEIGHT="28" CONF="0.99" STRING="株式会社テスト"/>'
            '<LINE TYPE="本文" ORDER="4" X="110" Y="485" WIDTH="100" HEIGHT="28" CONF="0.99" STRING="本店"/>'
            '<LINE TYPE="本文" ORDER="5" X="320" Y="485" WIDTH="260" HEIGHT="28" CONF="0.99" STRING="東京都千代田区"/>'
            '<LINE TYPE="本文" ORDER="6" X="110" Y="740" WIDTH="100" HEIGHT="28" CONF="0.99" STRING="目的"/>'
            '<LINE TYPE="本文" ORDER="7" X="320" Y="740" WIDTH="260" HEIGHT="28" CONF="0.99" STRING="ソフトウェア開発"/>'
            "</PAGE>"
        )
        ruled = build_scanned_ruled_table_layout(deskewed_tbl, {"page_xml": page_xml, "text": ""})
        self.assertIsNotNone(ruled)
        assert ruled is not None
        elems, _md, _plain, tbl_cnt = ruled
        self.assertEqual(tbl_cnt, 1)
        tbl_elem = [e for e in elems if e["type"] == "table"][0]
        self.assertEqual(tbl_elem["row_count"], 4)
        self.assertEqual(tbl_elem["col_count"], 2)

        # 3. Plain-text-only scan (no long rules) tilted by -2.5 deg CCW (Signal B fallback)
        plain_doc = np.full((1000, 800, 3), 255, dtype=np.uint8)
        for row_y in range(110, 890, 44):
            for col_x in range(90, 690, 26):
                cv2.rectangle(
                    plain_doc, (col_x, row_y), (col_x + 18, row_y + 18), (20, 20, 20), -1
                )
        mat_ccw = cv2.getRotationMatrix2D((400.0, 500.0), 2.5, 1.0)
        tilted_plain = cv2.warpAffine(
            plain_doc,
            mat_ccw,
            (800, 1000),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(255, 255, 255),
        )
        plain_deg = estimate_scan_skew_angle(tilted_plain)
        self.assertLessEqual(plain_deg, -1.8)
        self.assertGreaterEqual(plain_deg, -3.2)

    def test_low_res_upscale_and_exact_coordinate_restoration(self) -> None:
        """Verify small/low-res screenshots upscale for crisp OCR and map all returned
        coordinates accurately back to original pixel space, while 300-DPI pages stay untouched."""
        import numpy as np
        from PIL import Image, ImageDraw, ImageFont
        from ndlocr_gpui_bridge.scan_preprocess import (
            prepare_upscaled_for_ocr,
            scale_page_result_coordinates,
        )

        # 1. Tiny screenshot (480x160) with small ~11px glyphs
        pil = Image.new("RGB", (480, 160), (255, 255, 255))
        draw = ImageDraw.Draw(pil)
        font = ImageFont.load_default(size=12)
        draw.text((24, 36), "Small screenshot line one 12345", fill=(15, 15, 15), font=font)
        draw.text((24, 88), "Small screenshot line two 67890", fill=(15, 15, 15), font=font)
        small_arr = np.array(pil)

        up_img, scale = prepare_upscaled_for_ocr(small_arr)
        self.assertGreaterEqual(scale, 1.5)
        self.assertEqual(up_img.shape[1], int(round(480 * scale)))
        self.assertEqual(up_img.shape[0], int(round(160 * scale)))

        # Simulate OCR result returned in upscaled coordinates and verify exact restoration
        up_w, up_h = up_img.shape[1], up_img.shape[0]
        sx0, sy0, sw, sh = int(round(24 * scale)), int(round(36 * scale)), int(round(220 * scale)), int(round(18 * scale))
        mock_res = {
            "img_width": up_w,
            "img_height": up_h,
            "page_xml": (
                f'<PAGE IMAGENAME="cap.png" WIDTH="{up_w}" HEIGHT="{up_h}">'
                f'<LINE TYPE="本文" ORDER="0" X="{sx0}" Y="{sy0}" WIDTH="{sw}" HEIGHT="{sh}" CONF="0.99" STRING="Small screenshot line one"/>'
                "</PAGE>"
            ),
            "json_lines": [
                {
                    "id": 1,
                    "boundingBox": [[sx0, sy0], [sx0, sy0 + sh], [sx0 + sw, sy0], [sx0 + sw, sy0 + sh]],
                    "text": "Small screenshot line one",
                }
            ],
            "text_layer_lines": [
                {"x": sx0, "y": sy0, "width": sw, "height": sh, "text": "Small screenshot line one"}
            ],
            "text": "Small screenshot line one",
        }
        restored = scale_page_result_coordinates(mock_res, orig_w=480, orig_h=160, scale=scale)
        self.assertEqual(restored["img_width"], 480)
        self.assertEqual(restored["img_height"], 160)
        ln_el = ET.fromstring(restored["page_xml"]).find(".//LINE")
        self.assertIsNotNone(ln_el)
        assert ln_el is not None
        self.assertAlmostEqual(int(ln_el.get("X") or 0), 24, delta=1)
        self.assertAlmostEqual(int(ln_el.get("Y") or 0), 36, delta=1)
        self.assertAlmostEqual(int(ln_el.get("WIDTH") or 0), 220, delta=2)
        self.assertAlmostEqual(int(ln_el.get("HEIGHT") or 0), 18, delta=1)
        self.assertAlmostEqual(restored["text_layer_lines"][0]["width"], 220, delta=2)

        # 2. High-res 300-DPI page (2400x3200) must stay untouched (scale == 1.0)
        big_arr = np.full((2400, 1900, 3), 255, dtype=np.uint8)
        same_big, big_scale = prepare_upscaled_for_ocr(big_arr)
        self.assertEqual(big_scale, 1.0)
        self.assertIs(same_big, big_arr)

    def test_ultra_long_line_auto_split_prevents_parseq_truncation(self) -> None:
        """Verify horizontal lines exceeding ~85 chars are automatically split at clean
        inter-glyph gaps and seamlessly re-joined without artificial mid-word spaces."""
        import numpy as np
        from ndlocr_gpui_bridge.scan_preprocess import re_recognize_wide_spaced_lines

        h, w = 220, 2600
        img = np.full((h, w, 3), 255, dtype=np.uint8)

        # Line 1 (Y=20..62): 100 tightly-spaced Japanese glyphs (gw=20, gap=4 -> 2400px wide!)
        for i in range(100):
            gx = 40 + i * 24
            img[28:54, gx : gx + 20] = 20
            img[32:50, gx + 4 : gx + 16] = 255
            img[39:43, gx : gx + 20] = 20

        # Line 2 (Y=110..152): Normal 20-char Japanese line (must NOT trigger split!)
        for i in range(20):
            gx = 40 + i * 24
            img[118:144, gx : gx + 20] = 20
            img[122:140, gx + 4 : gx + 16] = 255

        page_xml = (
            f'<PAGE IMAGENAME="longline.png" WIDTH="{w}" HEIGHT="{h}">'
            '<LINE TYPE="本文" ORDER="0" X="30" Y="20" WIDTH="2430" HEIGHT="42" CONF="0.90" STRING="truncated_at_95_chars"/>'
            '<LINE TYPE="本文" ORDER="1" X="30" Y="110" WIDTH="500" HEIGHT="42" CONF="0.99" STRING="通常の長さの日本語文章です"/>'
            "</PAGE>"
        )
        calls: List[int] = []
        outputs = iter(["前半五十文字の規約条文テキスト", "後半五十文字の規約条文テキスト末尾"])

        class _MockRec:
            def read(self, crop):
                calls.append(crop.shape[1])
                return next(outputs)

        mock_rec = _MockRec()
        res = re_recognize_wide_spaced_lines(
            {"page_xml": page_xml, "text": "", "json_lines": [], "text_layer_lines": []},
            img,
            recognizer30=mock_rec,
            recognizer50=mock_rec,
            recognizer100=mock_rec,
        )
        # Exactly 2 chunk calls for Line 1, 0 calls for normal Line 2
        self.assertEqual(len(calls), 2)
        lines = res["text"].splitlines()
        self.assertEqual(
            lines,
            [
                "前半五十文字の規約条文テキスト後半五十文字の規約条文テキスト末尾",
                "通常の長さの日本語文章です",
            ],
        )

    def test_watermark_auto_detection_distinguishes_certificate_from_clean_and_photo(self) -> None:
        """Verify document_analyzer auto-detects full-page pale security watermarks
        (法務局 / 複写) while rejecting clean B&W scans, single red stamps, and color photos."""
        import cv2
        import numpy as np
        from PIL import Image
        from ndlocr_gpui_bridge.document_analyzer import detect_watermark_from_rgb_array

        # 1. Certificate with pale-green distributed security watermark -> True
        cert = np.full((900, 700, 3), 255, dtype=np.uint8)
        for y in range(40, 860, 44):
            cv2.line(cert, (30, y), (670, y + 14), (165, 212, 174), 4)
        for x in range(60, 640, 80):
            for y in range(70, 830, 120):
                cv2.circle(cert, (x, y), 18, (170, 215, 178), 3)
        cv2.rectangle(cert, (60, 120), (640, 760), (20, 20, 20), 2)
        has_wm, score = detect_watermark_from_rgb_array(cert, np)
        self.assertTrue(has_wm)
        self.assertGreater(score, 0.08)

        # 2. Clean B&W scan -> False
        clean_bw = np.full((900, 700, 3), 255, dtype=np.uint8)
        cv2.rectangle(clean_bw, (60, 120), (640, 760), (20, 20, 20), 2)
        self.assertFalse(detect_watermark_from_rgb_array(clean_bw, np)[0])

        # 3. Clean invoice with a single localized red stamp in bottom-right -> False
        with_stamp = clean_bw.copy()
        cv2.rectangle(with_stamp, (520, 660), (620, 750), (210, 65, 65), 5)
        self.assertFalse(detect_watermark_from_rgb_array(with_stamp, np)[0])

        # 4. Vivid full-color photograph / dark poster -> False
        photo = np.full((900, 700, 3), (40, 120, 210), dtype=np.uint8)
        cv2.circle(photo, (350, 450), 220, (230, 180, 30), -1)
        self.assertFalse(detect_watermark_from_rgb_array(photo, np)[0])

        # 5. End-to-end prepare_input_file exposes watermark_detected in document_analysis
        with tempfile.TemporaryDirectory() as tmpdir:
            img_path = Path(tmpdir) / "registry_wm.png"
            Image.fromarray(cert).save(str(img_path))
            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                prep = svc.prepare_input_file(str(img_path))
                da = prep["document_analysis"]
                self.assertTrue(da["watermark_detected"])
                self.assertTrue(da["recommended_remove_watermark"])
                self.assertIn("透かし検出", da["summary_ja"])
            finally:
                svc.cleanup()

    @unittest.skipUnless(
        os.environ.get("NDLOCR_RUN_MODEL_TESTS") == "1",
        "Set NDLOCR_RUN_MODEL_TESTS=1 to run full all-in-one real-ONNX regression benchmark",
    )
    def test_real_onnx_all_in_one_corporate_registry_and_exif_pipeline(self) -> None:
        """Full-pipeline real-ONNX integration & regression benchmark exercising ALL accuracy
        features simultaneously without mutual interference:
        1. 2-page scanned 履歴事項全部証明書 PDF with:
           - Pale-green distributed watermark (auto-detected + cleaned)
           - 2.0-deg scan tilt (auto-deskewed)
           - Ruled grid table with `rowspan=2`, wide-spaced `商　号`, floating 抹消下線
           - Dashed pseudo-separator `ーーーーーーーー` (must not hallucinate)
           - QR code + crimson red seal overlapping black text on page 2
           - Wide multi-column repeating footer (`整理番号 今12345  *下線...  1/2` & `2/2`)
             extracted cleanly into Word native footer & Markdown frontmatter!
        2. EXIF-rotated (Orientation=6) JPEG with real Japanese text (`御請求書`).
        """
        import cv2
        import numpy as np
        import pypdfium2 as pdfium
        from PIL import Image
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont

        pdfmetrics.registerFont(UnicodeCIDFont("HeiseiKakuGo-W5"))

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            out_dir = root / "out"

            # Helper: render clean Japanese vector PDF page -> raster RGB image, then inject scan artifacts
            def _make_registry_page(page_num: int) -> np.ndarray:
                tmp_pdf = root / f"vec_p{page_num}.pdf"
                c = canvas.Canvas(str(tmp_pdf), pagesize=(595, 842))
                c.setFont("HeiseiKakuGo-W5", 16)
                c.drawCentredString(297.5, 780, "履歴事項全部証明書")

                c.setFont("HeiseiKakuGo-W5", 11)
                if page_num == 1:
                    c.drawString(62, 710, "会社法人等番号")
                    c.drawString(200, 710, "0100-01-123456")
                    # Wide-spaced 2-char label `商　号` centered in left rowspan=2 cell
                    c.drawString(75, 610, "商")
                    c.drawString(112, 610, "号")
                    c.drawString(200, 648, "株式会社旧サンプル")
                    c.drawString(200, 578, "株式会社新サンプル")
                    c.drawString(62, 430, "役員に関する事項")
                    c.drawString(200, 480, "取締役 山田太郎")
                    c.drawString(200, 415, "代表取締役 佐藤花子")
                    c.drawString(200, 355, "令和1年10月1日就任")
                else:
                    c.drawString(62, 690, "資本金の額")
                    c.drawString(200, 690, "金1000万円")
                    c.drawString(62, 560, "発行可能株式総数")
                    c.drawString(200, 560, "10000株")
                    # Certification text at bottom (with red seal overlapping right side)
                    c.drawString(62, 240, "これは登記簿に記録されている事項の全部を証明した書面である。")
                    c.drawString(62, 205, "東京法務局 登記官 鈴木一郎")

                # Wide multi-column repeating footer on BOTH pages
                c.setFont("HeiseiKakuGo-W5", 9.5)
                c.drawString(42, 42, "整理番号 今12345")
                note = "*下線のあるものは抹消事項であることを示す"
                nx = 175.0
                for ch in note:
                    c.drawString(nx, 42, ch)
                    nx += 12.6
                c.drawString(520, 42, f"{page_num}/2")
                c.showPage()
                c.save()

                doc = pdfium.PdfDocument(tmp_pdf.read_bytes())
                try:
                    pg = doc[0]
                    try:
                        img = np.asarray(pg.render(scale=2.5).to_pil().convert("RGB")).copy()
                    finally:
                        pg.close()
                finally:
                    doc.close()

                ih, iw = img.shape[:2]
                # Overlay pale-green 法務局-style watermark across background (only on white pixels)
                wm_layer = np.full_like(img, 255)
                for wy in range(30, ih - 30, 56):
                    cv2.line(wm_layer, (30, wy), (iw - 30, wy + 18), (168, 214, 176), 4)
                for wx in range(80, iw - 80, 120):
                    for wy in range(90, ih - 90, 150):
                        cv2.circle(wm_layer, (wx, wy), 22, (172, 218, 180), 3)
                is_white = (img[:, :, 0] > 235) & (img[:, :, 1] > 235) & (img[:, :, 2] > 235)
                img[is_white] = wm_layer[is_white]

                # Draw crisp black ruled grid tables (coordinates in 2.5x PDF pixels, Y from top = (842 - pdf_y)*2.5)
                black = (18, 18, 18)
                x_l, x_m, x_r = int(48 * 2.5), int(182 * 2.5), int(548 * 2.5)
                if page_num == 1:
                    ys = [int((842 - py) * 2.5) for py in (745, 685, 540, 310)]
                    for yy in ys:
                        cv2.line(img, (x_l, yy), (x_r, yy), black, 3)
                    # Right-column-only interior divider between old & new name -> rowspan=2 on 商号!
                    y_mid = int((842 - 615) * 2.5)
                    cv2.line(img, (x_m, y_mid), (x_r, y_mid), black, 3)
                    for xx in (x_l, x_m, x_r):
                        cv2.line(img, (xx, ys[0]), (xx, ys[-1]), black, 3)
                    # Floating 抹消下線 under 株式会社旧サンプル (must NOT split rows!)
                    y_ul = int((842 - 640) * 2.5)
                    cv2.line(img, (int(196 * 2.5), y_ul), (int(330 * 2.5), y_ul), black, 2)
                    # Dashed pseudo-separator `ーーーーーーーー` inside 役員 cell (must NOT hallucinate!)
                    y_dash = int((842 - 448) * 2.5)
                    for dx in range(int(198 * 2.5), int(420 * 2.5), 24):
                        cv2.rectangle(img, (dx, y_dash), (dx + 16, y_dash + 3), black, -1)
                else:
                    ys = [int((842 - py) * 2.5) for py in (735, 645, 515)]
                    for yy in ys:
                        cv2.line(img, (x_l, yy), (x_r, yy), black, 3)
                    for xx in (x_l, x_m, x_r):
                        cv2.line(img, (xx, ys[0]), (xx, ys[-1]), black, 3)
                    # Add QR code at bottom-left above footer
                    mod = 6
                    qx, qy = 140, ih - 360
                    for fx, fy in ((qx, qy), (qx + 14 * mod, qy), (qx, qy + 14 * mod)):
                        cv2.rectangle(img, (fx, fy), (fx + 7 * mod - 1, fy + 7 * mod - 1), black, -1)
                        cv2.rectangle(img, (fx + mod, fy + mod), (fx + 6 * mod - 1, fy + 6 * mod - 1), (255, 255, 255), -1)
                        cv2.rectangle(img, (fx + 2 * mod, fy + 2 * mod), (fx + 5 * mod - 1, fy + 5 * mod - 1), black, -1)
                    for mr in range(21):
                        for mc in range(21):
                            if (mr < 8 and mc < 8) or (mr < 8 and mc >= 13) or (mr >= 13 and mc < 8):
                                continue
                            if (mr * 7 + mc * 13) % 2 == 0:
                                cv2.rectangle(img, (qx + mc * mod, qy + mr * mod), (qx + (mc + 1) * mod - 1, qy + (mr + 1) * mod - 1), black, -1)
                    # Add crimson official seal overlapping the end of `東京法務局 登記官 鈴木一郎`
                    sy0 = int((842 - 228) * 2.5)
                    sx0 = int(195 * 2.5)
                    crimson = (178, 32, 30)
                    seal_mask = np.zeros((ih, iw), dtype=np.uint8)
                    cv2.rectangle(seal_mask, (sx0, sy0), (sx0 + 115, sy0 + 115), 255, 5)
                    for lx in range(sx0 + 18, sx0 + 104, 18):
                        cv2.line(seal_mask, (lx, sy0 + 14), (lx, sy0 + 100), 255, 3)
                    # Stamp ink sits over white paper without erasing black text pixels
                    stamp_on_white = (seal_mask > 0) & (img[:, :, 0] > 140)
                    img[stamp_on_white] = crimson

                # Apply realistic 2.0-degree clockwise scan skew!
                rot_m = cv2.getRotationMatrix2D((iw * 0.5, ih * 0.5), -2.0, 1.0)
                img = cv2.warpAffine(
                    img,
                    rot_m,
                    (iw, ih),
                    flags=cv2.INTER_CUBIC,
                    borderMode=cv2.BORDER_CONSTANT,
                    borderValue=(255, 255, 255),
                )
                return img

            # Assemble the 2 scanned raster pages into a scanned PDF (zero embedded text)
            p1_png = root / "scan_p1.png"
            p2_png = root / "scan_p2.png"
            Image.fromarray(_make_registry_page(1)).save(str(p1_png))
            Image.fromarray(_make_registry_page(2)).save(str(p2_png))

            scan_pdf = root / "registry_all_in_one.pdf"
            c_pdf = canvas.Canvas(str(scan_pdf), pagesize=(595, 842))
            c_pdf.drawImage(ImageReader(str(p1_png)), 0, 0, width=595, height=842)
            c_pdf.showPage()
            c_pdf.drawImage(ImageReader(str(p2_png)), 0, 0, width=595, height=842)
            c_pdf.showPage()
            c_pdf.save()

            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                prep = svc.prepare_input_file(str(scan_pdf))
                # Auto-analyzer must detect watermark on the scanned registry PDF
                self.assertTrue(prep["document_analysis"]["watermark_detected"])

                res = svc.run_ocr(
                    output_dir=str(out_dir),
                    config_override={
                        "pdf_input_mode": "smart",
                        "pdf_resolution": 200,
                        "remove_watermark": True,
                        "exclude_qr_and_stamps": True,
                        "auto_deskew": True,
                        "table_structure": True,
                        "strip_headers_footers": True,
                        "txt": True,
                        "markdown": True,
                        "docx": True,
                        "json": False,
                        "xml": False,
                        "tei": False,
                        "pdf": False,
                        "visualize": False,
                    },
                    auto_load_models=True,
                )
                self.assertEqual(res["completed"], 2)
                self.assertEqual(res["pdf_summary"]["full_ocr"], 2)

                eff = Path(res["effective_output_dir"])
                md = (eff / "registry_all_in_one.md").read_text(encoding="utf-8")
                txt = (eff / "registry_all_in_one.txt").read_text(encoding="utf-8")
                docx_path = eff / "registry_all_in_one.docx"
                self.assertTrue(docx_path.is_file())

                # Key content accuracy checks across both pages
                self.assertIn("履歴事項全部証明書", md)
                self.assertIn("0100-01-123456", md)
                self.assertIn("商号", md)
                self.assertIn("株式会社新サンプル", md)
                self.assertIn("佐藤花子", md)
                self.assertIn("1000万円", md)
                self.assertIn("東京法務局", md)
                # Repeating footer extracted into Markdown frontmatter & Word native footer
                self.assertIn("footer:", md)
                self.assertIn("整理番号", md)
                # No separator hallucination
                self.assertNotIn("TO TO", txt)

                with zipfile.ZipFile(docx_path, "r") as zf:
                    doc_xml = zf.read("word/document.xml").decode("utf-8")
                    footer_xml = "".join(
                        zf.read(n).decode("utf-8")
                        for n in zf.namelist()
                        if n.startswith("word/footer")
                    )
                sections = self._docx_sections_header_footer(docx_path)
                self.assertEqual(len(sections), 2)  # one Word section per source page
                # Deskew + ruled-table grid must produce native Word rowspan (<w:vMerge>)
                self.assertIn('<w:vMerge w:val="restart"/>', doc_xml)
                self.assertIn("株式会社新サンプル", doc_xml)
                # The printed footer text exists either in that page's Word footer or body
                self.assertIn("整理番号", footer_xml + doc_xml)
                self.assertIn("下線のあるものは抹消事項であることを示す", footer_xml + doc_xml)

                # Part 2: EXIF-rotated (Orientation=6) Japanese JPEG must read cleanly via real ONNX!
                inv_pdf = root / "exif_inv.pdf"
                ci = canvas.Canvas(str(inv_pdf), pagesize=(420, 220))
                ci.setFont("HeiseiKakuGo-W5", 18)
                ci.drawString(50, 140, "御請求書")
                ci.setFont("HeiseiKakuGo-W5", 13)
                ci.drawString(50, 90, "株式会社テスト商事 御中")
                ci.showPage()
                ci.save()

                idoc = pdfium.PdfDocument(inv_pdf.read_bytes())
                try:
                    ipg = idoc[0]
                    try:
                        inv_pil = ipg.render(scale=2.5).to_pil().convert("RGB")
                    finally:
                        ipg.close()
                finally:
                    idoc.close()

                rot_inv = inv_pil.rotate(90, expand=True)
                inv_exif = rot_inv.getexif()
                inv_exif[274] = 6
                inv_jpg = root / "rotated_invoice.jpg"
                rot_inv.save(str(inv_jpg), format="JPEG", exif=inv_exif.tobytes())

                svc.prepare_input_file(str(inv_jpg))
                res_exif = svc.run_ocr(
                    output_dir=str(root / "out_exif"),
                    config_override={
                        "txt": True,
                        "markdown": False,
                        "docx": False,
                        "json": False,
                        "xml": False,
                        "tei": False,
                        "pdf": False,
                        "visualize": False,
                    },
                    auto_load_models=True,
                )
                exif_txt = res_exif["results"][0]["plain_text"]
                self.assertIn("御請求書", exif_txt)
                self.assertIn("株式会社テスト商事", exif_txt)
            finally:
                svc.cleanup()

    @unittest.skipUnless(
        os.environ.get("NDLOCR_RUN_MODEL_TESTS") == "1",
        "Set NDLOCR_RUN_MODEL_TESTS=1 to run full real-ONNX mixed PDF test",
    )
    def test_real_onnx_mixed_embedded_hybrid_and_scanned_pdf(self) -> None:
        env_sample = os.environ.get("NDLOCR_SAMPLE_IMAGE")
        sample_img = (
            Path(env_sample)
            if env_sample
            else Path(__file__).resolve().parents[3]
            / "ndlocr-lite"
            / "resource"
            / "yokogaki2026-04-24-103617.png"
        )
        if not sample_img.is_file():
            self.skipTest("Sample image not found")

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            pdf_path = root / "mixed_real.pdf"
            out_dir = root / "out"

            c = canvas.Canvas(str(pdf_path), pagesize=(500, 700))
            # Page 1: Pure embedded text
            c.drawString(40, 620, "Chapter 1: Digital Word Text Page")
            c.showPage()
            # Page 2: Hybrid (embedded header + real Japanese text image + embedded footer)
            c.drawString(40, 640, "Hybrid Header Text")
            c.drawImage(ImageReader(str(sample_img)), 40, 220, width=420, height=340, preserveAspectRatio=True)
            c.drawString(40, 100, "Hybrid Footer Text")
            c.showPage()
            # Page 3: Scanned image only
            c.drawImage(ImageReader(str(sample_img)), 20, 40, width=460, height=620, preserveAspectRatio=True)
            c.showPage()
            c.save()

            svc = NdlOcrBackendService(emit_event=lambda _t, _p: None)
            try:
                svc.initialize([])
                svc.prepare_input_file(str(pdf_path))
                res = svc.run_ocr(
                    output_dir=str(out_dir),
                    config_override={
                        "pdf_input_mode": "smart",
                        "pdf_page_output": False,
                        "txt": True,
                        "markdown": True,
                        "json": True,
                        "tei": False,
                        "pdf": False,
                        "visualize": False,
                    },
                    auto_load_models=True,
                )
                self.assertEqual(res["completed"], 3)
                self.assertEqual(
                    res["pdf_summary"],
                    {"embedded_text": 1, "hybrid": 1, "full_ocr": 1},
                )
                self.assertIn("Chapter 1: Digital Word Text Page", res["results"][0]["plain_text"])
                p2 = res["results"][1]["plain_text"]
                self.assertIn("Hybrid Header Text", p2)
                self.assertIn("つれづれ", p2)
                self.assertIn("Hybrid Footer Text", p2)
                self.assertIn("つれづれ", res["results"][2]["plain_text"])
            finally:
                svc.cleanup()


if __name__ == "__main__":
    unittest.main()
