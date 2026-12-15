use crate::backend::BackendClient;
use crate::capture::{CaptureRect, capture_fullscreen, crop_captured_image};
use crate::protocol::{Capabilities, InitializeResult, PagePreview};
use crate::updater::check_all_updates;
use crate::venv;
use serde_json::{Map, Value, json};
use std::fs;
use std::io::{self, BufRead, Write};
use std::path::PathBuf;
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

pub const MCP_SERVER_NAME: &str = "ndlocr-lite-alt";
pub const MCP_SERVER_VERSION: &str = env!("CARGO_PKG_VERSION");
pub const DEFAULT_PROTOCOL_VERSION: &str = "2025-03-26";
const SUPPORTED_PROTOCOL_VERSIONS: &[&str] = &["2025-03-26", "2024-11-05"];

pub struct McpServer {
    cli_args: Vec<String>,
    backend: Option<Arc<BackendClient>>,
    python_path: Option<PathBuf>,
    init_info: Option<InitializeResult>,
    capabilities: Capabilities,
    models_loaded: bool,
}

impl McpServer {
    pub fn new(cli_args: Vec<String>) -> Self {
        Self {
            cli_args,
            backend: None,
            python_path: None,
            init_info: None,
            capabilities: Capabilities::default(),
            models_loaded: false,
        }
    }

    fn ensure_backend(&mut self) -> Result<Arc<BackendClient>, String> {
        if let Some(client) = &self.backend {
            return Ok(Arc::clone(client));
        }
        let resolved = venv::resolve_python()?;
        let _ = crate::bootstrap::ensure_py_bridge_synced(&resolved.python_path, None);
        let (client, _events) = BackendClient::spawn(&resolved.python_path, &self.cli_args)?;
        let init = client.initialize(&self.cli_args)?;
        self.capabilities = init.capabilities.clone();
        self.init_info = Some(init);
        self.python_path = Some(resolved.python_path);
        self.backend = Some(Arc::clone(&client));
        Ok(client)
    }

    fn ensure_models(&mut self) -> Result<Arc<BackendClient>, String> {
        let client = self.ensure_backend()?;
        if !self.models_loaded {
            let loaded = client.load_models()?;
            self.capabilities = loaded.capabilities;
            self.models_loaded = true;
        }
        Ok(client)
    }

    fn make_temp_output_dir(prefix: &str) -> Result<PathBuf, String> {
        let ts = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let dir = std::env::temp_dir().join(format!(
            "ndlocr-mcp-{}-{}-{}",
            prefix,
            std::process::id(),
            ts
        ));
        fs::create_dir_all(&dir).map_err(|e| format!("Failed to create temp dir: {}", e))?;
        Ok(dir)
    }

    fn build_config_override(args: &Value, ephemeral: bool) -> Map<String, Value> {
        let mut cfg = Map::new();
        if ephemeral {
            // Avoid unnecessary disk writes when caller only wants extracted text.
            for key in [
                "txt",
                "json",
                "xml",
                "tei",
                "markdown",
                "docx",
                "html",
                "pdf",
                "text_daisy",
                "visualize",
            ] {
                cfg.insert(key.to_string(), Value::Bool(false));
            }
        }
        if let Some(v) = args.get("character_inclusion").and_then(Value::as_bool) {
            cfg.insert("character_inclusion".into(), Value::Bool(v));
        }
        if let Some(v) = args.get("table_structure").and_then(Value::as_bool) {
            cfg.insert("table_structure".into(), Value::Bool(v));
        }
        if let Some(mode) = args.get("pdf_mode").and_then(Value::as_str) {
            let trimmed = mode.trim();
            if !trimmed.is_empty() {
                cfg.insert("pdf_input_mode".into(), Value::String(trimmed.to_string()));
            }
        }
        if let Some(dir) = args.get("writing_direction").and_then(Value::as_str) {
            let trimmed = dir.trim();
            if !trimmed.is_empty() {
                cfg.insert(
                    "writing_direction".into(),
                    Value::String(trimmed.to_string()),
                );
            }
        }
        if let Some(rm) = args.get("ruby_mode").and_then(Value::as_str) {
            let trimmed = rm.trim();
            if !trimmed.is_empty() {
                cfg.insert("ruby_mode".into(), Value::String(trimmed.to_string()));
            }
        }
        if let Some(pl) = args.get("preserve_layout").and_then(Value::as_bool) {
            cfg.insert("preserve_layout".into(), Value::Bool(pl));
        }
        if let Some(rw) = args.get("remove_watermark").and_then(Value::as_bool) {
            cfg.insert("remove_watermark".into(), Value::Bool(rw));
        }
        if let Some(eq) = args.get("exclude_qr_and_stamps").and_then(Value::as_bool) {
            cfg.insert("exclude_qr_and_stamps".into(), Value::Bool(eq));
        }
        if let Some(save_obj) = args.get("save_outputs").and_then(Value::as_object) {
            for (k, v) in save_obj {
                cfg.insert(k.clone(), v.clone());
            }
        }
        cfg
    }

