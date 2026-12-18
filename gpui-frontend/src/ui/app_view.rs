use crate::backend::BackendClient;
use crate::bootstrap::{
    BOOTSTRAP_STEPS, BootstrapProgress, ensure_py_bridge_synced, run_auto_bootstrap,
};
use crate::capture::{CaptureRect, capture_fullscreen, crop_captured_image};
use crate::protocol::{
    BackendEvent, Capabilities, CaptureOcrResult, CropOcrResult, DocumentAnalysis,
    InitializeResult, LocaleOption, ModelLoadResult, OcrRunResult, PagePreview,
    PrepareInputResult, SetLocaleResult, SettingsField, SettingsSchema, SupportedExtensions,
    UpdateConfigResult,
};
use crate::shortcuts::{MainShortcutAction, resolve_main_shortcut};
use crate::ui::markdown::render_result_text;
use crate::ui::theme::{Theme, japanese_ui_font};
use crate::updater::{
    CURRENT_GUI_VERSION, GuiReleaseInfo, UpdateCheckResult, UpdateProgress, check_all_updates,
    download_and_schedule_gui_update, upgrade_upstream_ocr_in_venv,
};
use crate::venv;
use gpui::{
    AnyElement, Bounds, ClipboardItem, Context, FocusHandle, FontWeight, KeyDownEvent,
    MouseButton, MouseDownEvent, MouseMoveEvent, MouseUpEvent, ObjectFit, PathPromptOptions,
    Pixels, Point, SharedString, Window, canvas, div, img, prelude::*, px, rgb, rgba,
};
use serde_json::{Map, Value};
use std::cell::RefCell;
use std::collections::{HashMap, VecDeque};
use std::path::PathBuf;
use std::rc::Rc;
use std::sync::{Arc, Mutex, mpsc};
use std::thread;
use std::time::Duration;

const THIRD_PARTY_LICENSES_TEXT: &str = include_str!("../../../THIRD_PARTY_LICENSES.md");

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ActiveModal {
    None,
    Settings,
    Update,
    Licenses,
    CropSelect,
    CropZoom,
    CropResult,
    CaptureRegionSelect,
    CaptureConfirm,
    CaptureResult,
}

#[derive(Debug, Clone)]
struct RectSelection {
    start: Point<Pixels>,
    current: Point<Pixels>,
    dragging: bool,
    active: bool,
}

impl Default for RectSelection {
    fn default() -> Self {
        Self {
            start: Point::default(),
            current: Point::default(),
            dragging: false,
            active: false,
        }
    }
}

impl RectSelection {
    fn normalized_local(&self) -> Option<(f32, f32, f32, f32)> {
        if !self.active {
            return None;
        }
        let x1: f32 = self.start.x.into();
        let y1: f32 = self.start.y.into();
        let x2: f32 = self.current.x.into();
        let y2: f32 = self.current.y.into();
        let left = x1.min(x2);
        let top = y1.min(y2);
        let width = (x2 - x1).abs();
        let height = (y2 - y1).abs();
        if width < 2.0 || height < 2.0 {
            return None;
        }
        Some((left, top, width, height))
    }
}

enum UiMessage {
    BootstrapProgress(BootstrapProgress),
    BootstrapFinished(Result<PathBuf, String>),
    UpdateChecked(UpdateCheckResult),
    UpdateProgress(UpdateProgress),
    GuiUpdateFinished(Result<(), String>),
    OcrUpdateFinished(Result<PathBuf, String>),
    BackendEvent(BackendEvent),
    ModelsLoaded(Result<ModelLoadResult, String>),
    LocaleUpdated(Result<SetLocaleResult, String>),
    ConfigUpdated(Result<UpdateConfigResult, String>),
    InputPrepared(Result<PrepareInputResult, String>),
    OcrFinished(Result<OcrRunResult, String>),
    CropOcrFinished(Result<CropOcrResult, String>),
    CaptureScreenFinished(Result<PathBuf, String>),
    CaptureOcrFinished(Result<CaptureOcrResult, String>),
}

pub struct AppView {
    focus_handle: FocusHandle,
    backend: Option<Arc<BackendClient>>,
    backend_slot: Arc<Mutex<Option<Arc<BackendClient>>>>,
    ui_tx: mpsc::Sender<UiMessage>,
    ui_rx: mpsc::Receiver<UiMessage>,
    cli_args: Vec<String>,

    // Startup / auto-bootstrap / fatal error
    bootstrap_active: bool,
    bootstrap_step: usize,
    bootstrap_ratio: f32,
    bootstrap_message: String,
    bootstrap_target_venv: String,
    bootstrap_logs: VecDeque<String>,
    bootstrap_error: Option<String>,
    pending_connect_python: Option<PathBuf>,
    current_python_path: Option<PathBuf>,
    fatal_error: Option<String>,
    python_info: String,

    // In-app updater state (GUI self-update + upstream OCR update)
    update_checking: bool,
    update_check_result: Option<UpdateCheckResult>,
    update_running: bool,
    update_ratio: f32,
    update_message: String,
    update_logs: VecDeque<String>,
    update_error: Option<String>,
    pending_quit_for_update: bool,
    update_banner_dismissed: bool,

    // Backend-driven metadata & config
    app_version: String,
    locale: String,
    supported_locales: Vec<LocaleOption>,
    supported_extensions: SupportedExtensions,
    capabilities: Capabilities,
    config: Map<String, Value>,
    draft_config: Map<String, Value>,
    translations: HashMap<String, String>,
    settings_schema: SettingsSchema,

    // Status & progress
    model_loading: bool,
    busy: bool,
    ocr_running: bool,
    cancel_requested: bool,
    progress_ratio: Option<f32>,
    status_message: String,

    // Paths & preview state
    selected_input_path: String,
    last_effective_output_dir: Option<String>,
    input_preview_paths: Vec<String>,
    has_pdf_jobs: bool,
    document_analysis: Option<DocumentAnalysis>,
    preview_results: Vec<PagePreview>,
    preview_index: usize,
    preview_zoom: f32,

    // Modals & transient states
    active_modal: ActiveModal,
    crop_page_index: usize,
    crop_canvas_bounds: Rc<RefCell<Bounds<Pixels>>>,
    crop_selection: RectSelection,
    crop_busy: bool,
    crop_result: Option<CropOcrResult>,
    crop_error: Option<String>,

    // Capture state
    capture_fullscreen_path: Option<PathBuf>,
    capture_cropped_path: Option<PathBuf>,
    capture_canvas_bounds: Rc<RefCell<Bounds<Pixels>>>,
    capture_selection: RectSelection,
    capture_fixed_region: bool,
    capture_last_rect: Option<CaptureRect>,
    capture_table_structure: bool,
    capture_busy: bool,
    capture_result: Option<CaptureOcrResult>,
    capture_error: Option<String>,

    // Copy feedback
    copied_notice: Option<String>,
}

