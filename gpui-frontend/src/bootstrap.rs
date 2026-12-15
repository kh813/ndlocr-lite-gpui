use crate::venv::{
    candidate_venv_pythons, installed_py_bridge_version, legacy_user_app_support_dirs,
    resolve_app_base_dir, resolve_bundle_resources_dir, user_app_support_dir,
};
use std::env;
use std::fs;
use std::io::{self, BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::thread;
use std::time::{SystemTime, UNIX_EPOCH};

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
    for legacy in legacy_user_app_support_dirs() {
        list.push(legacy.join("bin").join(bin_name));
    }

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

fn make_path_writable(path: &Path) -> Result<(), String> {
    let meta = fs::metadata(path)
        .map_err(|e| format!("Failed to read metadata for {}: {}", path.display(), e))?;
    let mut perms = meta.permissions();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = perms.mode();
        let required = if meta.is_dir() { 0o700 } else { 0o600 };
        if (mode & required) == required {
            return Ok(());
        }
        perms.set_mode(mode | required);
    }
    #[cfg(not(unix))]
    {
        if !perms.readonly() {
            return Ok(());
        }
        perms.set_readonly(false);
    }
    fs::set_permissions(path, perms)
        .map_err(|e| format!("Failed to make {} writable: {}", path.display(), e))
}

/// Copy plain file bytes without invoking macOS `fcopyfile(..., COPYFILE_ALL)` or `clonefile`.
///
/// On macOS AppTranslocation mounts (and MDM/SIP-protected Macs), `std::fs::copy` calls
/// `fcopyfile(COPYFILE_ALL)`, which attempts to copy `com.apple.quarantine`,
/// `com.apple.provenance`, ACLs, and BSD flags from the read-only translocated bundle and can
/// fail with `EPERM` (`Operation not permitted (os error 1)`). Streaming raw bytes via
/// `File::open` + `File::create` + `io::copy` avoids copying restricted xattrs/metadata entirely.
fn copy_file_bytes(src: &Path, dst: &Path) -> Result<(), String> {
    let mut reader = fs::File::open(src)
        .map_err(|e| format!("Failed to open {} for reading: {}", src.display(), e))?;
    let mut writer = fs::File::create(dst)
        .map_err(|e| format!("Failed to create {} for writing: {}", dst.display(), e))?;
    io::copy(&mut reader, &mut writer).map_err(|e| {
        format!(
            "Failed to copy {} to {}: {}",
            src.display(),
            dst.display(),
            e
        )
    })?;
    Ok(())
}

/// Recursively copy `src` into a writable directory `dst`, skipping build/test artifacts
/// and ensuring copied directories and files are writable even when `src` resides on a
/// read-only mount (such as macOS AppTranslocation or `/Applications`).
pub(crate) fn copy_dir_recursive_writable(src: &Path, dst: &Path) -> Result<(), String> {
    fs::create_dir_all(dst)
        .map_err(|e| format!("Failed to create staging dir {}: {}", dst.display(), e))?;
    make_path_writable(dst)?;

    let entries = fs::read_dir(src)
        .map_err(|e| format!("Failed to read directory {}: {}", src.display(), e))?;
    for entry in entries {
        let entry = entry.map_err(|e| format!("Failed to iterate {}: {}", src.display(), e))?;
        let name = entry.file_name();
        let name_str = name.to_string_lossy();
        if name_str == "__pycache__"
            || name_str == "tests"
            || name_str == ".pytest_cache"
            || name_str.ends_with(".egg-info")
        {
            continue;
        }
        let src_path = entry.path();
        let dst_path = dst.join(&name);
        let file_type = entry
            .file_type()
            .map_err(|e| format!("Failed to inspect {}: {}", src_path.display(), e))?;
        if file_type.is_dir() {
            copy_dir_recursive_writable(&src_path, &dst_path)?;
        } else if file_type.is_file() {
            copy_file_bytes(&src_path, &dst_path)?;
            make_path_writable(&dst_path)?;
        }
    }
    Ok(())
}