    fn format_pages_text(pages: &[PagePreview], format: &str) -> String {
        let mut chunks = Vec::with_capacity(pages.len());
        for (idx, page) in pages.iter().enumerate() {
            let body = match format {
                "text" | "plain" => page.plain_text.clone(),
                "both" => format!(
                    "### Plain Text\n{}\n\n### Markdown\n{}",
                    page.plain_text, page.markdown_text
                ),
                _ => {
                    if page.markdown_text.is_empty() {
                        page.plain_text.clone()
                    } else {
                        page.markdown_text.clone()
                    }
                }
            };
            if pages.len() > 1 {
                let strat = page
                    .strategy
                    .as_deref()
                    .map(|s| format!(" [{}]", s))
                    .unwrap_or_default();
                chunks.push(format!(
                    "<!-- Page {} ({}){} -->\n{}",
                    idx + 1,
                    page.display_name,
                    strat,
                    body
                ));
            } else {
                chunks.push(body);
            }
        }
        chunks.join("\n\n---\n\n")
    }

    pub fn tool_definitions() -> Value {
        json!([
            {
                "name": "get_ocr_status",
                "description": "Return NDLOCR-Lite backend status, versions, Python venv path, supported extensions, and model readiness.",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": false
                }
            },
            {
                "name": "get_config",
                "description": "Get the current persisted NDLOCR-Lite GUI/OCR configuration (userconf.yaml) and backend-driven settings schema.",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": false
                }
            },
            {
                "name": "update_config",
                "description": "Update and persist NDLOCR-Lite configuration options (e.g. output formats txt/json/xml/tei/markdown/html/pdf/text_daisy, visualize, pdf_resolution, character_inclusion, table_structure, selected_output_path, langcode).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "patch": {
                            "type": "object",
                            "description": "Key-value pairs to merge into userconf.yaml."
                        }
                    },
                    "required": ["patch"]
                }
            },
            {
                "name": "ocr_image",
                "description": "Run Japanese/English OCR (NDLOCR-Lite: DEIMv2 + PARSeq + reading order + optional TableCenterNet) on an image file (jpg, png, tiff, jp2, bmp, webp) or PDF file and return recognized text/Markdown.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Absolute or relative path to the input image or PDF file."
                        },
                        "output_dir": {
                            "type": "string",
                            "description": "Optional directory to save OCR output files. When omitted, only extracted text is returned without persisting files."
                        },
                        "format": {
                            "type": "string",
                            "enum": ["markdown", "text", "both"],
                            "default": "markdown",
                            "description": "Output text format returned in the tool response."
                        },
                        "character_inclusion": {
                            "type": "boolean",
                            "description": "Normalize Japanese character variants and old glyph forms (異体字・旧字体包摂)."
                        },
                        "table_structure": {
                            "type": "boolean",
                            "description": "Enable TableCenterNet table structure recognition."
                        },
                        "pdf_mode": {
                            "type": "string",
                            "enum": ["smart", "ocr_only", "text_only"],
                            "default": "smart",
                            "description": "For PDF inputs: 'smart' extracts embedded text directly and runs OCR only on embedded images or scanned pages; 'ocr_only' forces full-page OCR; 'text_only' extracts embedded text only."
                        },
                        "writing_direction": {
                            "type": "string",
                            "enum": ["auto", "vertical", "horizontal"],
                            "default": "auto",
                            "description": "Document writing direction: 'auto' (document-wide scan), 'vertical' (right-to-left Japanese vertical text), or 'horizontal' (left-to-right)."
                        },
                        "ruby_mode": {
                            "type": "string",
                            "enum": ["ruby", "strip", "off"],
                            "default": "ruby",
                            "description": "Ruby (furigana) handling: 'ruby' attaches furigana (Word native <w:ruby> / Markdown {base|ruby} / TXT base（ruby）), 'strip' removes furigana, 'off' leaves as-is."
                        },
                        "preserve_layout": {
                            "type": "boolean",
                            "default": true,
                            "description": "For digital/hybrid PDFs (e.g. Word/Excel invoices), reconstruct vector tables, alignment (left/center/right), 2-column headers, and headings in Word/Markdown."
                        },
                        "remove_watermark": {
                            "type": "boolean",
                            "default": false,
                            "description": "Preprocess scanned images/PDFs to remove pale security watermarks, background patterns, and colored seals (e.g. 履歴事項全部証明書 / official certificates) before OCR and ruled-table reconstruction."
                        },
                        "exclude_qr_and_stamps": {
                            "type": "boolean",
                            "default": true,
                            "description": "Automatically mask QR codes and official stamps (vermilion seals, square/round seals) before OCR so they are not misread as gibberish."
                        },
                        "pages": {
                            "type": "string",
                            "description": "Optional 1-based PDF page selection (e.g. '1-3,5')."
                        },
                        "save_outputs": {
                            "type": "object",
                            "description": "Optional output format flags when output_dir is specified (e.g. {\"txt\": true, \"json\": true, \"markdown\": true, \"xml\": false, \"tei\": false, \"html\": false, \"pdf\": false, \"text_daisy\": false, \"visualize\": false})."
                        }
                    },
                    "required": ["path"]
                }
            },
            {
                "name": "ocr_pdf",
                "description": "Extract text from a multi-page or single-page PDF using smart page-by-page classification: Word/digital text pages are extracted directly without OCR, hybrid pages merge embedded text with OCR of embedded figures/images, and scanned pages are OCR'd sequentially with NDLOCR-Lite.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Absolute or relative path to the input PDF file."
                        },
                        "pdf_mode": {
                            "type": "string",
                            "enum": ["smart", "ocr_only", "text_only"],
                            "default": "smart",
                            "description": "Processing strategy: 'smart' (default), 'ocr_only' (force full-page OCR), or 'text_only' (embedded text only, fastest)."
                        },
                        "writing_direction": {
                            "type": "string",
                            "enum": ["auto", "vertical", "horizontal"],
                            "default": "auto",
                            "description": "Document writing direction: 'auto' (document-wide scan), 'vertical' (right-to-left Japanese vertical text), or 'horizontal' (left-to-right)."
                        },
                        "ruby_mode": {
                            "type": "string",
                            "enum": ["ruby", "strip", "off"],
                            "default": "ruby",
                            "description": "Ruby (furigana) handling: 'ruby' attaches furigana (Word native <w:ruby> / Markdown {base|ruby} / TXT base（ruby）), 'strip' removes furigana, 'off' leaves as-is."
                        },
                        "preserve_layout": {
                            "type": "boolean",
                            "default": true,
                            "description": "For digital/hybrid PDFs (e.g. Word/Excel invoices), reconstruct vector tables, alignment (left/center/right), 2-column headers, and headings in Word/Markdown."
                        },
                        "remove_watermark": {
                            "type": "boolean",
                            "default": false,
                            "description": "Preprocess scanned images/PDFs to remove pale security watermarks, background patterns, and colored seals (e.g. 履歴事項全部証明書 / official certificates) before OCR and ruled-table reconstruction."
                        },
                        "exclude_qr_and_stamps": {
                            "type": "boolean",
                            "default": true,
                            "description": "Automatically mask QR codes and official stamps (vermilion seals, square/round seals) before OCR so they are not misread as gibberish."
                        },
                        "pages": {
                            "type": "string",
                            "description": "Optional 1-based page selection (e.g. '1-3,5'). Omit to process all pages sequentially."
                        },
                        "output_dir": {
                            "type": "string",
                            "description": "Optional directory to persist output files (.txt, .md, .json, .xml, _text.pdf, etc.)."
                        },
                        "format": {
                            "type": "string",
                            "enum": ["markdown", "text", "both"],
                            "default": "markdown",
                            "description": "Output text format returned in the tool response."
                        },
                        "character_inclusion": {
                            "type": "boolean",
                            "description": "Normalize Japanese character variants and old glyph forms."
                        },
                        "table_structure": {
                            "type": "boolean",
                            "description": "Enable TableCenterNet table structure recognition on OCR'd pages/figures."
                        },
                        "save_outputs": {
                            "type": "object",
                            "description": "Optional output format flags when output_dir is specified."
                        }
                    },
                    "required": ["path"]
                }
            },
            {
                "name": "ocr_directory",
                "description": "Batch OCR all supported images and PDFs recursively inside a directory and save outputs to output_dir.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Directory containing input images and/or PDFs."
                        },
                        "output_dir": {
                            "type": "string",
                            "description": "Directory where OCR output files will be saved."
                        },
                        "format": {
                            "type": "string",
                            "enum": ["markdown", "text", "both"],
                            "default": "markdown",
                            "description": "Output text format returned in the tool response."
                        },
                        "character_inclusion": {
                            "type": "boolean",
                            "description": "Normalize Japanese character variants and old glyph forms."
                        },
                        "table_structure": {
                            "type": "boolean",
                            "description": "Enable TableCenterNet table structure recognition."
                        },
                        "pdf_mode": {
                            "type": "string",
                            "enum": ["smart", "ocr_only", "text_only"],
                            "default": "smart",
                            "description": "Processing strategy for PDF files in the directory."
                        },
                        "writing_direction": {
                            "type": "string",
                            "enum": ["auto", "vertical", "horizontal"],
                            "default": "auto",
                            "description": "Document writing direction: 'auto' (document-wide scan), 'vertical' (right-to-left), or 'horizontal' (left-to-right)."
                        },
                        "ruby_mode": {
                            "type": "string",
                            "enum": ["ruby", "strip", "off"],
                            "default": "ruby",
                            "description": "Ruby (furigana) handling: 'ruby', 'strip', or 'off'."
                        },
                        "remove_watermark": {
                            "type": "boolean",
                            "default": false,
                            "description": "Remove pale security watermarks and background patterns before OCR (for scanned official certificates)."
                        },
                        "save_outputs": {
                            "type": "object",
                            "description": "Optional output format flags (txt, json, xml, tei, markdown, html, pdf, text_daisy, visualize)."
                        }
                    },
                    "required": ["path", "output_dir"]
                }
            },
            {
                "name": "ocr_crop",
                "description": "Crop a rectangular pixel region (x, y, width, height) from an image and run NDLOCR-Lite OCR on that region.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "image_path": {
                            "type": "string",
                            "description": "Path to the source image file."
                        },
                        "x": { "type": "integer", "minimum": 0, "description": "Left X coordinate in pixels." },
                        "y": { "type": "integer", "minimum": 0, "description": "Top Y coordinate in pixels." },
                        "width": { "type": "integer", "minimum": 11, "description": "Crop width in pixels (>10)." },
                        "height": { "type": "integer", "minimum": 1, "description": "Crop height in pixels (>0)." },
                        "output_dir": {
                            "type": "string",
                            "description": "Optional directory to write cropped OCR text/HTML."
                        },
                        "format": {
                            "type": "string",
                            "enum": ["markdown", "text", "both"],
                            "default": "markdown"
                        },
                        "character_inclusion": { "type": "boolean" },
                        "table_structure": { "type": "boolean" },
                        "remove_watermark": { "type": "boolean" }
                    },
                    "required": ["image_path", "x", "y", "width", "height"]
                }
            },
            {
                "name": "ocr_screen_capture",
                "description": "Capture the current screen (full screen or optional rectangular region x, y, width, height) and run NDLOCR-Lite OCR on it.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "x": { "type": "integer", "minimum": 0, "description": "Optional left X coordinate in pixels." },
                        "y": { "type": "integer", "minimum": 0, "description": "Optional top Y coordinate in pixels." },
                        "width": { "type": "integer", "minimum": 6, "description": "Optional capture width in pixels." },
                        "height": { "type": "integer", "minimum": 6, "description": "Optional capture height in pixels." },
                        "output_dir": { "type": "string", "description": "Optional output directory." },
                        "format": {
                            "type": "string",
                            "enum": ["markdown", "text", "both"],
                            "default": "markdown"
                        },
                        "table_structure": { "type": "boolean" }
                    }
                }
            },
            {
                "name": "check_updates",
                "description": "Check GitHub Releases (GPUI frontend) and PyPI (upstream ndlocr-lite) for available updates.",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": false
                }
            }
        ])
    }

    fn call_tool(&mut self, name: &str, args: &Value) -> Value {
        match self.call_tool_inner(name, args) {
            Ok(text) => json!({
                "content": [{ "type": "text", "text": text }],
                "isError": false
            }),
            Err(err) => json!({
                "content": [{ "type": "text", "text": format!("Error: {}", err) }],
                "isError": true
            }),
        }
    }

    fn call_tool_inner(&mut self, name: &str, args: &Value) -> Result<String, String> {
        match name {
            "get_ocr_status" => {
                let _ = self.ensure_backend()?;
                let init = self.init_info.as_ref();
                let payload = json!({
                    "server": MCP_SERVER_NAME,
                    "gui_version": MCP_SERVER_VERSION,
                    "ocr_version": init.map(|i| i.app_version.as_str()).unwrap_or("unknown"),
                    "python_path": self.python_path.as_ref().map(|p| p.display().to_string()),
                    "models_loaded": self.models_loaded,
                    "capabilities": self.capabilities,
                    "supported_extensions": init.map(|i| &i.supported_extensions),
                });
                serde_json::to_string_pretty(&payload).map_err(|e| e.to_string())
            }
            "get_config" => {
                let _ = self.ensure_backend()?;
                let init = self
                    .init_info
                    .as_ref()
                    .ok_or_else(|| "Backend not initialized".to_string())?;
                let payload = json!({
                    "locale": init.locale,
                    "config": init.config,
                    "settings_schema": init.settings_schema,
                });
                serde_json::to_string_pretty(&payload).map_err(|e| e.to_string())
            }
            "update_config" => {
                let patch = args
                    .get("patch")
                    .and_then(Value::as_object)
                    .cloned()
                    .ok_or_else(|| "Missing required object argument `patch`".to_string())?;
                if patch.is_empty() {
                    return Err("`patch` object must not be empty".to_string());
                }
                let client = self.ensure_backend()?;
                let updated = client.update_config(patch)?;
                if let Some(init) = &mut self.init_info {
                    init.config = updated.config.clone();
                }
                serde_json::to_string_pretty(&json!({ "config": updated.config }))
                    .map_err(|e| e.to_string())
            }
            "ocr_image" | "ocr_pdf" => {
                let path = args
                    .get("path")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                    .ok_or_else(|| "Missing required argument `path`".to_string())?;
                let is_pdf = name == "ocr_pdf" || path.to_ascii_lowercase().ends_with(".pdf");
                if name == "ocr_pdf" && !path.to_ascii_lowercase().ends_with(".pdf") {
                    return Err("`ocr_pdf` requires a .pdf file path".to_string());
                }
                let format = args
                    .get("format")
                    .and_then(Value::as_str)
                    .unwrap_or("markdown");
                let pages = args
                    .get("pages")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty());
                let explicit_out = args
                    .get("output_dir")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty());

                let temp_out = if explicit_out.is_none() {
                    Some(Self::make_temp_output_dir(if is_pdf { "pdf" } else { "img" })?)
                } else {
                    None
                };
                let out_dir = explicit_out
                    .map(ToString::to_string)
                    .unwrap_or_else(|| temp_out.as_ref().unwrap().to_string_lossy().to_string());

                let cfg = Self::build_config_override(args, explicit_out.is_none());
                // For PDF inputs, avoid eager ONNX model loading so pure embedded-text PDFs finish instantly,
                // while allowing Python backend to auto-load models on demand for hybrid/scanned pages.
                let client = if is_pdf {
                    self.ensure_backend()?
                } else {
                    self.ensure_models()?
                };
                let prep = client.prepare_input_file(path);
                let run_res = prep.and_then(|_| {
                    client.run_ocr_with_params(&out_dir, Some(cfg), pages, is_pdf)
                });

                if let Some(tmp) = temp_out {
                    let _ = fs::remove_dir_all(tmp);
                }

                let done = run_res?;
                if is_pdf {
                    if let Some(summary) = &done.pdf_summary {
                        if summary.hybrid > 0 || summary.full_ocr > 0 {
                            self.models_loaded = true;
                        }
                    }
                }
                let body = Self::format_pages_text(&done.results, format);
                if let Some(saved_dir) = explicit_out {
                    let actual_dir = done
                        .effective_output_dir
                        .as_deref()
                        .unwrap_or(saved_dir);
                    Ok(format!(
                        "{}\n\n[Saved outputs to: {} | {}]",
                        body, actual_dir, done.message
                    ))
                } else {
                    Ok(body)
                }
            }
            "ocr_directory" => {
                let path = args
                    .get("path")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                    .ok_or_else(|| "Missing required argument `path`".to_string())?;
                let out_dir = args
                    .get("output_dir")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                    .ok_or_else(|| "Missing required argument `output_dir`".to_string())?;
                let format = args
                    .get("format")
                    .and_then(Value::as_str)
                    .unwrap_or("markdown");

                let cfg = Self::build_config_override(args, false);
                let client = self.ensure_models()?;
                client.prepare_input_directory(path)?;
                let done = client.run_ocr_with_options(out_dir, Some(cfg))?;
                let body = Self::format_pages_text(&done.results, format);
                Ok(format!(
                    "Summary: {} (output_dir: {})\n\n{}",
                    done.message, out_dir, body
                ))
            }
            "ocr_crop" => {
                let image_path = args
                    .get("image_path")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                    .ok_or_else(|| "Missing required argument `image_path`".to_string())?;
                let x = args
                    .get("x")
                    .and_then(Value::as_i64)
                    .ok_or_else(|| "Missing integer argument `x`".to_string())?
                    as i32;
                let y = args
                    .get("y")
                    .and_then(Value::as_i64)
                    .ok_or_else(|| "Missing integer argument `y`".to_string())?
                    as i32;
                let width = args
                    .get("width")
                    .and_then(Value::as_i64)
                    .ok_or_else(|| "Missing integer argument `width`".to_string())?
                    as i32;
                let height = args
                    .get("height")
                    .and_then(Value::as_i64)
                    .ok_or_else(|| "Missing integer argument `height`".to_string())?
                    as i32;
                let format = args
                    .get("format")
                    .and_then(Value::as_str)
                    .unwrap_or("markdown");
                let explicit_out = args
                    .get("output_dir")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty());

                let temp_out = if explicit_out.is_none() {
                    Some(Self::make_temp_output_dir("crop")?)
                } else {
                    None
                };
                let out_dir = explicit_out
                    .map(ToString::to_string)
                    .unwrap_or_else(|| temp_out.as_ref().unwrap().to_string_lossy().to_string());

                let cfg = Self::build_config_override(args, explicit_out.is_none());
                let client = self.ensure_models()?;
                let res = client.run_crop_ocr_with_options(
                    image_path,
                    x,
                    y,
                    width,
                    height,
                    &out_dir,
                    Some(cfg),
                );
                if let Some(tmp) = temp_out {
                    let _ = fs::remove_dir_all(tmp);
                }
                let done = res?;
                let text = match format {
                    "text" | "plain" => done.plain_text,
                    "both" => format!(
                        "### Plain Text\n{}\n\n### Markdown\n{}",
                        done.plain_text, done.markdown_text
                    ),
                    _ => {
                        if done.markdown_text.is_empty() {
                            done.plain_text
                        } else {
                            done.markdown_text
                        }
                    }
                };
                Ok(text)
            }
            "ocr_screen_capture" => {
                let full_path = capture_fullscreen()?;
                let region_args = (
                    args.get("x").and_then(Value::as_u64),
                    args.get("y").and_then(Value::as_u64),
                    args.get("width").and_then(Value::as_u64),
                    args.get("height").and_then(Value::as_u64),
                );
                let target_path = match region_args {
                    (Some(x), Some(y), Some(w), Some(h)) => {
                        let cropped = crop_captured_image(
                            &full_path,
                            CaptureRect {
                                x: x as u32,
                                y: y as u32,
                                width: w as u32,
                                height: h as u32,
                            },
                        )?;
                        let _ = fs::remove_file(&full_path);
                        cropped
                    }
                    (None, None, None, None) => full_path,
                    _ => {
                        let _ = fs::remove_file(&full_path);
                        return Err(
                            "Provide either all of `x`, `y`, `width`, `height` or none of them."
                                .to_string(),
                        );
                    }
                };
                let format = args
                    .get("format")
                    .and_then(Value::as_str)
                    .unwrap_or("markdown");
                let enable_table = args.get("table_structure").and_then(Value::as_bool);
                let explicit_out = args
                    .get("output_dir")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty());
                let temp_out = if explicit_out.is_none() {
                    Some(Self::make_temp_output_dir("cap")?)
                } else {
                    None
                };
                let out_dir = explicit_out
                    .map(ToString::to_string)
                    .unwrap_or_else(|| temp_out.as_ref().unwrap().to_string_lossy().to_string());

                let client = self.ensure_models()?;
                let res = client.run_capture_ocr(
                    &target_path.to_string_lossy(),
                    &out_dir,
                    enable_table,
                );
                let _ = fs::remove_file(&target_path);
                if let Some(tmp) = temp_out {
                    let _ = fs::remove_dir_all(tmp);
                }
                let done = res?;
                Ok(match format {
                    "text" | "plain" => done.plain_text,
                    "both" => format!(
                        "### Plain Text\n{}\n\n### Markdown\n{}",
                        done.plain_text, done.markdown_text
                    ),
                    _ => {
                        if done.markdown_text.is_empty() {
                            done.plain_text
                        } else {
                            done.markdown_text
                        }
                    }
                })
            }
            "check_updates" => {
                let current_ocr = self
                    .init_info
                    .as_ref()
                    .map(|i| i.app_version.clone())
                    .unwrap_or_else(|| "2.0.0".to_string());
                let res = check_all_updates(&current_ocr);
                let payload = json!({
                    "gui": match res.gui {
                        Ok(g) => json!({
                            "current": MCP_SERVER_VERSION,
                            "latest": g.tag_name,
                            "has_update": g.has_update,
                            "url": g.html_url,
                            "asset_url": g.asset_url,
                        }),
                        Err(e) => json!({ "error": e }),
                    },
                    "upstream_ocr": match res.upstream {
                        Ok(u) => json!({
                            "current": current_ocr,
                            "latest": u.latest_version,
                            "has_update": u.has_update,
                            "url": u.url,
                        }),
                        Err(e) => json!({ "error": e }),
                    }
                });
                serde_json::to_string_pretty(&payload).map_err(|e| e.to_string())
            }
            _ => Err(format!("Unknown tool: {}", name)),
        }
    }

    /// Process a single JSON-RPC request/notification and optionally return a JSON-RPC response.
    pub fn handle_message(&mut self, msg: &Value) -> Option<Value> {
        let id = msg.get("id").cloned();
        let method = msg.get("method").and_then(Value::as_str).unwrap_or("");
        let params = msg.get("params").cloned().unwrap_or_else(|| json!({}));

        // JSON-RPC notifications (no `id`) must not produce responses.
        if id.is_none() {
            return None;
        }
        let req_id = id.unwrap();

        match method {
            "initialize" => {
                let requested = params
                    .get("protocolVersion")
                    .and_then(Value::as_str)
                    .unwrap_or(DEFAULT_PROTOCOL_VERSION);
                let negotiated = if SUPPORTED_PROTOCOL_VERSIONS.contains(&requested) {
                    requested
                } else {
                    DEFAULT_PROTOCOL_VERSION
                };
                Some(json!({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": negotiated,
                        "capabilities": {
                            "tools": { "listChanged": false }
                        },
                        "serverInfo": {
                            "name": MCP_SERVER_NAME,
                            "version": MCP_SERVER_VERSION
                        },
                        "instructions": "Local Japanese/English OCR powered by NDLOCR-Lite (DEIMv2 layout detection, PARSeq text recognition, reading order, and TableCenterNet). Use ocr_image for single images/PDFs, ocr_directory for folders, ocr_crop for regions, and get_ocr_status for diagnostics."
                    }
                }))
            }
            "ping" => Some(json!({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {}
            })),
            "tools/list" => Some(json!({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": Self::tool_definitions()
                }
            })),
            "tools/call" => {
                let tool_name = params.get("name").and_then(Value::as_str).unwrap_or("");
                let tool_args = params
                    .get("arguments")
                    .cloned()
                    .unwrap_or_else(|| json!({}));
                let result = self.call_tool(tool_name, &tool_args);
                Some(json!({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": result
                }))
            }
            _ => Some(json!({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32601,
                    "message": format!("Method not found: {}", method)
                }
            })),
        }
    }

    pub fn shutdown(&mut self) {
        if let Some(client) = self.backend.take() {
            client.shutdown();
        }
    }
}