impl AppView {
    pub fn new(
        cli_args: Vec<String>,
        backend_slot: Arc<Mutex<Option<Arc<BackendClient>>>>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Self {
        let focus_handle = cx.focus_handle();
        focus_handle.focus(window, cx);

        let (ui_tx, ui_rx) = mpsc::channel::<UiMessage>();

        let mut view = Self {
            focus_handle,
            backend: None,
            backend_slot,
            ui_tx,
            ui_rx,
            cli_args,
            bootstrap_active: false,
            bootstrap_step: 0,
            bootstrap_ratio: 0.0,
            bootstrap_message: String::new(),
            bootstrap_target_venv: String::new(),
            bootstrap_logs: VecDeque::with_capacity(120),
            bootstrap_error: None,
            pending_connect_python: None,
            current_python_path: None,
            fatal_error: None,
            python_info: String::new(),
            update_checking: false,
            update_check_result: None,
            update_running: false,
            update_ratio: 0.0,
            update_message: String::new(),
            update_logs: VecDeque::with_capacity(80),
            update_error: None,
            pending_quit_for_update: false,
            update_banner_dismissed: false,
            app_version: "2.0.0".to_string(),
            locale: "ja".to_string(),
            supported_locales: vec![
                LocaleOption {
                    code: "ja".into(),
                    label: "日本語".into(),
                },
                LocaleOption {
                    code: "en".into(),
                    label: "English".into(),
                },
            ],
            supported_extensions: SupportedExtensions::default(),
            capabilities: Capabilities::default(),
            config: Map::new(),
            draft_config: Map::new(),
            translations: HashMap::new(),
            settings_schema: SettingsSchema::default(),
            model_loading: false,
            busy: false,
            ocr_running: false,
            cancel_requested: false,
            progress_ratio: None,
            status_message: String::new(),
            selected_input_path: String::new(),
            last_effective_output_dir: None,
            input_preview_paths: Vec::new(),
            has_pdf_jobs: false,
            document_analysis: None,
            preview_results: Vec::new(),
            preview_index: 0,
            preview_zoom: 1.0,
            active_modal: ActiveModal::None,
            crop_page_index: 0,
            crop_canvas_bounds: Rc::new(RefCell::new(Bounds::default())),
            crop_selection: RectSelection::default(),
            crop_busy: false,
            crop_result: None,
            crop_error: None,
            capture_fullscreen_path: None,
            capture_cropped_path: None,
            capture_canvas_bounds: Rc::new(RefCell::new(Bounds::default())),
            capture_selection: RectSelection::default(),
            capture_fixed_region: false,
            capture_last_rect: None,
            capture_table_structure: true,
            capture_busy: false,
            capture_result: None,
            capture_error: None,
            copied_notice: None,
        };

        view.connect_or_bootstrap(window);

        // Poll background events/results onto the GPUI UI thread
        cx.spawn(async move |this, cx| {
            loop {
                cx.background_executor()
                    .timer(Duration::from_millis(40))
                    .await;
                let keep_going = this.update(cx, |view, cx| {
                    if view.drain_messages() {
                        cx.notify();
                    }
                });
                if keep_going.is_err() {
                    break;
                }
            }
        })
        .detach();

        view
    }

    fn connect_or_bootstrap(&mut self, window: &mut Window) {
        self.fatal_error = None;
        self.bootstrap_error = None;
        match venv::resolve_python() {
            Ok(r) => {
                // If an existing venv has an older py-bridge installed (e.g. after app upgrade),
                // sync the bundled py-bridge asynchronously with progress feedback before connecting.
                if venv::installed_py_bridge_version(&r.python_path).as_deref()
                    != Some(CURRENT_GUI_VERSION)
                {
                    self.start_bridge_sync(r.python_path);
                } else {
                    self.bootstrap_active = false;
                    self.connect_with_python(r.python_path, window);
                }
            }
            Err(_) => {
                self.start_bootstrap();
            }
        }
    }

    fn start_bridge_sync(&mut self, python_path: PathBuf) {
        self.bootstrap_active = true;
        self.bootstrap_error = None;
        self.bootstrap_step = 4;
        self.bootstrap_ratio = 0.85;
        self.bootstrap_message = format!(
            "GUI ブリッジを v{} に更新中… / Updating GUI bridge to v{}…",
            CURRENT_GUI_VERSION, CURRENT_GUI_VERSION
        );
        self.bootstrap_logs.clear();

        let ui_tx = self.ui_tx.clone();
        let (prog_tx, prog_rx) = mpsc::channel::<BootstrapProgress>();

        let forward_tx = ui_tx.clone();
        thread::spawn(move || {
            for p in prog_rx {
                if forward_tx.send(UiMessage::BootstrapProgress(p)).is_err() {
                    break;
                }
            }
        });

        thread::spawn(move || {
            let res = ensure_py_bridge_synced(&python_path, Some(&prog_tx)).map(|_| python_path);
            let _ = ui_tx.send(UiMessage::BootstrapFinished(res));
        });
    }

    fn start_bootstrap(&mut self) {
        self.bootstrap_active = true;
        self.bootstrap_error = None;
        self.bootstrap_step = 0;
        self.bootstrap_ratio = 0.02;
        self.bootstrap_message = BOOTSTRAP_STEPS[0].0.to_string();
        self.bootstrap_logs.clear();

        let ui_tx = self.ui_tx.clone();
        let (prog_tx, prog_rx) = mpsc::channel::<BootstrapProgress>();

        let forward_tx = ui_tx.clone();
        thread::spawn(move || {
            for p in prog_rx {
                if forward_tx.send(UiMessage::BootstrapProgress(p)).is_err() {
                    break;
                }
            }
        });

        thread::spawn(move || {
            let res = run_auto_bootstrap(prog_tx);
            let _ = ui_tx.send(UiMessage::BootstrapFinished(res));
        });
    }

    fn connect_with_python(&mut self, python_path: PathBuf, window: &mut Window) {
        self.fatal_error = None;
        self.current_python_path = Some(python_path.clone());
        self.python_info = python_path.display().to_string();

        let (client, event_rx) = match BackendClient::spawn(&python_path, &self.cli_args) {
            Ok(pair) => pair,
            Err(err) => {
                self.fatal_error = Some(err);
                return;
            }
        };

        // Forward backend events into unified UI channel
        let tx = self.ui_tx.clone();
        thread::spawn(move || {
            for ev in event_rx {
                if tx.send(UiMessage::BackendEvent(ev)).is_err() {
                    break;
                }
            }
        });

        match client.initialize(&self.cli_args) {
            Ok(init) => {
                self.apply_initialize(init);
                window.set_window_title(&format!(
                    "NDLOCR-Lite Alt v{} (Engine v{})",
                    CURRENT_GUI_VERSION, self.app_version
                ));
                self.backend = Some(Arc::clone(&client));
                if let Ok(mut guard) = self.backend_slot.lock() {
                    *guard = Some(Arc::clone(&client));
                }
                self.start_model_loading();
                if self.update_check_result.is_none() && !self.update_checking {
                    self.start_update_check();
                }
            }
            Err(err) => {
                self.fatal_error = Some(format!(
                    "Failed to initialize Python bridge ({}):\n{}",
                    python_path.display(),
                    err
                ));
            }
        }
    }

    fn start_update_check(&mut self) {
        if self.update_checking {
            return;
        }
        self.update_checking = true;
        let current_ocr = self.app_version.clone();
        let tx = self.ui_tx.clone();
        thread::spawn(move || {
            let res = check_all_updates(&current_ocr);
            let _ = tx.send(UiMessage::UpdateChecked(res));
        });
    }

    fn has_any_update(&self) -> bool {
        let Some(res) = &self.update_check_result else {
            return false;
        };
        let gui_has = res.gui.as_ref().map(|g| g.has_update).unwrap_or(false);
        let ocr_has = res.upstream.as_ref().map(|u| u.has_update).unwrap_or(false);
        gui_has || ocr_has
    }

    fn start_gui_self_update(&mut self, release: GuiReleaseInfo, cx: &mut Context<Self>) {
        if self.update_running {
            return;
        }
        self.update_running = true;
        self.update_ratio = 0.05;
        self.update_message = format!("{} を準備中…", release.tag_name);
        self.update_logs.clear();
        self.update_error = None;

        let py_path = self.current_python_path.clone();
        let ui_tx = self.ui_tx.clone();
        let (prog_tx, prog_rx) = mpsc::channel::<UpdateProgress>();
        let forward_tx = ui_tx.clone();
        thread::spawn(move || {
            for p in prog_rx {
                if forward_tx.send(UiMessage::UpdateProgress(p)).is_err() {
                    break;
                }
            }
        });
        thread::spawn(move || {
            let res = download_and_schedule_gui_update(&release, py_path.as_deref(), prog_tx);
            let _ = ui_tx.send(UiMessage::GuiUpdateFinished(res));
        });
        cx.notify();
    }

    fn start_upstream_ocr_update(&mut self, cx: &mut Context<Self>) {
        if self.update_running {
            return;
        }
        let Some(py_path) = self.current_python_path.clone() else {
            return;
        };
        self.update_running = true;
        self.update_ratio = 0.05;
        self.update_message = "OCR 本体のアップデートを開始しています…".to_string();
        self.update_logs.clear();
        self.update_error = None;

        let old_client = self.backend.take();
        if let Ok(mut guard) = self.backend_slot.lock() {
            *guard = None;
        }

        let ui_tx = self.ui_tx.clone();
        let (prog_tx, prog_rx) = mpsc::channel::<UpdateProgress>();
        let forward_tx = ui_tx.clone();
        thread::spawn(move || {
            for p in prog_rx {
                if forward_tx.send(UiMessage::UpdateProgress(p)).is_err() {
                    break;
                }
            }
        });
        thread::spawn(move || {
            if let Some(client) = old_client {
                client.shutdown();
            }
            let res = upgrade_upstream_ocr_in_venv(&py_path, prog_tx).map(|()| py_path);
            let _ = ui_tx.send(UiMessage::OcrUpdateFinished(res));
        });
        cx.notify();
    }

    fn apply_initialize(&mut self, init: InitializeResult) {
        self.app_version = init.app_version;
        self.locale = init.locale;
        self.supported_locales = init.supported_locales;
        self.supported_extensions = init.supported_extensions;
        self.capabilities = init.capabilities;
        self.config = init.config;
        self.translations = init.translations;
        self.settings_schema = init.settings_schema;
        self.capture_table_structure = self.config_bool("table_structure", true);
    }

    fn start_model_loading(&mut self) {
        let Some(client) = self.backend.clone() else {
            return;
        };
        self.model_loading = true;
        self.progress_ratio = None;
        self.status_message = self.tr("loading_models", "Loading OCR models…");
        let tx = self.ui_tx.clone();
        thread::spawn(move || {
            let res = client.load_models();
            let _ = tx.send(UiMessage::ModelsLoaded(res));
        });
    }

    fn drain_messages(&mut self) -> bool {
        let mut changed = false;
        while let Ok(msg) = self.ui_rx.try_recv() {
            changed = true;
            match msg {
                UiMessage::BootstrapProgress(p) => {
                    self.bootstrap_step = p.step_index;
                    self.bootstrap_ratio = p.ratio.clamp(0.0, 1.0);
                    self.bootstrap_message = p.message;
                    self.bootstrap_target_venv = p.target_venv.display().to_string();
                    if let Some(line) = p.log_line {
                        if self.bootstrap_logs.len() >= 80 {
                            self.bootstrap_logs.pop_front();
                        }
                        self.bootstrap_logs.push_back(line);
                    }
                }
                UiMessage::BootstrapFinished(res) => match res {
                    Ok(py_path) => {
                        self.bootstrap_ratio = 1.0;
                        self.bootstrap_active = false;
                        self.bootstrap_error = None;
                        self.pending_connect_python = Some(py_path);
                    }
                    Err(err) => {
                        self.bootstrap_error = Some(err);
                    }
                },
                UiMessage::UpdateChecked(res) => {
                    self.update_checking = false;
                    self.update_check_result = Some(res);
                }
                UiMessage::UpdateProgress(p) => {
                    self.update_ratio = p.ratio.clamp(0.0, 1.0);
                    self.update_message = p.message;
                    if let Some(line) = p.log_line {
                        if self.update_logs.len() >= 60 {
                            self.update_logs.pop_front();
                        }
                        self.update_logs.push_back(line);
                    }
                }
                UiMessage::GuiUpdateFinished(res) => match res {
                    Ok(()) => {
                        self.update_ratio = 1.0;
                        self.pending_quit_for_update = true;
                    }
                    Err(err) => {
                        self.update_running = false;
                        self.update_error = Some(err);
                    }
                },
                UiMessage::OcrUpdateFinished(res) => {
                    self.update_running = false;
                    match res {
                        Ok(py_path) => {
                            self.update_ratio = 1.0;
                            self.update_error = None;
                            self.update_check_result = None;
                            self.active_modal = ActiveModal::None;
                            self.pending_connect_python = Some(py_path);
                        }
                        Err(err) => {
                            self.update_error = Some(err);
                            if let Some(py_path) = self.current_python_path.clone() {
                                self.pending_connect_python = Some(py_path);
                            }
                        }
                    }
                }
                UiMessage::BackendEvent(ev) => match ev {
                    BackendEvent::ModelLoading { message, ratio } => {
                        self.model_loading = true;
                        self.status_message = message;
                        if let Some(r) = ratio {
                            self.progress_ratio = Some(r.clamp(0.0, 1.0));
                        }
                    }
                    BackendEvent::ModelLoaded(res) => {
                        self.model_loading = false;
                        self.capabilities = res.capabilities;
                        self.status_message = res.message;
                        self.progress_ratio = Some(0.0);
                    }
                    BackendEvent::Status { message, busy } => {
                        self.status_message = message;
                        if busy {
                            self.busy = true;
                        }
                    }
                    BackendEvent::OcrProgress(prog) => {
                        self.progress_ratio = Some(prog.ratio.clamp(0.0, 1.0));
                        self.status_message = prog.message;
                        if let Some(page) = prog.page_result {
                            self.preview_results.push(page);
                        }
                    }
                    BackendEvent::StderrLine(_) => {}
                    BackendEvent::ProcessExited(reason) => {
                        if self.update_running || self.pending_quit_for_update {
                            continue;
                        }
                        self.model_loading = false;
                        self.busy = false;
                        self.ocr_running = false;
                        self.fatal_error = Some(reason);
                    }
                },
                UiMessage::ModelsLoaded(res) => {
                    self.model_loading = false;
                    self.progress_ratio = Some(0.0);
                    match res {
                        Ok(info) => {
                            self.capabilities = info.capabilities;
                            self.status_message = info.message;
                        }
                        Err(err) => {
                            self.status_message = format!("OCR model initialization failed: {}", err);
                        }
                    }
                }
                UiMessage::LocaleUpdated(res) => {
                    if let Ok(updated) = res {
                        self.locale = updated.locale;
                        self.config = updated.config;
                        self.translations = updated.translations;
                        self.settings_schema = updated.settings_schema;
                        if !self.ocr_running && !self.busy {
                            self.status_message = updated.status_message;
                        }
                    }
                }
                UiMessage::ConfigUpdated(res) => {
                    if let Ok(updated) = res {
                        self.config = updated.config;
                    }
                }
                UiMessage::InputPrepared(res) => {
                    self.busy = false;
                    match res {
                        Ok(prepared) => {
                            self.selected_input_path = prepared.input_path;
                            self.input_preview_paths = prepared.preview_paths;
                            self.has_pdf_jobs = prepared.pdf_count > 0;
                            self.document_analysis = prepared.document_analysis;
                            self.preview_results.clear();
                            self.preview_index = 0;
                            self.crop_page_index = 0;
                            if !prepared.message.is_empty() {
                                self.status_message = prepared.message;
                            }
                        }
                        Err(err) => {
                            self.status_message = err;
                        }
                    }
                }
                UiMessage::OcrFinished(res) => {
                    self.busy = false;
                    self.ocr_running = false;
                    self.cancel_requested = false;
                    match res {
                        Ok(done) => {
                            self.progress_ratio = Some(if done.cancelled {
                                done.completed as f32 / done.total.max(1) as f32
                            } else {
                                1.0
                            });
                            self.status_message = done.message;
                            if let Some(eff_dir) = done.effective_output_dir {
                                self.last_effective_output_dir = Some(eff_dir);
                            }
                            if !done.results.is_empty() {
                                self.preview_results = done.results;
                                self.preview_index = 0;
                            }
                        }
                        Err(err) => {
                            self.status_message = err;
                        }
                    }
                }
                UiMessage::CropOcrFinished(res) => {
                    self.crop_busy = false;
                    match res {
                        Ok(done) => {
                            self.crop_result = Some(done);
                            self.crop_error = None;
                            self.active_modal = ActiveModal::CropResult;
                        }
                        Err(err) => {
                            self.crop_error = Some(err);
                            self.active_modal = ActiveModal::CropResult;
                        }
                    }
                }
                UiMessage::CaptureScreenFinished(res) => {
                    self.capture_busy = false;
                    match res {
                        Ok(full_path) => {
                            if self.capture_fixed_region {
                                if let Some(rect) = self.capture_last_rect {
                                    match crop_captured_image(&full_path, rect) {
                                        Ok(cropped) => {
                                            self.capture_fullscreen_path = Some(full_path);
                                            self.capture_cropped_path = Some(cropped);
                                            self.active_modal = ActiveModal::CaptureConfirm;
                                            continue;
                                        }
                                        Err(err) => {
                                            self.capture_error = Some(err);
                                        }
                                    }
                                }
                            }
                            self.capture_fullscreen_path = Some(full_path);
                            self.capture_selection = RectSelection::default();
                            self.active_modal = ActiveModal::CaptureRegionSelect;
                        }
                        Err(err) => {
                            self.status_message = err;
                        }
                    }
                }
                UiMessage::CaptureOcrFinished(res) => {
                    self.capture_busy = false;
                    match res {
                        Ok(done) => {
                            self.capture_result = Some(done);
                            self.capture_error = None;
                            self.active_modal = ActiveModal::CaptureResult;
                        }
                        Err(err) => {
                            self.capture_error = Some(err);
                            self.active_modal = ActiveModal::CaptureResult;
                        }
                    }
                }
            }
        }
        changed
    }

    // ------------------------------------------------------------------
    // Helpers
    // ------------------------------------------------------------------

    fn tr(&self, key: &str, fallback: &str) -> String {
        self.translations
            .get(key)
            .cloned()
            .unwrap_or_else(|| fallback.to_string())
    }

    fn config_bool(&self, key: &str, default: bool) -> bool {
        self.config
            .get(key)
            .and_then(Value::as_bool)
            .unwrap_or(default)
    }

    fn config_string(&self, key: &str) -> Option<String> {
        self.config
            .get(key)
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(ToString::to_string)
    }

    fn is_locked(&self) -> bool {
        self.model_loading || self.busy || self.ocr_running
    }

    fn has_input(&self) -> bool {
        !self.input_preview_paths.is_empty() || self.has_pdf_jobs
    }

    fn has_output(&self) -> bool {
        self.config_string("selected_output_path").is_some()
    }

    fn can_run_ocr(&self) -> bool {
        // Allow clicking OCR even when output directory is unset; start_ocr will prompt for one and run immediately.
        !self.is_locked() && self.capabilities.models_ready && self.has_input()
    }

    fn can_crop_ocr(&self) -> bool {
        !self.is_locked()
            && self.capabilities.models_ready
            && !self.input_preview_paths.is_empty()
            && self.has_output()
    }

    fn can_capture_ocr(&self) -> bool {
        !self.is_locked() && self.capabilities.models_ready
    }

    fn can_nav_preview(&self) -> bool {
        !self.preview_results.is_empty() && !self.model_loading
    }

    fn persist_config_patch(&self, patch: Map<String, Value>) {
        if let Some(client) = self.backend.clone() {
            let tx = self.ui_tx.clone();
            thread::spawn(move || {
                let res = client.update_config(patch);
                let _ = tx.send(UiMessage::ConfigUpdated(res));
            });
        }
    }

    fn set_quick_config(&mut self, key: &str, value: Value, cx: &mut Context<Self>) {
        if self.is_locked() {
            return;
        }
        self.config.insert(key.to_string(), value.clone());
        let mut patch = Map::new();
        patch.insert(key.to_string(), value);
        self.persist_config_patch(patch);
        cx.notify();
    }

    // ------------------------------------------------------------------
    // Actions
    // ------------------------------------------------------------------

    fn switch_locale(&mut self, code: String, cx: &mut Context<Self>) {
        if self.is_locked() || self.locale == code {
            return;
        }
        if let Some(client) = self.backend.clone() {
            let tx = self.ui_tx.clone();
            thread::spawn(move || {
                let res = client.set_locale(&code);
                let _ = tx.send(UiMessage::LocaleUpdated(res));
            });
            cx.notify();
        }
    }

    fn select_input_file(&mut self, cx: &mut Context<Self>) {
        if self.is_locked() {
            return;
        }
        let prompt = self.tr("main_file_upload_btn", "Select Image or PDF");
        let rx = cx.prompt_for_paths(PathPromptOptions {
            files: true,
            directories: false,
            multiple: false,
            prompt: Some(prompt.into()),
        });
        cx.spawn(async move |this, cx| {
            let Ok(Ok(Some(paths))) = rx.await else {
                return;
            };
            let Some(path) = paths.into_iter().next() else {
                return;
            };
            let path_str = path.to_string_lossy().to_string();
            let _ = this.update(cx, |view, cx| {
                if let Some(client) = view.backend.clone() {
                    view.busy = true;
                    let tx = view.ui_tx.clone();
                    thread::spawn(move || {
                        let res = client.prepare_input_file(&path_str);
                        let _ = tx.send(UiMessage::InputPrepared(res));
                    });
                    cx.notify();
                }
            });
        })
        .detach();
    }

    fn select_input_directory(&mut self, cx: &mut Context<Self>) {
        if self.is_locked() {
            return;
        }
        let prompt = self.tr("main_directory_upload_btn", "Process Images in a Folder");
        let rx = cx.prompt_for_paths(PathPromptOptions {
            files: false,
            directories: true,
            multiple: false,
            prompt: Some(prompt.into()),
        });
        cx.spawn(async move |this, cx| {
            let Ok(Ok(Some(paths))) = rx.await else {
                return;
            };
            let Some(dir) = paths.into_iter().next() else {
                return;
            };
            let dir_str = dir.to_string_lossy().to_string();
            let _ = this.update(cx, |view, cx| {
                if let Some(client) = view.backend.clone() {
                    view.busy = true;
                    let tx = view.ui_tx.clone();
                    thread::spawn(move || {
                        let res = client.prepare_input_directory(&dir_str);
                        let _ = tx.send(UiMessage::InputPrepared(res));
                    });
                    cx.notify();
                }
            });
        })
        .detach();
    }

    fn select_output_directory(&mut self, cx: &mut Context<Self>) {
        self.select_output_directory_inner(false, cx);
    }

    fn select_output_directory_inner(&mut self, run_ocr_after: bool, cx: &mut Context<Self>) {
        if self.is_locked() {
            return;
        }
        let prompt = self.tr("main_directory_output_btn", "Select Output Directory");
        let rx = cx.prompt_for_paths(PathPromptOptions {
            files: false,
            directories: true,
            multiple: false,
            prompt: Some(prompt.into()),
        });
        cx.spawn(async move |this, cx| {
            let Ok(Ok(Some(paths))) = rx.await else {
                return;
            };
            let Some(dir) = paths.into_iter().next() else {
                return;
            };
            let dir_str = dir.to_string_lossy().to_string();
            let _ = this.update(cx, |view, cx| {
                view.last_effective_output_dir = None;
                view.config
                    .insert("selected_output_path".into(), Value::String(dir_str.clone()));
                let mut patch = Map::new();
                patch.insert("selected_output_path".into(), Value::String(dir_str));
                view.persist_config_patch(patch);
                if run_ocr_after {
                    view.start_ocr(cx);
                } else {
                    cx.notify();
                }
            });
        })
        .detach();
    }

    fn toggle_visualize(&mut self, cx: &mut Context<Self>) {
        if self.is_locked() {
            return;
        }
        let next = !self.config_bool("visualize", true);
        self.config.insert("visualize".into(), Value::Bool(next));
        let mut patch = Map::new();
        patch.insert("visualize".into(), Value::Bool(next));
        self.persist_config_patch(patch);
        cx.notify();
    }

    fn toggle_markdown_display(&mut self, cx: &mut Context<Self>) {
        let next = !self.config_bool("result_markdown_display", false);
        self.config
            .insert("result_markdown_display".into(), Value::Bool(next));
        let mut patch = Map::new();
        patch.insert("result_markdown_display".into(), Value::Bool(next));
        self.persist_config_patch(patch);
        cx.notify();
    }

    fn start_ocr(&mut self, cx: &mut Context<Self>) {
        if !self.can_run_ocr() {
            return;
        }
        let Some(output_dir) = self.config_string("selected_output_path") else {
            // Prompt the user to choose an output directory, then start OCR immediately.
            self.select_output_directory_inner(true, cx);
            return;
        };
        let Some(client) = self.backend.clone() else {
            return;
        };
        self.busy = true;
        self.ocr_running = true;
        self.cancel_requested = false;
        self.progress_ratio = Some(0.0);
        self.preview_results.clear();
        self.preview_index = 0;
        self.status_message = "Start".to_string();

        let tx = self.ui_tx.clone();
        thread::spawn(move || {
            let res = client.run_ocr(&output_dir);
            let _ = tx.send(UiMessage::OcrFinished(res));
        });
        cx.notify();
    }

    fn stop_ocr(&mut self, cx: &mut Context<Self>) {
        if !self.ocr_running || self.cancel_requested {
            return;
        }
        self.cancel_requested = true;
        self.status_message = self.tr(
            "main_ocr_cancel_requested",
            "Stop requested. OCR will stop after the current operation…",
        );
        if let Some(client) = self.backend.clone() {
            thread::spawn(move || {
                let _ = client.cancel_ocr();
            });
        }
        cx.notify();
    }

    fn preview_prev(&mut self, cx: &mut Context<Self>) {
        if !self.can_nav_preview() {
            return;
        }
        if self.preview_index > 0 {
            self.preview_index -= 1;
        } else {
            self.preview_index = self.preview_results.len().saturating_sub(1);
        }
        cx.notify();
    }

    fn preview_next(&mut self, cx: &mut Context<Self>) {
        if !self.can_nav_preview() {
            return;
        }
        if self.preview_index + 1 < self.preview_results.len() {
            self.preview_index += 1;
        } else {
            self.preview_index = 0;
        }
        cx.notify();
    }

    fn open_settings(&mut self, cx: &mut Context<Self>) {
        if self.is_locked() {
            return;
        }
        self.draft_config = self.config.clone();
        self.active_modal = ActiveModal::Settings;
        cx.notify();
    }

    fn save_settings(&mut self, cx: &mut Context<Self>) {
        let patch = self.draft_config.clone();
        self.config = self.draft_config.clone();
        self.capture_table_structure = self.config_bool("table_structure", true);
        self.persist_config_patch(patch);
        self.active_modal = ActiveModal::None;
        cx.notify();
    }

    fn open_crop_modal(&mut self, cx: &mut Context<Self>) {
        if !self.can_crop_ocr() {
            return;
        }
        self.crop_page_index = self
            .crop_page_index
            .min(self.input_preview_paths.len().saturating_sub(1));
        self.crop_selection = RectSelection::default();
        self.crop_result = None;
        self.crop_error = None;
        self.active_modal = ActiveModal::CropSelect;
        cx.notify();
    }

    fn compute_pixel_rect_from_dims(
        img_w: u32,
        img_h: u32,
        canvas_w: f32,
        canvas_h: f32,
        selection: &RectSelection,
    ) -> Option<(i32, i32, i32, i32)> {
        let (left, top, sel_w, sel_h) = selection.normalized_local()?;
        if canvas_w <= 1.0 || canvas_h <= 1.0 || img_w == 0 || img_h == 0 {
            return None;
        }
        let img_aspect = img_w as f32 / img_h as f32;
        let canvas_aspect = canvas_w / canvas_h;
        let (draw_w, draw_h, offset_x, offset_y) = if img_aspect > canvas_aspect {
            let dw = canvas_w;
            let dh = canvas_w / img_aspect;
            (dw, dh, 0.0, (canvas_h - dh) * 0.5)
        } else {
            let dh = canvas_h;
            let dw = canvas_h * img_aspect;
            (dw, dh, (canvas_w - dw) * 0.5, 0.0)
        };
        let scale_x = img_w as f32 / draw_w;
        let scale_y = img_h as f32 / draw_h;

        let rx = ((left - offset_x).max(0.0) * scale_x) as i32;
        let ry = ((top - offset_y).max(0.0) * scale_y) as i32;
        let rx2 = (((left + sel_w) - offset_x).min(draw_w).max(0.0) * scale_x) as i32;
        let ry2 = (((top + sel_h) - offset_y).min(draw_h).max(0.0) * scale_y) as i32;
        let rw = rx2 - rx;
        let rh = ry2 - ry;
        if rw <= 10 || rh <= 0 {
            return None;
        }
        Some((rx, ry, rw, rh))
    }

    fn compute_image_pixel_rect(
        image_path: &str,
        canvas_bounds: Bounds<Pixels>,
        selection: &RectSelection,
    ) -> Option<(i32, i32, i32, i32)> {
        let (img_w, img_h) = image::image_dimensions(image_path).ok()?;
        let cw: f32 = canvas_bounds.size.width.into();
        let ch: f32 = canvas_bounds.size.height.into();
        Self::compute_pixel_rect_from_dims(img_w, img_h, cw, ch, selection)
    }

    fn is_settings_field_enabled(
        field: &SettingsField,
        draft_config: &Map<String, Value>,
        capabilities: &Capabilities,
    ) -> bool {
        if let Some(dep_key) = &field.depends_on {
            let dep_val = draft_config
                .get(dep_key)
                .and_then(Value::as_bool)
                .unwrap_or(false);
            if !dep_val {
                return false;
            }
        }
        if let Some(cap) = &field.requires_capability {
            if cap == "table_structure_ready" && !capabilities.table_structure_ready {
                return false;
            }
        }
        true
    }

    fn run_crop_ocr(&mut self, cx: &mut Context<Self>) {
        if self.crop_busy {
            return;
        }
        let Some(image_path) = self.input_preview_paths.get(self.crop_page_index).cloned() else {
            return;
        };
        let bounds = *self.crop_canvas_bounds.borrow();
        let Some((x, y, w, h)) =
            Self::compute_image_pixel_rect(&image_path, bounds, &self.crop_selection)
        else {
            return;
        };
        let Some(client) = self.backend.clone() else {
            return;
        };
        let output_dir = self
            .config_string("selected_output_path")
            .unwrap_or_else(|| ".".to_string());

        self.crop_busy = true;
        let tx = self.ui_tx.clone();
        thread::spawn(move || {
            let res = client.run_crop_ocr(&image_path, x, y, w, h, &output_dir);
            let _ = tx.send(UiMessage::CropOcrFinished(res));
        });
        cx.notify();
    }

    fn start_capture_mode(&mut self, cx: &mut Context<Self>) {
        if !self.can_capture_ocr() || self.capture_busy {
            return;
        }
        self.capture_error = None;
        self.capture_result = None;
        self.capture_busy = true;
        let tx = self.ui_tx.clone();
        thread::spawn(move || {
            let res = capture_fullscreen();
            let _ = tx.send(UiMessage::CaptureScreenFinished(res));
        });
        cx.notify();
    }

    fn confirm_capture_region(&mut self, cx: &mut Context<Self>) {
        let Some(full_path) = self.capture_fullscreen_path.clone() else {
            return;
        };
        let bounds = *self.capture_canvas_bounds.borrow();
        let Some((x, y, w, h)) = Self::compute_image_pixel_rect(
            &full_path.to_string_lossy(),
            bounds,
            &self.capture_selection,
        ) else {
            return;
        };
        let rect = CaptureRect {
            x: x.max(0) as u32,
            y: y.max(0) as u32,
            width: w.max(0) as u32,
            height: h.max(0) as u32,
        };
        match crop_captured_image(&full_path, rect) {
            Ok(cropped) => {
                self.capture_last_rect = Some(rect);
                self.capture_cropped_path = Some(cropped);
                self.capture_error = None;
                self.active_modal = ActiveModal::CaptureConfirm;
            }
            Err(err) => {
                self.capture_error = Some(err);
            }
        }
        cx.notify();
    }

    fn run_capture_ocr(&mut self, cx: &mut Context<Self>) {
        if self.capture_busy {
            return;
        }
        let Some(img_path) = self.capture_cropped_path.clone() else {
            return;
        };
        let Some(client) = self.backend.clone() else {
            return;
        };
        let output_dir = self
            .config_string("selected_output_path")
            .unwrap_or_else(|| ".".to_string());
        let enable_table = if self.capabilities.table_structure_ready {
            Some(self.capture_table_structure)
        } else {
            Some(false)
        };
        self.capture_busy = true;
        let tx = self.ui_tx.clone();
        thread::spawn(move || {
            let res =
                client.run_capture_ocr(&img_path.to_string_lossy(), &output_dir, enable_table);
            let _ = tx.send(UiMessage::CaptureOcrFinished(res));
        });
        cx.notify();
    }

    fn copy_text(&mut self, text: String, cx: &mut Context<Self>) {
        if text.is_empty() {
            return;
        }
        cx.write_to_clipboard(ClipboardItem::new_string(text));
        self.copied_notice = Some(if self.locale == "ja" {
            "コピーしました".into()
        } else {
            "Copied".into()
        });
        cx.notify();
    }

    fn handle_key_down(&mut self, event: &KeyDownEvent, _window: &mut Window, cx: &mut Context<Self>) {
        if self.active_modal != ActiveModal::None {
            if event.keystroke.key == "escape" {
                self.active_modal = ActiveModal::None;
                cx.notify();
            }
            return;
        }
        if self.model_loading {
            return;
        }
        let mods = &event.keystroke.modifiers;
        let Some(action) = resolve_main_shortcut(
            &event.keystroke.key,
            mods.control,
            mods.platform,
            mods.shift,
            mods.alt,
        ) else {
            return;
        };

        match action {
            MainShortcutAction::SelectInputFile => self.select_input_file(cx),
            MainShortcutAction::SelectInputDirectory => self.select_input_directory(cx),
            MainShortcutAction::SelectOutputDirectory => self.select_output_directory(cx),
            MainShortcutAction::RunOcr => self.start_ocr(cx),
            MainShortcutAction::CropOcr => self.open_crop_modal(cx),
            MainShortcutAction::StopOcr => self.stop_ocr(cx),
            MainShortcutAction::CustomizeOutput => self.open_settings(cx),
            MainShortcutAction::CaptureOcr => self.start_capture_mode(cx),
            MainShortcutAction::PreviewPrevious => self.preview_prev(cx),
            MainShortcutAction::PreviewNext => self.preview_next(cx),
            MainShortcutAction::ToggleMarkdown => self.toggle_markdown_display(cx),
        }
    }

    // ------------------------------------------------------------------
    // Reusable styled primitives
    // ------------------------------------------------------------------

    fn button(
        id: impl Into<SharedString>,
        label: impl Into<SharedString>,
        enabled: bool,
        primary: bool,
        danger: bool,
        theme: Theme,
        on_click: impl Fn(&mut Self, &mut Window, &mut Context<Self>) + 'static,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let (bg, fg, border) = if !enabled {
            (theme.disabled_bg, theme.disabled_text, theme.border)
        } else if danger {
            (theme.danger, theme.danger_text, theme.danger)
        } else if primary {
            (theme.accent, theme.accent_text, theme.accent)
        } else {
            (theme.surface, theme.text, theme.border)
        };

        let mut el = div()
            .id(id.into())
            .px_3()
            .py_1p5()
            .rounded_md()
            .border_1()
            .border_color(border)
            .bg(bg)
            .text_sm()
            .font_weight(if primary || danger {
                FontWeight::SEMIBOLD
            } else {
                FontWeight::MEDIUM
            })
            .text_color(fg)
            .flex()
            .items_center()
            .justify_center()
            .child(label.into());

        if enabled {
            el = el
                .cursor_pointer()
                .on_click(cx.listener(move |this, _, window, cx| on_click(this, window, cx)));
        }
        el.into_any_element()
    }

