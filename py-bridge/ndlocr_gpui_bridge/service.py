"""Core backend service wrapping unmodified upstream ndlocr-lite modules."""

from __future__ import annotations

import argparse
from collections import Counter
import glob
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from uuid import uuid4

import xml.etree.ElementTree as ET
import yaml

from .document_analyzer import analyze_document, normalize_writing_direction
from .docx_writer import write_docx_document
from .flet_stub import ensure_flet_stub
from .source_metrics import page_text_metrics, table_frames
from .underline import (
    detect_underlines,
    marked_page_xml,
    page_has_underlines,
    to_html_underline,
)
from .header_footer import (
    build_markdown_frontmatter,
    extract_headers_footers,
    wrap_markdown_page_with_regions,
)
from .pdf_layout import build_digital_pdf_layout
from .scan_preprocess import (
    build_scanned_ruled_table_layout,
    filter_background_pattern_lines,
    filter_pseudo_separator_lines,
    prepare_upscaled_for_ocr,
    preprocess_scan_image,
    re_recognize_wide_spaced_lines,
    scale_page_result_coordinates,
)
from .ruby_processor import (
    apply_ruby_to_page_result,
    normalize_ruby_mode,
    unescape_ruby_markdown,
)
from .pdf_pipeline import (
    StreamingPdfOutputWriter,
    analyze_pdf_page,
    build_embedded_text_page_result,
    merge_hybrid_page_result,
    normalize_pdf_mode,
    ocr_lines_to_page_blocks,
    parse_page_selection,
)
from .schema import (
    SUPPORTED_EXTENSIONS,
    SUPPORTED_LOCALES,
    build_settings_schema,
    build_translations,
)


EmitEventFn = Callable[[str, Dict[str, Any]], None]