impl Drop for McpServer {
    fn drop(&mut self) {
        self.shutdown();
    }
}

/// Run the MCP server loop over stdin/stdout (JSON Lines).
pub fn run_mcp_server(cli_args: Vec<String>) -> i32 {
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out = stdout.lock();
    let mut server = McpServer::new(cli_args);

    for line_res in stdin.lock().lines() {
        let Ok(line) = line_res else {
            break;
        };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let response = match serde_json::from_str::<Value>(trimmed) {
            Ok(msg) => server.handle_message(&msg),
            Err(err) => Some(json!({
                "jsonrpc": "2.0",
                "id": Value::Null,
                "error": {
                    "code": -32700,
                    "message": format!("Parse error: {}", err)
                }
            })),
        };
        if let Some(resp) = response {
            if let Ok(serialized) = serde_json::to_string(&resp) {
                if writeln!(out, "{}", serialized).is_err() || out.flush().is_err() {
                    break;
                }
            }
        }
    }

    server.shutdown();
    0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mcp_initialize_ping_and_tools_list_conform_to_protocol() {
        let mut server = McpServer::new(vec![]);

        let init_resp = server
            .handle_message(&json!({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": { "name": "test-client", "version": "1.0" }
                }
            }))
            .expect("initialize returns response");
        assert_eq!(init_resp["id"], 1);
        assert_eq!(init_resp["result"]["protocolVersion"], "2024-11-05");
        assert_eq!(init_resp["result"]["serverInfo"]["name"], MCP_SERVER_NAME);

        // Notification must not produce a response
        assert!(server
            .handle_message(&json!({
                "jsonrpc": "2.0",
                "method": "notifications/initialized"
            }))
            .is_none());

        let ping_resp = server
            .handle_message(&json!({ "jsonrpc": "2.0", "id": 2, "method": "ping" }))
            .expect("ping returns response");
        assert_eq!(ping_resp["result"], json!({}));

        let list_resp = server
            .handle_message(&json!({ "jsonrpc": "2.0", "id": 3, "method": "tools/list" }))
            .expect("tools/list returns response");
        let tools = list_resp["result"]["tools"]
            .as_array()
            .expect("tools is array");
        let names: Vec<&str> = tools
            .iter()
            .filter_map(|t| t.get("name").and_then(Value::as_str))
            .collect();
        assert_eq!(
            names,
            vec![
                "get_ocr_status",
                "get_config",
                "update_config",
                "ocr_image",
                "ocr_pdf",
                "ocr_directory",
                "ocr_crop",
                "ocr_screen_capture",
                "check_updates",
            ]
        );

        let unknown_resp = server
            .handle_message(&json!({ "jsonrpc": "2.0", "id": 4, "method": "unknown/method" }))
            .expect("unknown method returns error");
        assert_eq!(unknown_resp["error"]["code"], -32601);
    }

    #[test]
    fn mcp_tools_call_returns_structured_tool_error_for_missing_args() {
        let mut server = McpServer::new(vec![]);
        for (tool, args, expected) in [
            ("ocr_image", json!({}), "Missing required argument `path`"),
            ("ocr_pdf", json!({}), "Missing required argument `path`"),
            ("ocr_pdf", json!({ "path": "not_a_pdf.png" }), "requires a .pdf file path"),
            ("ocr_directory", json!({ "path": "/tmp" }), "Missing required argument `output_dir`"),
            ("ocr_crop", json!({ "image_path": "a.png", "x": 0 }), "Missing integer argument `y`"),
            ("update_config", json!({}), "Missing required object argument `patch`"),
            ("update_config", json!({ "patch": {} }), "`patch` object must not be empty"),
            ("nonexistent_tool", json!({}), "Unknown tool"),
        ] {
            let resp = server
                .handle_message(&json!({
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": tool,
                        "arguments": args
                    }
                }))
                .expect("tools/call returns response");
            assert_eq!(resp["result"]["isError"], true, "tool={} should error", tool);
            let text = resp["result"]["content"][0]["text"]
                .as_str()
                .unwrap_or_default();
            assert!(
                text.contains(expected),
                "tool={} expected '{}' in '{}'",
                tool,
                expected,
                text
            );
        }
    }

    #[test]
    fn mcp_ephemeral_config_override_disables_disk_exports() {
        let cfg = McpServer::build_config_override(
            &json!({ "character_inclusion": true, "table_structure": false }),
            true,
        );
        assert_eq!(cfg.get("txt").and_then(Value::as_bool), Some(false));
        assert_eq!(cfg.get("pdf").and_then(Value::as_bool), Some(false));
        assert_eq!(
            cfg.get("character_inclusion").and_then(Value::as_bool),
            Some(true)
        );
        assert_eq!(
            cfg.get("table_structure").and_then(Value::as_bool),
            Some(false)
        );
    }

    #[test]
    fn mcp_get_ocr_status_roundtrip_with_local_venv() {
        if venv::resolve_python().is_err() {
            return;
        }
        let mut server = McpServer::new(vec![]);
        let resp = server
            .handle_message(&json!({
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {
                    "name": "get_ocr_status",
                    "arguments": {}
                }
            }))
            .expect("get_ocr_status returns response");
        assert_eq!(resp["result"]["isError"], false);
        let text = resp["result"]["content"][0]["text"]
            .as_str()
            .expect("status text");
        let parsed: Value = serde_json::from_str(text).expect("valid JSON status");
        assert_eq!(parsed["server"], MCP_SERVER_NAME);
        assert!(parsed["ocr_version"].as_str().is_some());
        server.shutdown();
    }
}
