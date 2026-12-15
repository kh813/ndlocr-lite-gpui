"""Tests for backend-driven translations and settings schema generation."""

from __future__ import annotations

import unittest

from ndlocr_gpui_bridge.flet_stub import ensure_flet_stub
from ndlocr_gpui_bridge.schema import build_settings_schema, build_translations


class TestSchema(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        ensure_flet_stub()

    def test_translations_for_ja_and_en(self) -> None:
        ja = build_translations("ja")
        en = build_translations("en")
        for key in (
            "main_explain",
            "main_file_upload_btn",
            "main_directory_upload_btn",
            "main_directory_output_btn",
            "main_stop_ocr_btn",
            "main_cap_btn",
            "main_customize_btn",
            "preview_markdown_switch",
        ):
            self.assertTrue(ja.get(key), f"Missing ja key: {key}")
            self.assertTrue(en.get(key), f"Missing en key: {key}")
        self.assertNotEqual(ja["main_explain"], en["main_explain"])
        self.assertEqual(ja["main_file_upload_btn"], "画像またはPDFを選択する")
        self.assertEqual(en["main_file_upload_btn"], "Select Image or PDF")
        self.assertEqual(ja["main_directory_upload_btn"], "フォルダを選択する")
        self.assertEqual(en["main_directory_upload_btn"], "Select Folder")

    def test_settings_schema_structure_and_dependencies(self) -> None:
        schema = build_settings_schema("ja", has_table_structure_feature=True)
        section_ids = [s["id"] for s in schema["sections"]]
        self.assertEqual(section_ids, ["output_formats", "pdf", "additional"])

        fields = {
            f["key"]: f
            for section in schema["sections"]
            for f in section["fields"]
        }
        self.assertIn("docx", fields)
        self.assertEqual(fields["docx"]["type"], "bool")
        self.assertIn("strip_headers_footers", fields)
        self.assertEqual(fields["strip_headers_footers"]["type"], "bool")
        self.assertIn("remove_watermark", fields)
        self.assertEqual(fields["remove_watermark"]["type"], "bool")
        self.assertIn("exclude_qr_and_stamps", fields)
        self.assertEqual(fields["exclude_qr_and_stamps"]["type"], "bool")
        self.assertIn("writing_direction", fields)
        self.assertEqual(fields["writing_direction"]["type"], "select")
        self.assertEqual(
            [opt["value"] for opt in fields["writing_direction"]["options"]],
            ["auto", "vertical", "horizontal"],
        )
        self.assertIn("ruby_mode", fields)
        self.assertEqual(fields["ruby_mode"]["type"], "select")
        self.assertEqual(
            [opt["value"] for opt in fields["ruby_mode"]["options"]],
            ["ruby", "strip", "off"],
        )
        self.assertEqual(fields["pdf_input_mode"]["type"], "select")
        self.assertIn("preserve_layout", fields)
        self.assertEqual(fields["preserve_layout"]["type"], "bool")
        self.assertEqual(
            [opt["value"] for opt in fields["pdf_input_mode"]["options"]],
            ["smart", "ocr_only", "text_only"],
        )
        self.assertEqual(fields["pdf_resolution"]["depends_on"], "pdf")
        self.assertEqual(fields["pdf_viztxt"]["depends_on"], "pdf")
        self.assertEqual(fields["pdf_merge"]["depends_on"], "pdf")
        self.assertEqual(
            fields["table_structure"]["requires_capability"],
            "table_structure_ready",
        )

    def test_settings_schema_omits_table_field_when_feature_absent(self) -> None:
        schema = build_settings_schema("en", has_table_structure_feature=False)
        keys = {
            f["key"]
            for section in schema["sections"]
            for f in section["fields"]
        }
        self.assertNotIn("table_structure", keys)


if __name__ == "__main__":
    unittest.main()
