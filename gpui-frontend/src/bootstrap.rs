use crate::venv::{
    candidate_venv_pythons, resolve_app_base_dir, resolve_bundle_resources_dir,
    user_app_support_dir,
};
use std::env;
use std::fs;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::thread;

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

pub const BOOTSTRAP_STEPS: &[(&str, &str)] = &[
    ("uv ランタイムの確認・取得", "Checking / installing uv"),
    ("Python 3.12 仮想環境 (venv) の作成", "Creating Python 3.12 venv"),
    ("NDLOCR-Lite 本体のインストール", "Installing upstream ndlocr-lite"),
    ("OCR 依存ライブラリのインストール", "Installing OCR dependencies"),
    ("GUI ブリッジのセットアップ", "Installing GUI bridge"),
];

#[derive(Debug, Clone)]
pub struct BootstrapProgress {
    pub step_index: usize,
    #[allow(dead_code)]
    pub total_steps: usize,
    pub ratio: f32,
    pub message: String,
    pub log_line: Option<String>,
    pub target_venv: PathBuf,
}

fn is_translocated_or_readonly_mount(path: &Path) -> bool {
    let s = path.to_string_lossy();
    s.contains("AppTranslocation") || s.starts_with("/Volumes/")
}

fn is_dir_writable(dir: &Path) -> bool {
    if !dir.is_dir() {
        return false;
    }
    let probe = dir.join(format!(".ndlocr_write_probe_{}", std::process::id()));
    match fs::write(&probe, b"ok") {
        Ok(()) => {
            let _ = fs::remove_file(&probe);
            true
        }
        Err(_) => false,
    }
}

/// Decide where to create `venv/`:
/// Prefer sibling `<app_base_dir>/venv` whenever writable (and not inside macOS App Translocation
/// or read-only DMG volumes); otherwise fall back to user app-support directory.
pub fn determine_target_venv_dir(exe_path: &Path) -> PathBuf {
    let base_dir = resolve_app_base_dir(exe_path);
    if !is_translocated_or_readonly_mount(&base_dir) && is_dir_writable(&base_dir) {
        return base_dir.join("venv");
    }
    user_app_support_dir().join("venv")
}

/// Locate the `py-bridge` source directory to install into `venv`:
/// 1. `NDLOCR_PY_BRIDGE_DIR` env override
/// 2. macOS `.app/Contents/Resources/py-bridge`
/// 3. Sibling `<app_base_dir>/py-bridge`
/// 4. Dev ancestor directories
pub fn find_py_bridge_source(exe_path: &Path) -> Option<PathBuf> {
    if let Ok(env_dir) = env::var("NDLOCR_PY_BRIDGE_DIR") {
        let p = PathBuf::from(env_dir.trim());
        if p.join("pyproject.toml").is_file() {
            return Some(p);
        }
    }
    if let Some(res_dir) = resolve_bundle_resources_dir(exe_path) {
        let bundled = res_dir.join("py-bridge");
        if bundled.join("pyproject.toml").is_file() {
            return Some(bundled);
        }
    }
    let base_dir = resolve_app_base_dir(exe_path);
    let sibling = base_dir.join("py-bridge");
    if sibling.join("pyproject.toml").is_file() {
        return Some(sibling);
    }
    let mut cursor = base_dir.parent();
    for _ in 0..5 {
        if let Some(dir) = cursor {
            let candidate = dir.join("py-bridge");
            if candidate.join("pyproject.toml").is_file() {
                return Some(candidate);
            }
            cursor = dir.parent();
        }
    }
    None
}

fn known_uv_candidates() -> Vec<PathBuf> {
    let bin_name = if cfg!(windows) { "uv.exe" } else { "uv" };
    let mut list = Vec::new();

    if let Ok(env_uv) = env::var("NDLOCR_UV") {
        list.push(PathBuf::from(env_uv.trim()));
    }
    let exe_path = env::current_exe().unwrap_or_else(|_| PathBuf::from("."));
    let base_dir = resolve_app_base_dir(&exe_path);
    list.push(base_dir.join(bin_name));
    if let Some(res) = resolve_bundle_resources_dir(&exe_path) {
        list.push(res.join("bin").join(bin_name));
        list.push(res.join(bin_name));
    }
    list.push(user_app_support_dir().join("bin").join(bin_name));

    if let Some(home) = env::var_os("HOME").or_else(|| env::var_os("USERPROFILE")) {
        let h = PathBuf::from(home);
        list.push(h.join(".local").join("bin").join(bin_name));
        list.push(h.join(".cargo").join("bin").join(bin_name));
    }
    #[cfg(target_os = "macos")]
    {
        list.push(PathBuf::from("/opt/homebrew/bin/uv"));
        list.push(PathBuf::from("/usr/local/bin/uv"));
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        list.push(PathBuf::from("/usr/local/bin/uv"));
        list.push(PathBuf::from("/usr/bin/uv"));
    }
    if let Some(path_var) = env::var_os("PATH") {
        for dir in env::split_paths(&path_var) {
            list.push(dir.join(bin_name));
        }
    }
    list
}

