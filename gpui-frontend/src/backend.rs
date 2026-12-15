use crate::protocol::{
    BackendEvent, CaptureOcrResult, CropOcrResult, InitializeResult, ModelLoadResult,
    OcrProgressEvent, OcrRunResult, PrepareInputResult, SetLocaleResult, UpdateConfigResult,
};
use serde::de::DeserializeOwned;
use serde_json::{json, Map, Value};
use std::collections::{HashMap, VecDeque};
use std::io::{BufRead, BufReader, Write};
use std::path::Path;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::thread;

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

type PendingMap = Arc<Mutex<HashMap<u64, mpsc::Sender<Result<Value, String>>>>>;

pub struct BackendClient {
    child: Mutex<Child>,
    stdin: Mutex<ChildStdin>,
    next_id: AtomicU64,
    pending: PendingMap,
    stderr_tail: Arc<Mutex<VecDeque<String>>>,
}

impl BackendClient {
    pub fn spawn(
        python_path: &Path,
        cli_args: &[String],
    ) -> Result<(Arc<Self>, mpsc::Receiver<BackendEvent>), String> {
        Self::spawn_with_env(python_path, cli_args, &[])
    }

    pub fn spawn_with_env(
        python_path: &Path,
        cli_args: &[String],
        extra_env: &[(&str, &str)],
    ) -> Result<(Arc<Self>, mpsc::Receiver<BackendEvent>), String> {
        let mut cmd = Command::new(python_path);
        cmd.arg("-m").arg("ndlocr_gpui_bridge");
        cmd.args(cli_args);
        cmd.stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .env("PYTHONUTF8", "1")
            .env("PYTHONIOENCODING", "utf-8")
            .env("PYTHONUNBUFFERED", "1");
        for (k, v) in extra_env {
            cmd.env(k, v);
        }

        #[cfg(windows)]
        {
            cmd.env("OPENBLAS_NUM_THREADS", "1")
                .env("OMP_NUM_THREADS", "1")
                .creation_flags(CREATE_NO_WINDOW);
        }

        let mut child = cmd.spawn().map_err(|e| {
            format!(
                "Failed to start Python backend ({}): {}",
                python_path.display(),
                e
            )
        })?;

        let stdin = child
            .stdin
            .take()
            .ok_or_else(|| "Failed to open stdin pipe to Python backend".to_string())?;
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| "Failed to open stdout pipe from Python backend".to_string())?;
        let stderr = child
            .stderr
            .take()
            .ok_or_else(|| "Failed to open stderr pipe from Python backend".to_string())?;

        let (event_tx, event_rx) = mpsc::channel::<BackendEvent>();
        let pending: PendingMap = Arc::new(Mutex::new(HashMap::new()));
        let stderr_tail: Arc<Mutex<VecDeque<String>>> =
            Arc::new(Mutex::new(VecDeque::with_capacity(120)));

        // Stderr reader thread
        {
            let tail = Arc::clone(&stderr_tail);
            let tx = event_tx.clone();
            thread::spawn(move || {
                let reader = BufReader::new(stderr);
                for line in reader.lines().map_while(Result::ok) {
                    if let Ok(mut buf) = tail.lock() {
                        if buf.len() >= 100 {
                            buf.pop_front();
                        }
                        buf.push_back(line.clone());
                    }
                    let _ = tx.send(BackendEvent::StderrLine(line));
                }
            });
        }