    fn checkbox(
        id: impl Into<SharedString>,
        label: impl Into<SharedString>,
        checked: bool,
        enabled: bool,
        theme: Theme,
        on_toggle: impl Fn(&mut Self, &mut Window, &mut Context<Self>) + 'static,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let box_bg = if !enabled {
            theme.disabled_bg
        } else if checked {
            theme.accent
        } else {
            theme.surface
        };
        let box_border = if !enabled {
            theme.border
        } else if checked {
            theme.accent
        } else {
            theme.border
        };
        let text_color = if enabled {
            theme.text
        } else {
            theme.disabled_text
        };

        let mut el = div()
            .id(id.into())
            .flex()
            .items_center()
            .gap_2()
            .py_0p5()
            .child(
                div()
                    .w(px(16.0))
                    .h(px(16.0))
                    .rounded(px(4.0))
                    .border_1()
                    .border_color(box_border)
                    .bg(box_bg)
                    .flex()
                    .items_center()
                    .justify_center()
                    .text_xs()
                    .font_weight(FontWeight::BOLD)
                    .text_color(theme.accent_text)
                    .child(if checked { "✓" } else { "" }),
            )
            .child(
                div()
                    .text_sm()
                    .text_color(text_color)
                    .child(label.into()),
            );

        if enabled {
            el = el
                .cursor_pointer()
                .on_click(cx.listener(move |this, _, window, cx| on_toggle(this, window, cx)));
        }
        el.into_any_element()
    }

    // ------------------------------------------------------------------
    // Update Modal (GUI Self-Update + Upstream OCR Update)
    // ------------------------------------------------------------------

    fn render_update_modal(&self, theme: Theme, cx: &mut Context<Self>) -> AnyElement {
        let is_ja = self.locale == "ja";

        let gui_section = {
            let (status_text, status_color, can_apply, release_opt, html_url) =
                match self.update_check_result.as_ref().map(|r| &r.gui) {
                    None => (
                        if is_ja {
                            "確認中…".to_string()
                        } else {
                            "Checking…".to_string()
                        },
                        theme.text_muted,
                        false,
                        None,
                        format!("https://github.com/{}/releases", crate::updater::GUI_REPO),
                    ),
                    Some(Ok(info)) => {
                        if info.has_update {
                            (
                                if is_ja {
                                    format!("新しいバージョン {} が利用可能", info.tag_name)
                                } else {
                                    format!("New version {} available", info.tag_name)
                                },
                                theme.accent,
                                info.asset_url.is_some(),
                                Some(info.clone()),
                                info.html_url.clone(),
                            )
                        } else {
                            (
                                if is_ja {
                                    format!("最新です ({})", info.tag_name)
                                } else {
                                    format!("Up to date ({})", info.tag_name)
                                },
                                theme.success,
                                false,
                                Some(info.clone()),
                                info.html_url.clone(),
                            )
                        }
                    }
                    Some(Err(err)) => (
                        if is_ja {
                            format!("確認失敗: {}", err)
                        } else {
                            format!("Check failed: {}", err)
                        },
                        theme.warning,
                        false,
                        None,
                        format!("https://github.com/{}/releases", crate::updater::GUI_REPO),
                    ),
                };

            let rel_for_btn = release_opt.clone();
            div()
                .p_3()
                .rounded_lg()
                .border_1()
                .border_color(theme.border)
                .bg(theme.surface_alt)
                .flex()
                .flex_col()
                .gap_2()
                .child(
                    div()
                        .flex()
                        .items_center()
                        .justify_between()
                        .child(
                            div()
                                .text_base()
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(theme.text)
                                .child(if is_ja {
                                    "GUI アプリ本体 (GPUI)"
                                } else {
                                    "GUI Application (GPUI)"
                                }),
                        )
                        .child(
                            div()
                                .text_xs()
                                .text_color(theme.text_muted)
                                .child(format!("v{}", CURRENT_GUI_VERSION)),
                        ),
                )
                .child(div().text_xs().text_color(status_color).child(status_text))
                .child(
                    div()
                        .flex()
                        .items_center()
                        .gap_2()
                        .pt_1()
                        .child(Self::button(
                            "apply-gui-update",
                            if is_ja {
                                "GUI をアップデートして再起動"
                            } else {
                                "Update GUI & Restart"
                            },
                            !self.update_running && !self.ocr_running && can_apply,
                            can_apply,
                            false,
                            theme,
                            move |this, _, cx| {
                                if let Some(rel) = rel_for_btn.clone() {
                                    this.start_gui_self_update(rel, cx);
                                }
                            },
                            cx,
                        ))
                        .child(Self::button(
                            "open-gui-releases",
                            "GitHub Releases",
                            true,
                            false,
                            false,
                            theme,
                            move |_, _, _| {
                                let _ = open::that(&html_url);
                            },
                            cx,
                        )),
                )
        };

        let ocr_section = {
            let (status_text, status_color, has_update, pypi_url) =
                match self.update_check_result.as_ref().map(|r| &r.upstream) {
                    None => (
                        if is_ja {
                            "確認中…".to_string()
                        } else {
                            "Checking…".to_string()
                        },
                        theme.text_muted,
                        false,
                        "https://pypi.org/project/ndlocr-lite/".to_string(),
                    ),
                    Some(Ok(info)) => {
                        if info.has_update {
                            (
                                if is_ja {
                                    format!("本家新バージョン v{} が利用可能", info.latest_version)
                                } else {
                                    format!("Upstream v{} available", info.latest_version)
                                },
                                theme.accent,
                                true,
                                info.url.clone(),
                            )
                        } else {
                            (
                                if is_ja {
                                    format!("最新です (v{})", info.latest_version)
                                } else {
                                    format!("Up to date (v{})", info.latest_version)
                                },
                                theme.success,
                                false,
                                info.url.clone(),
                            )
                        }
                    }
                    Some(Err(err)) => (
                        if is_ja {
                            format!("確認失敗: {}", err)
                        } else {
                            format!("Check failed: {}", err)
                        },
                        theme.warning,
                        false,
                        "https://pypi.org/project/ndlocr-lite/".to_string(),
                    ),
                };

            div()
                .p_3()
                .rounded_lg()
                .border_1()
                .border_color(theme.border)
                .bg(theme.surface_alt)
                .flex()
                .flex_col()
                .gap_2()
                .child(
                    div()
                        .flex()
                        .items_center()
                        .justify_between()
                        .child(
                            div()
                                .text_base()
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(theme.text)
                                .child(if is_ja {
                                    "OCR エンジン本体 (本家 ndlocr-lite)"
                                } else {
                                    "OCR Engine (Upstream ndlocr-lite)"
                                }),
                        )
                        .child(
                            div()
                                .text_xs()
                                .text_color(theme.text_muted)
                                .child(format!("v{}", self.app_version)),
                        ),
                )
                .child(div().text_xs().text_color(status_color).child(status_text))
                .child(
                    div()
                        .flex()
                        .items_center()
                        .gap_2()
                        .pt_1()
                        .child(Self::button(
                            "apply-ocr-update",
                            if is_ja {
                                "OCR 本体をアップデート (venv 内更新)"
                            } else {
                                "Update OCR Engine (venv)"
                            },
                            !self.update_running
                                && !self.ocr_running
                                && self.current_python_path.is_some(),
                            has_update,
                            false,
                            theme,
                            |this, _, cx| this.start_upstream_ocr_update(cx),
                            cx,
                        ))
                        .child(Self::button(
                            "open-pypi-page",
                            "PyPI",
                            true,
                            false,
                            false,
                            theme,
                            move |_, _, _| {
                                let _ = open::that(&pypi_url);
                            },
                            cx,
                        )),
                )
        };

        let show_progress = self.update_running || !self.update_logs.is_empty() || self.update_error.is_some();
        let pct = (self.update_ratio * 100.0).round() as u32;
        let mut log_col = div().flex().flex_col().gap_0p5().w_full();
        for line in self.update_logs.iter().rev().take(12).rev() {
            log_col = log_col.child(
                div()
                    .text_xs()
                    .text_color(theme.text_muted)
                    .child(line.clone()),
            );
        }

        div()
            .id("update-modal-backdrop")
            .absolute()
            .inset_0()
            .bg(theme.overlay_bg)
            .flex()
            .items_center()
            .justify_center()
            .child(
                div()
                    .w(px(640.0))
                    .p_5()
                    .rounded_xl()
                    .bg(theme.surface)
                    .border_1()
                    .border_color(theme.border)
                    .shadow_lg()
                    .flex()
                    .flex_col()
                    .gap_3()
                    .child(
                        div()
                            .text_lg()
                            .font_weight(FontWeight::BOLD)
                            .text_color(theme.text)
                            .child(if is_ja {
                                "アップデート管理"
                            } else {
                                "Software Updates"
                            }),
                    )
                    .child(gui_section)
                    .child(ocr_section)
                    .when(show_progress, |d| {
                        d.child(
                            div()
                                .flex()
                                .flex_col()
                                .gap_1p5()
                                .child(
                                    div()
                                        .flex()
                                        .items_center()
                                        .justify_between()
                                        .child(
                                            div()
                                                .text_xs()
                                                .font_weight(FontWeight::SEMIBOLD)
                                                .text_color(theme.text)
                                                .child(self.update_message.clone()),
                                        )
                                        .child(
                                            div()
                                                .text_xs()
                                                .font_weight(FontWeight::BOLD)
                                                .text_color(theme.accent)
                                                .child(format!("{}%", pct)),
                                        ),
                                )
                                .child(
                                    div()
                                        .w(px(590.0))
                                        .h(px(10.0))
                                        .rounded_full()
                                        .bg(theme.surface_alt)
                                        .border_1()
                                        .border_color(theme.border)
                                        .overflow_hidden()
                                        .child(
                                            div()
                                                .h_full()
                                                .w(px(590.0 * self.update_ratio.clamp(0.0, 1.0)))
                                                .bg(if self.update_error.is_some() {
                                                    theme.danger
                                                } else {
                                                    theme.accent
                                                }),
                                        ),
                                )
                                .child(
                                    div()
                                        .id("update-log-scroll")
                                        .h(px(110.0))
                                        .p_2()
                                        .rounded_md()
                                        .bg(theme.surface_alt)
                                        .border_1()
                                        .border_color(theme.border)
                                        .overflow_y_scroll()
                                        .child(log_col),
                                )
                                .when_some(self.update_error.clone(), |d2, err| {
                                    d2.child(
                                        div()
                                            .p_2()
                                            .rounded_md()
                                            .border_1()
                                            .border_color(theme.danger)
                                            .text_xs()
                                            .text_color(theme.danger)
                                            .child(err),
                                    )
                                }),
                        )
                    })
                    .child(
                        div()
                            .flex()
                            .justify_end()
                            .gap_2()
                            .pt_1()
                            .child(Self::button(
                                "recheck-updates",
                                if is_ja { "再確認" } else { "Check Again" },
                                !self.update_running && !self.update_checking,
                                false,
                                false,
                                theme,
                                |this, _, cx| {
                                    this.update_check_result = None;
                                    this.start_update_check();
                                    cx.notify();
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "close-update-modal",
                                self.tr("common_close", "Close"),
                                !self.update_running,
                                false,
                                false,
                                theme,
                                |this, _, cx| {
                                    this.active_modal = ActiveModal::None;
                                    cx.notify();
                                },
                                cx,
                            )),
                    ),
            )
            .into_any_element()
    }

    // ------------------------------------------------------------------
    // Dynamic Settings Modal (Backend-Driven via settings_schema)
    // ------------------------------------------------------------------

    fn render_settings_field(
        &self,
        field: &SettingsField,
        theme: Theme,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let enabled =
            Self::is_settings_field_enabled(field, &self.draft_config, &self.capabilities);

        let key = field.key.clone();
        let indent_px = if field.indent { px(20.0) } else { px(0.0) };

        match field.field_type.as_str() {
            "bool" => {
                let checked = self
                    .draft_config
                    .get(&field.key)
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                div()
                    .pl(indent_px)
                    .child(Self::checkbox(
                        format!("setting-{}", field.key),
                        field.label.clone(),
                        checked,
                        enabled,
                        theme,
                        move |this, _, cx| {
                            let cur = this
                                .draft_config
                                .get(&key)
                                .and_then(Value::as_bool)
                                .unwrap_or(false);
                            this.draft_config.insert(key.clone(), Value::Bool(!cur));
                            cx.notify();
                        },
                        cx,
                    ))
                    .into_any_element()
            }
            "int" => {
                let cur_val = self
                    .draft_config
                    .get(&field.key)
                    .and_then(Value::as_i64)
                    .unwrap_or(300);
                let min_v = field.min.unwrap_or(72);
                let max_v = field.max.unwrap_or(1200);
                let suffix = field.suffix.clone().unwrap_or_default();
                let key_minus = key.clone();
                let key_plus = key.clone();

                let mut row = div()
                    .pl(indent_px)
                    .flex()
                    .items_center()
                    .gap_2()
                    .py_1()
                    .child(
                        div()
                            .text_sm()
                            .text_color(if enabled {
                                theme.text
                            } else {
                                theme.disabled_text
                            })
                            .child(field.label.clone()),
                    )
                    .child(Self::button(
                        format!("int-minus-{}", field.key),
                        "-50",
                        enabled && cur_val > min_v,
                        false,
                        false,
                        theme,
                        move |this, _, cx| {
                            let v = this
                                .draft_config
                                .get(&key_minus)
                                .and_then(Value::as_i64)
                                .unwrap_or(300);
                            this.draft_config
                                .insert(key_minus.clone(), Value::from((v - 50).max(min_v)));
                            cx.notify();
                        },
                        cx,
                    ))
                    .child(
                        div()
                            .px_3()
                            .py_1()
                            .rounded_md()
                            .border_1()
                            .border_color(theme.border)
                            .bg(theme.surface)
                            .text_sm()
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(if enabled {
                                theme.text
                            } else {
                                theme.disabled_text
                            })
                            .child(format!("{} {}", cur_val, suffix)),
                    )
                    .child(Self::button(
                        format!("int-plus-{}", field.key),
                        "+50",
                        enabled && cur_val < max_v,
                        false,
                        false,
                        theme,
                        move |this, _, cx| {
                            let v = this
                                .draft_config
                                .get(&key_plus)
                                .and_then(Value::as_i64)
                                .unwrap_or(300);
                            this.draft_config
                                .insert(key_plus.clone(), Value::from((v + 50).min(max_v)));
                            cx.notify();
                        },
                        cx,
                    ));

                // Quick DPI presets when key is pdf_resolution
                if field.key == "pdf_resolution" {
                    for preset in [150_i64, 200, 300, 400, 600] {
                        let pk = key.clone();
                        let active = cur_val == preset;
                        row = row.child(Self::button(
                            format!("dpi-preset-{}", preset),
                            format!("{}", preset),
                            enabled,
                            active,
                            false,
                            theme,
                            move |this, _, cx| {
                                this.draft_config.insert(pk.clone(), Value::from(preset));
                                cx.notify();
                            },
                            cx,
                        ));
                    }
                }
                row.into_any_element()
            }
            "select" => {
                let current_val = self
                    .draft_config
                    .get(&field.key)
                    .and_then(Value::as_str)
                    .map(ToString::to_string)
                    .unwrap_or_else(|| {
                        field
                            .options
                            .first()
                            .map(|o| o.value.clone())
                            .unwrap_or_default()
                    });
                let mut opts_row = div().flex().flex_wrap().items_center().gap_1p5();
                for opt in &field.options {
                    let fk = key.clone();
                    let val = opt.value.clone();
                    let active = current_val == opt.value;
                    opts_row = opts_row.child(Self::button(
                        format!("select-{}-{}", field.key, opt.value),
                        opt.label.clone(),
                        enabled,
                        active,
                        false,
                        theme,
                        move |this, _, cx| {
                            this.draft_config.insert(fk.clone(), Value::String(val.clone()));
                            cx.notify();
                        },
                        cx,
                    ));
                }
                div()
                    .pl(indent_px)
                    .py_1()
                    .flex()
                    .flex_col()
                    .gap_1p5()
                    .child(
                        div()
                            .text_sm()
                            .text_color(if enabled {
                                theme.text
                            } else {
                                theme.disabled_text
                            })
                            .child(field.label.clone()),
                    )
                    .child(opts_row)
                    .into_any_element()
            }
            _ => div().into_any_element(),
        }
    }

    fn render_licenses_modal(&self, theme: Theme, cx: &mut Context<Self>) -> AnyElement {
        let is_ja = self.locale == "ja";
        let mut body = div().flex().flex_col().gap_1().w_full();
        for line in THIRD_PARTY_LICENSES_TEXT.lines() {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                body = body.child(div().h(px(4.0)));
                continue;
            }
            if trimmed == "---" {
                body = body.child(div().w_full().h(px(1.0)).my_1().bg(theme.border));
                continue;
            }
            if let Some(rest) = trimmed.strip_prefix("# ") {
                body = body.child(
                    div()
                        .text_base()
                        .font_weight(FontWeight::BOLD)
                        .text_color(theme.text)
                        .child(SharedString::from(rest.to_string())),
                );
            } else if let Some(rest) = trimmed.strip_prefix("## ") {
                body = body.child(
                    div()
                        .pt_1()
                        .text_sm()
                        .font_weight(FontWeight::BOLD)
                        .text_color(theme.accent)
                        .child(SharedString::from(rest.to_string())),
                );
            } else if let Some(rest) = trimmed.strip_prefix("### ") {
                body = body.child(
                    div()
                        .text_xs()
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(theme.text)
                        .child(SharedString::from(rest.to_string())),
                );
            } else {
                body = body.child(
                    div()
                        .text_xs()
                        .text_color(theme.text_muted)
                        .child(SharedString::from(line.to_string())),
                );
            }
        }

        div()
            .id("licenses-modal-backdrop")
            .absolute()
            .inset_0()
            .bg(theme.overlay_bg)
            .flex()
            .items_center()
            .justify_center()
            .child(
                div()
                    .w(px(760.0))
                    .max_h(px(720.0))
                    .p_5()
                    .rounded_xl()
                    .bg(theme.surface)
                    .border_1()
                    .border_color(theme.border)
                    .shadow_lg()
                    .flex()
                    .flex_col()
                    .gap_3()
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .child(
                                div()
                                    .text_lg()
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(theme.text)
                                    .child(if is_ja {
                                        "ライセンス・クレジット表示"
                                    } else {
                                        "Licenses & Third-Party Credits"
                                    }),
                            )
                            .child(
                                div()
                                    .text_xs()
                                    .text_color(theme.text_muted)
                                    .child(format!(
                                        "NDLOCR-Lite Alt v{} (Apache-2.0) / Engine v{}",
                                        CURRENT_GUI_VERSION, self.app_version
                                    )),
                            ),
                    )
                    .child(
                        div()
                            .p_2()
                            .rounded_md()
                            .bg(theme.surface_alt)
                            .border_1()
                            .border_color(theme.border)
                            .text_xs()
                            .text_color(theme.text)
                            .child(if is_ja {
                                "本アプリは独立した非公式 OSS（Apache-2.0）です。実行時に無改変利用する本家 ndlocr-lite（CC BY 4.0・国立国会図書館）、DEIMv2（Apache-2.0）、DINOv3 蒸留モデル（Meta DINOv3 License）、PARSeq（Apache-2.0）および各依存ライブラリのライセンス・商用利用条件を以下に表示します。"
                            } else {
                                "Independent unofficial OSS (Apache-2.0). Below are the attributions and commercial-use terms for upstream ndl-lab/ndlocr-lite (CC BY 4.0, NDL), DEIMv2 (Apache-2.0), DINOv3 backbone (Meta DINOv3 License), PARSeq (Apache-2.0), and all Rust/Python dependencies."
                            }),
                    )
                    .child(
                        div()
                            .id("licenses-scroll")
                            .h(px(430.0))
                            .p_3()
                            .rounded_md()
                            .bg(theme.surface_alt)
                            .border_1()
                            .border_color(theme.border)
                            .overflow_y_scroll()
                            .child(body),
                    )
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .gap_2()
                            .child(
                                div()
                                    .flex()
                                    .items_center()
                                    .gap_2()
                                    .child(Self::button(
                                        "open-upstream-ndl-btn",
                                        "ndl-lab/ndlocr-lite (CC BY 4.0)",
                                        true,
                                        false,
                                        false,
                                        theme,
                                        |_, _, _| {
                                            let _ = open::that("https://github.com/ndl-lab/ndlocr-lite");
                                        },
                                        cx,
                                    ))
                                    .child(Self::button(
                                        "open-dinov3-license-btn",
                                        "Meta DINOv3 License",
                                        true,
                                        false,
                                        false,
                                        theme,
                                        |_, _, _| {
                                            let _ = open::that(
                                                "https://github.com/facebookresearch/dinov3/blob/main/LICENSE.md",
                                            );
                                        },
                                        cx,
                                    )),
                            )
                            .child(Self::button(
                                "close-licenses-modal-btn",
                                if is_ja { "閉じる" } else { "Close" },
                                true,
                                true,
                                false,
                                theme,
                                |this, _, cx| {
                                    this.active_modal = ActiveModal::None;
                                    cx.notify();
                                },
                                cx,
                            )),
                    ),
            )
            .into_any_element()
    }

    fn render_settings_modal(&self, theme: Theme, cx: &mut Context<Self>) -> AnyElement {
        let mut sections_col = div().flex().flex_col().gap_3().w_full();
        for section in &self.settings_schema.sections {
            let mut fields_box = if section.layout == "grid" {
                div().flex().flex_wrap().gap_3()
            } else {
                div().flex().flex_col().gap_1p5()
            };
            for field in &section.fields {
                fields_box = fields_box.child(self.render_settings_field(field, theme, cx));
            }

            sections_col = sections_col.child(
                div()
                    .p_3()
                    .rounded_lg()
                    .border_1()
                    .border_color(theme.border)
                    .bg(theme.surface_alt)
                    .flex()
                    .flex_col()
                    .gap_2()
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .child(
                                div()
                                    .text_base()
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(theme.text)
                                    .child(section.title.clone()),
                            )
                            .child(
                                div()
                                    .text_xs()
                                    .text_color(theme.text_muted)
                                    .child(section.description.clone()),
                            ),
                    )
                    .child(div().w_full().h(px(1.0)).bg(theme.border))
                    .child(fields_box),
            );
        }

        div()
            .id("settings-modal-backdrop")
            .absolute()
            .inset_0()
            .bg(theme.overlay_bg)
            .flex()
            .items_center()
            .justify_center()
            .child(
                div()
                    .w(px(780.0))
                    .max_h(px(720.0))
                    .p_5()
                    .rounded_xl()
                    .bg(theme.surface)
                    .border_1()
                    .border_color(theme.border)
                    .shadow_lg()
                    .flex()
                    .flex_col()
                    .gap_3()
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .gap_1()
                            .child(
                                div()
                                    .text_lg()
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(theme.text)
                                    .child(self.tr("customize_dlg_modal_title", "Output settings")),
                            )
                            .child(
                                div()
                                    .text_xs()
                                    .text_color(theme.text_muted)
                                    .child(self.tr("customize_dlg_modal_explain", "")),
                            ),
                    )
                    .child(
                        div()
                            .id("settings-scroll")
                            .flex_1()
                            .overflow_y_scroll()
                            .child(sections_col),
                    )
                    .child(
                        div()
                            .flex()
                            .justify_end()
                            .gap_2()
                            .pt_2()
                            .child(Self::button(
                                "settings-cancel",
                                self.tr("common_cancel", "Cancel"),
                                true,
                                false,
                                false,
                                theme,
                                |this, _, cx| {
                                    this.active_modal = ActiveModal::None;
                                    cx.notify();
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "settings-save",
                                self.tr("customize_save", "Save settings"),
                                true,
                                true,
                                false,
                                theme,
                                |this, _, cx| this.save_settings(cx),
                                cx,
                            )),
                    ),
            )
            .into_any_element()
    }

    // ------------------------------------------------------------------
    // Interactive Selection Canvas (shared by Crop & Capture region modals)
    // ------------------------------------------------------------------

    fn render_selectable_image_canvas(
        &self,
        id: &'static str,
        image_path: String,
        width_px: f32,
        height_px: f32,
        bounds_cell: Rc<RefCell<Bounds<Pixels>>>,
        selection: &RectSelection,
        border_hex: u32,
        is_capture: bool,
        theme: Theme,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let bounds_for_canvas = Rc::clone(&bounds_cell);
        let bounds_down = Rc::clone(&bounds_cell);
        let bounds_move = Rc::clone(&bounds_cell);

        let mut stack = div()
            .id(id)
            .relative()
            .w(px(width_px))
            .h(px(height_px))
            .bg(theme.surface_alt)
            .border_1()
            .border_color(theme.border)
            .rounded_md()
            .overflow_hidden()
            .cursor_crosshair()
            .child(
                img(PathBuf::from(image_path))
                    .w_full()
                    .h_full()
                    .object_fit(ObjectFit::Contain),
            )
            .child(
                canvas(
                    move |bounds, _, _| {
                        *bounds_for_canvas.borrow_mut() = bounds;
                    },
                    |_, _, _, _| {},
                )
                .absolute()
                .inset_0(),
            )
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(move |this, ev: &MouseDownEvent, _, cx| {
                    let b = *bounds_down.borrow();
                    let local = Point {
                        x: ev.position.x - b.origin.x,
                        y: ev.position.y - b.origin.y,
                    };
                    let sel = if is_capture {
                        &mut this.capture_selection
                    } else {
                        &mut this.crop_selection
                    };
                    sel.start = local;
                    sel.current = local;
                    sel.dragging = true;
                    sel.active = true;
                    cx.notify();
                }),
            )
            .on_mouse_move(cx.listener(move |this, ev: &MouseMoveEvent, _, cx| {
                let sel = if is_capture {
                    &mut this.capture_selection
                } else {
                    &mut this.crop_selection
                };
                if !sel.dragging {
                    return;
                }
                let b = *bounds_move.borrow();
                sel.current = Point {
                    x: ev.position.x - b.origin.x,
                    y: ev.position.y - b.origin.y,
                };
                cx.notify();
            }))
            .on_mouse_up(
                MouseButton::Left,
                cx.listener(move |this, _ev: &MouseUpEvent, _, cx| {
                    let sel = if is_capture {
                        &mut this.capture_selection
                    } else {
                        &mut this.crop_selection
                    };
                    sel.dragging = false;
                    cx.notify();
                }),
            );

        if let Some((left, top, width, height)) = selection.normalized_local() {
            stack = stack.child(
                div()
                    .absolute()
                    .left(px(left))
                    .top(px(top))
                    .w(px(width))
                    .h(px(height))
                    .border_2()
                    .border_color(rgb(border_hex))
                    .bg(rgba((border_hex << 8) | 0x2a)),
            );
        }

        stack.into_any_element()
    }

    // ------------------------------------------------------------------
    // Crop Modals (Select, Zoom, Result)
    // ------------------------------------------------------------------

    fn render_crop_modal(&self, theme: Theme, cx: &mut Context<Self>) -> AnyElement {
        let image_path = self
            .input_preview_paths
            .get(self.crop_page_index)
            .cloned()
            .unwrap_or_default();
        let has_selection = self.crop_selection.normalized_local().is_some();

        div()
            .id("crop-modal-backdrop")
            .absolute()
            .inset_0()
            .bg(theme.overlay_bg)
            .flex()
            .items_center()
            .justify_center()
            .child(
                div()
                    .p_5()
                    .rounded_xl()
                    .bg(theme.surface)
                    .border_1()
                    .border_color(theme.border)
                    .shadow_lg()
                    .flex()
                    .flex_col()
                    .gap_3()
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .child(
                                div()
                                    .text_base()
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(theme.text)
                                    .child(format!(
                                        "{} ({}/{})",
                                        self.tr("imageselector_cropocr_btn", "Crop OCR"),
                                        self.crop_page_index + 1,
                                        self.input_preview_paths.len().max(1)
                                    )),
                            )
                            .child(
                                div()
                                    .text_xs()
                                    .text_color(theme.text_muted)
                                    .child(if self.locale == "ja" {
                                        "画像上をドラッグして範囲を選択してください"
                                    } else {
                                        "Drag on the image to select a region"
                                    }),
                            ),
                    )
                    .child(self.render_selectable_image_canvas(
                        "crop-canvas",
                        image_path,
                        680.0,
                        480.0,
                        Rc::clone(&self.crop_canvas_bounds),
                        &self.crop_selection,
                        0x2563eb,
                        false,
                        theme,
                        cx,
                    ))
                    .child(
                        div()
                            .flex()
                            .justify_end()
                            .gap_2()
                            .child(Self::button(
                                "crop-zoom",
                                self.tr("imageselector_zoom_btn", "Zoom"),
                                !self.crop_busy,
                                false,
                                false,
                                theme,
                                |this, _, cx| {
                                    this.active_modal = ActiveModal::CropZoom;
                                    cx.notify();
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "crop-prev",
                                self.tr("imageselector_prev_btn", "Prev Image"),
                                !self.crop_busy && self.input_preview_paths.len() > 1,
                                false,
                                false,
                                theme,
                                |this, _, cx| {
                                    if this.crop_page_index > 0 {
                                        this.crop_page_index -= 1;
                                    } else {
                                        this.crop_page_index =
                                            this.input_preview_paths.len().saturating_sub(1);
                                    }
                                    this.crop_selection = RectSelection::default();
                                    cx.notify();
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "crop-next",
                                self.tr("imageselector_next_btn", "Next Image"),
                                !self.crop_busy && self.input_preview_paths.len() > 1,
                                false,
                                false,
                                theme,
                                |this, _, cx| {
                                    if this.crop_page_index + 1 < this.input_preview_paths.len() {
                                        this.crop_page_index += 1;
                                    } else {
                                        this.crop_page_index = 0;
                                    }
                                    this.crop_selection = RectSelection::default();
                                    cx.notify();
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "crop-run",
                                if self.crop_busy {
                                    "OCR...".to_string()
                                } else {
                                    self.tr("imageselector_cropocr_btn", "Crop OCR")
                                },
                                !self.crop_busy && has_selection,
                                true,
                                false,
                                theme,
                                |this, _, cx| this.run_crop_ocr(cx),
                                cx,
                            ))
                            .child(Self::button(
                                "crop-cancel",
                                self.tr("common_cancel", "Cancel"),
                                !self.crop_busy,
                                false,
                                false,
                                theme,
                                |this, _, cx| {
                                    this.active_modal = ActiveModal::None;
                                    cx.notify();
                                },
                                cx,
                            )),
                    ),
            )
            .into_any_element()
    }

    fn render_crop_zoom_modal(&self, theme: Theme, cx: &mut Context<Self>) -> AnyElement {
        let image_path = self
            .input_preview_paths
            .get(self.crop_page_index)
            .cloned()
            .unwrap_or_default();
        div()
            .id("crop-zoom-backdrop")
            .absolute()
            .inset_0()
            .bg(theme.overlay_bg)
            .flex()
            .items_center()
            .justify_center()
            .child(
                div()
                    .w(px(900.0))
                    .h(px(720.0))
                    .p_4()
                    .rounded_xl()
                    .bg(theme.surface)
                    .border_1()
                    .border_color(theme.border)
                    .flex()
                    .flex_col()
                    .gap_3()
                    .child(
                        div()
                            .id("crop-zoom-scroll")
                            .flex_1()
                            .overflow_scroll()
                            .bg(theme.surface_alt)
                            .rounded_md()
                            .child(
                                img(PathBuf::from(image_path))
                                    .w(px(1400.0))
                                    .object_fit(ObjectFit::Contain),
                            ),
                    )
                    .child(
                        div().flex().justify_end().child(Self::button(
                            "crop-zoom-close",
                            self.tr("common_close", "Close"),
                            true,
                            false,
                            false,
                            theme,
                            |this, _, cx| {
                                this.active_modal = ActiveModal::CropSelect;
                                cx.notify();
                            },
                            cx,
                        )),
                    ),
            )
            .into_any_element()
    }

    fn render_crop_result_modal(&self, theme: Theme, cx: &mut Context<Self>) -> AnyElement {
        let use_md = self.config_bool("result_markdown_display", false);
        let (img_path, plain, md, elapsed) = if let Some(res) = &self.crop_result {
            (
                Some(res.crop_image_path.clone()),
                res.plain_text.clone(),
                res.markdown_text.clone(),
                format!("{:.2} sec", res.elapsed),
            )
        } else {
            let err = self.crop_error.clone().unwrap_or_default();
            (None, err.clone(), err, String::new())
        };
        let copy_src = if use_md { md.clone() } else { plain.clone() };

        div()
            .id("crop-result-backdrop")
            .absolute()
            .inset_0()
            .bg(theme.overlay_bg)
            .flex()
            .items_center()
            .justify_center()
            .child(
                div()
                    .w(px(860.0))
                    .h(px(520.0))
                    .p_5()
                    .rounded_xl()
                    .bg(theme.surface)
                    .border_1()
                    .border_color(theme.border)
                    .shadow_lg()
                    .flex()
                    .flex_col()
                    .gap_3()
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .child(
                                div()
                                    .text_lg()
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(theme.text)
                                    .child(self.tr("imageselector_result_title", "OCR Result")),
                            )
                            .child(div().text_xs().text_color(theme.text_muted).child(elapsed)),
                    )
                    .child(
                        div()
                            .flex_1()
                            .flex()
                            .gap_3()
                            .min_h_0()
                            .child(
                                div()
                                    .w(px(300.0))
                                    .h_full()
                                    .rounded_md()
                                    .border_1()
                                    .border_color(theme.border)
                                    .bg(theme.surface_alt)
                                    .flex()
                                    .items_center()
                                    .justify_center()
                                    .child(if let Some(p) = img_path {
                                        img(PathBuf::from(p))
                                            .w_full()
                                            .h_full()
                                            .object_fit(ObjectFit::Contain)
                                            .into_any_element()
                                    } else {
                                        div().into_any_element()
                                    }),
                            )
                            .child(
                                div()
                                    .flex_1()
                                    .h_full()
                                    .flex()
                                    .flex_col()
                                    .gap_2()
                                    .child(
                                        div()
                                            .flex()
                                            .items_center()
                                            .justify_between()
                                            .child(Self::checkbox(
                                                "crop-res-md-toggle",
                                                self.tr(
                                                    "preview_markdown_switch",
                                                    "Formatted view (Markdown)",
                                                ),
                                                use_md,
                                                true,
                                                theme,
                                                |this, _, cx| this.toggle_markdown_display(cx),
                                                cx,
                                            ))
                                            .child(Self::button(
                                                "crop-res-copy",
                                                if self.locale == "ja" { "コピー" } else { "Copy" },
                                                !copy_src.is_empty(),
                                                false,
                                                false,
                                                theme,
                                                move |this, _, cx| {
                                                    this.copy_text(copy_src.clone(), cx)
                                                },
                                                cx,
                                            )),
                                    )
                                    .child(
                                        div()
                                            .id("crop-res-text-scroll")
                                            .flex_1()
                                            .p_3()
                                            .rounded_md()
                                            .border_1()
                                            .border_color(theme.border)
                                            .bg(theme.surface_alt)
                                            .overflow_y_scroll()
                                            .child(render_result_text(&plain, &md, use_md, theme)),
                                    ),
                            ),
                    )
                    .child(
                        div().flex().justify_end().child(Self::button(
                            "crop-res-ok",
                            self.tr("ok_label", "OK"),
                            true,
                            true,
                            false,
                            theme,
                            |this, _, cx| {
                                this.active_modal = ActiveModal::CropSelect;
                                cx.notify();
                            },
                            cx,
                        )),
                    ),
            )
            .into_any_element()
    }

    // ------------------------------------------------------------------
    // Capture Modals (Region Select, Confirm, Result)
    // ------------------------------------------------------------------

    fn render_capture_region_modal(&self, theme: Theme, cx: &mut Context<Self>) -> AnyElement {
        let full_path = self
            .capture_fullscreen_path
            .as_ref()
            .map(|p| p.to_string_lossy().to_string())
            .unwrap_or_default();
        let has_sel = self.capture_selection.normalized_local().is_some();

        div()
            .id("capture-select-backdrop")
            .absolute()
            .inset_0()
            .bg(theme.overlay_bg)
            .flex()
            .items_center()
            .justify_center()
            .child(
                div()
                    .p_5()
                    .rounded_xl()
                    .bg(theme.surface)
                    .border_1()
                    .border_color(theme.border)
                    .shadow_lg()
                    .flex()
                    .flex_col()
                    .gap_3()
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .child(
                                div()
                                    .text_base()
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(theme.text)
                                    .child(self.tr("main_cap_btn", "ScreenCapture Mode")),
                            )
                            .child(
                                div()
                                    .text_xs()
                                    .text_color(theme.text_muted)
                                    .child(if self.locale == "ja" {
                                        "キャプチャする範囲をドラッグで囲ってください"
                                    } else {
                                        "Drag to select the screen area to capture"
                                    }),
                            ),
                    )
                    .child(self.render_selectable_image_canvas(
                        "capture-canvas",
                        full_path,
                        760.0,
                        460.0,
                        Rc::clone(&self.capture_canvas_bounds),
                        &self.capture_selection,
                        0xdc2626,
                        true,
                        theme,
                        cx,
                    ))
                    .child(
                        div()
                            .flex()
                            .justify_end()
                            .gap_2()
                            .child(Self::button(
                                "cap-sel-cancel",
                                self.tr("common_cancel", "Cancel"),
                                true,
                                false,
                                false,
                                theme,
                                |this, _, cx| {
                                    this.active_modal = ActiveModal::None;
                                    cx.notify();
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "cap-sel-confirm",
                                if self.locale == "ja" {
                                    "この範囲で決定"
                                } else {
                                    "Use Region"
                                },
                                has_sel,
                                true,
                                false,
                                theme,
                                |this, _, cx| this.confirm_capture_region(cx),
                                cx,
                            )),
                    ),
            )
            .into_any_element()
    }

    fn render_capture_confirm_modal(&self, theme: Theme, cx: &mut Context<Self>) -> AnyElement {
        let img_path = self.capture_cropped_path.clone();
        div()
            .id("capture-confirm-backdrop")
            .absolute()
            .inset_0()
            .bg(theme.overlay_bg)
            .flex()
            .items_center()
            .justify_center()
            .child(
                div()
                    .w(px(560.0))
                    .p_5()
                    .rounded_xl()
                    .bg(theme.surface)
                    .border_1()
                    .border_color(theme.border)
                    .shadow_lg()
                    .flex()
                    .flex_col()
                    .gap_3()
                    .child(
                        div()
                            .text_lg()
                            .font_weight(FontWeight::BOLD)
                            .text_color(theme.text)
                            .child(self.tr("capturetool_result_title", "Captured Image")),
                    )
                    .child(
                        div()
                            .w_full()
                            .h(px(320.0))
                            .rounded_md()
                            .border_1()
                            .border_color(theme.border)
                            .bg(theme.surface_alt)
                            .flex()
                            .items_center()
                            .justify_center()
                            .child(if let Some(p) = img_path {
                                img(p)
                                    .w_full()
                                    .h_full()
                                    .object_fit(ObjectFit::Contain)
                                    .into_any_element()
                            } else {
                                div().into_any_element()
                            }),
                    )
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .child(
                                div()
                                    .flex()
                                    .flex_col()
                                    .gap_1()
                                    .child(Self::checkbox(
                                        "cap-fix-region",
                                        self.tr("capturetool_fixregion", "Fix Region"),
                                        self.capture_fixed_region,
                                        self.capture_last_rect.is_some(),
                                        theme,
                                        |this, _, cx| {
                                            this.capture_fixed_region = !this.capture_fixed_region;
                                            cx.notify();
                                        },
                                        cx,
                                    ))
                                    .when(self.capabilities.table_structure_available, |d| {
                                        d.child(Self::checkbox(
                                            "cap-table-struct",
                                            self.tr(
                                                "capture_table_structure_label",
                                                "Table structure",
                                            ),
                                            self.capture_table_structure,
                                            self.capabilities.table_structure_ready,
                                            theme,
                                            |this, _, cx| {
                                                this.capture_table_structure =
                                                    !this.capture_table_structure;
                                                cx.notify();
                                            },
                                            cx,
                                        ))
                                    }),
                            )
                            .child(
                                div()
                                    .flex()
                                    .gap_2()
                                    .child(Self::button(
                                        "cap-retry",
                                        self.tr("capturetool_retry_btn", "Retake"),
                                        !self.capture_busy,
                                        false,
                                        false,
                                        theme,
                                        |this, _, cx| this.start_capture_mode(cx),
                                        cx,
                                    ))
                                    .child(Self::button(
                                        "cap-run",
                                        if self.capture_busy {
                                            "OCR...".to_string()
                                        } else {
                                            self.tr("capturetool_ocr_button", "OCR")
                                        },
                                        !self.capture_busy,
                                        true,
                                        false,
                                        theme,
                                        |this, _, cx| this.run_capture_ocr(cx),
                                        cx,
                                    ))
                                    .child(Self::button(
                                        "cap-close",
                                        self.tr("common_close", "Close"),
                                        !self.capture_busy,
                                        false,
                                        false,
                                        theme,
                                        |this, _, cx| {
                                            this.active_modal = ActiveModal::None;
                                            cx.notify();
                                        },
                                        cx,
                                    )),
                            ),
                    ),
            )
            .into_any_element()
    }

    fn render_capture_result_modal(&self, theme: Theme, cx: &mut Context<Self>) -> AnyElement {
        let use_md = self.config_bool("result_markdown_display", false);
        let (img_path, plain, md, elapsed) = if let Some(res) = &self.capture_result {
            (
                Some(PathBuf::from(&res.image_path)),
                res.plain_text.clone(),
                res.markdown_text.clone(),
                format!("{:.2} sec", res.elapsed),
            )
        } else {
            let err = self.capture_error.clone().unwrap_or_default();
            (self.capture_cropped_path.clone(), err.clone(), err, String::new())
        };
        let copy_src = if use_md { md.clone() } else { plain.clone() };

        div()
            .id("capture-result-backdrop")
            .absolute()
            .inset_0()
            .bg(theme.overlay_bg)
            .flex()
            .items_center()
            .justify_center()
            .child(
                div()
                    .w(px(860.0))
                    .h(px(520.0))
                    .p_5()
                    .rounded_xl()
                    .bg(theme.surface)
                    .border_1()
                    .border_color(theme.border)
                    .shadow_lg()
                    .flex()
                    .flex_col()
                    .gap_3()
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .child(
                                div()
                                    .text_lg()
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(theme.text)
                                    .child(self.tr("capturetool_resultocr_title", "OCR Result")),
                            )
                            .child(div().text_xs().text_color(theme.text_muted).child(elapsed)),
                    )
                    .child(
                        div()
                            .flex_1()
                            .flex()
                            .gap_3()
                            .min_h_0()
                            .child(
                                div()
                                    .w(px(300.0))
                                    .h_full()
                                    .rounded_md()
                                    .border_1()
                                    .border_color(theme.border)
                                    .bg(theme.surface_alt)
                                    .flex()
                                    .items_center()
                                    .justify_center()
                                    .child(if let Some(p) = img_path {
                                        img(p)
                                            .w_full()
                                            .h_full()
                                            .object_fit(ObjectFit::Contain)
                                            .into_any_element()
                                    } else {
                                        div().into_any_element()
                                    }),
                            )
                            .child(
                                div()
                                    .flex_1()
                                    .h_full()
                                    .flex()
                                    .flex_col()
                                    .gap_2()
                                    .child(
                                        div()
                                            .flex()
                                            .items_center()
                                            .justify_between()
                                            .child(Self::checkbox(
                                                "cap-res-md-toggle",
                                                self.tr(
                                                    "preview_markdown_switch",
                                                    "Formatted view (Markdown)",
                                                ),
                                                use_md,
                                                true,
                                                theme,
                                                |this, _, cx| this.toggle_markdown_display(cx),
                                                cx,
                                            ))
                                            .child(Self::button(
                                                "cap-res-copy",
                                                if self.locale == "ja" { "コピー" } else { "Copy" },
                                                !copy_src.is_empty(),
                                                false,
                                                false,
                                                theme,
                                                move |this, _, cx| {
                                                    this.copy_text(copy_src.clone(), cx)
                                                },
                                                cx,
                                            )),
                                    )
                                    .child(
                                        div()
                                            .id("cap-res-text-scroll")
                                            .flex_1()
                                            .p_3()
                                            .rounded_md()
                                            .border_1()
                                            .border_color(theme.border)
                                            .bg(theme.surface_alt)
                                            .overflow_y_scroll()
                                            .child(render_result_text(&plain, &md, use_md, theme)),
                                    ),
                            ),
                    )
                    .child(
                        div().flex().justify_end().child(Self::button(
                            "cap-res-close",
                            self.tr("common_close", "Close"),
                            true,
                            true,
                            false,
                            theme,
                            |this, _, cx| {
                                this.active_modal = ActiveModal::CaptureConfirm;
                                cx.notify();
                            },
                            cx,
                        )),
                    ),
            )
            .into_any_element()
    }
}