fn find_existing_uv() -> Option<PathBuf> {
    known_uv_candidates().into_iter().find(|p| p.is_file())
}

pub(crate) fn run_streaming_command(
    mut cmd: Command,
    step_index: usize,
    start_ratio: f32,
    end_ratio: f32,
    base_message: &str,
    target_venv: &Path,
    progress_tx: &mpsc::Sender<BootstrapProgress>,
) -> Result<(), String> {
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("Failed to start command: {}", e))?;

    let stdout = child.stdout.take();
    let stderr = child.stderr.take();
    let (line_tx, line_rx) = mpsc::channel::<String>();

    let t1 = stdout.map(|out| {
        let tx = line_tx.clone();
        thread::spawn(move || {
            for line in BufReader::new(out).lines().map_while(Result::ok) {
                let _ = tx.send(line);
            }
        })
    });
    let t2 = stderr.map(|err| {
        let tx = line_tx.clone();
        thread::spawn(move || {
            for line in BufReader::new(err).lines().map_while(Result::ok) {
                let _ = tx.send(line);
            }
        })
    });
    drop(line_tx);

    let mut seen_lines: usize = 0;
    let mut tail_lines: Vec<String> = Vec::new();
    for line in line_rx {
        let trimmed = line.trim().to_string();
        if trimmed.is_empty() {
            continue;
        }
        seen_lines += 1;
        if tail_lines.len() >= 15 {
            tail_lines.remove(0);
        }
        tail_lines.push(trimmed.clone());

        // Smooth asymptotic progression within [start_ratio, end_ratio)
        let frac = 1.0 - (1.0 / (1.0 + seen_lines as f32 * 0.12));
        let ratio = start_ratio + (end_ratio - start_ratio) * frac.min(0.95);
        let _ = progress_tx.send(BootstrapProgress {
            step_index,
            total_steps: BOOTSTRAP_STEPS.len(),
            ratio,
            message: base_message.to_string(),
            log_line: Some(trimmed),
            target_venv: target_venv.to_path_buf(),
        });
    }

    if let Some(h) = t1 {
        let _ = h.join();
    }
    if let Some(h) = t2 {
        let _ = h.join();
    }

    let status = child
        .wait()
        .map_err(|e| format!("Failed waiting for command: {}", e))?;
    if !status.success() {
        let detail = tail_lines.join("\n");
        return Err(format!(
            "Command failed (exit {:?}) during '{}':\n{}",
            status.code(),
            base_message,
            detail
        ));
    }
    Ok(())
}

pub(crate) fn ensure_uv(
    target_venv: &Path,
    progress_tx: &mpsc::Sender<BootstrapProgress>,
) -> Result<PathBuf, String> {
    if let Some(uv) = find_existing_uv() {
        let _ = progress_tx.send(BootstrapProgress {
            step_index: 0,
            total_steps: BOOTSTRAP_STEPS.len(),
            ratio: 0.15,
            message: BOOTSTRAP_STEPS[0].0.to_string(),
            log_line: Some(format!("Using uv: {}", uv.display())),
            target_venv: target_venv.to_path_buf(),
        });
        return Ok(uv);
    }

    let install_dir = user_app_support_dir().join("bin");
    fs::create_dir_all(&install_dir)
        .map_err(|e| format!("Failed to create {}: {}", install_dir.display(), e))?;

    let _ = progress_tx.send(BootstrapProgress {
        step_index: 0,
        total_steps: BOOTSTRAP_STEPS.len(),
        ratio: 0.04,
        message: "uv をダウンロード中… / Downloading uv…".to_string(),
        log_line: Some("Downloading uv installer from astral.sh…".to_string()),
        target_venv: target_venv.to_path_buf(),
    });

    #[cfg(not(windows))]
    {
        let mut cmd = Command::new("/bin/sh");
        cmd.args([
            "-c",
            "curl -LsSf https://astral.sh/uv/install.sh | sh",
        ])
        .env("UV_INSTALL_DIR", &install_dir)
        .env("UV_NO_MODIFY_PATH", "1");
        run_streaming_command(
            cmd,
            0,
            0.05,
            0.15,
            "uv をインストール中… / Installing uv…",
            target_venv,
            progress_tx,
        )?;
        let uv_bin = install_dir.join("uv");
        if uv_bin.is_file() {
            return Ok(uv_bin);
        }
    }

    #[cfg(windows)]
    {
        let mut cmd = Command::new("powershell");
        cmd.args([
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            "irm https://astral.sh/uv/install.ps1 | iex",
        ])
        .env("UV_INSTALL_DIR", &install_dir)
        .env("UV_NO_MODIFY_PATH", "1");
        run_streaming_command(
            cmd,
            0,
            0.05,
            0.15,
            "uv をインストール中… / Installing uv…",
            target_venv,
            progress_tx,
        )?;
        let uv_bin = install_dir.join("uv.exe");
        if uv_bin.is_file() {
            return Ok(uv_bin);
        }
    }

    find_existing_uv().ok_or_else(|| {
        "Could not locate `uv` after installation. Please install uv manually (https://docs.astral.sh/uv/).".to_string()
    })
}