/// Install `py-bridge` into `venv_python` by first staging a writable copy under `staging_root`.
/// This prevents `setuptools` from attempting to create `*.egg-info` inside a read-only
/// macOS AppTranslocation bundle or `/Applications` directory.
pub(crate) fn install_py_bridge_from_source(
    uv: &Path,
    venv_python: &Path,
    bridge_src: &Path,
    staging_root: &Path,
    target_venv: &Path,
    progress_tx: &mpsc::Sender<BootstrapProgress>,
) -> Result<(), String> {
    fs::create_dir_all(staging_root)
        .map_err(|e| format!("Failed to create staging root {}: {}", staging_root.display(), e))?;
    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let staged_dir = staging_root.join(format!("py-bridge-{}-{}", std::process::id(), stamp));
    if staged_dir.exists() {
        let _ = fs::remove_dir_all(&staged_dir);
    }

    copy_dir_recursive_writable(bridge_src, &staged_dir)?;

    let mut cmd_bridge = Command::new(uv);
    cmd_bridge
        .arg("pip")
        .arg("install")
        .arg("--reinstall")
        .arg("--python")
        .arg(venv_python)
        .arg("--no-deps")
        .arg(&staged_dir);
    let install_res = run_streaming_command(
        cmd_bridge,
        4,
        0.90,
        0.99,
        BOOTSTRAP_STEPS[4].0,
        target_venv,
        progress_tx,
    );
    let _ = fs::remove_dir_all(&staged_dir);
    install_res
}

/// Synchronize `ndlocr-gpui-bridge` in an existing `venv` when its installed version differs
/// from `expected_version` (e.g. after upgrading the `.app`/`.exe` while keeping an existing `venv`).
/// Returns `Ok(true)` if an upgrade/reinstall was performed, or `Ok(false)` if already up to date.
pub(crate) fn sync_py_bridge_if_outdated(
    uv: &Path,
    venv_python: &Path,
    bridge_src: &Path,
    staging_root: &Path,
    expected_version: &str,
    progress_tx: Option<&mpsc::Sender<BootstrapProgress>>,
) -> Result<bool, String> {
    if installed_py_bridge_version(venv_python).as_deref() == Some(expected_version) {
        return Ok(false);
    }
    let venv_dir = venv_python
        .parent()
        .and_then(Path::parent)
        .unwrap_or(venv_python);
    let (dummy_tx, _dummy_rx) = mpsc::channel();
    let tx = progress_tx.unwrap_or(&dummy_tx);
    let _ = tx.send(BootstrapProgress {
        step_index: 4,
        total_steps: BOOTSTRAP_STEPS.len(),
        ratio: 0.90,
        message: format!(
            "GUI ブリッジを v{} に更新中… / Updating GUI bridge to v{}…",
            expected_version, expected_version
        ),
        log_line: Some(format!("Syncing py-bridge from {}", bridge_src.display())),
        target_venv: venv_dir.to_path_buf(),
    });
    install_py_bridge_from_source(uv, venv_python, bridge_src, staging_root, venv_dir, tx)?;
    Ok(true)
}