        // Stdout JSON-RPC reader thread
        {
            let pending_map = Arc::clone(&pending);
            let tail = Arc::clone(&stderr_tail);
            let tx = event_tx;
            thread::spawn(move || {
                let reader = BufReader::new(stdout);
                for line in reader.lines().map_while(Result::ok) {
                    let trimmed = line.trim();
                    if trimmed.is_empty() {
                        continue;
                    }
                    let Ok(val) = serde_json::from_str::<Value>(trimmed) else {
                        continue;
                    };

                    if val.get("method").and_then(Value::as_str) == Some("event") {
                        if let Some(params) = val.get("params") {
                            let ev_type = params
                                .get("type")
                                .and_then(Value::as_str)
                                .unwrap_or_default();
                            let payload = params.get("payload").cloned().unwrap_or(Value::Null);
                            match ev_type {
                                "model_loading" => {
                                    let message = payload
                                        .get("message")
                                        .and_then(Value::as_str)
                                        .unwrap_or("Loading models...")
                                        .to_string();
                                    let ratio = payload
                                        .get("ratio")
                                        .and_then(Value::as_f64)
                                        .map(|v| v as f32);
                                    let _ = tx.send(BackendEvent::ModelLoading { message, ratio });
                                }
                                "model_loaded" => {
                                    if let Ok(parsed) =
                                        serde_json::from_value::<ModelLoadResult>(payload)
                                    {
                                        let _ = tx.send(BackendEvent::ModelLoaded(parsed));
                                    }
                                }
                                "status" => {
                                    let message = payload
                                        .get("message")
                                        .and_then(Value::as_str)
                                        .unwrap_or_default()
                                        .to_string();
                                    let busy = payload
                                        .get("busy")
                                        .and_then(Value::as_bool)
                                        .unwrap_or(false);
                                    let _ = tx.send(BackendEvent::Status { message, busy });
                                }
                                "ocr_progress" => {
                                    if let Ok(parsed) =
                                        serde_json::from_value::<OcrProgressEvent>(payload)
                                    {
                                        let _ = tx.send(BackendEvent::OcrProgress(parsed));
                                    }
                                }
                                _ => {}
                            }
                        }
                        continue;
                    }

                    if let Some(id) = val.get("id").and_then(Value::as_u64) {
                        let sender = pending_map.lock().ok().and_then(|mut map| map.remove(&id));
                        if let Some(resp_tx) = sender {
                            if let Some(err) = val.get("error") {
                                let msg = err
                                    .get("message")
                                    .and_then(Value::as_str)
                                    .unwrap_or("Backend error")
                                    .to_string();
                                let _ = resp_tx.send(Err(msg));
                            } else {
                                let res = val.get("result").cloned().unwrap_or(Value::Null);
                                let _ = resp_tx.send(Ok(res));
                            }
                        }
                    }
                }

                // EOF: fail all pending calls and notify UI
                let recent_err = tail
                    .lock()
                    .map(|b| b.iter().cloned().collect::<Vec<_>>().join("\n"))
                    .unwrap_or_default();
                let reason = if recent_err.is_empty() {
                    "Python backend process exited unexpectedly.".to_string()
                } else {
                    format!("Python backend exited:\n{}", recent_err)
                };
                if let Ok(mut map) = pending_map.lock() {
                    for (_, resp_tx) in map.drain() {
                        let _ = resp_tx.send(Err(reason.clone()));
                    }
                }
                let _ = tx.send(BackendEvent::ProcessExited(reason));
            });
        }

        let client = Arc::new(Self {
            child: Mutex::new(child),
            stdin: Mutex::new(stdin),
            next_id: AtomicU64::new(1),
            pending,
            stderr_tail,
        });

