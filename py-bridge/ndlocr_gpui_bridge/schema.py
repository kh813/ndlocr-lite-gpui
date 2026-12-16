"""Build backend-driven translations and settings schema from upstream ndlocr-lite."""

from __future__ import annotations

from typing import Any, Dict


SUPPORTED_LOCALES = [
    {"code": "ja", "label": "日本語"},
    {"code": "en", "label": "English"},
]

SUPPORTED_EXTENSIONS = {
    "image": ["jpg", "jpeg", "png", "tiff", "tif", "jp2", "bmp", "webp"],
    "pdf": ["pdf"],
}

# Explicit overrides for NDLOCR-Lite Alt UI copy (without modifying upstream localelabel.py).
_OVERRIDE_TRANSLATIONS = {
    "main_file_upload_btn": {
        "ja": "画像またはPDFを選択する",
        "en": "Select Image or PDF",
    },
    "main_directory_upload_btn": {
        "ja": "フォルダを選択する",
        "en": "Select Folder",
    },
    "main_explain": {
        "ja": "文字起こしを行う画像・PDFまたはフォルダ、出力先フォルダを選択してOCRボタンを押してください",
        "en": "Please select an image, PDF, or folder and an output directory, then click OCR",
    },
}

# Supplementary UI labels not yet keyed in upstream localelabel.TRANSLATIONS.
_EXTRA_TRANSLATIONS = {
    "preview_markdown_switch": {
        "ja": "整形表示（Markdown）",
        "en": "Formatted view (Markdown)",
    },
    "capture_table_structure_label": {
        "ja": "表の構造化",
        "en": "Table structure",
    },
    "output_txt_label": {"ja": "TXT", "en": "TXT"},
    "output_json_label": {"ja": "JSON", "en": "JSON"},
    "output_markdown_label": {"ja": "Markdown（.md）", "en": "Markdown (.md)"},
    "output_docx_label": {"ja": "Word（.docx）", "en": "Word (.docx)"},
    "output_html_label": {"ja": "HTML（.html）", "en": "HTML (.html)"},
    "output_xml_label": {"ja": "XML", "en": "XML"},
    "output_tei_label": {"ja": "TEI", "en": "TEI"},
    "output_pdf_label": {"ja": "透明テキスト付PDF", "en": "Searchable PDF (invisible text)"},
    "output_pdf_resolution_label": {"ja": "PDFの出力解像度", "en": "PDF resolution"},
    "output_pdf_viztxt_label": {
        "ja": "PDFに青色で文字を重ねる",
        "en": "Overlay visible blue text on PDF",
    },
    "output_pdf_merge_label": {
        "ja": "出力ファイルを1つのpdfにまとめる",
        "en": "Merge output PDFs into one file",
    },
    "output_pdf_page_output_label": {
        "ja": "複数ページPDFのページ毎ファイル（TXT/JSON/XML/TEI/HTML）も個別出力する",
        "en": "Also output per-page files (TXT/JSON/XML/TEI/HTML) for multi-page PDFs",
    },
    "pdf_input_mode_label": {
        "ja": "PDFの読み込み方式",
        "en": "PDF processing mode",
    },
    "pdf_input_mode_smart": {
        "ja": "自動判定（テキスト抽出＋画像領域OCR）",
        "en": "Smart (extract text + OCR images)",
    },
    "pdf_input_mode_ocr_only": {
        "ja": "全ページOCR（本家互換）",
        "en": "Full-page OCR (upstream compatible)",
    },
    "pdf_input_mode_text_only": {
        "ja": "埋め込みテキスト抽出のみ（高速）",
        "en": "Embedded text only (fast)",
    },
    "preserve_layout_label": {
        "ja": "デジタルPDFのレイアウト・表を忠実に再現（右寄せ/中央寄せ/2カラム/罫線表）",
        "en": "Preserve digital PDF layout & vector tables (alignment, 2-column, ruled tables)",
    },
    "output_text_daisy_label": {
        "ja": "テキストDAISY（DAISY 3）",
        "en": "Text DAISY (DAISY 3)",
    },
    "output_table_structure_label": {
        "ja": "表構造の推定（HTML出力）",
        "en": "Table structure recognition (HTML output)",
    },
    "strip_headers_footers_label": {
        "ja": "ヘッダー・フッター・ページ番号を本文から分離（Wordはヘッダー/フッターに反映）",
        "en": "Separate headers, footers & page numbers (map to Word header/footer)",
    },
    "remove_watermark_label": {
        "ja": "透かし・地紋を除去（履歴事項全部証明書・登記簿等のスキャン向け）",
        "en": "Remove watermarks & background patterns (for scanned official certificates)",
    },
    "exclude_qr_and_stamps_label": {
        "ja": "QRコード・印鑑を文字起こし対象から除外する（推奨）",
        "en": "Exclude QR codes and stamps from OCR (recommended)",
    },
    "auto_deskew_label": {
        "ja": "スキャン画像の傾きを自動補正する（斜めスキャン・罫線表向け・推奨）",
        "en": "Auto-deskew slightly tilted scans (improves ruled tables & OCR, recommended)",
    },
    "writing_direction_label": {
        "ja": "文書の書字方向（縦書き／横書き）",
        "en": "Document writing direction",
    },
    "writing_direction_auto": {
        "ja": "自動判別（推奨）",
        "en": "Auto-detect (recommended)",
    },
    "writing_direction_vertical": {
        "ja": "縦書き（右→左）",
        "en": "Vertical (right-to-left)",
    },
    "writing_direction_horizontal": {
        "ja": "横書き（左→右）",
        "en": "Horizontal (left-to-right)",
    },
    "ruby_mode_label": {
        "ja": "ルビ（フリガナ）の処理",
        "en": "Ruby (furigana) handling",
    },
    "ruby_mode_ruby": {
        "ja": "ルビとして付与（Wordネイティブ / Markdown {親|ルビ}）",
        "en": "Attach ruby (Word native / Markdown {base|ruby})",
    },
    "ruby_mode_strip": {
        "ja": "ルビを除去（本文のみ）",
        "en": "Strip ruby (body text only)",
    },
    "ruby_mode_off": {
        "ja": "変換しない（そのまま）",
        "en": "Keep as-is (off)",
    },
    "loading_models": {
        "ja": "OCRモデルを読み込み中…",
        "en": "Loading OCR models…",
    },
    "crop_btn_label": {
        "ja": "Crop&OCR",
        "en": "Crop&OCR",
    },
    "ocr_btn_label": {
        "ja": "OCR",
        "en": "OCR",
    },
    "ok_label": {
        "ja": "OK",
        "en": "OK",
    },
}