impl Render for AppView {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        if self.pending_quit_for_update {
            self.pending_quit_for_update = false;
            if let Some(client) = self.backend.take() {
                client.shutdown();
            }
            if let Ok(mut guard) = self.backend_slot.lock() {
                *guard = None;
            }
            cx.quit();
        }
        if let Some(py_path) = self.pending_connect_python.take() {
            self.connect_with_python(py_path, window);
        }

        let theme = Theme::from_window(window);

        // First-launch automatic bootstrap screen (progress bar + step checklist + live logs)
        if self.bootstrap_active {
            let pct = (self.bootstrap_ratio * 100.0).round() as u32;
            let bar_width = 560.0_f32;
            let fill_width = bar_width * self.bootstrap_ratio.clamp(0.0, 1.0);
            let is_err = self.bootstrap_error.is_some();

            let mut steps_list = div().flex().flex_col().gap_1p5().w_full();
            for (idx, (ja_label, en_label)) in BOOTSTRAP_STEPS.iter().enumerate() {
                let done = !is_err && (idx < self.bootstrap_step || pct >= 100);
                let active = idx == self.bootstrap_step && pct < 100;
                let (marker, marker_color, text_color) = if done {
                    ("✓", theme.success, theme.text)
                } else if active && is_err {
                    ("✕", theme.danger, theme.danger)
                } else if active {
                    ("●", theme.accent, theme.text)
                } else {
                    ("○", theme.text_muted, theme.text_muted)
                };
                steps_list = steps_list.child(
                    div()
                        .flex()
                        .items_center()
                        .gap_2()
                        .child(
                            div()
                                .w(px(18.0))
                                .text_sm()
                                .font_weight(FontWeight::BOLD)
                                .text_color(marker_color)
                                .child(marker),
                        )
                        .child(
                            div()
                                .text_sm()
                                .font_weight(if active {
                                    FontWeight::SEMIBOLD
                                } else {
                                    FontWeight::NORMAL
                                })
                                .text_color(text_color)
                                .child(format!("{} / {}", ja_label, en_label)),
                        ),
                );
            }

            let mut log_col = div().flex().flex_col().gap_0p5().w_full();
            for line in self.bootstrap_logs.iter().rev().take(18).rev() {
                log_col = log_col.child(
                    div()
                        .text_xs()
                        .text_color(theme.text_muted)
                        .child(line.clone()),
                );
            }

            return div()
                .font(japanese_ui_font())
                .size_full()
                .bg(theme.bg)
                .p_8()
                .flex()
                .flex_col()
                .items_center()
                .justify_center()
                .child(
                    div()
                        .w(px(640.0))
                        .p_6()
                        .rounded_xl()
                        .bg(theme.surface)
                        .border_1()
                        .border_color(if is_err { theme.danger } else { theme.border })
                        .shadow_lg()
                        .flex()
                        .flex_col()
                        .gap_4()
                        .child(
                            div()
                                .flex()
                                .flex_col()
                                .gap_1()
                                .child(
                                    div()
                                        .text_xl()
                                        .font_weight(FontWeight::BOLD)
                                        .text_color(theme.text)
                                        .child("NDLOCR-Lite Alt 初回自動セットアップ"),
                                )
                                .child(
                                    div()
                                        .text_xs()
                                        .text_color(theme.text_muted)
                                        .child("初回のみ Python 実行環境（venv）と OCR パッケージを自動構築します。数分かかる場合があります。"),
                                ),
                        )
                        .child(
                            div()
                                .flex()
                                .flex_col()
                                .gap_1p5()
                                .child(
                                    div()
                                        .flex()
                                        .items_center()
                                        .justify_between()
                                        .child(
                                            div()
                                                .text_sm()
                                                .font_weight(FontWeight::SEMIBOLD)
                                                .text_color(if is_err {
                                                    theme.danger
                                                } else {
                                                    theme.text
                                                })
                                                .child(self.bootstrap_message.clone()),
                                        )
                                        .child(
                                            div()
                                                .text_sm()
                                                .font_weight(FontWeight::BOLD)
                                                .text_color(theme.accent)
                                                .child(format!("{}%", pct)),
                                        ),
                                )
                                .child(
                                    div()
                                        .w(px(bar_width))
                                        .h(px(12.0))
                                        .rounded_full()
                                        .bg(theme.surface_alt)
                                        .border_1()
                                        .border_color(theme.border)
                                        .overflow_hidden()
                                        .child(
                                            div()
                                                .h_full()
                                                .w(px(fill_width))
                                                .bg(if is_err {
                                                    theme.danger
                                                } else {
                                                    theme.accent
                                                }),
                                        ),
                                )
                                .when(!self.bootstrap_target_venv.is_empty(), |d| {
                                    d.child(
                                        div()
                                            .text_xs()
                                            .text_color(theme.text_muted)
                                            .truncate()
                                            .child(format!(
                                                "インストール先: {}",
                                                self.bootstrap_target_venv
                                            )),
                                    )
                                }),
                        )
                        .child(
                            div()
                                .p_3()
                                .rounded_lg()
                                .bg(theme.surface_alt)
                                .border_1()
                                .border_color(theme.border)
                                .child(steps_list),
                        )
                        .child(
                            div()
                                .id("bootstrap-log-scroll")
                                .h(px(160.0))
                                .p_3()
                                .rounded_lg()
                                .bg(theme.surface_alt)
                                .border_1()
                                .border_color(theme.border)
                                .overflow_y_scroll()
                                .child(log_col),
                        )
                        .when_some(self.bootstrap_error.clone(), |d, err| {
                            d.child(
                                div()
                                    .p_3()
                                    .rounded_md()
                                    .border_1()
                                    .border_color(theme.danger)
                                    .bg(theme.surface_alt)
                                    .text_xs()
                                    .text_color(theme.danger)
                                    .child(err),
                            )
                            .child(
                                div().flex().justify_end().child(Self::button(
                                    "retry-bootstrap",
                                    "再試行 / Retry Setup",
                                    true,
                                    true,
                                    false,
                                    theme,
                                    |this, _, cx| {
                                        this.start_bootstrap();
                                        cx.notify();
                                    },
                                    cx,
                                )),
                            )
                        }),
                )
                .into_any_element();
        }