/// Filter upstream requirements:
/// - Remove `flet` / `flet[...]`
/// - Relax macOS-only `onnxruntime==1.23.2` pin so TableCenterNet (`DeformConv`) works on macOS
pub fn filter_upstream_requirements(lines: &[String]) -> Vec<String> {
    let mut out = Vec::new();
    for raw in lines {
        let trimmed = raw.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let pkg_part = trimmed.split(';').next().unwrap_or("").trim().to_lowercase();
        if pkg_part.starts_with("flet") {
            let next_ch = pkg_part.as_bytes().get(4).copied();
            if next_ch.is_none()
                || matches!(
                    next_ch,
                    Some(b'[' | b'=' | b'>' | b'<' | b'~' | b'!' | b' ')
                )
            {
                continue;
            }
        }
        if trimmed.contains("or sys_platform == \"darwin\"")
            || trimmed.contains("or sys_platform == 'darwin'")
        {
            continue;
        }
        let cleaned = trimmed
            .replace(" and sys_platform != \"darwin\"", "")
            .replace(" and sys_platform != 'darwin'", "");
        out.push(cleaned);
    }
    out
}

/// Run the full zero-CLI bootstrap flow synchronously on a worker thread,
/// streaming progress updates to the GPUI view.
pub fn run_auto_bootstrap(
    progress_tx: mpsc::Sender<BootstrapProgress>,
) -> Result<PathBuf, String> {
    let exe_path = env::current_exe().unwrap_or_else(|_| PathBuf::from("."));
    let target_venv = determine_target_venv_dir(&exe_path);
    if let Some(parent) = target_venv.parent() {
        fs::create_dir_all(parent)
            .map_err(|e| format!("Failed to create directory {}: {}", parent.display(), e))?;
    }

    let send_step = |step_index: usize, ratio: f32, msg: &str, log: Option<String>| {
        let _ = progress_tx.send(BootstrapProgress {
            step_index,
            total_steps: BOOTSTRAP_STEPS.len(),
            ratio,
            message: msg.to_string(),
            log_line: log,
            target_venv: target_venv.clone(),
        });
    };

    // Step 1: Ensure uv
    send_step(
        0,
        0.02,
        BOOTSTRAP_STEPS[0].0,
        Some(format!("Target venv: {}", target_venv.display())),
    );
    let uv = ensure_uv(&target_venv, &progress_tx)?;

    // Step 2: Create Python 3.12 venv
    send_step(
        1,
        0.16,
        BOOTSTRAP_STEPS[1].0,
        Some("Creating Python 3.12 virtual environment…".to_string()),
    );
    let py_version = env::var("NDLOCR_PYTHON_VERSION").unwrap_or_else(|_| "3.12".to_string());
    let mut cmd_venv = Command::new(&uv);
    cmd_venv
        .arg("venv")
        .arg("--python")
        .arg(&py_version)
        .arg("--clear")
        .arg(&target_venv);
    run_streaming_command(
        cmd_venv,
        1,
        0.16,
        0.35,
        BOOTSTRAP_STEPS[1].0,
        &target_venv,
        &progress_tx,
    )?;

    let venv_python = candidate_venv_pythons(&target_venv)
        .into_iter()
        .find(|p| p.is_file())
        .ok_or_else(|| {
            format!(
                "Python executable not found inside created venv: {}",
                target_venv.display()
            )
        })?;

    // Step 3: Install upstream ndlocr-lite (--no-deps)
    let upstream_source =
        env::var("NDLOCR_UPSTREAM_SOURCE").unwrap_or_else(|_| "ndlocr-lite".to_string());
    send_step(
        2,
        0.36,
        BOOTSTRAP_STEPS[2].0,
        Some(format!("Installing {} (--no-deps)…", upstream_source)),
    );
    let mut cmd_upstream = Command::new(&uv);
    cmd_upstream
        .arg("pip")
        .arg("install")
        .arg("--python")
        .arg(&venv_python)
        .arg("--no-deps")
        .arg(&upstream_source);
    run_streaming_command(
        cmd_upstream,
        2,
        0.36,
        0.55,
        BOOTSTRAP_STEPS[2].0,
        &target_venv,
        &progress_tx,
    )?;

    // Step 4: Resolve non-flet requirements from installed ndlocr-lite metadata and install them
    send_step(
        3,
        0.56,
        BOOTSTRAP_STEPS[3].0,
        Some("Resolving OCR dependencies (excluding flet)…".to_string()),
    );
    let mut req_cmd = Command::new(&venv_python);
    req_cmd.args([
        "-c",
        "from importlib.metadata import requires\nfor r in (requires('ndlocr-lite') or []):\n    print(r)",
    ]);
    #[cfg(windows)]
    req_cmd.creation_flags(CREATE_NO_WINDOW);
    let req_out = req_cmd
        .output()
        .map_err(|e| format!("Failed to read ndlocr-lite metadata: {}", e))?;
    if !req_out.status.success() {
        return Err(format!(
            "Failed to inspect ndlocr-lite dependencies: {}",
            String::from_utf8_lossy(&req_out.stderr)
        ));
    }
    let raw_lines: Vec<String> = String::from_utf8_lossy(&req_out.stdout)
        .lines()
        .map(ToString::to_string)
        .collect();
    let filtered = filter_upstream_requirements(&raw_lines);
    if filtered.is_empty() {
        return Err("No dependencies resolved for ndlocr-lite.".to_string());
    }

    let tmp_req = env::temp_dir().join(format!("ndlocr_req_{}.txt", std::process::id()));
    fs::write(&tmp_req, filtered.join("\n"))
        .map_err(|e| format!("Failed to write temporary requirements file: {}", e))?;

    let mut cmd_deps = Command::new(&uv);
    cmd_deps
        .arg("pip")
        .arg("install")
        .arg("--python")
        .arg(&venv_python)
        .arg("-r")
        .arg(&tmp_req);
    let deps_res = run_streaming_command(
        cmd_deps,
        3,
        0.58,
        0.88,
        BOOTSTRAP_STEPS[3].0,
        &target_venv,
        &progress_tx,
    );
    let _ = fs::remove_file(&tmp_req);
    deps_res?;

    // Step 5: Install py-bridge from bundled Resources or sibling directory
    send_step(
        4,
        0.90,
        BOOTSTRAP_STEPS[4].0,
        Some("Installing ndlocr-gpui-bridge…".to_string()),
    );
    let bridge_src = find_py_bridge_source(&exe_path).ok_or_else(|| {
        "Bundled `py-bridge` directory was not found inside the application bundle or sibling folder."
            .to_string()
    })?;
    let mut cmd_bridge = Command::new(&uv);
    cmd_bridge
        .arg("pip")
        .arg("install")
        .arg("--python")
        .arg(&venv_python)
        .arg("--no-deps")
        .arg(&bridge_src);
    run_streaming_command(
        cmd_bridge,
        4,
        0.90,
        0.99,
        BOOTSTRAP_STEPS[4].0,
        &target_venv,
        &progress_tx,
    )?;

    send_step(
        4,
        1.0,
        "セットアップ完了！起動しています…",
        Some("Setup complete. Launching NDLOCR-Lite…".to_string()),
    );

    Ok(venv_python)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn filters_out_flet_and_darwin_ort_pin() {
        let input = vec![
            "# comment".to_string(),
            "flet[desktop]==1.1.2".to_string(),
            "flet==1.1.2".to_string(),
            "numpy==2.2.2".to_string(),
            "onnxruntime==1.31.1; python_version >= \"3.11\" and sys_platform != \"darwin\""
                .to_string(),
            "onnxruntime==1.23.2; python_version == \"3.10\" or sys_platform == \"darwin\""
                .to_string(),
            "pillow==13.0.0".to_string(),
        ];
        let out = filter_upstream_requirements(&input);
        assert_eq!(
            out,
            vec![
                "numpy==2.2.2".to_string(),
                "onnxruntime==1.31.1; python_version >= \"3.11\"".to_string(),
                "pillow==13.0.0".to_string(),
            ]
        );
    }

    #[test]
    fn detects_translocated_paths() {
        assert!(is_translocated_or_readonly_mount(Path::new(
            "/private/var/folders/xx/AppTranslocation/1234/d"
        )));
        assert!(is_translocated_or_readonly_mount(Path::new(
            "/Volumes/NDLOCR-Lite"
        )));
        assert!(!is_translocated_or_readonly_mount(Path::new(
            "/Users/test/Apps"
        )));
    }
}