        Ok((client, event_rx))
    }

    pub fn call<T: DeserializeOwned>(&self, method: &str, params: Value) -> Result<T, String> {
        let id = self.next_id.fetch_add(1, Ordering::SeqCst);
        let (tx, rx) = mpsc::channel();
        {
            let mut map = self
                .pending
                .lock()
                .map_err(|_| "Pending map poisoned".to_string())?;
            map.insert(id, tx);
        }

        let req = json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params,
        });
        let line = serde_json::to_string(&req).map_err(|e| e.to_string())?;
        {
            let mut stdin = self
                .stdin
                .lock()
                .map_err(|_| "Stdin mutex poisoned".to_string())?;
            if let Err(e) = writeln!(stdin, "{}", line).and_then(|_| stdin.flush()) {
                if let Ok(mut map) = self.pending.lock() {
                    map.remove(&id);
                }
                return Err(format!("Failed to write to Python backend: {}", e));
            }
        }

        let val = rx
            .recv()
            .map_err(|_| "Python backend disconnected before responding".to_string())??;
        serde_json::from_value(val)
            .map_err(|e| format!("Failed to parse `{}` response: {}", method, e))
    }

    pub fn initialize(&self, cli_args: &[String]) -> Result<InitializeResult, String> {
        self.call("initialize", json!({ "cli_args": cli_args }))
    }

    pub fn load_models(&self) -> Result<ModelLoadResult, String> {
        self.call("load_models", json!({}))
    }

    pub fn set_locale(&self, locale: &str) -> Result<SetLocaleResult, String> {
        self.call("set_locale", json!({ "locale": locale }))
    }

    pub fn update_config(&self, patch: Map<String, Value>) -> Result<UpdateConfigResult, String> {
        self.call("update_config", json!({ "patch": patch }))
    }

    pub fn prepare_input_file(&self, path: &str) -> Result<PrepareInputResult, String> {
        self.call("prepare_input_file", json!({ "path": path }))
    }

    pub fn prepare_input_directory(&self, path: &str) -> Result<PrepareInputResult, String> {
        self.call("prepare_input_directory", json!({ "path": path }))
    }

    pub fn run_ocr(&self, output_dir: &str) -> Result<OcrRunResult, String> {
        self.run_ocr_with_options(output_dir, None)
    }

    pub fn run_ocr_with_options(
        &self,
        output_dir: &str,
        config_override: Option<Map<String, Value>>,
    ) -> Result<OcrRunResult, String> {
        self.run_ocr_with_params(output_dir, config_override, None, false)
    }

    pub fn run_ocr_with_params(
        &self,
        output_dir: &str,
        config_override: Option<Map<String, Value>>,
        pages: Option<&str>,
        auto_load_models: bool,
    ) -> Result<OcrRunResult, String> {
        let mut params = Map::new();
        params.insert("output_dir".into(), Value::String(output_dir.to_string()));
        if let Some(cfg) = config_override {
            params.insert("config_override".into(), Value::Object(cfg));
        }
        if let Some(p) = pages {
            if !p.trim().is_empty() {
                params.insert("pages".into(), Value::String(p.to_string()));
            }
        }
        if auto_load_models {
            params.insert("auto_load_models".into(), Value::Bool(true));
        }
        self.call("run_ocr", Value::Object(params))
    }

    pub fn cancel_ocr(&self) -> Result<Value, String> {
        self.call("cancel_ocr", json!({}))
    }

    pub fn run_crop_ocr(
        &self,
        image_path: &str,
        x: i32,
        y: i32,
        width: i32,
        height: i32,
        output_dir: &str,
    ) -> Result<CropOcrResult, String> {
        self.run_crop_ocr_with_options(image_path, x, y, width, height, output_dir, None)
    }

    pub fn run_crop_ocr_with_options(
        &self,
        image_path: &str,
        x: i32,
        y: i32,
        width: i32,
        height: i32,
        output_dir: &str,
        config_override: Option<Map<String, Value>>,
    ) -> Result<CropOcrResult, String> {
        let mut params = Map::new();
        params.insert("image_path".into(), Value::String(image_path.to_string()));
        params.insert(
            "crop_rect".into(),
            json!({ "x": x, "y": y, "width": width, "height": height }),
        );
        params.insert("output_dir".into(), Value::String(output_dir.to_string()));
        if let Some(cfg) = config_override {
            params.insert("config_override".into(), Value::Object(cfg));
        }
        self.call("run_crop_ocr", Value::Object(params))
    }

    pub fn run_capture_ocr(
        &self,
        image_path: &str,
        output_dir: &str,
        enable_table_structure: Option<bool>,
    ) -> Result<CaptureOcrResult, String> {
        self.call(
            "run_capture_ocr",
            json!({
                "image_path": image_path,
                "output_dir": output_dir,
                "enable_table_structure": enable_table_structure,
            }),
        )
    }

    pub fn shutdown(&self) {
        let _ = self.call::<Value>("shutdown", json!({}));
        if let Ok(mut child) = self.child.lock() {
            for _ in 0..20 {
                if let Ok(Some(_)) = child.try_wait() {
                    return;
                }
                thread::sleep(std::time::Duration::from_millis(50));
            }
            let _ = child.kill();
            let _ = child.wait();
        }
    }

    #[allow(dead_code)]
    pub fn recent_stderr(&self) -> String {
        self.stderr_tail
            .lock()
            .map(|b| b.iter().cloned().collect::<Vec<_>>().join("\n"))
            .unwrap_or_default()
    }
}

impl Drop for BackendClient {
    fn drop(&mut self) {
        if let Ok(mut child) = self.child.lock() {
            if let Ok(None) = child.try_wait() {
                let _ = child.kill();
                let _ = child.wait();
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::venv;

    #[test]
    fn backend_client_roundtrip_initialize_config_locale_shutdown() {
        let Ok(resolved) = venv::resolve_python() else {
            // Skip integration check if sibling venv is not built yet.
            return;
        };

        let tmp_dir = std::env::temp_dir().join(format!(
            "ndlocr-rust-test-{}",
            std::process::id()
        ));
        let _ = std::fs::create_dir_all(&tmp_dir);
        let tmp_str = tmp_dir.to_string_lossy().to_string();

        let (client, _events) = BackendClient::spawn_with_env(
            &resolved.python_path,
            &[],
            &[("NDLOCR_DATA_DIR", &tmp_str)],
        )
        .expect("spawn bridge");

        let init = client.initialize(&[]).expect("initialize should succeed");
        assert!(!init.app_version.is_empty());
        assert!(!init.settings_schema.sections.is_empty());
        assert!(!init.translations.is_empty());

        let loc_en = client.set_locale("en").expect("set_locale(en)");
        assert_eq!(loc_en.locale, "en");

        let mut patch = Map::new();
        patch.insert("markdown".into(), Value::Bool(true));
        patch.insert("pdf_resolution".into(), Value::from(400));
        let updated = client.update_config(patch).expect("update_config");
        assert_eq!(updated.config.get("markdown").and_then(Value::as_bool), Some(true));
        assert_eq!(updated.config.get("pdf_resolution").and_then(Value::as_i64), Some(400));

        let cancel_res = client.cancel_ocr().expect("cancel_ocr should respond immediately");
        assert_eq!(
            cancel_res.get("cancel_requested").and_then(Value::as_bool),
            Some(true)
        );

        let err = client
            .prepare_input_file("/nonexistent/path/to/image.png")
            .unwrap_err();
        assert!(err.contains("not found"));

        client.shutdown();
        let _ = std::fs::remove_dir_all(&tmp_dir);
    }
}