        // Fatal error screen (backend crash)
        if let Some(err) = self.fatal_error.clone() {
            return div()
                .font(japanese_ui_font())
                .size_full()
                .bg(theme.bg)
                .p_8()
                .flex()
                .flex_col()
                .items_center()
                .justify_center()
                .gap_4()
                .child(
                    div()
                        .max_w(px(720.0))
                        .p_6()
                        .rounded_xl()
                        .bg(theme.surface)
                        .border_1()
                        .border_color(theme.danger)
                        .flex()
                        .flex_col()
                        .gap_3()
                        .child(
                            div()
                                .text_lg()
                                .font_weight(FontWeight::BOLD)
                                .text_color(theme.danger)
                                .child("NDLOCR-Lite Python Backend Error"),
                        )
                        .child(
                            div()
                                .p_3()
                                .rounded_md()
                                .bg(theme.surface_alt)
                                .text_xs()
                                .text_color(theme.text)
                                .child(err),
                        )
                        .child(
                            div().flex().justify_end().child(Self::button(
                                "retry-backend",
                                "Retry Backend Connection",
                                true,
                                true,
                                false,
                                theme,
                                |this, window, cx| {
                                    this.connect_or_bootstrap(window);
                                    cx.notify();
                                },
                                cx,
                            )),
                        ),
                )
                .into_any_element();
        }