def _default_data_dir() -> Path:
    env_dir = os.environ.get("NDLOCR_DATA_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "ndlocr-lite"
    if sys.platform == "win32":
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        return root / "ndlocr-lite"
    root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "ndlocr-lite"


def _find_bundled_model_dir(source_dir: Path) -> Path:
    candidates: List[Path] = []
    env_model_dir = os.environ.get("NDLOCR_MODEL_DIR")
    if env_model_dir:
        candidates.append(Path(env_model_dir).expanduser().resolve())
    candidates.extend(
        [
            source_dir / "model",
            Path(sys.prefix).resolve().parent / "models",
            Path(sys.prefix).resolve().parent / "model",
            Path(sys.prefix).resolve().parent.parent / "ndlocr-lite" / "src" / "model",
        ]
    )
    for candidate in candidates:
        if candidate.is_dir() and any(candidate.glob("*.onnx")):
            return candidate
    return source_dir / "model"


class NdlOcrBackendService:
    """Stateful backend orchestrating upstream ndlocr-lite for the GPUI frontend."""

    def __init__(self, emit_event: EmitEventFn) -> None:
        ensure_flet_stub()

        self._emit = emit_event
        self._data_dir = _default_data_dir()
        self._config_path = self._data_dir / "userconf.yaml"
        self._temp_root = Path(tempfile.gettempdir()) / f"ndlocr-lite-gpui-{os.getpid()}"
        self._pdf_tmp_dir = self._temp_root / "pdf_preview"
        self._crop_tmp_dir = self._temp_root / "crop_preview"

        self._runtime_loaded = False
        self._runtime_loaded_on_main_thread: Optional[bool] = None
        self._runtime_lock = threading.Lock()
        self._model_lock = threading.Lock()
        self._cancel_event = threading.Event()

        # Upstream modules loaded lazily or on initialize
        self._ocr: Any = None
        self._np: Any = None
        self._Image: Any = None
        self._pypdfium2: Any = None
        self._convert_tei: Any = None
        self._categories_org_name_index: Any = None
        self._table_feature: Any = None
        self._source_dir: Optional[Path] = None

        # Loaded model sessions
        self._detector: Any = None
        self._recognizer100: Any = None
        self._recognizer30: Any = None
        self._recognizer50: Any = None
        self._table_recognizer: Any = None
        self._models_ready = False
        self._table_ready = False
        self._table_error: Optional[str] = None
        self._model_elapsed: Optional[float] = None

        # Current input state
        self._input_preview_paths: List[str] = []
        self._standalone_image_paths: List[str] = []
        self._pdf_job_paths: List[str] = []
        self._input_source_dir_name: Optional[str] = None
        self._last_document_analysis: Optional[Dict[str, Any]] = None
        self._crop_counter = 0

        # CLI args & config
        self._args: Optional[argparse.Namespace] = None
        self._config: Dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Initialization & configuration
    # ------------------------------------------------------------------

    def _load_lightweight_upstream(self) -> None:
        if self._source_dir is not None:
            return
        import version as upstream_version
        from optional_features import load_optional_features

        self._source_dir = Path(upstream_version.__file__).resolve().parent
        features = load_optional_features()
        self._table_feature = (
            features.table_structure.create_feature()
            if features.table_structure is not None
            else None
        )

    def ensure_runtime_modules_loaded(self) -> None:
        """Load native C/DLL runtime modules (ideally on the main thread).

        On Windows, importing NumPy/OpenBLAS or native DLLs for the first time inside
        a background worker thread while the main thread is blocked on piped stdin can
        deadlock in the Windows DLL loader lock (`DllMain`). Call this on the main
        thread before submitting heavy jobs to a worker pool.
        """
        self._load_runtime_modules()

    def _load_runtime_modules(self) -> None:
        if self._runtime_loaded:
            return
        with self._runtime_lock:
            if self._runtime_loaded:
                return
            if sys.platform == "win32":
                os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
                os.environ.setdefault("OMP_NUM_THREADS", "1")
            import numpy as np_mod
            from PIL import Image as pil_image_mod
            from PIL import ImageFile as pil_image_file_mod
            import ocr as ocr_mod
            import pypdfium2 as pypdfium2_mod
            from tools.ndlkoten2tei import convert_tei as convert_tei_fn
            from ndl_parser import categories_org_name_index as cat_map

            pil_image_file_mod.MAXBLOCK = 1024 * 1024 * 128
            self._np = np_mod
            self._Image = pil_image_mod
            self._ocr = ocr_mod
            self._pypdfium2 = pypdfium2_mod
            self._convert_tei = convert_tei_fn
            self._categories_org_name_index = cat_map
            self._runtime_loaded_on_main_thread = (
                threading.current_thread() is threading.main_thread()
            )
            self._runtime_loaded = True

    def _build_default_config(self) -> Dict[str, Any]:
        try:
            from ndlocr_lite_gui.gui_config import build_default_config

            cfg = dict(build_default_config())
        except Exception:
            cfg = {
                "langcode": "ja",
                "json": True,
                "xml": True,
                "tei": True,
                "txt": True,
                "markdown": False,
                "html": False,
                "pdf": False,
                "pdf_viztxt": False,
                "pdf_merge": True,
                "pdf_page_output": True,
                "pdf_resolution": 300,
                "text_daisy": False,
                "character_inclusion": False,
                "result_markdown_display": False,
                "selected_output_path": None,
                "visualize": True,
            }
        cfg.setdefault("html", False)
        cfg.setdefault("character_inclusion", False)
        cfg.setdefault("pdf_input_mode", "smart")
        # NDLOCR-Lite Alt v0.2.1 defaults: enable merged TXT, Markdown, and Word (.docx)
        # while keeping per-page split output optional (userconf.yaml still overrides these).
        cfg["markdown"] = True
        cfg["docx"] = True
        cfg["pdf_page_output"] = False
        cfg["strip_headers_footers"] = True
        cfg.setdefault("writing_direction", "auto")
        cfg.setdefault("ruby_mode", "ruby")
        cfg.setdefault("preserve_layout", True)
        cfg.setdefault("remove_watermark", False)
        cfg.setdefault("exclude_qr_and_stamps", True)
        cfg.setdefault("auto_deskew", True)
        if self._table_feature is not None:
            cfg.update(self._table_feature.default_config())
        return cfg

    def _load_user_config(self) -> Dict[str, Any]:
        default_cfg = self._build_default_config()
        loaded: Dict[str, Any] = {}
        if self._config_path.is_file():
            try:
                with self._config_path.open("r", encoding="utf-8") as f:
                    raw = yaml.safe_load(f)
                    if isinstance(raw, dict):
                        loaded = raw
            except Exception as exc:
                print(f"[WARN] Failed to load {self._config_path}: {exc}", file=sys.stderr)
        return default_cfg | loaded

    def _save_user_config(self) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        with self._config_path.open("w", encoding="utf-8") as f:
            yaml.dump(self._config, f, default_flow_style=False, allow_unicode=True)

    def _parse_cli_args(self, argv: List[str]) -> argparse.Namespace:
        assert self._source_dir is not None
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--det-weights", type=str, default=None)
        parser.add_argument(
            "--det-classes",
            type=str,
            default=str(self._source_dir / "config" / "ndl.yaml"),
        )
        parser.add_argument("--det-score-threshold", type=float, default=0.2)
        parser.add_argument("--det-conf-threshold", type=float, default=0.2)
        parser.add_argument("--det-iou-threshold", type=float, default=0.2)
        parser.add_argument("--det-overlap-threshold", type=float, default=0.7)
        parser.add_argument("--rec-weights30", type=str, default=None)
        parser.add_argument("--rec-weights50", type=str, default=None)
        parser.add_argument("--rec-weights", type=str, default=None)
        parser.add_argument(
            "--rec-classes",
            type=str,
            default=str(self._source_dir / "config" / "NDLmoji.yaml"),
        )
        parser.add_argument("--device", type=str, choices=["cpu", "cuda"], default="cpu")
        if self._table_feature is not None:
            self._table_feature.add_arguments(parser, self._source_dir)
            parser.set_defaults(table_weights=None)
        args, _ = parser.parse_known_args(argv)
        return args

    def _capabilities_payload(self) -> Dict[str, Any]:
        return {
            "models_ready": self._models_ready,
            "table_structure_available": self._table_feature is not None,
            "table_structure_ready": self._table_ready,
            "crop_ocr": True,
            "capture_ocr": True,
        }

    def initialize(self, cli_args: Optional[List[str]] = None) -> Dict[str, Any]:
        self._load_lightweight_upstream()
        import version as upstream_version

        self._args = self._parse_cli_args(list(cli_args or []))
        self._config = self._load_user_config()
        lang = str(self._config.get("langcode", "ja"))

        return {
            "app_version": str(getattr(upstream_version, "__version__", "2.0.0")),
            "locale": lang,
            "supported_locales": SUPPORTED_LOCALES,
            "supported_extensions": SUPPORTED_EXTENSIONS,
            "capabilities": self._capabilities_payload(),
            "config": dict(self._config),
            "translations": build_translations(lang),
            "settings_schema": build_settings_schema(
                lang,
                has_table_structure_feature=self._table_feature is not None,
            ),
            "config_path": str(self._config_path),
        }

    def set_locale(self, locale: str) -> Dict[str, Any]:
        lang = "en" if str(locale).lower().startswith("en") else "ja"
        self._config["langcode"] = lang
        self._save_user_config()
        return {
            "locale": lang,
            "config": dict(self._config),
            "translations": build_translations(lang),
            "settings_schema": build_settings_schema(
                lang,
                has_table_structure_feature=self._table_feature is not None,
            ),
            "status_message": self._model_ready_status_message(lang),
        }

    def update_config(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        if isinstance(patch, dict):
            if "pdf_resolution" in patch:
                try:
                    patch["pdf_resolution"] = max(72, min(1200, int(patch["pdf_resolution"])))
                except (TypeError, ValueError):
                    patch["pdf_resolution"] = int(self._config.get("pdf_resolution", 300))
            if "pdf_input_mode" in patch:
                patch["pdf_input_mode"] = normalize_pdf_mode(patch["pdf_input_mode"])
            if "writing_direction" in patch:
                patch["writing_direction"] = normalize_writing_direction(patch["writing_direction"])
            if "ruby_mode" in patch:
                patch["ruby_mode"] = normalize_ruby_mode(patch["ruby_mode"])
            self._config.update(patch)
            self._save_user_config()
        return {"config": dict(self._config)}

    # ------------------------------------------------------------------
    # Model loading
    # ------------------------------------------------------------------

    def _model_ready_status_message(self, lang: Optional[str] = None) -> str:
        lang = lang or str(self._config.get("langcode", "ja"))
        if not self._models_ready or self._model_elapsed is None:
            return build_translations(lang)["loading_models"]
        elapsed = self._model_elapsed
        if lang == "ja":
            if self._table_feature is None:
                return f"OCRモデル準備完了 ({elapsed:.1f}秒)"
            if self._table_ready:
                return f"OCR / 表推定モデル準備完了 ({elapsed:.1f}秒)"
            return f"OCRモデル準備完了 / 表推定初期化失敗 ({elapsed:.1f}秒)"
        if self._table_feature is None:
            return f"OCR models ready ({elapsed:.1f} sec)"
        if self._table_ready:
            return f"OCR / TableInfer models ready ({elapsed:.1f} sec)"
        return f"OCR models ready / TableInfer models unavailable ({elapsed:.1f} sec)"

    def load_models(self) -> Dict[str, Any]:
        with self._model_lock:
            self._load_lightweight_upstream()
            if self._args is None:
                self._args = self._parse_cli_args([])

            lang = str(self._config.get("langcode", "ja"))

            def emit_loading(ratio: float, ja_msg: str, en_msg: str) -> None:
                self._emit(
                    "model_loading",
                    {
                        "loading": True,
                        "ratio": max(0.0, min(1.0, float(ratio))),
                        "message": ja_msg if lang == "ja" else en_msg,
                    },
                )

            emit_loading(0.05, "OCRモデルを準備中…", "Preparing OCR models…")

            started = time.perf_counter()
            self._load_runtime_modules()

            assert self._source_dir is not None
            from model_download import MODELS, TABLE_MODEL, get_model_path, model_cache_dir

            bundled_dir = _find_bundled_model_dir(self._source_dir)
            cache_dir = model_cache_dir()

            model_items = list(MODELS.items())
            if self._table_feature is not None:
                model_items.append(("table_weights", TABLE_MODEL))
            total_models = max(len(model_items), 1)

            for idx, (option, (filename, expected_hash)) in enumerate(model_items):
                if getattr(self._args, option, None) is not None:
                    continue
                is_cached = (bundled_dir / filename).is_file() or (cache_dir / filename).is_file()
                ratio = 0.08 + 0.50 * (idx / total_models)
                if is_cached:
                    emit_loading(
                        ratio,
                        f"モデルを確認中 ({idx + 1}/{total_models}): {filename}",
                        f"Checking model ({idx + 1}/{total_models}): {filename}",
                    )
                else:
                    emit_loading(
                        ratio,
                        f"初回モデルをダウンロード中 ({idx + 1}/{total_models}): {filename}",
                        f"Downloading model ({idx + 1}/{total_models}): {filename}",
                    )
                try:
                    resolved_path = str(get_model_path(filename, expected_hash, bundled_dir))
                    setattr(self._args, option, resolved_path)
                except Exception as exc:
                    if option == "table_weights":
                        self._table_error = str(exc)
                        print(
                            f"[WARN] Table model download failed: {exc}",
                            file=sys.stderr,
                        )
                    else:
                        raise

            emit_loading(0.62, "レイアウト認識モデルを読み込み中…", "Loading layout detector…")
            self._detector = self._ocr.get_detector(self._args)

            emit_loading(0.74, "文字認識モデルを読み込み中 (1/3)…", "Loading recognizer (1/3)…")
            self._recognizer100 = self._ocr.get_recognizer(self._args)

            emit_loading(0.82, "文字認識モデルを読み込み中 (2/3)…", "Loading recognizer (2/3)…")
            self._recognizer30 = self._ocr.get_recognizer(
                self._args, weights_path=self._args.rec_weights30
            )

            emit_loading(0.88, "文字認識モデルを読み込み中 (3/3)…", "Loading recognizer (3/3)…")
            self._recognizer50 = self._ocr.get_recognizer(
                self._args, weights_path=self._args.rec_weights50
            )
            self._models_ready = True

            self._table_recognizer = None
            self._table_ready = False
            if self._table_feature is not None and self._table_error is None:
                emit_loading(0.94, "表構造認識モデルを読み込み中…", "Loading table recognizer…")
                try:
                    rec = self._table_feature.create_recognizer(self._args)
                    rec.load()
                    self._table_recognizer = rec
                    self._table_ready = True
                except Exception as exc:
                    self._table_error = str(exc)
                    print(
                        f"[WARN] Table structure initialization failed: {exc}",
                        file=sys.stderr,
                    )

            self._model_elapsed = time.perf_counter() - started
            message = self._model_ready_status_message()
            payload = {
                "loading": False,
                "elapsed": self._model_elapsed,
                "message": message,
                "table_error": self._table_error,
                "capabilities": self._capabilities_payload(),
            }
            self._emit("model_loaded", payload)
            return payload

    # ------------------------------------------------------------------
    # Input preparation (single file / directory + PDF preview render)
    # ------------------------------------------------------------------

    def _clear_pdf_tmp(self) -> None:
        self._pdf_tmp_dir.mkdir(parents=True, exist_ok=True)
        for p in glob.glob(str(self._pdf_tmp_dir / "*.jpg")):
            try:
                os.remove(p)
            except OSError:
                pass

    def _open_pdf_document(self, pdf_path: str):
        # Load via bytes to avoid Windows PDFium C API non-ASCII path issues.
        return self._pypdfium2.PdfDocument(Path(pdf_path).read_bytes())

    def _render_pdf_preview(self, pdf_path: str, filestem: str) -> List[str]:
        self._load_runtime_modules()
        self._pdf_tmp_dir.mkdir(parents=True, exist_ok=True)
        doc = self._open_pdf_document(pdf_path)
        preview_paths: List[str] = []
        try:
            scale = 100 / 72
            for idx in range(len(doc)):
                page = doc[idx]
                try:
                    bitmap = page.render(scale=scale)
                    image = bitmap.to_pil()
                    out_path = str(self._pdf_tmp_dir / f"{filestem}_{idx:05}.jpg")
                    image.convert("RGB").save(out_path)
                    preview_paths.append(out_path)
                finally:
                    page.close()
        finally:
            doc.close()
        return preview_paths

    def prepare_input_file(self, file_path: str) -> Dict[str, Any]:
        target = str(Path(file_path).expanduser().resolve())
        if not os.path.isfile(target):
            raise FileNotFoundError(f"Input file not found: {target}")

        self._input_preview_paths.clear()
        self._standalone_image_paths.clear()
        self._pdf_job_paths.clear()
        self._input_source_dir_name = None
        self._last_document_analysis = None
        self._clear_pdf_tmp()

        lang = str(self._config.get("langcode", "ja"))
        ext = Path(target).suffix.lstrip(".").lower()

        if ext == "pdf":
            self._pdf_job_paths.append(target)
            msg = (
                f"pdfファイルの前処理中…… {target}"
                if lang == "ja"
                else f"preprocessing pdf…… {target}"
            )
            self._emit("status", {"message": msg, "busy": True})
            previews = self._render_pdf_preview(target, Path(target).stem)
            self._input_preview_paths.extend(previews)
            done_msg = (
                "pdfファイルの前処理完了"
                if lang == "ja"
                else "Preprocessing of pdf complete"
            )
        elif ext in SUPPORTED_EXTENSIONS["image"]:
            self._load_runtime_modules()
            self._standalone_image_paths.append(target)
            self._input_preview_paths.append(self._prepare_image_preview_path(target))
            done_msg = ""
        else:
            raise ValueError(f"Unsupported file type: .{ext}")

        self._load_runtime_modules()
        doc_analysis = analyze_document(
            pdf_paths=self._pdf_job_paths,
            image_paths=self._standalone_image_paths,
            preview_paths=self._input_preview_paths,
            open_pdf_fn=self._open_pdf_document,
            pil_image_mod=self._Image,
            np_mod=self._np,
        )
        self._last_document_analysis = doc_analysis

        return {
            "input_path": target,
            "preview_paths": list(self._input_preview_paths),
            "image_count": len(self._standalone_image_paths),
            "pdf_count": len(self._pdf_job_paths),
            "total_preview_pages": len(self._input_preview_paths),
            "message": done_msg,
            "document_analysis": doc_analysis,
        }

    def prepare_input_directory(self, dir_path: str) -> Dict[str, Any]:
        target_dir = str(Path(dir_path).expanduser().resolve())
        if not os.path.isdir(target_dir):
            raise FileNotFoundError(f"Input directory not found: {target_dir}")

        self._input_preview_paths.clear()
        self._standalone_image_paths.clear()
        self._pdf_job_paths.clear()
        self._input_source_dir_name = Path(target_dir).name or None
        self._last_document_analysis = None
        self._clear_pdf_tmp()

        lang = str(self._config.get("langcode", "ja"))
        image_exts = set(SUPPORTED_EXTENSIONS["image"])
        all_files: List[Tuple[str, str]] = []
        pdf_counter: Counter[str] = Counter()

        for root, dirs, files in os.walk(target_dir):
            dirs.sort()
            files.sort()
            for filename in files:
                full_path = os.path.join(root, filename)
                ext = Path(filename).suffix.lstrip(".").lower()
                if ext in image_exts:
                    all_files.append((full_path, "image"))
                elif ext == "pdf":
                    all_files.append((full_path, "pdf"))
                    pdf_counter[filename] += 1

        all_files.sort(key=lambda item: item[0])

        self._load_runtime_modules()
        for full_path, ftype in all_files:
            if ftype == "image":
                self._standalone_image_paths.append(full_path)
                self._input_preview_paths.append(self._prepare_image_preview_path(full_path))
            else:
                self._pdf_job_paths.append(full_path)
                filename = os.path.basename(full_path)
                if pdf_counter[filename] > 1:
                    rel_path = os.path.relpath(full_path, start=target_dir)
                    filestem = os.path.splitext(rel_path)[0].replace(os.sep, "-")
                else:
                    filestem = os.path.splitext(filename)[0]
                msg = (
                    f"pdfファイルの前処理中…… {full_path}"
                    if lang == "ja"
                    else f"preprocessing pdf…… {full_path}"
                )
                self._emit("status", {"message": msg, "busy": True})
                try:
                    previews = self._render_pdf_preview(full_path, filestem)
                    self._input_preview_paths.extend(previews)
                except Exception as exc:
                    print(f"[WARN] Error preprocessing PDF {full_path}: {exc}", file=sys.stderr)

        self._load_runtime_modules()
        doc_analysis = analyze_document(
            pdf_paths=self._pdf_job_paths,
            image_paths=self._standalone_image_paths,
            preview_paths=self._input_preview_paths,
            open_pdf_fn=self._open_pdf_document,
            pil_image_mod=self._Image,
            np_mod=self._np,
        )
        self._last_document_analysis = doc_analysis

        done_msg = "処理完了" if lang == "ja" else "Processing complete"
        return {
            "input_path": target_dir,
            "preview_paths": list(self._input_preview_paths),
            "image_count": len(self._standalone_image_paths),
            "pdf_count": len(self._pdf_job_paths),
            "total_preview_pages": len(self._input_preview_paths),
            "message": done_msg,
            "document_analysis": doc_analysis,
        }

    # ------------------------------------------------------------------
    # Helpers matching upstream GUI output logic
    # ------------------------------------------------------------------

    def _get_text_transform(self, cfg: Optional[Dict[str, Any]] = None):
        target_cfg = cfg if cfg is not None else self._config
        if target_cfg.get("character_inclusion", False):
            from character_inclusion import apply_character_inclusion

            return apply_character_inclusion
        return None

    def _build_result_markdown(self, page_result: Dict[str, Any], table_fragments: List[Dict[str, Any]]) -> str:
        layout_md = page_result.get("layout_markdown")
        if layout_md and not table_fragments:
            return unescape_ruby_markdown(str(layout_md))
        rendered = self._ocr.build_markdown_text_from_xml(
            # Printed underlines (e.g. 抹消下線) are reproduced as <u>…</u>
            marked_page_xml(str(page_result.get("page_xml", ""))),
            table_markdowns=table_fragments,
            markdown_styles=page_result.get("markdown_styles"),
        )
        if rendered or (page_result.get("page_xml") and table_fragments):
            return to_html_underline(unescape_ruby_markdown(rendered))
        return unescape_ruby_markdown(
            str(page_result.get("markdown_text") or page_result.get("text") or "")
        )

    def _build_gui_markdown(self, page_result: Dict[str, Any], page_tables: List[Dict[str, Any]]) -> str:
        fragments = (
            self._table_feature.preview_fragments(page_tables)
            if self._table_feature is not None
            else []
        )
        return self._build_result_markdown(page_result, fragments)

    def _build_output_markdown(self, page_result: Dict[str, Any], page_tables: List[Dict[str, Any]]) -> str:
        fragments = (
            self._table_feature.markdown_fragments(page_tables)
            if self._table_feature is not None
            else []
        )
        return self._build_result_markdown(page_result, fragments)

    def _table_item_to_html(self, item: Dict[str, Any], page_result: Dict[str, Any]) -> Optional[str]:
        if not isinstance(item, dict) or item.get("error"):
            return None
        if item.get("html"):
            return str(item["html"])
        cells = item.get("cells")
        if cells and self._table_feature is not None:
            try:
                return str(
                    self._table_feature.engine.cells_to_html(
                        list(cells),
                        page_result.get("json_lines") or [],
                        table_bbox=item.get("layout_bbox"),
                    )
                )
            except Exception:
                return None
        return None

    def _build_docx_page_payload(
        self,
        label: str,
        page_result: Dict[str, Any],
        page_tables: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Build a page dict for `write_docx_document` with inline rowspan/colspan Word tables."""
        payload = self._build_docx_page_payload_body(label, page_result, page_tables)
        # Reproduce the source page's paper size and writing direction (縦書き)
        payload["page_size_pt"] = page_result.get("page_size_pt")
        payload["vertical"] = self._page_is_vertical(page_result)
        # ...and its typesetting (text area, type size, line pitch), so Word sets the page
        # like the source instead of in fixed 10pt with 1-inch margins
        payload["text_metrics"] = page_text_metrics(
            str(page_result.get("page_xml") or ""),
            page_result.get("page_size_pt"),
            vertical=payload["vertical"],
            frames=table_frames(payload.get("layout_elements")),
        )
        return payload

    def _build_docx_page_payload_body(
        self,
        label: str,
        page_result: Dict[str, Any],
        page_tables: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        valid_tables: List[Tuple[Dict[str, Any], str]] = []
        for item in page_tables or []:
            tbl_html = self._table_item_to_html(item, page_result)
            if tbl_html:
                valid_tables.append((item, tbl_html))

        if valid_tables and self._table_feature is not None and page_result.get("page_xml"):
            fragments = self._table_feature.markdown_fragments([item for item, _ in valid_tables])
            table_tokens: Dict[str, str] = {}
            for fragment, (_, tbl_html) in zip(fragments, valid_tables):
                token = f"NDLOCRDOCXTABLE{uuid4().hex}"
                table_tokens[token] = tbl_html
                fragment["markdown"] = token
            structured_text = self._build_result_markdown(page_result, fragments)
            return {
                "label": label,
                "text": structured_text,
                "table_tokens": table_tokens,
                "markdown_source": True,
            }

        layout_elements = page_result.get("layout_elements")
        if isinstance(layout_elements, list) and layout_elements and not valid_tables:
            return {
                "label": label,
                "text": str(page_result.get("text") or ""),
                "layout_elements": layout_elements,
                "markdown_source": False,
            }

        if page_has_underlines(page_result) and not valid_tables:
            # Rebuild from the line data so printed underlines reach Word
            docx_text = self._build_result_markdown(page_result, [])
            return {"label": label, "text": docx_text, "table_htmls": [], "markdown_source": True}
        docx_text = str(page_result.get("markdown_text") or page_result.get("text") or "")
        return {
            "label": label,
            "text": docx_text,
            "table_htmls": [tbl_html for _, tbl_html in valid_tables],
            "markdown_source": "{" in docx_text and "|" in docx_text,
        }

    def _build_output_html(
        self,
        document_name: str,
        pages: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]],
    ) -> str:
        from html_output import build_html_document

        markdown_pages: List[str] = []
        table_snippets: Dict[str, str] = {}
        for page_result, page_tables in pages:
            fragments = (
                self._table_feature.markdown_fragments(page_tables)
                if self._table_feature is not None
                else []
            )
            for fragment, item in zip(fragments, page_tables or []):
                if item.get("html") and not item.get("error"):
                    token = "NDLOCRTABLE" + uuid4().hex
                    table_snippets[token] = str(item["html"])
                    fragment["markdown"] = token
            markdown_pages.append(self._build_result_markdown(page_result, fragments))
        return build_html_document(document_name, markdown_pages, table_snippets)

    def _create_image_pdf(
        self,
        output_path: str,
        img: Any,
        bboxlistobj: List[Dict[str, Any]],
        viztxtflag: bool,
        resolution: int = 300,
    ) -> None:
        from reportlab.lib.colors import blue
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from reportlab.pdfgen import canvas

        img_h, img_w = img.shape[:2]
        dpi = max(float(resolution), 1.0)
        page_w = img_w * 72.0 / dpi
        page_h = img_h * 72.0 / dpi

        pdfmetrics.registerFont(UnicodeCIDFont("HeiseiMin-W3", isVertical=True))
        pdfmetrics.registerFont(UnicodeCIDFont("HeiseiKakuGo-W5", isVertical=False))

        c = canvas.Canvas(output_path, pagesize=(page_w, page_h))
        pilimg_data = io.BytesIO()
        pilimg = self._Image.fromarray(img)
        if pilimg.mode in ("RGBA", "LA", "P"):
            pilimg = pilimg.convert("RGB")
        try:
            pilimg.save(pilimg_data, format="JPEG")
        except Exception:
            pilimg.save(pilimg_data, format="PNG")
        pilimg_data.seek(0)

        c.drawImage(
            ImageReader(pilimg_data),
            0,
            0,
            width=page_w,
            height=page_h,
            preserveAspectRatio=False,
            mask=None,
        )
        if viztxtflag:
            c.setFillAlpha(1)
            c.setFillColor(blue)
        else:
            c.setFillAlpha(0)

        for bboxobj in bboxlistobj:
            text = bboxobj.get("text", "")
            if not text:
                continue
            bbox = bboxobj["boundingBox"]
            xmin = bbox[0][0]
            ymin = bbox[0][1]
            line_w = bbox[2][0] - bbox[0][0]
            line_h = bbox[1][1] - bbox[0][1]
            line = {
                "x": xmin,
                "y": ymin,
                "width": line_w,
                "height": line_h,
                "text": text,
                "is_vertical": line_h > line_w,
            }
            self._ocr._draw_text_layer_line(
                canvas_obj=c,
                line=line,
                img_width=img_w,
                img_height=img_h,
                page_width=page_w,
                page_height=page_h,
                visible=viztxtflag,
            )
        c.save()

    def _render_pdf_page_array(self, pdf_path: str, page_index: int, scale: float):
        pdf_doc = self._open_pdf_document(pdf_path)
        try:
            page = pdf_doc[page_index]
            try:
                bitmap = page.render(scale=scale)
                return self._np.asarray(bitmap.to_pil().convert("RGB"))
            finally:
                page.close()
        finally:
            pdf_doc.close()

    def _load_upright_pil_image(self, input_path: str):
        """Open an image and apply EXIF orientation (`exif_transpose`) so smartphone/scanner
        photos with rotated EXIF headers are always upright before OCR or cropping."""
        from PIL import ImageOps

        with self._Image.open(input_path) as pil_img:
            transposed = ImageOps.exif_transpose(pil_img)
            return transposed.convert("RGB")

    def _prepare_image_preview_path(self, input_path: str) -> str:
        """Return `input_path` directly unless EXIF orientation requires rotation, in which
        case save an upright preview copy so GPUI preview and Crop&OCR coordinates align."""
        try:
            with self._Image.open(input_path) as pil_img:
                exif = pil_img.getexif()
                orientation = int(exif.get(274, 1)) if exif else 1
                if orientation not in (2, 3, 4, 5, 6, 7, 8):
                    return input_path
                from PIL import ImageOps

                upright = ImageOps.exif_transpose(pil_img).convert("RGB")
                self._pdf_tmp_dir.mkdir(parents=True, exist_ok=True)
                stem = Path(input_path).stem
                out_path = str(self._pdf_tmp_dir / f"exif_{stem}_{uuid4().hex[:8]}.jpg")
                upright.save(out_path, format="JPEG", quality=95)
                return out_path
        except Exception:
            return input_path

    def _load_rgb_image_array(self, input_path: str):
        return self._np.asarray(self._load_upright_pil_image(input_path))

    def _run_ocr_with_postprocessing(
        self,
        img: Any,
        *,
        inputname: str,
        outputpath: str,
        text_transform: Optional[Callable[[str], str]] = None,
        allow_upscale: bool = True,
    ) -> Dict[str, Any]:
        """Run upstream OCR on `img` (auto-upscaling tiny/low-res inputs cleanly with exact
        coordinate restoration) followed by separator / background-pattern hallucination filtering
        and wide/long-line re-recognition."""
        orig_h, orig_w = img.shape[:2]
        if allow_upscale:
            ocr_img, scale = prepare_upscaled_for_ocr(img)
        else:
            ocr_img, scale = img, 1.0

        page_result = self._ocr._run_ocr_on_image_array(
            detector=self._detector,
            recognizer30=self._recognizer30,
            recognizer50=self._recognizer50,
            recognizer100=self._recognizer100,
            inputname=inputname,
            img=ocr_img,
            outputpath=outputpath,
            save_viz=False,
            text_transform=text_transform,
        )
        page_result = filter_pseudo_separator_lines(
            page_result,
            ocr_img,
            markdown_builder=self._ocr.build_markdown_text_from_page,
        )
        page_result = re_recognize_wide_spaced_lines(
            page_result,
            ocr_img,
            recognizer30=self._recognizer30,
            recognizer50=self._recognizer50,
            recognizer100=self._recognizer100,
            text_transform=text_transform,
            markdown_builder=self._ocr.build_markdown_text_from_page,
        )
        # Runs after re-recognition so footer/header lines recovered from orphan DEIMv2 blocks
        # (which may actually be decorative borders) are verified as well.
        page_result = filter_background_pattern_lines(
            page_result,
            ocr_img,
            recognizer30=self._recognizer30,
            recognizer50=self._recognizer50,
            recognizer100=self._recognizer100,
            markdown_builder=self._ocr.build_markdown_text_from_page,
        )
        page_result = detect_underlines(page_result, ocr_img)
        if scale > 1.01:
            page_result = scale_page_result_coordinates(
                page_result,
                orig_w=orig_w,
                orig_h=orig_h,
                scale=scale,
            )
        return page_result

    def _should_run_table_structure(
        self,
        override: Optional[bool] = None,
        cfg: Optional[Dict[str, Any]] = None,
    ) -> bool:
        if self._table_feature is None or not self._table_ready or self._table_recognizer is None:
            return False
        if override is not None:
            return bool(override)
        target_cfg = cfg if cfg is not None else self._config
        return bool(target_cfg.get("table_structure", True))

    # ------------------------------------------------------------------
    # Batch OCR execution & cancellation
    # ------------------------------------------------------------------

    def cancel_ocr(self) -> Dict[str, Any]:
        self._cancel_event.set()
        lang = str(self._config.get("langcode", "ja"))
        msg = build_translations(lang)["main_ocr_cancel_requested"]
        self._emit("status", {"message": msg, "busy": True})
        return {"cancel_requested": True, "message": msg}

    def _ensure_models_for_ocr(self, *, auto_load_models: bool) -> None:
        if self._models_ready:
            return
        if auto_load_models:
            self.load_models()
            return
        raise RuntimeError("OCR models are not ready yet.")

    def _resolve_effective_writing_direction(self, cfg: Dict[str, Any]) -> str:
        explicit = normalize_writing_direction(cfg.get("writing_direction", "auto"))
        if explicit in ("vertical", "horizontal"):
            return explicit
        if isinstance(self._last_document_analysis, dict):
            rec = normalize_writing_direction(
                self._last_document_analysis.get("recommended_writing_direction", "auto")
            )
            if rec in ("vertical", "horizontal"):
                return rec
        return "auto"

    def _apply_writing_direction_to_ocr_page(
        self,
        page_result: Dict[str, Any],
        img: Any,
        effective_direction: str,
        text_transform: Optional[Callable[[str], str]] = None,
    ) -> Dict[str, Any]:
        """Enforce explicit or document-wide vertical/horizontal reading order on an OCR page.

        Leaves upstream ndlocr-lite modules untouched while preventing sparse pages or
        short vertical/horizontal lines from flipping to the wrong direction.
        """
        if effective_direction not in ("vertical", "horizontal"):
            return page_result
        page_xml = str(page_result.get("page_xml") or "")
        if not page_xml:
            return page_result
        try:
            page_elem = ET.fromstring(page_xml)
        except ET.ParseError:
            return page_result

        # Gather direct & nested non-table LINE elements and their parent containers
        parent_map = {child: parent for parent in page_elem.iter() for child in parent}
        table_lines = set()
        for blk in page_elem.findall(".//BLOCK"):
            if (blk.get("TYPE") or "") in ("表組", "表"):
                for ln in blk.findall(".//LINE"):
                    table_lines.add(ln)

        all_lines = list(page_elem.findall(".//LINE"))
        if not all_lines:
            return page_result

        # 1. Optional short-line PARSeq orientation correction for ambiguous near-square boxes
        if img is not None and self._recognizer30 is not None:
            img_h, img_w = img.shape[:2]
            for ln in all_lines:
                if ln in table_lines:
                    continue
                if (ln.get("TYPE") or "本文") not in ("本文", "タイトル本文"):
                    continue
                try:
                    x = max(0, int(ln.get("X", "0")))
                    y = max(0, int(ln.get("Y", "0")))
                    w = int(ln.get("WIDTH", "0"))
                    h = int(ln.get("HEIGHT", "0"))
                except ValueError:
                    continue
                if w <= 2 or h <= 2 or x + w > img_w or y + h > img_h:
                    continue
                crop = img[y : y + h, x : x + w]
                if crop.size == 0:
                    continue
                if effective_direction == "vertical" and h <= w * 0.8 and h >= w * 0.45:
                    # Pad top & bottom so upstream PARSEQ.preprocess (h > w * 0.8) rotates 90 CCW
                    target_h = int(w * 0.96) + 4
                    pad_total = max(0, target_h - h)
                    pad_top = pad_total // 2
                    pad_bot = pad_total - pad_top
                    bg = int(self._np.percentile(crop, 90))
                    padded = self._np.pad(
                        crop,
                        ((pad_top, pad_bot), (0, 0), (0, 0)),
                        mode="constant",
                        constant_values=bg,
                    )
                    re_txt = str(self._recognizer30.read(padded) or "").strip()
                    if re_txt:
                        if text_transform is not None:
                            re_txt = text_transform(re_txt)
                        ln.set("STRING", re_txt)
                elif effective_direction == "horizontal" and h > w * 0.8 and w >= h * 0.45:
                    # Pad left & right so upstream PARSEQ.preprocess does NOT rotate 90 CCW
                    target_w = int(h * 1.45) + 4
                    pad_total = max(0, target_w - w)
                    pad_left = pad_total // 2
                    pad_right = pad_total - pad_left
                    bg = int(self._np.percentile(crop, 90))
                    padded = self._np.pad(
                        crop,
                        ((0, 0), (pad_left, pad_right), (0, 0)),
                        mode="constant",
                        constant_values=bg,
                    )
                    re_txt = str(self._recognizer30.read(padded) or "").strip()
                    if re_txt:
                        if text_transform is not None:
                            re_txt = text_transform(re_txt)
                        ln.set("STRING", re_txt)

        # 2. Enforce document-wide reading order on non-table LINEs
        sortable: List[Tuple[ET.Element, float, float, float, float]] = []
        for ln in all_lines:
            try:
                x = float(ln.get("X", "0"))
                y = float(ln.get("Y", "0"))
                w = max(1.0, float(ln.get("WIDTH", "1")))
                h = max(1.0, float(ln.get("HEIGHT", "1")))
            except ValueError:
                x, y, w, h = 0.0, 0.0, 1.0, 1.0
            sortable.append((ln, x, y, w, h))

        if effective_direction == "vertical":
            widths = sorted(item[3] for item in sortable)
            med_w = widths[len(widths) // 2] if widths else 20.0
            col_tol = max(6.0, med_w * 0.55)
            by_x_desc = sorted(sortable, key=lambda it: (-(it[1] + it[3] * 0.5), it[2]))
            columns: List[Tuple[float, List[Tuple[ET.Element, float, float, float, float]]]] = []
            for item in by_x_desc:
                cx = item[1] + item[3] * 0.5
                placed = False
                for idx, (col_cx, col_items) in enumerate(columns):
                    if abs(cx - col_cx) <= col_tol:
                        col_items.append(item)
                        new_cx = sum(it[1] + it[3] * 0.5 for it in col_items) / len(col_items)
                        columns[idx] = (new_cx, col_items)
                        placed = True
                        break
                if not placed:
                    columns.append((cx, [item]))
            columns.sort(key=lambda c: -c[0])
            ordered_lines: List[ET.Element] = []
            for _cx, col_items in columns:
                col_items.sort(key=lambda it: it[2])
                ordered_lines.extend(it[0] for it in col_items)
        else:
            heights = sorted(item[4] for item in sortable)
            med_h = heights[len(heights) // 2] if heights else 20.0
            row_tol = max(6.0, med_h * 0.45)
            by_y_asc = sorted(sortable, key=lambda it: (it[2], it[1]))
            rows: List[List[Tuple[ET.Element, float, float, float, float]]] = []
            for item in by_y_asc:
                if rows and abs(item[2] - rows[-1][0][2]) <= row_tol:
                    rows[-1].append(item)
                else:
                    rows.append([item])
            ordered_lines = []
            for row in rows:
                row.sort(key=lambda it: it[1])
                ordered_lines.extend(it[0] for it in row)

        # Update ORDER attributes and detach/reattach non-table LINE elements in sorted order
        order_index = {ln: idx for idx, ln in enumerate(ordered_lines)}
        for ln, idx in order_index.items():
            ln.set("ORDER", str(idx))

        # Reorder children inside each TEXTBLOCK and at PAGE root while preserving BLOCK/table elements
        for tb in list(page_elem.findall(".//TEXTBLOCK")):
            tb_lines = [ch for ch in list(tb) if ch.tag == "LINE"]
            tb_other = [ch for ch in list(tb) if ch.tag != "LINE"]
            tb_lines.sort(key=lambda el: order_index.get(el, 10**9))
            tb[:] = tb_lines + tb_other

        def _child_sort_key(el: ET.Element) -> int:
            if el.tag == "LINE":
                return order_index.get(el, 10**9)
            desc = [order_index[l] for l in el.findall(".//LINE") if l in order_index]
            return min(desc) if desc else 10**9

        top_children = list(page_elem)
        top_children.sort(key=_child_sort_key)
        page_elem[:] = top_children

        # Rebuild synchronized plain text, json_lines, text_layer_lines, and markdown_text
        final_lines = list(page_elem.findall(".//LINE"))
        new_texts: List[str] = []
        new_json_lines: List[Dict[str, Any]] = []
        new_text_layer: List[Dict[str, Any]] = []
        for idx, ln in enumerate(final_lines):
            txt = ln.get("STRING") or ""
            new_texts.append(txt)
            x = int(ln.get("X", "0"))
            y = int(ln.get("Y", "0"))
            w = int(ln.get("WIDTH", "1"))
            h = int(ln.get("HEIGHT", "1"))
            is_vert = (h > w) if effective_direction == "auto" else (effective_direction == "vertical")
            try:
                conf = float(ln.get("CONF", "0.0"))
            except ValueError:
                conf = 0.0
            new_json_lines.append(
                {
                    "boundingBox": [[x, y], [x, y + h], [x + w, y], [x + w, y + h]],
                    "id": idx,
                    "isVertical": "true" if is_vert else "false",
                    "text": txt,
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
                    "text": txt,
                    "is_vertical": is_vert,
                }
            )

        updated = dict(page_result)
        updated["page_xml"] = ET.tostring(page_elem, encoding="unicode")
        updated["text"] = "\n".join(new_texts)
        updated["json_lines"] = new_json_lines
        updated["text_layer_lines"] = new_text_layer
        try:
            updated["markdown_text"] = unescape_ruby_markdown(
                self._ocr.build_markdown_text_from_page(
                    page_elem,
                    markdown_styles=updated.get("markdown_styles"),
                )
            )
        except Exception:
            updated["markdown_text"] = updated["text"]
        return updated

    @staticmethod
    def _pdf_page_size_pt(pdf_doc: Any, page_index: int) -> Optional[Tuple[float, float]]:
        """Printed paper size of a PDF page in points (rotation applied)."""
        try:
            page = pdf_doc[page_index]
            try:
                w, h = page.get_size()
            finally:
                page.close()
            return (float(w), float(h)) if w > 0 and h > 0 else None
        except Exception:
            return None

    @staticmethod
    def _image_page_size_pt(path: str, width_px: int, height_px: int) -> Optional[Tuple[float, float]]:
        """Paper size of a scanned/photographed page: from the image's DPI when recorded,
        otherwise the standard paper size it matches at a common scan resolution."""
        if width_px <= 0 or height_px <= 0:
            return None
        dpi = None
        try:
            from PIL import Image as _PILImage

            with _PILImage.open(path) as im:
                raw = im.info.get("dpi")
            if raw:
                dx = float(raw[0] if isinstance(raw, (tuple, list)) else raw)
                if 50.0 <= dx <= 2400.0:
                    dpi = dx
        except Exception:
            dpi = None
        if dpi:
            return (width_px * 72.0 / dpi, height_px * 72.0 / dpi)
        papers_mm = [(297, 420), (210, 297), (148, 210), (257, 364), (182, 257), (216, 279), (216, 356)]
        short_px, long_px = sorted((width_px, height_px))
        for guess in (300.0, 200.0, 400.0, 150.0, 600.0):
            s_mm, l_mm = short_px * 25.4 / guess, long_px * 25.4 / guess
            for ps, pl in papers_mm:
                if abs(s_mm - ps) <= ps * 0.04 and abs(l_mm - pl) <= pl * 0.04:
                    return (width_px * 72.0 / guess, height_px * 72.0 / guess)
        return None  # unknown: the Word writer falls back to A4

    @staticmethod
    def _page_is_vertical(page_result: Dict[str, Any]) -> bool:
        """縦書き page: most characters sit in vertical (taller than wide) text lines."""
        page_xml = str(page_result.get("page_xml") or "")
        if not page_xml:
            return False
        try:
            root = ET.fromstring(page_xml)
        except ET.ParseError:
            return False
        vert = horiz = 0
        for el in root.iter("LINE"):
            n = len(str(el.get("STRING") or "").strip())
            try:
                w, h = float(el.get("WIDTH") or 0), float(el.get("HEIGHT") or 0)
            except ValueError:
                continue
            if n <= 1 or w <= 0 or h <= 0:
                continue
            if h > w * 1.2:
                vert += n
            else:
                horiz += n
        return vert > horiz and vert >= 10

    def _render_pdf_page_from_doc(self, pdf_doc: Any, page_index: int, scale: float):
        page = pdf_doc[page_index]
        try:
            bitmap = page.render(scale=scale)
            pil_img = bitmap.to_pil().convert("RGB")
            return self._np.array(pil_img)
        finally:
            page.close()

    def run_ocr(
        self,
        output_dir: Optional[str] = None,
        config_override: Optional[Dict[str, Any]] = None,
        pages: Optional[str] = None,
        auto_load_models: bool = False,
    ) -> Dict[str, Any]:
        cfg = dict(self._config)
        if isinstance(config_override, dict):
            cfg.update(config_override)
        pdf_mode = normalize_pdf_mode(
            cfg.get("pdf_mode") or cfg.get("pdf_input_mode", "smart")
        )

        # Preserve strict error when models are not ready and no auto-loading / text-only PDF job applies.
        can_run_without_models = bool(self._pdf_job_paths) and not self._standalone_image_paths and (
            auto_load_models or pdf_mode == "text_only"
        )
        if not self._models_ready and not can_run_without_models:
            raise RuntimeError("OCR models are not ready yet.")

        outputpath = output_dir or cfg.get("selected_output_path")
        if not outputpath:
            raise ValueError("Output directory is not selected.")
        os.makedirs(outputpath, exist_ok=True)

        self._cancel_event.clear()
        self._load_runtime_modules()
        from pdf_output_utils import should_output_pdf_pages_separately, write_pdf_page_outputs

        all_start = time.time()
        all_json_list: List[Dict[str, Any]] = []
        tei_json_list: List[Dict[str, Any]] = []
        pdf_out_paths: List[str] = []
        preview_results: List[Dict[str, Any]] = []
        pdf_strategy_totals: Dict[str, int] = {
            "embedded_text": 0,
            "hybrid": 0,
            "full_ocr": 0,
        }

        pdf_page_plans: List[Tuple[str, List[int]]] = []
        total_pages = len(self._standalone_image_paths)
        for pdf_path in self._pdf_job_paths:
            doc_tmp = self._open_pdf_document(pdf_path)
            try:
                page_count = len(doc_tmp)
            finally:
                doc_tmp.close()
            selected_indices = parse_page_selection(pages, page_count)
            pdf_page_plans.append((pdf_path, selected_indices))
            total_pages += len(selected_indices)

        if total_pages == 0:
            raise ValueError("No input images or PDFs selected.")

        # Automatically organize multi-page outputs into:
        #   <output_dir>/<original_name>/        -> final merged outputs (.docx, .md, .txt, _text.pdf, etc.)
        #   <output_dir>/<original_name>/pages/  -> per-page intermediate outputs, viz images, JSON/XML/TEI
        # Single-page inputs keep the original flat layout directly in <output_dir>/.
        details_dir = outputpath
        if total_pages > 1:
            subfolder_name: Optional[str] = None
            if len(pdf_page_plans) == 1 and not self._standalone_image_paths:
                subfolder_name = Path(pdf_page_plans[0][0]).stem
            elif self._input_source_dir_name:
                subfolder_name = self._input_source_dir_name
            elif len(pdf_page_plans) > 0:
                subfolder_name = Path(pdf_page_plans[0][0]).stem
            if subfolder_name:
                outputpath = os.path.join(outputpath, subfolder_name)
                os.makedirs(outputpath, exist_ok=True)
                details_dir = os.path.join(outputpath, "pages")
                os.makedirs(details_dir, exist_ok=True)

        completed = 0
        cancelled = False
        lang = str(cfg.get("langcode", "ja"))
        render_dpi = max(float(cfg.get("pdf_resolution", 300)), 1.0)
        render_scale = render_dpi / 72.0
        table_crop_padding = getattr(self._args, "table_crop_padding", 8)
        text_transform = self._get_text_transform(cfg)
        effective_direction = self._resolve_effective_writing_direction(cfg)
        ruby_mode = normalize_ruby_mode(cfg.get("ruby_mode", "ruby"))

        # 1. Process PDF documents sequentially from page 1 -> end using streaming temp files
        for pdf_path, selected_indices in pdf_page_plans:
            pdf_path_obj = Path(pdf_path)
            output_stem = pdf_path_obj.stem
            pdf_doc = self._open_pdf_document(str(pdf_path_obj))
            stream_writer = StreamingPdfOutputWriter(
                outputpath,
                output_stem,
                staging_parent=details_dir,
            )
            page_results: List[Dict[str, Any]] = []
            html_pages: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]] = []
            pdf_completed = True

            try:
                doc_page_count = len(pdf_doc)
                plan_len = len(selected_indices)
                separate_pages = should_output_pdf_pages_separately(
                    plan_len, cfg.get("pdf_page_output", True)
                )
                for plan_pos, page_index in enumerate(selected_indices):
                    if self._cancel_event.is_set():
                        pdf_completed = False
                        cancelled = True
                        break
                    page_name = f"{output_stem}_{page_index + 1:05}.png"
                    self._emit(
                        "ocr_progress",
                        {
                            "completed": completed,
                            "total": total_pages,
                            "ratio": completed / max(total_pages, 1),
                            "message": f"{pdf_path_obj.name} page {page_index + 1}/{doc_page_count}",
                        },
                    )

                    page_obj = pdf_doc[page_index]
                    layout_info = None
                    try:
                        analysis = analyze_pdf_page(
                            page_obj, page_index, pdf_mode=pdf_mode
                        )
                        if (
                            cfg.get("preserve_layout", True)
                            and analysis.strategy in ("embedded_text", "hybrid")
                        ):
                            try:
                                layout_info = build_digital_pdf_layout(
                                    page_obj,
                                    analysis,
                                    writing_direction=effective_direction,
                                )
                            except Exception:
                                layout_info = None
                    finally:
                        page_obj.close()

                    page_tables: List[Dict[str, Any]] = []
                    rendered_img = None

                    if analysis.strategy == "embedded_text":
                        page_result = build_embedded_text_page_result(
                            analysis,
                            page_name=page_name,
                            render_scale=render_scale,
                            text_transform=text_transform,
                            writing_direction=effective_direction,
                        )
                        page_result = apply_ruby_to_page_result(
                            page_result,
                            ruby_mode=ruby_mode,
                            writing_direction=effective_direction,
                            text_transform=text_transform,
                        )
                        if layout_info is not None:
                            page_result["layout_elements"] = layout_info["elements"]
                            page_result["layout_markdown"] = layout_info["markdown"]
                            page_result["markdown_text"] = layout_info["markdown"]
                            page_result["markdown"] = layout_info["markdown"]
                            if layout_info.get("plain_text"):
                                page_result["text"] = layout_info["plain_text"]
                    elif analysis.strategy == "hybrid":
                        self._ensure_models_for_ocr(auto_load_models=auto_load_models)
                        rendered_img = self._render_pdf_page_from_doc(
                            pdf_doc, page_index, render_scale
                        )
                        img_h, img_w = rendered_img.shape[:2]
                        scale_x = (
                            float(img_w) / float(analysis.page_width_pt)
                            if analysis.page_width_pt > 0
                            else render_scale
                        )
                        scale_y = (
                            float(img_h) / float(analysis.page_height_pt)
                            if analysis.page_height_pt > 0
                            else render_scale
                        )
                        ocr_blocks = []
                        pad_px = 6
                        for reg_idx, reg in enumerate(analysis.candidate_image_regions):
                            px0 = max(0, int(round(reg.x0 * scale_x)) - pad_px)
                            py0 = max(0, int(round(reg.y0 * scale_y)) - pad_px)
                            px1 = min(img_w, int(round(reg.x1 * scale_x)) + pad_px)
                            py1 = min(img_h, int(round(reg.y1 * scale_y)) + pad_px)
                            if (px1 - px0) < 12 or (py1 - py0) < 12:
                                continue
                            crop_arr = self._np.ascontiguousarray(rendered_img[py0:py1, px0:px1])
                            crop_arr = preprocess_scan_image(
                                crop_arr,
                                remove_watermark=bool(cfg.get("remove_watermark", False)),
                                exclude_qr_and_stamps=bool(cfg.get("exclude_qr_and_stamps", True)),
                                auto_deskew=bool(cfg.get("auto_deskew", True)),
                            )
                            crop_name = f"{output_stem}_{page_index + 1:05}_img{reg_idx + 1:02}.png"
                            crop_res = self._run_ocr_with_postprocessing(
                                crop_arr,
                                inputname=crop_name,
                                outputpath=outputpath,
                                text_transform=text_transform,
                            )
                            if self._should_run_table_structure(cfg=cfg):
                                crop_res, crop_tables = self._table_feature.infer(
                                    crop_arr,
                                    crop_res,
                                    self._table_recognizer,
                                    table_crop_padding,
                                )
                                for item in crop_tables:
                                    item["page_index"] = page_index
                                if crop_tables:
                                    page_tables.extend(crop_tables)
                            ocr_blocks.extend(
                                ocr_lines_to_page_blocks(
                                    crop_res.get("json_lines") or [],
                                    offset_x=px0,
                                    offset_y=py0,
                                )
                            )
                        if page_tables:
                            self._table_feature.write_html_files(
                                pdf_path_obj.name, page_tables, details_dir, output_stem
                            )
                        page_result = merge_hybrid_page_result(
                            analysis,
                            page_name=page_name,
                            img_width=img_w,
                            img_height=img_h,
                            render_scale=render_scale,
                            ocr_blocks=ocr_blocks,
                            ocr_image_count=len(analysis.candidate_image_regions),
                            text_transform=text_transform,
                            writing_direction=effective_direction,
                        )
                        page_result = apply_ruby_to_page_result(
                            page_result,
                            ruby_mode=ruby_mode,
                            writing_direction=effective_direction,
                            img=rendered_img,
                            recognizer=self._recognizer30,
                            np_mod=self._np,
                            text_transform=text_transform,
                        )
                        if layout_info is not None:
                            hyb_elems = list(layout_info["elements"])
                            hyb_md = str(layout_info["markdown"])
                            # Append any newly OCR'd image-region lines (e.g. DocuSign seal text)
                            extra_ocr = [
                                str(ln.get("text") or "").strip()
                                for ln in (page_result.get("json_lines") or [])
                                if ln.get("source") == "ocr" and str(ln.get("text") or "").strip()
                            ]
                            if extra_ocr:
                                for ex in extra_ocr:
                                    hyb_elems.append(
                                        {
                                            "type": "paragraph",
                                            "text": ex,
                                            "align": "left",
                                            "heading_level": 0,
                                        }
                                    )
                                hyb_md = (hyb_md + "\n\n" + "\n".join(extra_ocr)).strip()
                            page_result["layout_elements"] = hyb_elems
                            page_result["layout_markdown"] = hyb_md
                            page_result["markdown_text"] = hyb_md
                            page_result["markdown"] = hyb_md
                    else:
                        self._ensure_models_for_ocr(auto_load_models=auto_load_models)
                        rendered_img = self._render_pdf_page_from_doc(
                            pdf_doc, page_index, render_scale
                        )
                        rendered_img = preprocess_scan_image(
                            rendered_img,
                            remove_watermark=bool(cfg.get("remove_watermark", False)),
                            exclude_qr_and_stamps=bool(cfg.get("exclude_qr_and_stamps", True)),
                            auto_deskew=bool(cfg.get("auto_deskew", True)),
                        )
                        page_result = self._run_ocr_with_postprocessing(
                            rendered_img,
                            inputname=page_name,
                            outputpath=outputpath,
                            text_transform=text_transform,
                        )
                        page_result = self._apply_writing_direction_to_ocr_page(
                            page_result,
                            rendered_img,
                            effective_direction,
                            text_transform=text_transform,
                        )
                        page_result = apply_ruby_to_page_result(
                            page_result,
                            ruby_mode=ruby_mode,
                            writing_direction=effective_direction,
                            img=rendered_img,
                            recognizer=self._recognizer30,
                            np_mod=self._np,
                            text_transform=text_transform,
                            markdown_builder=self._ocr.build_markdown_text_from_page,
                        )
                        page_result["strategy"] = "full_ocr"
                        page_result["embedded_char_count"] = analysis.embedded_char_count
                        page_result["ocr_image_count"] = analysis.total_image_count
                        ruled_table_hit = False
                        if cfg.get("table_structure", True):
                            ruled_res = build_scanned_ruled_table_layout(
                                rendered_img,
                                page_result,
                                recognizer30=self._recognizer30,
                                recognizer50=self._recognizer50,
                                recognizer100=self._recognizer100,
                                text_transform=text_transform,
                            )
                            if ruled_res is not None:
                                r_elems, r_md, r_plain, _r_cnt = ruled_res
                                page_result["layout_elements"] = r_elems
                                page_result["layout_markdown"] = r_md
                                page_result["markdown_text"] = r_md
                                page_result["markdown"] = r_md
                                if r_plain:
                                    page_result["text"] = r_plain
                                ruled_table_hit = True
                        if not ruled_table_hit and self._should_run_table_structure(cfg=cfg):
                            page_result, page_tables = self._table_feature.infer(
                                rendered_img,
                                page_result,
                                self._table_recognizer,
                                table_crop_padding,
                            )
                            for item in page_tables:
                                item["page_index"] = page_index
                            self._table_feature.write_html_files(
                                pdf_path_obj.name, page_tables, details_dir, output_stem
                            )

                    strategy = str(page_result.get("strategy", "full_ocr"))
                    pdf_strategy_totals[strategy] = pdf_strategy_totals.get(strategy, 0) + 1
                    # The printed paper size, reproduced as this page's Word section
                    page_result["page_size_pt"] = self._pdf_page_size_pt(pdf_doc, page_index)

                    page_results.append(page_result)
                    page_info = {
                        "page_index": page_index,
                        "img_width": page_result["img_width"],
                        "img_height": page_result["img_height"],
                        "img_name": page_result["img_name"],
                        "strategy": strategy,
                    }
                    page_md = self._build_gui_markdown(page_result, page_tables)
                    output_md = self._build_output_markdown(page_result, page_tables)
                    html_pages.append((page_result, page_tables))

                    # Sequentially append each completed page to temporary files on disk
                    stream_writer.append_page(
                        page_index=page_index,
                        text=page_result["text"],
                        markdown=output_md,
                        page_xml=page_result["page_xml"],
                        json_lines=page_result["json_lines"],
                        page_info=page_info,
                        strategy=strategy,
                    )

                    if cfg.get("html", False) and separate_pages:
                        Path(details_dir, f"{output_stem}_{page_index + 1:05}.html").write_text(
                            self._build_output_html(page_name, [(page_result, page_tables)]),
                            encoding="utf-8",
                        )

                    page_json_obj = write_pdf_page_outputs(
                        details_dir,
                        output_stem,
                        page_index,
                        page_result,
                        source_path=str(pdf_path_obj),
                        write_json=separate_pages and bool(cfg.get("json", True)),
                        write_xml=separate_pages and bool(cfg.get("xml", True)),
                        write_txt=separate_pages and bool(cfg.get("txt", True)),
                        write_tei=separate_pages and bool(cfg.get("tei", True)),
                        convert_tei_func=self._convert_tei if cfg.get("tei", True) else None,
                        include_xml_in_json=True,
                        source_dpi=render_dpi,
                    )
                    all_json_list.append(page_json_obj)
                    if not separate_pages:
                        tei_json_list.append(page_json_obj)

                    preview_img_path = (
                        self._input_preview_paths[completed]
                        if completed < len(self._input_preview_paths)
                        else ""
                    )
                    if cfg.get("visualize", True) and rendered_img is not None and self._detector is not None:
                        viz_path = os.path.join(details_dir, f"viz_{page_name}")
                        self._detector.drawxml_detections(
                            npimg=rendered_img,
                            xmlstr="<OCRDATASET>\n" + page_result["page_xml"] + "\n</OCRDATASET>",
                            categories=self._categories_org_name_index,
                            outputimgpath=viz_path,
                        )
                        if os.path.exists(viz_path):
                            preview_img_path = viz_path

                    item_preview = {
                        "index": completed,
                        "display_name": os.path.basename(preview_img_path) if preview_img_path else page_name,
                        "image_path": preview_img_path,
                        "plain_text": page_result["text"],
                        "markdown_text": page_md,
                        "strategy": strategy,
                    }
                    preview_results.append(item_preview)
                    completed += 1
                    strategy_tag = {
                        "embedded_text": "テキスト抽出" if lang == "ja" else "text",
                        "hybrid": "ハイブリッド" if lang == "ja" else "hybrid",
                        "full_ocr": "OCR",
                    }.get(strategy, strategy)
                    self._emit(
                        "ocr_progress",
                        {
                            "completed": completed,
                            "total": total_pages,
                            "ratio": completed / max(total_pages, 1),
                            "message": f"{pdf_path_obj.name} page {page_index + 1}/{doc_page_count} [{strategy_tag}]",
                            "page_result": item_preview,
                        },
                    )
            except Exception:
                stream_writer.cleanup()
                raise
            finally:
                pdf_doc.close()

            if not pdf_completed:
                stream_writer.cleanup()
                break

            # Atomically finalize combined outputs from sequential temporary files.
            # Merged .txt / .md / .docx live in `outputpath`; JSON / XML / per-page details live in `details_dir`.
            stream_writer.finalize(
                write_txt=bool(cfg.get("txt", True)),
                write_markdown=bool(cfg.get("markdown", False)),
                write_xml=bool(cfg.get("xml", True)) and not separate_pages,
                write_json=bool(cfg.get("json", True)) and not separate_pages,
                pdf_path=str(pdf_path_obj),
                render_dpi=render_dpi,
                details_dir=details_dir,
            )

            strip_hf = bool(cfg.get("strip_headers_footers", True))
            hf_info = extract_headers_footers(page_results) if strip_hf else None
            effective_pdf_pages = (
                hf_info.cleaned_page_results if hf_info is not None else page_results
            )

            if hf_info is not None and hf_info.removed_line_count > 0:
                if cfg.get("txt", True):
                    Path(outputpath, f"{output_stem}.txt").write_text(
                        "\n\n".join(str(p.get("text") or "") for p in effective_pdf_pages),
                        encoding="utf-8",
                    )
                if cfg.get("markdown", False):
                    fm = build_markdown_frontmatter(
                        header_text=hf_info.header_text,
                        footer_text=hf_info.footer_text,
                        has_page_numbers=hf_info.has_page_numbers,
                    )
                    cleaned_mds: List[str] = []
                    for p_idx, (c_res, (_, p_tables)) in enumerate(
                        zip(effective_pdf_pages, html_pages)
                    ):
                        md_body = wrap_markdown_page_with_regions(
                            self._build_output_markdown(c_res, p_tables),
                            hf_info.page_regions[p_idx]
                            if p_idx < len(hf_info.page_regions)
                            else None,
                        )
                        if p_idx > 0:
                            orig_p = (
                                selected_indices[p_idx] + 1
                                if p_idx < len(selected_indices)
                                else p_idx + 1
                            )
                            cleaned_mds.append(f"---\n<!-- page: {orig_p} -->\n\n{md_body}")
                        else:
                            cleaned_mds.append(md_body)
                    Path(outputpath, f"{output_stem}.md").write_text(
                        fm + "\n\n".join(cleaned_mds),
                        encoding="utf-8",
                    )

            if cfg.get("docx", False):
                docx_pages: List[Dict[str, Any]] = []
                for p_idx, (c_res, (_, p_tables)) in enumerate(
                    zip(effective_pdf_pages, html_pages)
                ):
                    orig_page_num = (
                        selected_indices[p_idx] + 1
                        if p_idx < len(selected_indices)
                        else p_idx + 1
                    )
                    docx_pages.append(
                        self._build_docx_page_payload(
                            f"{pdf_path_obj.name} — Page {orig_page_num}",
                            c_res,
                            p_tables,
                        )
                    )
                write_docx_document(
                    Path(outputpath, f"{output_stem}.docx"),
                    docx_pages,
                    header_text=hf_info.header_text if hf_info is not None else "",
                    footer_text=hf_info.footer_text if hf_info is not None else "",
                    # Each source page's own header/footer/page number, reproduced in its own
                    # Word section at the printed position. Word's PAGE/NUMPAGES field is never
                    # used: it would print numbers that the source pages do not contain.
                    page_regions=hf_info.page_regions if hf_info is not None else None,
                    include_page_numbers=False,
                    # No synthetic "file — Page N" headings in the body either.
                    include_page_headers=False,
                    page_number_position=(
                        hf_info.page_number_position if hf_info is not None else "footer"
                    ),
                )

            if cfg.get("html", False) and not separate_pages:
                Path(outputpath, f"{output_stem}.html").write_text(
                    self._build_output_html(pdf_path_obj.name, html_pages), encoding="utf-8"
                )
            if cfg.get("pdf", False):
                out_pdf = os.path.join(outputpath, f"{output_stem}_text.pdf")
                if len(selected_indices) == doc_page_count:
                    self._ocr.embed_text_layer_pdf(
                        input_pdf=str(pdf_path_obj),
                        output_pdf=out_pdf,
                        page_results=page_results,
                        visible_text=bool(cfg.get("pdf_viztxt", False)),
                    )
                else:
                    from pypdf import PdfReader, PdfWriter

                    subset_src = os.path.join(
                        outputpath, f".ndlocr_subset_{output_stem}_{os.getpid()}.pdf"
                    )
                    try:
                        reader = PdfReader(str(pdf_path_obj))
                        sub_writer = PdfWriter()
                        for idx in selected_indices:
                            sub_writer.add_page(reader.pages[idx])
                        with open(subset_src, "wb") as sf:
                            sub_writer.write(sf)
                        self._ocr.embed_text_layer_pdf(
                            input_pdf=subset_src,
                            output_pdf=out_pdf,
                            page_results=page_results,
                            visible_text=bool(cfg.get("pdf_viztxt", False)),
                        )
                    finally:
                        if os.path.exists(subset_src):
                            try:
                                os.remove(subset_src)
                            except OSError:
                                pass
                pdf_out_paths.append(out_pdf)

        # 2. Process standalone images
        batch_image_items: List[Tuple[str, Dict[str, Any], List[Dict[str, Any]]]] = []
        if not cancelled and self._standalone_image_paths:
            self._ensure_models_for_ocr(auto_load_models=auto_load_models)
            for inputpath in self._standalone_image_paths:
                if self._cancel_event.is_set():
                    cancelled = True
                    break
                self._emit(
                    "ocr_progress",
                    {
                        "completed": completed,
                        "total": total_pages,
                        "ratio": completed / max(total_pages, 1),
                        "message": inputpath,
                    },
                )
                img = self._load_rgb_image_array(inputpath)
                img = preprocess_scan_image(
                    img,
                    remove_watermark=bool(cfg.get("remove_watermark", False)),
                    exclude_qr_and_stamps=bool(cfg.get("exclude_qr_and_stamps", True)),
                    auto_deskew=bool(cfg.get("auto_deskew", True)),
                )
                img_h, img_w = img.shape[:2]
                imgname = os.path.basename(inputpath)
                source_size_pt = self._image_page_size_pt(inputpath, img_w, img_h)
                output_stem = os.path.splitext(imgname)[0]

                page_result = self._run_ocr_with_postprocessing(
                    img,
                    inputname=imgname,
                    outputpath=outputpath,
                    text_transform=text_transform,
                )
                page_result = self._apply_writing_direction_to_ocr_page(
                    page_result,
                    img,
                    effective_direction,
                    text_transform=text_transform,
                )
                page_result = apply_ruby_to_page_result(
                    page_result,
                    ruby_mode=ruby_mode,
                    writing_direction=effective_direction,
                    img=img,
                    recognizer=self._recognizer30,
                    np_mod=self._np,
                    text_transform=text_transform,
                    markdown_builder=self._ocr.build_markdown_text_from_page,
                )
                page_tables = []
                ruled_table_hit = False
                if cfg.get("table_structure", True):
                    ruled_res = build_scanned_ruled_table_layout(
                        img,
                        page_result,
                        recognizer30=self._recognizer30,
                        recognizer50=self._recognizer50,
                        recognizer100=self._recognizer100,
                        text_transform=text_transform,
                    )
                    if ruled_res is not None:
                        r_elems, r_md, r_plain, _r_cnt = ruled_res
                        page_result["layout_elements"] = r_elems
                        page_result["layout_markdown"] = r_md
                        page_result["markdown_text"] = r_md
                        page_result["markdown"] = r_md
                        if r_plain:
                            page_result["text"] = r_plain
                        ruled_table_hit = True
                if not ruled_table_hit and self._should_run_table_structure(cfg=cfg):
                    page_result, page_tables = self._table_feature.infer(
                        img, page_result, self._table_recognizer, table_crop_padding
                    )
                    if page_tables:
                        self._table_feature.write_html_files(
                            imgname, page_tables, details_dir, output_stem
                        )

                page_result["page_size_pt"] = source_size_pt
                allxmlstr = "<OCRDATASET>\n" + page_result["page_xml"] + "\n</OCRDATASET>"
                resjsonarray = page_result["json_lines"]
                page_md = self._build_gui_markdown(page_result, page_tables)

                alljsonobj = {
                    "contents": [resjsonarray],
                    "imginfo": {
                        "img_width": img_w,
                        "img_height": img_h,
                        "img_path": inputpath,
                        "img_name": imgname,
                    },
                    "xml": allxmlstr,
                }
                all_json_list.append(alljsonobj)
                tei_json_list.append(alljsonobj)

                # For multi-image batches, individual page outputs go into `details_dir` (`pages/`),
                # while final merged outputs go into `outputpath`. For single-image jobs, both are the same dir.
                per_img_dir = details_dir if total_pages > 1 else outputpath

                if cfg.get("xml", True):
                    Path(per_img_dir, f"{output_stem}.xml").write_text(allxmlstr, encoding="utf-8")

                preview_img_path = inputpath
                if cfg.get("visualize", True):
                    viz_path = os.path.join(per_img_dir, "viz_" + imgname)
                    if viz_path.lower().endswith(".jp2"):
                        viz_path = viz_path[:-4] + ".jpg"
                    self._detector.drawxml_detections(
                        npimg=img,
                        xmlstr=allxmlstr,
                        categories=self._categories_org_name_index,
                        outputimgpath=viz_path,
                    )
                    if os.path.exists(viz_path):
                        preview_img_path = viz_path

                if cfg.get("json", True):
                    Path(per_img_dir, f"{output_stem}.json").write_text(
                        json.dumps(alljsonobj, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                if cfg.get("txt", True):
                    Path(per_img_dir, f"{output_stem}.txt").write_text(
                        page_result["text"], encoding="utf-8"
                    )
                output_md = self._build_output_markdown(page_result, page_tables)
                if cfg.get("markdown", False):
                    Path(per_img_dir, f"{output_stem}.md").write_text(
                        output_md,
                        encoding="utf-8",
                    )
                docx_page_payload = self._build_docx_page_payload(
                    imgname,
                    page_result,
                    page_tables,
                )
                if cfg.get("docx", False) and len(self._standalone_image_paths) == 1:
                    write_docx_document(
                        Path(outputpath, f"{output_stem}.docx"),
                        [docx_page_payload],
                        include_page_headers=False,
                    )
                batch_image_items.append((imgname, page_result, page_tables))
                if cfg.get("html", False):
                    Path(per_img_dir, f"{output_stem}.html").write_text(
                        self._build_output_html(imgname, [(page_result, page_tables)]),
                        encoding="utf-8",
                    )
                if cfg.get("pdf", False):
                    pdf_outpath = os.path.join(per_img_dir, f"{output_stem}.pdf")
                    self._create_image_pdf(
                        pdf_outpath,
                        img,
                        resjsonarray,
                        bool(cfg.get("pdf_viztxt", False)),
                        resolution=int(cfg.get("pdf_resolution", 300)),
                    )
                    pdf_out_paths.append(pdf_outpath)

                item_preview = {
                    "index": completed,
                    "display_name": os.path.basename(preview_img_path),
                    "image_path": preview_img_path,
                    "plain_text": page_result["text"],
                    "markdown_text": page_md,
                }
                preview_results.append(item_preview)
                completed += 1
                self._emit(
                    "ocr_progress",
                    {
                        "completed": completed,
                        "total": total_pages,
                        "ratio": completed / max(total_pages, 1),
                        "message": inputpath,
                        "page_result": item_preview,
                    },
                )

            # Merge multi-image folder batches into single combined files (.txt / .md / .docx)
            if not cancelled and len(batch_image_items) > 1:
                batch_stem = self._input_source_dir_name or "merged_ocr"
                strip_hf = bool(cfg.get("strip_headers_footers", True))
                raw_img_results = [pr for _, pr, _ in batch_image_items]
                hf_img = extract_headers_footers(raw_img_results) if strip_hf else None
                eff_img_results = (
                    hf_img.cleaned_page_results if hf_img is not None else raw_img_results
                )
                if cfg.get("txt", True):
                    Path(outputpath, f"{batch_stem}.txt").write_text(
                        "\n\n".join(str(p.get("text") or "") for p in eff_img_results),
                        encoding="utf-8",
                    )
                if cfg.get("markdown", False):
                    fm = (
                        build_markdown_frontmatter(
                            header_text=hf_img.header_text,
                            footer_text=hf_img.footer_text,
                            has_page_numbers=hf_img.has_page_numbers,
                        )
                        if hf_img is not None and hf_img.removed_line_count > 0
                        else ""
                    )
                    regions_img = (
                        hf_img.page_regions if hf_img is not None else []
                    )
                    md_chunks = [
                        wrap_markdown_page_with_regions(
                            self._build_output_markdown(c_res, p_tables),
                            regions_img[i] if i < len(regions_img) else None,
                        )
                        for i, (c_res, (_, _, p_tables)) in enumerate(
                            zip(eff_img_results, batch_image_items)
                        )
                    ]
                    Path(outputpath, f"{batch_stem}.md").write_text(
                        fm + "\n\n---\n\n".join(md_chunks), encoding="utf-8"
                    )
                if cfg.get("docx", False):
                    merged_docx_pages = [
                        self._build_docx_page_payload(imgname, c_res, p_tables)
                        for c_res, (imgname, _, p_tables) in zip(eff_img_results, batch_image_items)
                    ]
                    write_docx_document(
                        Path(outputpath, f"{batch_stem}.docx"),
                        merged_docx_pages,
                        header_text=hf_img.header_text if hf_img is not None else "",
                        footer_text=hf_img.footer_text if hf_img is not None else "",
                        # Each source page's own header/footer/page number, reproduced in its own
                        # Word section at the printed position. Word's PAGE/NUMPAGES field is never
                        # used: it would print numbers that the source pages do not contain.
                        page_regions=hf_img.page_regions if hf_img is not None else None,
                        include_page_numbers=False,
                        # No synthetic "file — Page N" headings in the body either.
                        include_page_headers=False,
                        page_number_position=(
                            hf_img.page_number_position if hf_img is not None else "footer"
                        ),
                    )

        # 3. Document-level outputs (TEI, Text DAISY, merged PDF)
        elapsed = time.time() - all_start
        pdf_total_done = sum(pdf_strategy_totals.values())
        pdf_breakdown = ""
        if pdf_total_done > 0:
            parts = []
            if pdf_strategy_totals["embedded_text"]:
                parts.append(
                    f"テキスト抽出 {pdf_strategy_totals['embedded_text']}"
                    if lang == "ja"
                    else f"text {pdf_strategy_totals['embedded_text']}"
                )
            if pdf_strategy_totals["hybrid"]:
                parts.append(
                    f"ハイブリッド {pdf_strategy_totals['hybrid']}"
                    if lang == "ja"
                    else f"hybrid {pdf_strategy_totals['hybrid']}"
                )
            if pdf_strategy_totals["full_ocr"]:
                parts.append(f"OCR {pdf_strategy_totals['full_ocr']}")
            if parts:
                pdf_breakdown = " (" + ", ".join(parts) + ")"

        if cancelled:
            summary_msg = build_translations(lang)["main_ocr_cancelled"].format(
                completed=completed, total=total_pages, elapsed=elapsed
            )
        elif lang == "ja":
            summary_msg = f"{total_pages} 件処理完了{pdf_breakdown} / 所要時間 {elapsed:.2f} 秒"
        else:
            summary_msg = f"{total_pages} items completed{pdf_breakdown} / Total time {elapsed:.2f} sec"

        if cfg.get("tei", True) and tei_json_list:
            tei_base = (
                self._input_preview_paths[0]
                if self._input_preview_paths
                else tei_json_list[0]["imginfo"]["img_name"]
            )
            tei_path = os.path.join(
                details_dir, os.path.splitext(os.path.basename(tei_base))[0] + "_tei.xml"
            )
            with open(tei_path, "wb") as wf:
                wf.write(self._convert_tei(tei_json_list))

        if cfg.get("text_daisy", False) and all_json_list:
            from uicomponent.textdaisy import TextDaisyExporter

            first_name = all_json_list[0].get("imginfo", {}).get("img_name", "ocr")
            book_stem = os.path.splitext(os.path.basename(first_name))[0] or "ocr"
            daisy_result = TextDaisyExporter(
                title=book_stem,
                language=lang,
                producer="NDLOCR-Lite",
            ).export(
                all_json_list,
                outputpath,
                folder_name=book_stem + "_textdaisy",
                make_zip=True,
            )
            daisy_path = daisy_result.zip_path or daisy_result.directory
            summary_msg = f"{summary_msg} / Text DAISY: {os.path.basename(daisy_path)}"

        if cfg.get("pdf", False) and cfg.get("pdf_merge", True) and len(pdf_out_paths) > 1:
            from pypdf import PdfReader, PdfWriter

            writer = PdfWriter()
            for p in pdf_out_paths:
                reader = PdfReader(p)
                for page_obj in reader.pages:
                    writer.add_page(page_obj)
            base_name = (
                self._input_preview_paths[0]
                if self._input_preview_paths
                else pdf_out_paths[0]
            )
            merged_pdf_path = os.path.join(
                outputpath, os.path.splitext(os.path.basename(base_name))[0] + "_merged.pdf"
            )
            with open(merged_pdf_path, "wb") as wf:
                writer.write(wf)
            for p in pdf_out_paths:
                try:
                    os.remove(p)
                except OSError:
                    pass

        # Remove empty pages/ subfolder if no intermediate files were written
        if details_dir != outputpath:
            try:
                if os.path.isdir(details_dir) and not os.listdir(details_dir):
                    os.rmdir(details_dir)
            except OSError:
                pass

        self._cancel_event.clear()
        return {
            "completed": completed,
            "total": total_pages,
            "cancelled": cancelled,
            "elapsed": elapsed,
            "message": summary_msg,
            "results": preview_results,
            "pdf_summary": pdf_strategy_totals,
            "effective_output_dir": outputpath,
        }

    # ------------------------------------------------------------------
    # Crop OCR & Capture OCR
    # ------------------------------------------------------------------

    def run_crop_ocr(
        self,
        image_path: str,
        crop_rect: Dict[str, int],
        output_dir: Optional[str] = None,
        config_override: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not self._models_ready:
            raise RuntimeError("OCR models are not ready yet.")
        self._load_runtime_modules()
        cfg = dict(self._config)
        if isinstance(config_override, dict):
            cfg.update(config_override)

        started = time.time()
        rgb_img = self._load_upright_pil_image(image_path)
        img_w, img_h = rgb_img.size
        x = max(0, min(img_w - 1, int(crop_rect.get("x", 0))))
        y = max(0, min(img_h - 1, int(crop_rect.get("y", 0))))
        w = max(0, int(crop_rect.get("width", 0)))
        h = max(0, int(crop_rect.get("height", 0)))
        x2 = min(img_w, x + w)
        y2 = min(img_h, y + h)
        if (x2 - x) <= 10 or (y2 - y) <= 0:
            raise ValueError("Selected crop region is too small.")
        im_crop = rgb_img.crop((x, y, x2, y2))

        self._crop_tmp_dir.mkdir(parents=True, exist_ok=True)
        stem = Path(image_path).stem
        crop_name = f"{stem}_cropped_{self._crop_counter}.png"
        self._crop_counter += 1
        crop_preview_path = str(self._crop_tmp_dir / crop_name)
        im_crop.save(crop_preview_path, format="PNG")

        out_dir = output_dir or self._config.get("selected_output_path") or os.getcwd()
        os.makedirs(out_dir, exist_ok=True)
        output_stem = Path(crop_name).stem

        npimg = self._np.asarray(im_crop)
        npimg = preprocess_scan_image(
            npimg,
            remove_watermark=bool(cfg.get("remove_watermark", False)),
            exclude_qr_and_stamps=bool(cfg.get("exclude_qr_and_stamps", True)),
            auto_deskew=bool(cfg.get("auto_deskew", True)),
        )
        page_result = self._run_ocr_with_postprocessing(
            npimg,
            inputname=crop_name,
            outputpath=out_dir,
            text_transform=self._get_text_transform(cfg),
        )
        page_tables: List[Dict[str, Any]] = []
        if self._should_run_table_structure(cfg=cfg):
            page_result, page_tables = self._table_feature.infer(
                npimg, page_result, self._table_recognizer
            )
            if page_tables:
                self._table_feature.write_html_files(
                    crop_name, page_tables, out_dir, output_stem
                )

        if cfg.get("html", False):
            Path(out_dir, f"{output_stem}.html").write_text(
                self._build_output_html(crop_name, [(page_result, page_tables)]),
                encoding="utf-8",
            )
        Path(out_dir, f"{output_stem}.txt").write_text(
            page_result["text"], encoding="utf-8"
        )

        return {
            "crop_image_path": crop_preview_path,
            "plain_text": page_result["text"],
            "markdown_text": self._build_gui_markdown(page_result, page_tables),
            "elapsed": time.time() - started,
        }

    def run_capture_ocr(
        self,
        image_path: str,
        output_dir: Optional[str] = None,
        enable_table_structure: Optional[bool] = None,
    ) -> Dict[str, Any]:
        if not self._models_ready:
            raise RuntimeError("OCR models are not ready yet.")
        self._load_runtime_modules()

        started = time.time()
        out_dir = output_dir or self._config.get("selected_output_path") or os.getcwd()
        filename_base = f"captureimg_{time.time_ns()}"
        npimg = self._load_rgb_image_array(image_path)
        npimg = preprocess_scan_image(
            npimg,
            remove_watermark=bool(self._config.get("remove_watermark", False)),
            exclude_qr_and_stamps=bool(self._config.get("exclude_qr_and_stamps", True)),
            auto_deskew=bool(self._config.get("auto_deskew", True)),
        )

        page_result = self._run_ocr_with_postprocessing(
            npimg,
            inputname=filename_base,
            outputpath=out_dir,
            text_transform=self._get_text_transform(),
        )
        page_tables: List[Dict[str, Any]] = []
        if self._should_run_table_structure(override=enable_table_structure):
            page_result, page_tables = self._table_feature.infer(
                npimg, page_result, self._table_recognizer
            )
            if page_tables:
                self._table_feature.write_html_files(
                    filename_base, page_tables, out_dir, filename_base
                )

        if self._config.get("html", False):
            os.makedirs(out_dir, exist_ok=True)
            Path(out_dir, f"{filename_base}.html").write_text(
                self._build_output_html(filename_base, [(page_result, page_tables)]),
                encoding="utf-8",
            )

        return {
            "image_path": image_path,
            "plain_text": page_result["text"],
            "markdown_text": self._build_gui_markdown(page_result, page_tables),
            "json_lines": page_result["json_lines"],
            "elapsed": time.time() - started,
        }

    def cleanup(self) -> None:
        if self._temp_root.exists():
            shutil.rmtree(self._temp_root, ignore_errors=True)