/// Check if an existing `venv` has an outdated `ndlocr_gpui_bridge` compared to the running
/// binary (`CARGO_PKG_VERSION`), and if so, reinstall the bundled `py-bridge` via writable staging.
pub fn ensure_py_bridge_synced(
    venv_python: &Path,
    progress_tx: Option<&mpsc::Sender<BootstrapProgress>>,
) -> Result<bool, String> {
    let expected = env!("CARGO_PKG_VERSION");
    if installed_py_bridge_version(venv_python).as_deref() == Some(expected) {
        return Ok(false);
    }
    let exe_path = env::current_exe().unwrap_or_else(|_| PathBuf::from("."));
    let Some(bridge_src) = find_py_bridge_source(&exe_path) else {
        // Dev/custom environments without bundled py-bridge source: keep existing install.
        return Ok(false);
    };
    let venv_dir = venv_python
        .parent()
        .and_then(Path::parent)
        .unwrap_or(venv_python);
    let (dummy_tx, _dummy_rx) = mpsc::channel();
    let tx = progress_tx.unwrap_or(&dummy_tx);
    let uv = ensure_uv(venv_dir, tx)?;
    let staging_root = user_app_support_dir().join("tmp");
    sync_py_bridge_if_outdated(
        &uv,
        venv_python,
        &bridge_src,
        &staging_root,
        expected,
        progress_tx,
    )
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

    let tmp_dir = user_app_support_dir().join("tmp");
    fs::create_dir_all(&tmp_dir)
        .map_err(|e| format!("Failed to create temporary dir {}: {}", tmp_dir.display(), e))?;
    let tmp_req = tmp_dir.join(format!("ndlocr_req_{}.txt", std::process::id()));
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

    // Step 5: Install py-bridge from bundled Resources or sibling directory via writable staging copy
    send_step(
        4,
        0.90,
        BOOTSTRAP_STEPS[4].0,
        Some("Installing ndlocr-gpui-bridge (writable staging copy)…".to_string()),
    );
    let bridge_src = find_py_bridge_source(&exe_path).ok_or_else(|| {
        "Bundled `py-bridge` directory was not found inside the application bundle or sibling folder."
            .to_string()
    })?;
    install_py_bridge_from_source(
        &uv,
        &venv_python,
        &bridge_src,
        &tmp_dir,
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

    #[test]
    fn translocated_app_falls_back_to_dot_ndlocr_lite_alt_venv() {
        let exe = Path::new(
            "/private/var/folders/qn/test/T/AppTranslocation/ABC/d/ndlocr-lite-alt.app/Contents/MacOS/ndlocr-lite-alt",
        );
        let target = determine_target_venv_dir(exe);
        assert_eq!(target, user_app_support_dir().join("venv"));
        assert!(
            target.to_string_lossy().contains(".ndlocr-lite-alt"),
            "Fallback venv should live under ~/.ndlocr-lite-alt: {}",
            target.display()
        );
    }

    fn set_tree_readonly(path: &Path, readonly: bool) {
        if path.is_dir() {
            if !readonly {
                let _ = make_path_writable(path);
            }
            if let Ok(entries) = fs::read_dir(path) {
                for entry in entries.flatten() {
                    set_tree_readonly(&entry.path(), readonly);
                }
            }
        }
        if let Ok(meta) = fs::metadata(path) {
            let mut perms = meta.permissions();
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                if readonly {
                    perms.set_mode(if meta.is_dir() { 0o555 } else { 0o444 });
                } else {
                    perms.set_mode(if meta.is_dir() { 0o755 } else { 0o644 });
                }
            }
            #[cfg(not(unix))]
            {
                perms.set_readonly(readonly);
            }
            let _ = fs::set_permissions(path, perms);
        }
    }

    #[test]
    fn installs_py_bridge_from_readonly_source_directory() {
        // Simulate macOS AppTranslocation / /Applications where Contents/Resources/py-bridge is strictly read-only.
        let Some(uv) = find_existing_uv() else {
            return;
        };
        let repo_bridge = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .expect("repo root")
            .join("py-bridge");
        assert!(repo_bridge.join("pyproject.toml").is_file());

        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let root = env::temp_dir().join(format!(
            "ndlocr_ro_bridge_test_{}_{}",
            std::process::id(),
            stamp
        ));
        let ro_bridge = root.join("readonly_app_resources").join("py-bridge");
        let venv_dir = root.join("dot_ndlocr_lite_alt").join("venv");
        let staging_root = root.join("dot_ndlocr_lite_alt").join("tmp");

        copy_dir_recursive_writable(&repo_bridge, &ro_bridge)
            .expect("copy py-bridge into test fixture");
        // Mark the entire source tree read-only (0o555 dirs / 0o444 files on macOS/Unix)
        set_tree_readonly(&ro_bridge, true);

        let result = (|| -> Result<(), String> {
            // Create a real lightweight temp venv with uv
            let status = Command::new(&uv)
                .args(["venv", "--python", "3.12", "--clear"])
                .arg(&venv_dir)
                .status()
                .map_err(|e| format!("failed to run uv venv: {}", e))?;
            if !status.success() {
                return Err(format!("uv venv failed with {:?}", status.code()));
            }
            let venv_python = candidate_venv_pythons(&venv_dir)
                .into_iter()
                .find(|p| p.is_file())
                .ok_or_else(|| "venv python not found".to_string())?;

            let (tx, _rx) = mpsc::channel();
            install_py_bridge_from_source(
                &uv,
                &venv_python,
                &ro_bridge,
                &staging_root,
                &venv_dir,
                &tx,
            )?;

            // 1. Read-only source directory must remain untouched (no *.egg-info written inside)
            let has_egg_info = fs::read_dir(&ro_bridge)
                .map_err(|e| e.to_string())?
                .flatten()
                .any(|e| e.file_name().to_string_lossy().ends_with(".egg-info"));
            if has_egg_info {
                return Err("egg-info was unexpectedly written inside read-only py-bridge".into());
            }

            // 2. Installed package must be importable from the new venv
            let check = Command::new(&venv_python)
                .args(["-c", "import ndlocr_gpui_bridge; print(ndlocr_gpui_bridge.__version__)"])
                .output()
                .map_err(|e| format!("failed to import ndlocr_gpui_bridge: {}", e))?;
            if !check.status.success() {
                return Err(format!(
                    "ndlocr_gpui_bridge import failed: {}",
                    String::from_utf8_lossy(&check.stderr)
                ));
            }

            // 3. Staging directory must be cleaned up after install
            let remaining: Vec<_> = fs::read_dir(&staging_root)
                .map_err(|e| e.to_string())?
                .flatten()
                .collect();
            if !remaining.is_empty() {
                return Err(format!("staging root not cleaned up: {:?}", remaining));
            }

            Ok(())
        })();

        // Restore write permissions before cleanup so remove_dir_all succeeds
        set_tree_readonly(&ro_bridge, false);
        let _ = fs::remove_dir_all(&root);

        result.expect("py-bridge install from read-only source must succeed");
    }

    #[test]
    fn syncs_outdated_py_bridge_version_in_existing_venv() {
        // Regression test: upgrading .app/.exe while keeping an existing venv that still has an
        // older ndlocr-gpui-bridge installed MUST automatically refresh py-bridge to match CARGO_PKG_VERSION.
        let Some(uv) = find_existing_uv() else {
            return;
        };
        let repo_bridge = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .expect("repo root")
            .join("py-bridge");

        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let root = env::temp_dir().join(format!(
            "ndlocr_sync_bridge_test_{}_{}",
            std::process::id(),
            stamp
        ));
        let old_bridge = root.join("old_py_bridge");
        let ro_new_bridge = root.join("ro_new_py_bridge");
        let venv_dir = root.join("existing_venv");
        let staging_root = root.join("tmp");

        // Build an outdated v0.1.0 bridge package fixture
        fs::create_dir_all(old_bridge.join("ndlocr_gpui_bridge")).expect("mkdir old bridge");
        fs::write(
            old_bridge.join("pyproject.toml"),
            r#"[build-system]
requires = ["setuptools>=61.0"]
build-backend = "setuptools.build_meta"

[project]
name = "ndlocr-gpui-bridge"
version = "0.1.0"
dependencies = []

[tool.setuptools.packages.find]
where = ["."]
include = ["ndlocr_gpui_bridge*"]
"#,
        )
        .expect("write old pyproject");
        fs::write(
            old_bridge.join("ndlocr_gpui_bridge").join("__init__.py"),
            "__version__ = '0.1.0'\n",
        )
        .expect("write old __init__.py");

        copy_dir_recursive_writable(&repo_bridge, &ro_new_bridge).expect("copy new bridge");
        set_tree_readonly(&ro_new_bridge, true);

        let result = (|| -> Result<(), String> {
            let status = Command::new(&uv)
                .args(["venv", "--python", "3.12", "--clear"])
                .arg(&venv_dir)
                .status()
                .map_err(|e| format!("failed to run uv venv: {}", e))?;
            if !status.success() {
                return Err(format!("uv venv failed with {:?}", status.code()));
            }
            let venv_python = candidate_venv_pythons(&venv_dir)
                .into_iter()
                .find(|p| p.is_file())
                .ok_or_else(|| "venv python not found".to_string())?;

            // Install outdated 0.1.0 bridge into the existing venv
            let old_status = Command::new(&uv)
                .args(["pip", "install", "--python"])
                .arg(&venv_python)
                .arg("--no-deps")
                .arg(&old_bridge)
                .status()
                .map_err(|e| format!("failed to install old bridge: {}", e))?;
            if !old_status.success() {
                return Err("failed to install old 0.1.0 bridge".into());
            }
            assert_eq!(
                installed_py_bridge_version(&venv_python).as_deref(),
                Some("0.1.0")
            );

            // Sync against read-only new bridge -> must upgrade to CARGO_PKG_VERSION
            let expected = env!("CARGO_PKG_VERSION");
            let synced = sync_py_bridge_if_outdated(
                &uv,
                &venv_python,
                &ro_new_bridge,
                &staging_root,
                expected,
                None,
            )?;
            if !synced {
                return Err("Expected sync_py_bridge_if_outdated to return true on version mismatch".into());
            }
            let after_ver = installed_py_bridge_version(&venv_python);
            if after_ver.as_deref() != Some(expected) {
                return Err(format!(
                    "Expected upgraded version {}, got {:?}",
                    expected, after_ver
                ));
            }

            // Calling sync again must be a fast no-op (returns false)
            let synced_again = sync_py_bridge_if_outdated(
                &uv,
                &venv_python,
                &ro_new_bridge,
                &staging_root,
                expected,
                None,
            )?;
            if synced_again {
                return Err("Expected second sync call to return false when already up to date".into());
            }

            // Verify updated label override & docx_writer module are present in upgraded venv
            let check = Command::new(&venv_python)
                .args([
                    "-c",
                    "from ndlocr_gpui_bridge import docx_writer, schema; assert schema._OVERRIDE_TRANSLATIONS['main_file_upload_btn']['ja'] == '画像またはPDFを選択する'; print('ok')",
                ])
                .output()
                .map_err(|e| e.to_string())?;
            if !check.status.success() {
                return Err(format!(
                    "Upgraded bridge verification failed: {}",
                    String::from_utf8_lossy(&check.stderr)
                ));
            }
            Ok(())
        })();

        set_tree_readonly(&ro_new_bridge, false);
        let _ = fs::remove_dir_all(&root);
        result.expect("outdated py-bridge in existing venv must auto-sync");
    }

    #[test]
    fn copy_dir_recursive_writable_copies_bytes_without_inheriting_xattrs_or_readonly() {
        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let root = env::temp_dir().join(format!(
            "ndlocr_copy_xattr_test_{}_{}",
            std::process::id(),
            stamp
        ));
        let src_dir = root.join("src");
        let dst_dir = root.join("dst");
        let src_file = src_dir.join("ndlocr_gpui_bridge").join("document_analyzer.py");
        fs::create_dir_all(src_file.parent().unwrap()).expect("create src");
        fs::write(&src_file, b"# test bridge source\nX = 1\n").expect("write src");

        // On macOS, attach com.apple.quarantine and a custom xattr to simulate AppTranslocation
        #[cfg(target_os = "macos")]
        {
            let _ = Command::new("xattr")
                .args([
                    "-w",
                    "com.apple.quarantine",
                    "0083;67600000;Safari;",
                    src_file.to_str().unwrap(),
                ])
                .status();
            let _ = Command::new("xattr")
                .args([
                    "-w",
                    "com.example.test_attr",
                    "restricted",
                    src_file.to_str().unwrap(),
                ])
                .status();
        }
        set_tree_readonly(&src_dir, true);

        let copy_res = copy_dir_recursive_writable(&src_dir, &dst_dir);
        set_tree_readonly(&src_dir, false);
        copy_res.expect("byte-stream copy must succeed from read-only quarantined source");

        let dst_file = dst_dir.join("ndlocr_gpui_bridge").join("document_analyzer.py");
        assert_eq!(
            fs::read(&dst_file).expect("read dst"),
            b"# test bridge source\nX = 1\n"
        );
        assert!(
            !fs::metadata(&dst_file).unwrap().permissions().readonly(),
            "destination file must be writable"
        );

        #[cfg(target_os = "macos")]
        {
            let out = Command::new("xattr")
                .arg(dst_file.to_str().unwrap())
                .output()
                .expect("run xattr");
            let attrs = String::from_utf8_lossy(&out.stdout);
            assert!(
                !attrs.contains("com.apple.quarantine") && !attrs.contains("com.example.test_attr"),
                "destination file must not inherit source xattrs (fcopyfile regression): {:?}",
                attrs
            );
        }

        let _ = fs::remove_dir_all(&root);
    }
}