        let locked = self.is_locked();
        let output_dir_display = self
            .config_string("selected_output_path")
            .unwrap_or_else(|| self.tr("a11y_value_not_selected", "Not selected"));
        let input_display = if self.selected_input_path.is_empty() {
            self.tr("a11y_value_not_selected", "Not selected")
        } else {
            self.selected_input_path.clone()
        };

        let current_preview = self.preview_results.get(self.preview_index).cloned();
        let preview_img_path = current_preview
            .as_ref()
            .map(|p| p.image_path.clone())
            .filter(|s| !s.is_empty())
            .or_else(|| self.input_preview_paths.get(self.preview_index).cloned());
        let preview_name = current_preview
            .as_ref()
            .map(|p| p.display_name.clone())
            .or_else(|| {
                preview_img_path
                    .as_ref()
                    .and_then(|p| std::path::Path::new(p).file_name())
                    .map(|n| n.to_string_lossy().to_string())
            })
            .unwrap_or_else(|| self.tr("a11y_value_not_selected", "Not selected"));
        let preview_plain = current_preview
            .as_ref()
            .map(|p| p.plain_text.clone())
            .unwrap_or_default();
        let preview_md = current_preview
            .as_ref()
            .map(|p| p.markdown_text.clone())
            .unwrap_or_default();
        let use_md = self.config_bool("result_markdown_display", false);
        let copy_payload = if use_md {
            preview_md.clone()
        } else {
            preview_plain.clone()
        };

