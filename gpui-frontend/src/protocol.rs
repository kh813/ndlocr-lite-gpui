#![allow(dead_code)]

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::collections::HashMap;

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct LocaleOption {
    pub code: String,
    pub label: String,
}

#[derive(Debug, Clone, Deserialize, Serialize, Default)]
pub struct SupportedExtensions {
    pub image: Vec<String>,
    pub pdf: Vec<String>,
}

#[derive(Debug, Clone, Deserialize, Serialize, Default)]
pub struct Capabilities {
    #[serde(default)]
    pub models_ready: bool,
    #[serde(default)]
    pub table_structure_available: bool,
    #[serde(default)]
    pub table_structure_ready: bool,
    #[serde(default)]
    pub crop_ocr: bool,
    #[serde(default)]
    pub capture_ocr: bool,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct SelectOption {
    pub value: String,
    pub label: String,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct SettingsField {
    pub key: String,
    #[serde(rename = "type")]
    pub field_type: String,
    pub label: String,
    #[serde(default)]
    pub suffix: Option<String>,
    #[serde(default)]
    pub min: Option<i64>,
    #[serde(default)]
    pub max: Option<i64>,
    #[serde(default)]
    pub depends_on: Option<String>,
    #[serde(default)]
    pub requires_capability: Option<String>,
    #[serde(default)]
    pub indent: bool,
    #[serde(default)]
    pub options: Vec<SelectOption>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct SettingsSection {
    pub id: String,
    pub title: String,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub layout: String,
    #[serde(default)]
    pub fields: Vec<SettingsField>,
}

#[derive(Debug, Clone, Deserialize, Serialize, Default)]
pub struct SettingsSchema {
    #[serde(default)]
    pub sections: Vec<SettingsSection>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct InitializeResult {
    pub app_version: String,
    pub locale: String,
    pub supported_locales: Vec<LocaleOption>,
    pub supported_extensions: SupportedExtensions,
    pub capabilities: Capabilities,
    pub config: Map<String, Value>,
    pub translations: HashMap<String, String>,
    pub settings_schema: SettingsSchema,
}

#[derive(Debug, Clone, Deserialize)]
pub struct SetLocaleResult {
    pub locale: String,
    pub config: Map<String, Value>,
    pub translations: HashMap<String, String>,
    pub settings_schema: SettingsSchema,
    pub status_message: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct UpdateConfigResult {
    pub config: Map<String, Value>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct ModelLoadResult {
    pub elapsed: f64,
    pub message: String,
    pub table_error: Option<String>,
    pub capabilities: Capabilities,
}

#[derive(Debug, Clone, Deserialize, Serialize, Default)]
pub struct DocumentAnalysis {
    #[serde(default)]
    pub total_pages: usize,
    #[serde(default)]
    pub scanned_pages: usize,
    #[serde(default)]
    pub detected_direction: String,
    #[serde(default)]
    pub confidence: f64,
    #[serde(default)]
    pub vertical_pages: usize,
    #[serde(default)]
    pub horizontal_pages: usize,
    #[serde(default)]
    pub mixed_pages: usize,
    #[serde(default)]
    pub unknown_pages: usize,
    #[serde(default)]
    pub recommended_writing_direction: String,
    #[serde(default)]
    pub recommended_pdf_mode: String,
    #[serde(default)]
    pub watermark_detected: bool,
    #[serde(default)]
    pub watermark_pages: usize,
    #[serde(default)]
    pub pdf_strategy_counts: PdfSummary,
    #[serde(default)]
    pub summary_ja: String,
    #[serde(default)]
    pub summary_en: String,
}

#[derive(Debug, Clone, Deserialize)]
pub struct PrepareInputResult {
    pub input_path: String,
    pub preview_paths: Vec<String>,
    pub image_count: usize,
    pub pdf_count: usize,
    pub total_preview_pages: usize,
    pub message: String,
    #[serde(default)]
    pub document_analysis: Option<DocumentAnalysis>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct PagePreview {
    pub index: usize,
    pub display_name: String,
    pub image_path: String,
    pub plain_text: String,
    pub markdown_text: String,
    #[serde(default)]
    pub strategy: Option<String>,
}

#[derive(Debug, Clone, Deserialize, Serialize, Default)]
pub struct PdfSummary {
    #[serde(default)]
    pub embedded_text: usize,
    #[serde(default)]
    pub hybrid: usize,
    #[serde(default)]
    pub full_ocr: usize,
}

#[derive(Debug, Clone, Deserialize)]
pub struct OcrRunResult {
    pub completed: usize,
    pub total: usize,
    pub cancelled: bool,
    pub elapsed: f64,
    pub message: String,
    pub results: Vec<PagePreview>,
    #[serde(default)]
    pub pdf_summary: Option<PdfSummary>,
    #[serde(default)]
    pub effective_output_dir: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct CropOcrResult {
    pub crop_image_path: String,
    pub plain_text: String,
    pub markdown_text: String,
    pub elapsed: f64,
}

#[derive(Debug, Clone, Deserialize)]
pub struct CaptureOcrResult {
    pub image_path: String,
    pub plain_text: String,
    pub markdown_text: String,
    pub elapsed: f64,
}

#[derive(Debug, Clone, Deserialize)]
pub struct OcrProgressEvent {
    pub completed: usize,
    pub total: usize,
    pub ratio: f32,
    pub message: String,
    #[serde(default)]
    pub page_result: Option<PagePreview>,
}

#[derive(Debug, Clone)]
pub enum BackendEvent {
    ModelLoading { message: String, ratio: Option<f32> },
    ModelLoaded(ModelLoadResult),
    Status { message: String, busy: bool },
    OcrProgress(OcrProgressEvent),
    StderrLine(String),
    ProcessExited(String),
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn accepts_future_upstream_config_and_schema_fields_without_frontend_changes() {
        let raw = json!({
            "app_version": "2.5.0",
            "locale": "ja",
            "supported_locales": [
                {"code": "ja", "label": "日本語"},
                {"code": "en", "label": "English"}
            ],
            "supported_extensions": {
                "image": ["jpg", "png"],
                "pdf": ["pdf"]
            },
            "capabilities": {
                "models_ready": false,
                "table_structure_available": true,
                "table_structure_ready": false,
                "crop_ocr": true,
                "capture_ocr": true,
                "future_experimental_feature": true
            },
            "config": {
                "langcode": "ja",
                "txt": true,
                "epub": true,
                "future_numeric_option": 42
            },
            "translations": {
                "main_explain": "テスト"
            },
            "settings_schema": {
                "sections": [
                    {
                        "id": "future_section",
                        "title": "将来追加セクション",
                        "description": "フロントエンド改変不要で描画可能",
                        "layout": "column",
                        "fields": [
                            {
                                "key": "epub",
                                "type": "bool",
                                "label": "EPUB出力"
                            },
                            {
                                "key": "future_numeric_option",
                                "type": "int",
                                "label": "数値オプション",
                                "min": 1,
                                "max": 100,
                                "depends_on": "epub"
                            }
                        ]
                    }
                ]
            }
        });

        let parsed: InitializeResult = serde_json::from_value(raw).expect("schema should deserialize");
        assert_eq!(parsed.app_version, "2.5.0");
        assert_eq!(parsed.config.get("epub").and_then(Value::as_bool), Some(true));
        assert_eq!(
            parsed
                .config
                .get("future_numeric_option")
                .and_then(Value::as_i64),
            Some(42)
        );
        assert_eq!(parsed.settings_schema.sections.len(), 1);
        assert_eq!(parsed.settings_schema.sections[0].fields.len(), 2);
    }

    #[test]
    fn document_analysis_deserializes_watermark_flags_with_defaults() {
        let with_wm = serde_json::json!({
            "total_pages": 2,
            "scanned_pages": 2,
            "detected_direction": "horizontal",
            "watermark_detected": true,
            "watermark_pages": 2,
            "summary_ja": "自動判別: 横書き / 透かし検出（透かし除去推奨）"
        });
        let parsed: DocumentAnalysis =
            serde_json::from_value(with_wm).expect("DocumentAnalysis with watermark fields");
        assert!(parsed.watermark_detected);
        assert_eq!(parsed.watermark_pages, 2);

        let legacy = serde_json::json!({
            "total_pages": 1,
            "scanned_pages": 1,
            "detected_direction": "vertical"
        });
        let parsed_legacy: DocumentAnalysis =
            serde_json::from_value(legacy).expect("legacy DocumentAnalysis without watermark");
        assert!(!parsed_legacy.watermark_detected);
        assert_eq!(parsed_legacy.watermark_pages, 0);
    }
}