def build_translations(langcode: str) -> Dict[str, str]:
    """Merge upstream TRANSLATIONS with supplementary UI labels for the given locale."""
    from uicomponent.localelabel import TRANSLATIONS

    lang = "en" if str(langcode).lower().startswith("en") else "ja"
    result: Dict[str, str] = {}

    for key, mapping in TRANSLATIONS.items():
        if isinstance(mapping, dict):
            result[key] = str(mapping.get(lang) or mapping.get("ja") or key)

    for key, mapping in _EXTRA_TRANSLATIONS.items():
        result.setdefault(key, str(mapping.get(lang) or mapping.get("ja") or key))

    for key, mapping in _OVERRIDE_TRANSLATIONS.items():
        result[key] = str(mapping.get(lang) or mapping.get("ja") or key)

    return result


def build_settings_schema(
    langcode: str,
    *,
    has_table_structure_feature: bool = True,
) -> Dict[str, Any]:
    """Return the backend-driven settings schema rendered dynamically by GPUI."""
    t = build_translations(langcode)

    additional_fields = [
        {
            "key": "writing_direction",
            "type": "select",
            "label": t["writing_direction_label"],
            "options": [
                {"value": "auto", "label": t["writing_direction_auto"]},
                {"value": "vertical", "label": t["writing_direction_vertical"]},
                {"value": "horizontal", "label": t["writing_direction_horizontal"]},
            ],
        },
        {
            "key": "ruby_mode",
            "type": "select",
            "label": t["ruby_mode_label"],
            "options": [
                {"value": "ruby", "label": t["ruby_mode_ruby"]},
                {"value": "strip", "label": t["ruby_mode_strip"]},
                {"value": "off", "label": t["ruby_mode_off"]},
            ],
        },
        {
            "key": "strip_headers_footers",
            "type": "bool",
            "label": t["strip_headers_footers_label"],
        },
        {
            "key": "remove_watermark",
            "type": "bool",
            "label": t["remove_watermark_label"],
        },
        {
            "key": "exclude_qr_and_stamps",
            "type": "bool",
            "label": t["exclude_qr_and_stamps_label"],
        },
        {
            "key": "auto_deskew",
            "type": "bool",
            "label": t["auto_deskew_label"],
        },
        {
            "key": "text_daisy",
            "type": "bool",
            "label": t["output_text_daisy_label"],
        },
        {
            "key": "character_inclusion",
            "type": "bool",
            "label": t["main_character_inclusion_label"],
        },
    ]
    if has_table_structure_feature:
        additional_fields.append(
            {
                "key": "table_structure",
                "type": "bool",
                "label": t["output_table_structure_label"],
                "requires_capability": "table_structure_ready",
            }
        )

    return {
        "sections": [
            {
                "id": "output_formats",
                "title": t["customize_formats_title"],
                "description": t["customize_formats_explain"],
                "layout": "grid",
                "fields": [
                    {"key": "txt", "type": "bool", "label": t["output_txt_label"]},
                    {"key": "markdown", "type": "bool", "label": t["output_markdown_label"]},
                    {"key": "docx", "type": "bool", "label": t["output_docx_label"]},
                    {"key": "json", "type": "bool", "label": t["output_json_label"]},
                    {"key": "html", "type": "bool", "label": t["output_html_label"]},
                    {"key": "xml", "type": "bool", "label": t["output_xml_label"]},
                    {"key": "tei", "type": "bool", "label": t["output_tei_label"]},
                ],
            },
            {
                "id": "pdf",
                "title": t["customize_pdf_title"],
                "description": t["customize_pdf_explain"],
                "layout": "column",
                "fields": [
                    {
                        "key": "pdf_input_mode",
                        "type": "select",
                        "label": t["pdf_input_mode_label"],
                        "options": [
                            {"value": "smart", "label": t["pdf_input_mode_smart"]},
                            {"value": "ocr_only", "label": t["pdf_input_mode_ocr_only"]},
                            {"value": "text_only", "label": t["pdf_input_mode_text_only"]},
                        ],
                    },
                    {"key": "preserve_layout", "type": "bool", "label": t["preserve_layout_label"]},
                    {"key": "pdf", "type": "bool", "label": t["output_pdf_label"]},
                    {
                        "key": "pdf_resolution",
                        "type": "int",
                        "label": t["output_pdf_resolution_label"],
                        "suffix": "dpi",
                        "min": 72,
                        "max": 1200,
                        "depends_on": "pdf",
                    },
                    {
                        "key": "pdf_viztxt",
                        "type": "bool",
                        "label": t["output_pdf_viztxt_label"],
                        "depends_on": "pdf",
                        "indent": True,
                    },
                    {
                        "key": "pdf_merge",
                        "type": "bool",
                        "label": t["output_pdf_merge_label"],
                        "depends_on": "pdf",
                        "indent": True,
                    },
                    {
                        "key": "pdf_page_output",
                        "type": "bool",
                        "label": t["output_pdf_page_output_label"],
                    },
                ],
            },
            {
                "id": "additional",
                "title": t["customize_additional_title"],
                "description": t["customize_additional_explain"],
                "layout": "column",
                "fields": additional_fields,
            },
        ]
    }