        // Locale segmented control
        let mut locale_bar = div()
            .flex()
            .rounded_md()
            .border_1()
            .border_color(theme.border)
            .overflow_hidden();
        for loc in self.supported_locales.clone() {
            let active = loc.code == self.locale;
            let code = loc.code.clone();
            let mut seg = div()
                .id(SharedString::from(format!("locale-{}", loc.code)))
                .px_3()
                .py_1()
                .text_sm()
                .bg(if active { theme.accent } else { theme.surface })
                .text_color(if active {
                    theme.accent_text
                } else if locked {
                    theme.disabled_text
                } else {
                    theme.text
                })
                .child(loc.label);
            if !locked {
                seg = seg
                    .cursor_pointer()
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.switch_locale(code.clone(), cx);
                    }));
            }
            locale_bar = locale_bar.child(seg);
        }

        // Progress bar
        let progress_pct_text = self
            .progress_ratio
            .filter(|_| self.model_loading || self.ocr_running)
            .map(|r| format!("{}%", (r.clamp(0.0, 1.0) * 100.0).round() as u32));
        let progress_fill_w = match self.progress_ratio {
            Some(r) => px(260.0 * r.clamp(0.0, 1.0)),
            None => px(80.0),
        };
        let progress_bar = div()
            .flex()
            .items_center()
            .gap_2()
            .child(
                div()
                    .w(px(260.0))
                    .h(px(8.0))
                    .rounded_full()
                    .bg(theme.surface_alt)
                    .border_1()
                    .border_color(theme.border)
                    .overflow_hidden()
                    .child(
                        div()
                            .h_full()
                            .w(progress_fill_w)
                            .bg(if self.model_loading {
                                theme.warning
                            } else if self.ocr_running {
                                theme.accent
                            } else {
                                theme.success
                            }),
                    ),
            )
            .when_some(progress_pct_text, |d, pct| {
                d.child(
                    div()
                        .text_xs()
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(theme.text_muted)
                        .child(pct),
                )
            });

        let open_out_dir = self
            .last_effective_output_dir
            .clone()
            .or_else(|| self.config_string("selected_output_path"));
        let available_gui_update = if !self.update_banner_dismissed {
            self.update_check_result
                .as_ref()
                .and_then(|r| r.gui.as_ref().ok())
                .filter(|g| g.has_update && g.asset_url.is_some())
                .cloned()
        } else {
            None
        };
        let needs_output_dir = !self.has_output();

        let mut root = div()
            .id("ndlocr-root")
            .font(japanese_ui_font())
            .track_focus(&self.focus_handle)
            .on_key_down(cx.listener(Self::handle_key_down))
            .relative()
            .size_full()
            .bg(theme.bg)
            .text_color(theme.text)
            .p_3()
            .flex()
            .flex_col()
            .gap_2()
            // Section 1: App Settings Bar
            .child(
                div()
                    .flex()
                    .items_center()
                    .justify_between()
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap_3()
                            .child(locale_bar)
                            .child(
                                div()
                                    .px_2()
                                    .py_0p5()
                                    .rounded_md()
                                    .bg(theme.surface_alt)
                                    .border_1()
                                    .border_color(theme.border)
                                    .text_xs()
                                    .text_color(theme.text_muted)
                                    .child(format!(
                                        "NDLOCR-Lite Alt v{} / Engine v{}",
                                        CURRENT_GUI_VERSION, self.app_version
                                    )),
                            )
                            .child(Self::button(
                                "open-update-modal-btn",
                                if self.has_any_update() {
                                    if self.locale == "ja" {
                                        "↑ 更新あり"
                                    } else {
                                        "↑ Update Available"
                                    }
                                } else if self.locale == "ja" {
                                    "更新を確認"
                                } else {
                                    "Updates"
                                },
                                !locked,
                                self.has_any_update(),
                                false,
                                theme,
                                |this, _, cx| {
                                    this.active_modal = ActiveModal::Update;
                                    this.update_error = None;
                                    if this.update_check_result.is_none() && !this.update_checking {
                                        this.start_update_check();
                                    }
                                    cx.notify();
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "open-licenses-modal-btn",
                                if self.locale == "ja" {
                                    "ライセンス"
                                } else {
                                    "Licenses"
                                },
                                true,
                                false,
                                false,
                                theme,
                                |this, _, cx| {
                                    this.active_modal = ActiveModal::Licenses;
                                    cx.notify();
                                },
                                cx,
                            )),
                    )
                    .child(
                        div()
                            .text_xs()
                            .text_color(theme.text_muted)
                            .child(format!("Python: {}", self.python_info)),
                    ),
            )
            // Optional Self-Update Banner when a newer GUI release is detected
            .when_some(available_gui_update, |d, rel| {
                let tag = rel.tag_name.clone();
                let rel_for_btn = rel.clone();
                let is_ja = self.locale == "ja";
                d.child(
                    div()
                        .px_3()
                        .py_2()
                        .rounded_lg()
                        .bg(theme.surface)
                        .border_1()
                        .border_color(theme.accent)
                        .flex()
                        .items_center()
                        .justify_between()
                        .gap_3()
                        .child(
                            div()
                                .text_sm()
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(theme.accent)
                                .child(if is_ja {
                                    format!(
                                        "新しいバージョン {} が利用可能です（クリックで自動更新・再起動できます）",
                                        tag
                                    )
                                } else {
                                    format!(
                                        "New version {} is available (one-click self-update & restart)",
                                        tag
                                    )
                                }),
                        )
                        .child(
                            div()
                                .flex()
                                .items_center()
                                .gap_2()
                                .child(Self::button(
                                    "banner-apply-gui-update",
                                    if is_ja {
                                        "今すぐ更新して再起動"
                                    } else {
                                        "Update & Restart"
                                    },
                                    !self.update_running && !self.ocr_running,
                                    true,
                                    false,
                                    theme,
                                    move |this, _, cx| {
                                        this.active_modal = ActiveModal::Update;
                                        this.start_gui_self_update(rel_for_btn.clone(), cx);
                                    },
                                    cx,
                                ))
                                .child(Self::button(
                                    "banner-dismiss-update",
                                    "×",
                                    true,
                                    false,
                                    false,
                                    theme,
                                    |this, _, cx| {
                                        this.update_banner_dismissed = true;
                                        cx.notify();
                                    },
                                    cx,
                                )),
                        ),
                )
            })
            // Section 2: Input Selection (File / Folder / Target Path / Screen Capture)
            .child(
                div()
                    .px_3()
                    .py_2()
                    .rounded_lg()
                    .bg(theme.surface)
                    .border_1()
                    .border_color(theme.border)
                    .flex()
                    .items_center()
                    .gap_2()
                    .child(Self::button(
                        "select-file-btn",
                        self.tr("main_file_upload_btn", "Select Image or PDF"),
                        !locked,
                        false,
                        false,
                        theme,
                        |this, _, cx| this.select_input_file(cx),
                        cx,
                    ))
                    .child(Self::button(
                        "select-dir-btn",
                        self.tr("main_directory_upload_btn", "Select Folder"),
                        !locked,
                        false,
                        false,
                        theme,
                        |this, _, cx| this.select_input_directory(cx),
                        cx,
                    ))
                    .child(
                        div()
                            .pl_1()
                            .text_sm()
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(theme.text_muted)
                            .child(self.tr("main_target_label", "Target Path:")),
                    )
                    .child(
                        div()
                            .flex_1()
                            .min_w_0()
                            .text_sm()
                            .text_color(theme.text)
                            .truncate()
                            .child(input_display),
                    )
                    .child(
                        div()
                            .w(px(1.0))
                            .h_5()
                            .bg(theme.border),
                    )
                    .child(Self::button(
                        "capture-mode-btn",
                        self.tr("main_cap_btn", "ScreenCapture Mode"),
                        self.can_capture_ocr(),
                        false,
                        false,
                        theme,
                        |this, _, cx| this.start_capture_mode(cx),
                        cx,
                    )),
            )
            // Section 3: Output Selection + OCR Execution & Status (compact single panel)
            .child({
                let is_ja = self.locale == "ja";
                let show_output_hint =
                    needs_output_dir && !self.ocr_running && !self.model_loading;
                let status_line_text = if show_output_hint {
                    if is_ja {
                        if self.has_input() {
                            "出力先が未選択です。左のボタンで指定するか、OCR を押すと保存先を選択してそのまま実行できます。".to_string()
                        } else {
                            "出力先フォルダを選択してください（未選択のまま OCR を押しても選択できます）。".to_string()
                        }
                    } else if self.has_input() {
                        "Output folder not set. Pick one on the left, or press OCR to choose and run immediately.".to_string()
                    } else {
                        "Select an output folder (pressing OCR without one will also prompt you).".to_string()
                    }
                } else {
                    self.status_message.clone()
                };

                div()
                    .px_3()
                    .py_2()
                    .rounded_lg()
                    .bg(theme.surface)
                    .border_1()
                    .border_color(if needs_output_dir && self.has_input() {
                        theme.accent
                    } else {
                        theme.border
                    })
                    .flex()
                    .flex_col()
                    .gap_1p5()
                    // Action row: Output selection + Output Settings | OCR / Stop / Crop&OCR
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap_2()
                            .child(Self::button(
                                "select-output-btn",
                                self.tr("main_directory_output_btn", "Select Output Directory"),
                                !locked,
                                needs_output_dir,
                                false,
                                theme,
                                |this, _, cx| this.select_output_directory(cx),
                                cx,
                            ))
                            .child(
                                div()
                                    .pl_1()
                                    .text_sm()
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(theme.text_muted)
                                    .child(self.tr("main_output_label", "Output Path:")),
                            )
                            .child(
                                div()
                                    .flex_1()
                                    .min_w_0()
                                    .text_sm()
                                    .text_color(if needs_output_dir {
                                        theme.accent
                                    } else {
                                        theme.text
                                    })
                                    .truncate()
                                    .child(output_dir_display),
                            )
                            .when_some(open_out_dir, |d, dir_to_open| {
                                d.child(Self::button(
                                    "open-output-folder",
                                    if is_ja {
                                        "フォルダを開く"
                                    } else {
                                        "Open Folder"
                                    },
                                    true,
                                    false,
                                    false,
                                    theme,
                                    move |_, _, _| {
                                        let _ = open::that(&dir_to_open);
                                    },
                                    cx,
                                ))
                            })
                            .child(Self::button(
                                "customize-output-btn",
                                self.tr("main_customize_btn", "Output settings"),
                                !locked,
                                false,
                                false,
                                theme,
                                |this, _, cx| this.open_settings(cx),
                                cx,
                            ))
                            .child(
                                div()
                                    .w(px(1.0))
                                    .h_5()
                                    .bg(theme.border),
                            )
                            .child(Self::button(
                                "run-ocr-btn",
                                self.tr("ocr_btn_label", "OCR"),
                                self.can_run_ocr(),
                                true,
                                false,
                                theme,
                                |this, _, cx| this.start_ocr(cx),
                                cx,
                            ))
                            .child(Self::button(
                                "stop-ocr-btn",
                                self.tr("main_stop_ocr_btn", "Stop OCR"),
                                self.ocr_running && !self.cancel_requested,
                                false,
                                true,
                                theme,
                                |this, _, cx| this.stop_ocr(cx),
                                cx,
                            ))
                            .child(Self::button(
                                "crop-ocr-btn",
                                self.tr("crop_btn_label", "Crop&OCR"),
                                self.can_crop_ocr(),
                                false,
                                false,
                                theme,
                                |this, _, cx| this.open_crop_modal(cx),
                                cx,
                            )),
                    )
                    // Slim status strip: Progress bar + Status/Hint + Save Visualization checkbox
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .gap_3()
                            .child(
                                div()
                                    .flex_1()
                                    .min_w_0()
                                    .flex()
                                    .items_center()
                                    .gap_3()
                                    .child(progress_bar)
                                    .child(
                                        div()
                                            .flex_1()
                                            .min_w_0()
                                            .text_xs()
                                            .text_color(if show_output_hint {
                                                theme.accent
                                            } else {
                                                theme.text_muted
                                            })
                                            .truncate()
                                            .child(status_line_text),
                                    ),
                            )
                            .child(Self::checkbox(
                                "visualize-checkbox",
                                self.tr(
                                    "main_visualize_label",
                                    "Save Visualization Results",
                                ),
                                self.config_bool("visualize", true),
                                !locked,
                                theme,
                                |this, _, cx| this.toggle_visualize(cx),
                                cx,
                            )),
                    )
            })
            // Section 4: Pre-OCR Auto-Detect & Quick Parameter Bar (always visible to prevent preview layout shift)
            .child({
                let is_ja = self.locale == "ja";
                let has_input = self.has_input();
                let quick_enabled = has_input && !locked;
                let pdf_quick_enabled = has_input && self.has_pdf_jobs && !locked;
                let label_color = if has_input {
                    theme.text_muted
                } else {
                    theme.disabled_text
                };
                let pdf_label_color = if pdf_quick_enabled {
                    theme.text_muted
                } else {
                    theme.disabled_text
                };

                let cur_dir = self
                    .config_string("writing_direction")
                    .unwrap_or_else(|| "auto".to_string());
                let cur_pdf_mode = self
                    .config_string("pdf_input_mode")
                    .unwrap_or_else(|| "smart".to_string());
                let cur_ruby_mode = self
                    .config_string("ruby_mode")
                    .unwrap_or_else(|| "ruby".to_string());
                let strip_hf = self.config_bool("strip_headers_footers", true);
                let preserve_layout = self.config_bool("preserve_layout", true);
                let remove_wm = self.config_bool("remove_watermark", false);
                let tbl_on = self.config_bool("table_structure", true);
                let tbl_avail = self.capabilities.table_structure_ready;

                let detected_hint = self.document_analysis.as_ref().and_then(|a| {
                    match a.recommended_writing_direction.as_str() {
                        "vertical" => Some(if is_ja { "→縦書き" } else { "→Vertical" }),
                        "horizontal" => Some(if is_ja { "→横書き" } else { "→Horizontal" }),
                        _ => None,
                    }
                });
                let auto_label = match detected_hint {
                    Some(h) if is_ja => format!("自動 ({})", h),
                    Some(h) => format!("Auto ({})", h),
                    None if is_ja => "自動".to_string(),
                    None => "Auto".to_string(),
                };
                let (summary_text, summary_color) = match self.document_analysis.as_ref() {
                    Some(a) if has_input => (
                        if is_ja {
                            a.summary_ja.clone()
                        } else {
                            a.summary_en.clone()
                        },
                        theme.accent,
                    ),
                    _ if has_input => (
                        if is_ja {
                            "自動判別: 入力ファイルを読み込み済み".to_string()
                        } else {
                            "Auto-detect: Input loaded".to_string()
                        },
                        theme.text_muted,
                    ),
                    _ => (
                        if is_ja {
                            "自動判別: ファイルを選択すると書字方向・PDF種別などを自動判別します".to_string()
                        } else {
                            "Auto-detect: Select a file to detect writing direction and PDF type".to_string()
                        },
                        theme.disabled_text,
                    ),
                };

                div()
                    .px_3()
                    .py_2()
                    .rounded_lg()
                    .bg(if has_input {
                        theme.surface
                    } else {
                        theme.surface_alt
                    })
                    .border_1()
                    .border_color(theme.border)
                    .flex()
                    .flex_col()
                    .gap_1p5()
                    .child(
                        div()
                            .text_xs()
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(summary_color)
                            .truncate()
                            .child(summary_text),
                    )
                    // Row 1: PDF mode (first) + Writing direction (same line)
                    .child(
                        div()
                            .flex()
                            .flex_wrap()
                            .items_center()
                            .gap_2()
                            .child(
                                div()
                                    .text_xs()
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(pdf_label_color)
                                    .child("PDF:"),
                            )
                            .child(Self::button(
                                "quick-pdf-smart",
                                if is_ja { "スマート" } else { "Smart" },
                                pdf_quick_enabled,
                                cur_pdf_mode == "smart",
                                false,
                                theme,
                                |this, _, cx| {
                                    this.set_quick_config(
                                        "pdf_input_mode",
                                        Value::String("smart".into()),
                                        cx,
                                    );
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "quick-pdf-ocr",
                                if is_ja { "全ページOCR" } else { "Full OCR" },
                                pdf_quick_enabled,
                                cur_pdf_mode == "ocr_only",
                                false,
                                theme,
                                |this, _, cx| {
                                    this.set_quick_config(
                                        "pdf_input_mode",
                                        Value::String("ocr_only".into()),
                                        cx,
                                    );
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "quick-pdf-text",
                                if is_ja { "テキスト抽出" } else { "Text Only" },
                                pdf_quick_enabled,
                                cur_pdf_mode == "text_only",
                                false,
                                theme,
                                |this, _, cx| {
                                    this.set_quick_config(
                                        "pdf_input_mode",
                                        Value::String("text_only".into()),
                                        cx,
                                    );
                                },
                                cx,
                            ))
                            .child(
                                div()
                                    .pl_2()
                                    .text_xs()
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(label_color)
                                    .child(if is_ja { "書字方向:" } else { "Direction:" }),
                            )
                            .child(Self::button(
                                "quick-dir-auto",
                                auto_label,
                                quick_enabled,
                                cur_dir == "auto",
                                false,
                                theme,
                                |this, _, cx| {
                                    this.set_quick_config(
                                        "writing_direction",
                                        Value::String("auto".into()),
                                        cx,
                                    );
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "quick-dir-vertical",
                                if is_ja {
                                    "縦書き (右→左)"
                                } else {
                                    "Vertical (R→L)"
                                },
                                quick_enabled,
                                cur_dir == "vertical",
                                false,
                                theme,
                                |this, _, cx| {
                                    this.set_quick_config(
                                        "writing_direction",
                                        Value::String("vertical".into()),
                                        cx,
                                    );
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "quick-dir-horizontal",
                                if is_ja {
                                    "横書き (左→右)"
                                } else {
                                    "Horizontal (L→R)"
                                },
                                quick_enabled,
                                cur_dir == "horizontal",
                                false,
                                theme,
                                |this, _, cx| {
                                    this.set_quick_config(
                                        "writing_direction",
                                        Value::String("horizontal".into()),
                                        cx,
                                    );
                                },
                                cx,
                            )),
                    )
                    // Row 2: Ruby mode + Other toggles on a separate line
                    .child(
                        div()
                            .flex()
                            .flex_wrap()
                            .items_center()
                            .gap_2()
                            .child(
                                div()
                                    .text_xs()
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(label_color)
                                    .child(if is_ja { "ルビ:" } else { "Ruby:" }),
                            )
                            .child(Self::button(
                                "quick-ruby-attach",
                                if is_ja { "付与" } else { "Attach" },
                                quick_enabled,
                                cur_ruby_mode == "ruby",
                                false,
                                theme,
                                |this, _, cx| {
                                    this.set_quick_config(
                                        "ruby_mode",
                                        Value::String("ruby".into()),
                                        cx,
                                    );
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "quick-ruby-strip",
                                if is_ja { "除去" } else { "Strip" },
                                quick_enabled,
                                cur_ruby_mode == "strip",
                                false,
                                theme,
                                |this, _, cx| {
                                    this.set_quick_config(
                                        "ruby_mode",
                                        Value::String("strip".into()),
                                        cx,
                                    );
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "quick-ruby-off",
                                if is_ja { "そのまま" } else { "Off" },
                                quick_enabled,
                                cur_ruby_mode == "off",
                                false,
                                theme,
                                |this, _, cx| {
                                    this.set_quick_config(
                                        "ruby_mode",
                                        Value::String("off".into()),
                                        cx,
                                    );
                                },
                                cx,
                            ))
                            .child(
                                div()
                                    .pl_2()
                                    .text_xs()
                                    .font_weight(FontWeight::SEMIBOLD)
                                    .text_color(label_color)
                                    .child(if is_ja { "その他:" } else { "Other:" }),
                            )
                            .child(Self::button(
                                "quick-toggle-layout",
                                if is_ja {
                                    if preserve_layout {
                                        "レイアウト再現: ON"
                                    } else {
                                        "レイアウト再現: OFF"
                                    }
                                } else if preserve_layout {
                                    "Layout: ON"
                                } else {
                                    "Layout: OFF"
                                },
                                pdf_quick_enabled,
                                preserve_layout,
                                false,
                                theme,
                                move |this, _, cx| {
                                    this.set_quick_config(
                                        "preserve_layout",
                                        Value::Bool(!preserve_layout),
                                        cx,
                                    );
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "quick-toggle-hf",
                                if is_ja {
                                    if strip_hf {
                                        "ヘッダー/フッター分離: ON"
                                    } else {
                                        "ヘッダー/フッター分離: OFF"
                                    }
                                } else if strip_hf {
                                    "Header/Footer Split: ON"
                                } else {
                                    "Header/Footer Split: OFF"
                                },
                                quick_enabled,
                                strip_hf,
                                false,
                                theme,
                                move |this, _, cx| {
                                    this.set_quick_config(
                                        "strip_headers_footers",
                                        Value::Bool(!strip_hf),
                                        cx,
                                    );
                                },
                                cx,
                            ))
                            .child(Self::button(
                                "quick-toggle-watermark",
                                {
                                    let wm_rec = has_input
                                        && self
                                            .document_analysis
                                            .as_ref()
                                            .map(|a| a.watermark_detected)
                                            .unwrap_or(false);
                                    if is_ja {
                                        if remove_wm {
                                            "透かし除去: ON"
                                        } else if wm_rec {
                                            "透かし除去: OFF (推奨)"
                                        } else {
                                            "透かし除去: OFF"
                                        }
                                    } else if remove_wm {
                                        "Watermark: ON"
                                    } else if wm_rec {
                                        "Watermark: OFF (Rec)"
                                    } else {
                                        "Watermark: OFF"
                                    }
                                },
                                quick_enabled,
                                remove_wm,
                                false,
                                theme,
                                move |this, _, cx| {
                                    this.set_quick_config(
                                        "remove_watermark",
                                        Value::Bool(!remove_wm),
                                        cx,
                                    );
                                },
                                cx,
                            ))
                            .when(tbl_avail, |row| {
                                row.child(Self::button(
                                    "quick-toggle-table",
                                    if is_ja {
                                        if tbl_on {
                                            "表構造: ON"
                                        } else {
                                            "表構造: OFF"
                                        }
                                    } else if tbl_on {
                                        "Tables: ON"
                                    } else {
                                        "Tables: OFF"
                                    },
                                    quick_enabled,
                                    tbl_on,
                                    false,
                                    theme,
                                    move |this, _, cx| {
                                        this.set_quick_config(
                                            "table_structure",
                                            Value::Bool(!tbl_on),
                                            cx,
                                        );
                                    },
                                    cx,
                                ))
                            }),
                    )
            })
            // Section 6: Step 4 Preview Area
            .child(
                div()
                    .flex_1()
                    .min_h_0()
                    .p_3()
                    .rounded_lg()
                    .bg(theme.surface)
                    .border_1()
                    .border_color(theme.border)
                    .flex()
                    .flex_col()
                    .gap_2()
                    // Preview top bar
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .justify_between()
                            .gap_2()
                            .child(
                                div()
                                    .flex()
                                    .items_center()
                                    .gap_2()
                                    .child(
                                        div()
                                            .text_sm()
                                            .font_weight(FontWeight::BOLD)
                                            .text_color(theme.text)
                                            .child(self.tr(
                                                "main_preview_label",
                                                "Preview of Result",
                                            )),
                                    )
                                    .child(Self::button(
                                        "preview-prev-btn",
                                        self.tr("main_prev_btn", "Prev Image"),
                                        self.can_nav_preview(),
                                        false,
                                        false,
                                        theme,
                                        |this, _, cx| this.preview_prev(cx),
                                        cx,
                                    ))
                                    .child(Self::button(
                                        "preview-next-btn",
                                        self.tr("main_next_btn", "Next Image"),
                                        self.can_nav_preview(),
                                        false,
                                        false,
                                        theme,
                                        |this, _, cx| this.preview_next(cx),
                                        cx,
                                    ))
                                    .child(
                                        div()
                                            .text_xs()
                                            .text_color(theme.text_muted)
                                            .child(if self.preview_results.is_empty() {
                                                preview_name
                                            } else {
                                                format!(
                                                    "{} ({}/{})",
                                                    preview_name,
                                                    self.preview_index + 1,
                                                    self.preview_results.len()
                                                )
                                            }),
                                    ),
                            )
                            // Zoom controls
                            .child(
                                div()
                                    .flex()
                                    .items_center()
                                    .gap_1()
                                    .child(Self::button(
                                        "zoom-out",
                                        "−",
                                        self.preview_zoom > 1.0,
                                        false,
                                        false,
                                        theme,
                                        |this, _, cx| {
                                            this.preview_zoom =
                                                (this.preview_zoom - 0.5).max(1.0);
                                            cx.notify();
                                        },
                                        cx,
                                    ))
                                    .child(
                                        div()
                                            .px_2()
                                            .text_xs()
                                            .text_color(theme.text_muted)
                                            .child(format!(
                                                "{:.0}%",
                                                self.preview_zoom * 100.0
                                            )),
                                    )
                                    .child(Self::button(
                                        "zoom-in",
                                        "+",
                                        self.preview_zoom < 5.0,
                                        false,
                                        false,
                                        theme,
                                        |this, _, cx| {
                                            this.preview_zoom =
                                                (this.preview_zoom + 0.5).min(5.0);
                                            cx.notify();
                                        },
                                        cx,
                                    ))
                                    .child(Self::button(
                                        "zoom-reset",
                                        "1:1",
                                        (self.preview_zoom - 1.0).abs() > 0.01,
                                        false,
                                        false,
                                        theme,
                                        |this, _, cx| {
                                            this.preview_zoom = 1.0;
                                            cx.notify();
                                        },
                                        cx,
                                    )),
                            ),
                    )
                    // Preview split content (Left: Image, Right: Text/Markdown)
                    .child(
                        div()
                            .flex_1()
                            .min_h_0()
                            .flex()
                            .gap_3()
                            .child({
                                let is_fit_zoom = (self.preview_zoom - 1.0).abs() <= 0.01;
                                let is_zoomed_in = self.preview_zoom > 1.01;
                                div()
                                    .id("preview-image-scroll")
                                    .w(px(460.0))
                                    .h_full()
                                    .p_1()
                                    .rounded_md()
                                    .border_1()
                                    .border_color(theme.border)
                                    .bg(theme.surface_alt)
                                    .when(is_zoomed_in, |d| d.overflow_scroll())
                                    .when(!is_zoomed_in, |d| d.overflow_hidden())
                                    .flex()
                                    .when(!is_zoomed_in, |d| d.items_center().justify_center())
                                    .when(is_zoomed_in, |d| d.items_start().justify_start())
                                    .child(if let Some(path) = preview_img_path {
                                        if is_fit_zoom {
                                            img(PathBuf::from(path))
                                                .size_full()
                                                .object_fit(ObjectFit::Contain)
                                                .into_any_element()
                                        } else {
                                            let base_w = 440.0 * self.preview_zoom;
                                            let base_h = 580.0 * self.preview_zoom;
                                            img(PathBuf::from(path))
                                                .w(px(base_w))
                                                .h(px(base_h))
                                                .object_fit(ObjectFit::Contain)
                                                .into_any_element()
                                        }
                                    } else {
                                        div()
                                            .text_xs()
                                            .text_color(theme.text_muted)
                                            .child(self.tr(
                                                "a11y_main_preview_image",
                                                "OCR input or visualization result image",
                                            ))
                                            .into_any_element()
                                    })
                            })
                            .child(
                                div()
                                    .flex_1()
                                    .h_full()
                                    .min_w_0()
                                    .flex()
                                    .flex_col()
                                    .gap_2()
                                    .child(
                                        div()
                                            .flex()
                                            .items_center()
                                            .justify_between()
                                            .child(Self::checkbox(
                                                "preview-md-switch",
                                                self.tr(
                                                    "preview_markdown_switch",
                                                    "Formatted view (Markdown)",
                                                ),
                                                use_md,
                                                true,
                                                theme,
                                                |this, _, cx| this.toggle_markdown_display(cx),
                                                cx,
                                            ))
                                            .child(
                                                div()
                                                    .flex()
                                                    .items_center()
                                                    .gap_2()
                                                    .when_some(
                                                        self.copied_notice.clone(),
                                                        |d, msg| {
                                                            d.child(
                                                                div()
                                                                    .text_xs()
                                                                    .text_color(theme.success)
                                                                    .child(msg),
                                                            )
                                                        },
                                                    )
                                                    .child(Self::button(
                                                        "copy-preview-btn",
                                                        if self.locale == "ja" {
                                                            "テキストをコピー"
                                                        } else {
                                                            "Copy Text"
                                                        },
                                                        !copy_payload.is_empty(),
                                                        false,
                                                        false,
                                                        theme,
                                                        move |this, _, cx| {
                                                            this.copy_text(
                                                                copy_payload.clone(),
                                                                cx,
                                                            )
                                                        },
                                                        cx,
                                                    )),
                                            ),
                                    )
                                    .child(
                                        div()
                                            .id("preview-text-scroll")
                                            .flex_1()
                                            .p_3()
                                            .rounded_md()
                                            .border_1()
                                            .border_color(theme.border)
                                            .bg(theme.surface_alt)
                                            .overflow_y_scroll()
                                            .child(render_result_text(
                                                &preview_plain,
                                                &preview_md,
                                                use_md,
                                                theme,
                                            )),
                                    ),
                            ),
                    ),
            );

        // Active modal overlay
        match self.active_modal {
            ActiveModal::None => {}
            ActiveModal::Settings => {
                root = root.child(self.render_settings_modal(theme, cx));
            }
            ActiveModal::Update => {
                root = root.child(self.render_update_modal(theme, cx));
            }
            ActiveModal::Licenses => {
                root = root.child(self.render_licenses_modal(theme, cx));
            }
            ActiveModal::CropSelect => {
                root = root.child(self.render_crop_modal(theme, cx));
            }
            ActiveModal::CropZoom => {
                root = root.child(self.render_crop_zoom_modal(theme, cx));
            }
            ActiveModal::CropResult => {
                root = root.child(self.render_crop_result_modal(theme, cx));
            }
            ActiveModal::CaptureRegionSelect => {
                root = root.child(self.render_capture_region_modal(theme, cx));
            }
            ActiveModal::CaptureConfirm => {
                root = root.child(self.render_capture_confirm_modal(theme, cx));
            }
            ActiveModal::CaptureResult => {
                root = root.child(self.render_capture_result_modal(theme, cx));
            }
        }

        root.into_any_element()
    }
}

#[cfg(test)]
mod regression_tests {
    use super::*;

    #[test]
    fn file_picker_uses_async_gpui_prompt_to_prevent_reentrant_borrow_panic() {
        let src = include_str!("app_view.rs");
        let prod_src = src.split("#[cfg(test)]").next().unwrap_or(src);
        assert!(
            prod_src.contains("cx.prompt_for_paths("),
            "AppView must use async GPUI cx.prompt_for_paths"
        );
        assert!(
            !prod_src.contains("rfd::FileDialog") && !prod_src.contains("pick_file("),
            "Synchronous modal file pickers must not be called from GPUI handlers"
        );
    }

    #[test]
    fn crop_coordinate_mapping_handles_landscape_portrait_reverse_drag_and_clamping() {
        // Landscape 2000x1000 inside 600x600 canvas -> drawn at 600x300, offset_y = 150
        let sel = RectSelection {
            start: Point { x: px(300.0), y: px(300.0) },
            current: Point { x: px(0.0), y: px(150.0) }, // reversed drag (bottom-right -> top-left)
            dragging: false,
            active: true,
        };
        let rect = AppView::compute_pixel_rect_from_dims(2000, 1000, 600.0, 600.0, &sel)
            .expect("valid landscape selection");
        assert_eq!(rect, (0, 0, 1000, 500));

        // Portrait 1000x2000 inside 600x600 canvas -> drawn at 300x600, offset_x = 150
        let sel_portrait = RectSelection {
            start: Point { x: px(150.0), y: px(0.0) },
            current: Point { x: px(450.0), y: px(300.0) },
            dragging: false,
            active: true,
        };
        let rect_p = AppView::compute_pixel_rect_from_dims(1000, 2000, 600.0, 600.0, &sel_portrait)
            .expect("valid portrait selection");
        assert_eq!(rect_p, (0, 0, 1000, 1000));

        // Dragging completely in letterbox margin must return None
        let margin_only = RectSelection {
            start: Point { x: px(0.0), y: px(0.0) },
            current: Point { x: px(100.0), y: px(100.0) },
            dragging: false,
            active: true,
        };
        assert_eq!(
            AppView::compute_pixel_rect_from_dims(2000, 1000, 600.0, 600.0, &margin_only),
            None
        );

        // Tiny selection (<= 10px width) must return None
        let tiny = RectSelection {
            start: Point { x: px(150.0), y: px(150.0) },
            current: Point { x: px(152.0), y: px(170.0) },
            dragging: false,
            active: true,
        };
        assert_eq!(
            AppView::compute_pixel_rect_from_dims(600, 600, 600.0, 600.0, &tiny),
            None
        );
    }

    #[test]
    fn dynamic_settings_field_evaluates_depends_on_and_capabilities() {
        let pdf_dep_field = SettingsField {
            key: "pdf_viztxt".into(),
            field_type: "bool".into(),
            label: "PDF text".into(),
            suffix: None,
            min: None,
            max: None,
            depends_on: Some("pdf".into()),
            requires_capability: None,
            indent: true,
            options: Vec::new(),
        };
        let table_field = SettingsField {
            key: "table_structure".into(),
            field_type: "bool".into(),
            label: "Table".into(),
            suffix: None,
            min: None,
            max: None,
            depends_on: None,
            requires_capability: Some("table_structure_ready".into()),
            indent: false,
            options: Vec::new(),
        };

        let mut cfg = Map::new();
        cfg.insert("pdf".into(), Value::Bool(false));
        let mut caps = Capabilities::default();
        assert!(!AppView::is_settings_field_enabled(&pdf_dep_field, &cfg, &caps));
        assert!(!AppView::is_settings_field_enabled(&table_field, &cfg, &caps));

        cfg.insert("pdf".into(), Value::Bool(true));
        caps.table_structure_ready = true;
        assert!(AppView::is_settings_field_enabled(&pdf_dep_field, &cfg, &caps));
        assert!(AppView::is_settings_field_enabled(&table_field, &cfg, &caps));
    }

    #[test]
    fn embedded_third_party_licenses_contains_required_attributions() {
        for needle in [
            "Apache License, Version 2.0",
            "CC BY 4.0",
            "https://github.com/ndl-lab/ndlocr-lite",
            "https://github.com/facebookresearch/dinov3/blob/main/LICENSE.md",
            "DEIMv2",
            "PARSeq",
            "TableCenterNet",
            "gpui",
            "pypdfium2",
            "opencv-python-headless",
            "onnxruntime",
        ] {
            assert!(
                THIRD_PARTY_LICENSES_TEXT.contains(needle),
                "THIRD_PARTY_LICENSES.md missing required attribution: {}",
                needle
            );
        }
    }
}
