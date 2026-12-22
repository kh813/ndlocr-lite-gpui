use crate::bootstrap::{
    copy_dir_recursive_writable, ensure_uv, filter_upstream_requirements, find_py_bridge_source,
};
#[allow(unused_imports)]
use crate::venv::{resolve_app_base_dir, resolve_bundle_resources_dir, user_app_support_dir};
use serde_json::Value;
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

pub const GUI_REPO: &str = "kh813/ndlocr-lite-gpui";
pub const CURRENT_GUI_VERSION: &str = env!("CARGO_PKG_VERSION");

#[derive(Debug, Clone)]
pub struct GuiReleaseInfo {
    pub tag_name: String,
    #[allow(dead_code)]
    pub version: String,
    pub html_url: String,
    #[allow(dead_code)]
    pub asset_name: Option<String>,
    pub asset_url: Option<String>,
    pub has_update: bool,
}

#[derive(Debug, Clone)]
pub struct UpstreamReleaseInfo {
    pub latest_version: String,
    pub url: String,
    pub has_update: bool,
}

#[derive(Debug, Clone)]
pub struct UpdateCheckResult {
    pub gui: Result<GuiReleaseInfo, String>,
    pub upstream: Result<UpstreamReleaseInfo, String>,
}

#[derive(Debug, Clone)]
pub struct UpdateProgress {
    pub ratio: f32,
    pub message: String,
    pub log_line: Option<String>,
}

/// Parse semantic version prefix `(major, minor, patch)` from strings like `"v0.0.2"` or `"2.1.0"`.
pub fn parse_semver(raw: &str) -> Option<(u64, u64, u64)> {
    let trimmed = raw.trim().trim_start_matches('v').trim_start_matches('V');
    let core = trimmed.split(['-', '+']).next().unwrap_or(trimmed);
    let mut parts = core.split('.');
    let major = parts.next()?.parse::<u64>().ok()?;
    let minor = parts.next().unwrap_or("0").parse::<u64>().ok()?;
    let patch = parts.next().unwrap_or("0").parse::<u64>().ok()?;
    Some((major, minor, patch))
}

pub fn is_newer_version(current: &str, latest: &str) -> bool {
    match (parse_semver(current), parse_semver(latest)) {
        (Some(c), Some(l)) => l > c,
        _ => false,
    }
}

fn fetch_json(url: &str) -> Result<Value, String> {
    #[cfg(not(windows))]
    let output = Command::new("curl")
        .args([
            "-fsSL",
            "--max-time",
            "10",
            "-H",
            "Accept: application/vnd.github+json",
            "-H",
            "User-Agent: ndlocr-lite-gpui",
            url,
        ])
        .output()
        .map_err(|e| format!("Failed to run curl: {}", e))?;

    #[cfg(windows)]
    let output = {
        let mut cmd = Command::new("powershell");
        cmd.args([
            "-NoProfile",
            "-Command",
            &format!(
                "(Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 -Headers @{{'User-Agent'='ndlocr-lite-gpui'}} -Uri '{}').Content",
                url
            ),
        ]);
        cmd.creation_flags(CREATE_NO_WINDOW);
        cmd.output()
            .map_err(|e| format!("Failed to run powershell: {}", e))?
    };

    if !output.status.success() {
        return Err(format!(
            "HTTP request failed ({}): {}",
            url,
            String::from_utf8_lossy(&output.stderr).trim()
        ));
    }
    serde_json::from_slice(&output.stdout).map_err(|e| format!("Invalid JSON from {}: {}", url, e))
}

fn expected_asset_suffix() -> &'static str {
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    {
        "macos-arm64.tar.gz"
    }
    #[cfg(all(target_os = "macos", target_arch = "x86_64"))]
    {
        "macos-x86_64.tar.gz"
    }
    #[cfg(all(target_os = "windows", target_arch = "x86_64"))]
    {
        "windows-x64.zip"
    }
    #[cfg(not(any(
        all(target_os = "macos", target_arch = "aarch64"),
        all(target_os = "macos", target_arch = "x86_64"),
        all(target_os = "windows", target_arch = "x86_64")
    )))]
    {
        "linux-x64.tar.gz"
    }
}

pub fn parse_github_release(json: &Value, current_version: &str, suffix: &str) -> Result<GuiReleaseInfo, String> {
    let tag_name = json
        .get("tag_name")
        .and_then(Value::as_str)
        .ok_or_else(|| "Release JSON missing tag_name".to_string())?
        .to_string();
    let version = tag_name.trim_start_matches('v').to_string();
    let html_url = json
        .get("html_url")
        .and_then(Value::as_str)
        .map(ToString::to_string)
        .unwrap_or_else(|| format!("https://github.com/{}/releases/tag/{}", GUI_REPO, tag_name));

    let mut asset_name = None;
    let mut asset_url = None;
    if let Some(assets) = json.get("assets").and_then(Value::as_array) {
        for asset in assets {
            let name = asset.get("name").and_then(Value::as_str).unwrap_or("");
            let dl = asset
                .get("browser_download_url")
                .and_then(Value::as_str)
                .unwrap_or("");
            if name.ends_with(suffix) && !dl.is_empty() {
                asset_name = Some(name.to_string());
                asset_url = Some(dl.to_string());
                break;
            }
        }
    }

    let has_update = is_newer_version(current_version, &version);
    Ok(GuiReleaseInfo {
        tag_name,
        version,
        html_url,
        asset_name,
        asset_url,
        has_update,
    })
}

pub fn parse_pypi_release(json: &Value, current_version: &str) -> Result<UpstreamReleaseInfo, String> {
    let latest_version = json
        .get("info")
        .and_then(|i| i.get("version"))
        .and_then(Value::as_str)
        .ok_or_else(|| "PyPI JSON missing info.version".to_string())?
        .to_string();
    let url = json
        .get("info")
        .and_then(|i| i.get("project_url"))
        .and_then(Value::as_str)
        .map(ToString::to_string)
        .unwrap_or_else(|| "https://pypi.org/project/ndlocr-lite/".to_string());
    let has_update = is_newer_version(current_version, &latest_version);
    Ok(UpstreamReleaseInfo {
        latest_version,
        url,
        has_update,
    })
}

pub fn check_all_updates(current_ocr_version: &str) -> UpdateCheckResult {
    let gui_url = format!("https://api.github.com/repos/{}/releases/latest", GUI_REPO);
    let gui = fetch_json(&gui_url).and_then(|v| {
        parse_github_release(&v, CURRENT_GUI_VERSION, expected_asset_suffix())
    });

    let pypi_url = "https://pypi.org/pypi/ndlocr-lite/json";
    let upstream = fetch_json(pypi_url).and_then(|v| parse_pypi_release(&v, current_ocr_version));

    UpdateCheckResult { gui, upstream }
}

/// Return the enclosing `.app` bundle path when running from inside a macOS app bundle.
#[allow(dead_code)]
pub fn current_macos_app_bundle(exe_path: &Path) -> Option<PathBuf> {
    if !cfg!(target_os = "macos") {
        return None;
    }
    let res = resolve_bundle_resources_dir(exe_path)?;
    let contents = res.parent()?;
    let app = contents.parent()?;
    if app.extension().and_then(|s| s.to_str()) == Some("app") {
        Some(app.to_path_buf())
    } else {
        None
    }
}

#[allow(dead_code)]
fn find_extracted_app_bundle(dir: &Path) -> Option<PathBuf> {
    if dir.extension().and_then(|s| s.to_str()) == Some("app")
        && dir.join("Contents").join("MacOS").is_dir()
    {
        return Some(dir.to_path_buf());
    }
    let entries = fs::read_dir(dir).ok()?;
    for entry in entries.flatten() {
        let p = entry.path();
        if p.is_dir() {
            if let Some(found) = find_extracted_app_bundle(&p) {
                return Some(found);
            }
        }
    }
    None
}

fn emit(tx: &mpsc::Sender<UpdateProgress>, ratio: f32, message: &str, log_line: Option<String>) {
    let _ = tx.send(UpdateProgress {
        ratio: ratio.clamp(0.0, 1.0),
        message: message.to_string(),
        log_line,
    });
}

fn run_streamed_step(
    mut cmd: Command,
    start_ratio: f32,
    end_ratio: f32,
    message: &str,
    tx: &mpsc::Sender<UpdateProgress>,
) -> Result<(), String> {
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("Failed to spawn process: {}", e))?;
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

    let mut seen = 0usize;
    let mut tail = Vec::new();
    for line in line_rx {
        let trimmed = line.trim().to_string();
        if trimmed.is_empty() {
            continue;
        }
        seen += 1;
        if tail.len() >= 12 {
            tail.remove(0);
        }
        tail.push(trimmed.clone());
        let frac = 1.0 - (1.0 / (1.0 + seen as f32 * 0.15));
        let ratio = start_ratio + (end_ratio - start_ratio) * frac.min(0.95);
        emit(tx, ratio, message, Some(trimmed));
    }

    if let Some(h) = t1 {
        let _ = h.join();
    }
    if let Some(h) = t2 {
        let _ = h.join();
    }

    let status = child.wait().map_err(|e| e.to_string())?;
    if !status.success() {
        return Err(format!(
            "{} failed (exit {:?}):\n{}",
            message,
            status.code(),
            tail.join("\n")
        ));
    }
    Ok(())
}

/// Build the detached macOS helper script that waits for the current PID to exit,
/// atomically installs/replaces the `.app` bundle (with rollback on error), clears quarantine,
/// and relaunches the updated app while keeping `venv/` untouched.
#[allow(dead_code)]
pub fn build_macos_replace_script(
    pid: u32,
    target_app: &Path,
    new_app: &Path,
    staging_root: &Path,
) -> String {
    let target = target_app.to_string_lossy().replace('\'', "'\\''");
    let new_src = new_app.to_string_lossy().replace('\'', "'\\''");
    let stage = staging_root.to_string_lossy().replace('\'', "'\\''");
    format!(
        r#"#!/bin/sh
set -eu
PID="{pid}"
TARGET='{target}'
NEW_APP='{new_src}'
BACKUP="${{TARGET}}.old.$$"
STAGE='{stage}'

# Wait up to 10 seconds for the current app process to exit cleanly
i=0
while kill -0 "$PID" 2>/dev/null && [ "$i" -lt 100 ]; do
  sleep 0.1
  i=$((i + 1))
done

mkdir -p "$(dirname "$TARGET")"
if [ -e "$TARGET" ]; then
  mv "$TARGET" "$BACKUP"
fi
if mv "$NEW_APP" "$TARGET"; then
  xattr -dr com.apple.quarantine "$TARGET" 2>/dev/null || true
  rm -rf "$BACKUP" "$STAGE"
  open "$TARGET"
else
  if [ -e "$BACKUP" ]; then
    mv "$BACKUP" "$TARGET" || true
  fi
  exit 1
fi
"#
    )
}

/// Ask Security.framework where a translocated `.app` really lives on disk.
/// `SecTranslocateCreateOriginalPathForURL` is looked up at run time, so a macOS that lacks it
/// simply yields `None`.
#[cfg(target_os = "macos")]
fn original_path_for_translocated(app: &Path) -> Option<PathBuf> {
    use std::ffi::{c_char, c_int, c_void, CStr};
    use std::os::unix::ffi::OsStrExt;

    type CFTypeRef = *const c_void;
    type OriginalPathFn = unsafe extern "C" fn(CFTypeRef, *mut CFTypeRef) -> CFTypeRef;

    #[link(name = "CoreFoundation", kind = "framework")]
    unsafe extern "C" {
        fn CFURLCreateFromFileSystemRepresentation(
            alloc: CFTypeRef,
            buf: *const u8,
            len: isize,
            is_dir: u8,
        ) -> CFTypeRef;
        fn CFURLGetFileSystemRepresentation(
            url: CFTypeRef,
            resolve_against_base: u8,
            buf: *mut u8,
            max_len: isize,
        ) -> u8;
        fn CFRelease(cf: CFTypeRef);
    }
    unsafe extern "C" {
        fn dlopen(path: *const c_char, mode: c_int) -> *mut c_void;
        fn dlsym(handle: *mut c_void, symbol: *const c_char) -> *mut c_void;
    }
    const RTLD_LAZY: c_int = 0x1;

    unsafe {
        let lib = dlopen(
            c"/System/Library/Frameworks/Security.framework/Security".as_ptr(),
            RTLD_LAZY,
        );
        if lib.is_null() {
            return None;
        }
        let sym = dlsym(lib, c"SecTranslocateCreateOriginalPathForURL".as_ptr());
        if sym.is_null() {
            return None;
        }
        let original_path: OriginalPathFn = std::mem::transmute(sym);

        let bytes = app.as_os_str().as_bytes();
        let url = CFURLCreateFromFileSystemRepresentation(
            std::ptr::null(),
            bytes.as_ptr(),
            bytes.len() as isize,
            1,
        );
        if url.is_null() {
            return None;
        }
        let mut err: CFTypeRef = std::ptr::null();
        let orig = original_path(url, &mut err);
        CFRelease(url);
        if !err.is_null() {
            CFRelease(err);
        }
        if orig.is_null() {
            return None;
        }
        let mut buf = vec![0u8; 4096];
        let ok = CFURLGetFileSystemRepresentation(orig, 1, buf.as_mut_ptr(), buf.len() as isize);
        CFRelease(orig);
        if ok == 0 {
            return None;
        }
        let path = CStr::from_ptr(buf.as_ptr() as *const c_char).to_bytes();
        let path = PathBuf::from(std::ffi::OsStr::from_bytes(path));
        let path = PathBuf::from(path.to_string_lossy().trim_end_matches('/'));
        (path.extension().and_then(|s| s.to_str()) == Some("app")
            && !path.to_string_lossy().contains("AppTranslocation"))
        .then_some(path)
    }
}

#[cfg(not(target_os = "macos"))]
#[allow(dead_code)]
fn original_path_for_translocated(_app: &Path) -> Option<PathBuf> {
    None
}

/// Resolve where macOS self-update should place the updated `.app`:
/// - If running from a writable `.app` bundle (not AppTranslocation / read-only DMG): replace in-place.
/// - Otherwise (e.g. AppTranslocation from Downloads or read-only `/Applications`): install permanently
///   into `~/Applications/ndlocr-lite-alt.app` so Gatekeeper prompts never recur on future updates.
#[allow(dead_code)]
pub fn resolve_macos_update_target(exe_path: &Path) -> Result<(PathBuf, bool), String> {
    let home = env::var_os("HOME")
        .map(PathBuf::from)
        .ok_or_else(|| "HOME environment variable is not set.".to_string())?;
    resolve_macos_update_target_with(exe_path, &home, original_path_for_translocated)
}

/// `resolve_macos_update_target` with the home folder and the AppTranslocation lookup
/// passed in, so the choice can be tested without a real translocated launch.
#[allow(dead_code)]
pub(crate) fn resolve_macos_update_target_with(
    exe_path: &Path,
    home: &Path,
    original_path: impl Fn(&Path) -> Option<PathBuf>,
) -> Result<(PathBuf, bool), String> {
    if let Some(running_app) = current_macos_app_bundle(exe_path) {
        // A quarantined app is run from a random read-only AppTranslocation mount. Map it back
        // to where the user actually put it, so the update replaces that copy instead of
        // dropping a second one into ~/Applications.
        let current_app = if running_app.to_string_lossy().contains("AppTranslocation") {
            original_path(&running_app).unwrap_or(running_app)
        } else {
            running_app
        };
        let s = current_app.to_string_lossy();
        let is_readonly_mount = s.contains("AppTranslocation") || s.starts_with("/Volumes/");
        if !is_readonly_mount {
            if let Some(parent_dir) = current_app.parent() {
                let probe = parent_dir.join(format!(".ndlocr_update_probe_{}", std::process::id()));
                if fs::write(&probe, b"ok").is_ok() {
                    let _ = fs::remove_file(&probe);
                    return Ok((current_app, false));
                }
            }
        }
    }
    let user_apps = home.join("Applications");
    fs::create_dir_all(&user_apps)
        .map_err(|e| format!("Failed to create {}: {}", user_apps.display(), e))?;
    Ok((user_apps.join("ndlocr-lite-alt.app"), true))
}

/// Where a GUI self-update downloads and unpacks the new release: the system temp folder
/// (`$TMPDIR` / `%TEMP%`), never next to the installed app or in the user's data folder.
pub(crate) fn gui_update_stage_root(pid: u32) -> PathBuf {
    env::temp_dir().join(format!("ndlocr-gui-update-{}", pid))
}

/// Build the detached Windows PowerShell updater script that waits for the current PID to exit,
/// replaces the release files (keeping sibling `venv\` intact), cleans staging, and relaunches.
#[allow(dead_code)]
pub fn build_windows_replace_script(
    pid: u32,
    target_dir: &Path,
    new_dir: &Path,
    exe_name: &str,
    staging_root: &Path,
) -> String {
    let target = target_dir.to_string_lossy().replace('\'', "''");
    let src = new_dir.to_string_lossy().replace('\'', "''");
    let stage = staging_root.to_string_lossy().replace('\'', "''");
    let exe = exe_name.replace('\'', "''");
    format!(
        r#"$ErrorActionPreference = 'Stop'
$pidToWait = {pid}
$targetDir = '{target}'
$sourceDir = '{src}'
$stageDir = '{stage}'
$exeName = '{exe}'

for ($i = 0; $i -lt 120; $i++) {{
    if (-not (Get-Process -Id $pidToWait -ErrorAction SilentlyContinue)) {{ break }}
    Start-Sleep -Milliseconds 100
}}

New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
Get-ChildItem -Path $sourceDir -Force | ForEach-Object {{
    if ($_.Name -ieq 'venv') {{ return }}
    $dest = Join-Path $targetDir $_.Name
    if ($_.PSIsContainer) {{
        if (Test-Path $dest) {{ Remove-Item -Recurse -Force $dest }}
        Copy-Item -Recurse -Force $_.FullName $dest
    }} else {{
        Copy-Item -Force $_.FullName $dest
    }}
}}

$newExe = Join-Path $targetDir $exeName
if (Test-Path $newExe) {{
    Start-Process -FilePath $newExe -WorkingDirectory $targetDir
}}
Start-Sleep -Milliseconds 300
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $stageDir
"#
    )
}

#[allow(dead_code)]
fn find_extracted_windows_bundle_dir(extract_dir: &Path) -> Option<PathBuf> {
    let exe_name = "ndlocr-lite-alt.exe";
    if extract_dir.join(exe_name).is_file() {
        return Some(extract_dir.to_path_buf());
    }
    if let Ok(entries) = fs::read_dir(extract_dir) {
        for entry in entries.flatten() {
            let p = entry.path();
            if p.is_dir() && p.join(exe_name).is_file() {
                return Some(p);
            }
        }
    }
    None
}

fn refresh_py_bridge_in_venv(
    venv_python: &Path,
    new_bridge_src: &Path,
    stage_root: &Path,
    tx: &mpsc::Sender<UpdateProgress>,
) {
    if !venv_python.is_file() || !new_bridge_src.join("pyproject.toml").is_file() {
        return;
    }
    emit(
        tx,
        0.82,
        "Python ブリッジを更新中…",
        Some("Updating ndlocr-gpui-bridge in existing venv…".into()),
    );
    let bridge_stage = stage_root.join("py-bridge-stage");
    let _ = fs::remove_dir_all(&bridge_stage);
    if copy_dir_recursive_writable(new_bridge_src, &bridge_stage).is_err() {
        return;
    }
    let (dummy_tx, _) = mpsc::channel();
    if let Ok(uv) = ensure_uv(venv_python.parent().unwrap_or(venv_python), &dummy_tx) {
        let mut br_cmd = Command::new(&uv);
        br_cmd
            .args(["pip", "install", "--reinstall", "--python"])
            .arg(venv_python)
            .arg("--no-deps")
            .arg(&bridge_stage);
        let _ = run_streamed_step(br_cmd, 0.82, 0.92, "Python ブリッジを更新中…", tx);
    }
    let _ = fs::remove_dir_all(&bridge_stage);
}

/// Download the latest release archive (macOS `.app` or Windows `.zip`), update bundled `py-bridge`
/// in the existing `venv`, and schedule detached replacement + relaunch. Caller must quit upon `Ok(())`.
pub fn download_and_schedule_gui_update(
    release: &GuiReleaseInfo,
    venv_python: Option<&Path>,
    tx: mpsc::Sender<UpdateProgress>,
) -> Result<(), String> {
    #[cfg(all(not(target_os = "macos"), not(windows)))]
    {
        let _ = (release, venv_python, tx);
        return Err(
            "In-app GUI self-update is currently supported on macOS and Windows. Please download the latest release from GitHub."
                .to_string(),
        );
    }

    #[cfg(windows)]
    {
        let asset_url = release.asset_url.as_deref().ok_or_else(|| {
            format!(
                "No Windows asset ({}) found in release {}.",
                expected_asset_suffix(),
                release.tag_name
            )
        })?;
        let exe_path = env::current_exe().map_err(|e| e.to_string())?;
        let target_dir = resolve_app_base_dir(&exe_path);
        let exe_name = exe_path
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("ndlocr-lite-alt.exe")
            .to_string();

        let probe = target_dir.join(format!(".ndlocr_update_probe_{}", std::process::id()));
        fs::write(&probe, b"ok").map_err(|_| {
            format!(
                "Cannot write to {} to update {}. Move the app to a writable folder or update manually.",
                target_dir.display(),
                exe_name
            )
        })?;
        let _ = fs::remove_file(&probe);

        let stage_root = gui_update_stage_root(std::process::id());
        let _ = fs::remove_dir_all(&stage_root);
        fs::create_dir_all(&stage_root).map_err(|e| e.to_string())?;
        let archive_path = stage_root.join("release.zip");
        let extract_dir = stage_root.join("extracted");
        fs::create_dir_all(&extract_dir).map_err(|e| e.to_string())?;

        emit(
            &tx,
            0.08,
            &format!("{} をダウンロード中…", release.tag_name),
            Some(format!("Downloading {}", asset_url)),
        );
        let mut dl_cmd = Command::new("powershell");
        dl_cmd.args([
            "-NoProfile",
            "-Command",
            &format!(
                "Invoke-WebRequest -UseBasicParsing -Uri '{}' -OutFile '{}'",
                asset_url.replace('\'', "''"),
                archive_path.to_string_lossy().replace('\'', "''")
            ),
        ]);
        run_streamed_step(
            dl_cmd,
            0.10,
            0.65,
            &format!("{} をダウンロード中…", release.tag_name),
            &tx,
        )?;

        emit(
            &tx,
            0.68,
            "アーカイブを展開中…",
            Some("Extracting release archive…".into()),
        );
        let mut unzip_cmd = Command::new("powershell");
        unzip_cmd.args([
            "-NoProfile",
            "-Command",
            &format!(
                "Expand-Archive -Force -Path '{}' -DestinationPath '{}'",
                archive_path.to_string_lossy().replace('\'', "''"),
                extract_dir.to_string_lossy().replace('\'', "''")
            ),
        ]);
        run_streamed_step(unzip_cmd, 0.68, 0.80, "アーカイブを展開中…", &tx)?;

        let new_bundle_dir = find_extracted_windows_bundle_dir(&extract_dir).ok_or_else(|| {
            "Downloaded archive did not contain ndlocr-lite-alt.exe.".to_string()
        })?;

        if let Some(py) = venv_python {
            refresh_py_bridge_in_venv(py, &new_bundle_dir.join("py-bridge"), &stage_root, &tx);
        }

        emit(
            &tx,
            0.96,
            "アプリを差し替えて再起動します…",
            Some(format!("Replacing {} and relaunching…", target_dir.display())),
        );
        let script_path = stage_root.join("apply_update.ps1");
        let script_body = build_windows_replace_script(
            std::process::id(),
            &target_dir,
            &new_bundle_dir,
            &exe_name,
            &stage_root,
        );
        fs::write(&script_path, script_body).map_err(|e| e.to_string())?;

        let mut helper = Command::new("powershell");
        helper
            .args([
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-WindowStyle",
                "Hidden",
                "-File",
            ])
            .arg(&script_path)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW);
        helper
            .spawn()
            .map_err(|e| format!("Failed to launch update helper: {}", e))?;

        emit(&tx, 1.0, "再起動しています…", None);
        Ok(())
    }

    #[cfg(target_os = "macos")]
    {
        let asset_url = release.asset_url.as_deref().ok_or_else(|| {
            format!(
                "No macOS asset ({}) found in release {}.",
                expected_asset_suffix(),
                release.tag_name
            )
        })?;
        let exe_path = env::current_exe().map_err(|e| e.to_string())?;
        let (target_app, relocated_to_user_apps) = resolve_macos_update_target(&exe_path)?;

        let stage_root = gui_update_stage_root(std::process::id());
        let _ = fs::remove_dir_all(&stage_root);
        fs::create_dir_all(&stage_root).map_err(|e| e.to_string())?;
        let archive_path = stage_root.join("release.tar.gz");
        let extract_dir = stage_root.join("extracted");
        fs::create_dir_all(&extract_dir).map_err(|e| e.to_string())?;

        // 1. Download archive
        emit(
            &tx,
            0.08,
            &format!("{} をダウンロード中…", release.tag_name),
            Some(format!("Downloading {}", asset_url)),
        );
        let mut dl_cmd = Command::new("curl");
        dl_cmd
            .args(["-fL", "--retry", "2", "-o"])
            .arg(&archive_path)
            .arg(asset_url);
        run_streamed_step(
            dl_cmd,
            0.10,
            0.65,
            &format!("{} をダウンロード中…", release.tag_name),
            &tx,
        )?;

        // 2. Extract archive
        emit(&tx, 0.68, "アーカイブを展開中…", Some("Extracting release archive…".into()));
        let mut tar_cmd = Command::new("tar");
        tar_cmd
            .arg("-xzf")
            .arg(&archive_path)
            .arg("-C")
            .arg(&extract_dir);
        run_streamed_step(tar_cmd, 0.68, 0.80, "アーカイブを展開中…", &tx)?;

        let new_app = find_extracted_app_bundle(&extract_dir).ok_or_else(|| {
            "Downloaded archive did not contain a valid .app bundle.".to_string()
        })?;

        // 3. Also refresh ndlocr-gpui-bridge in existing venv via writable staging copy
        if let Some(py) = venv_python {
            let new_bridge = new_app.join("Contents").join("Resources").join("py-bridge");
            refresh_py_bridge_in_venv(py, &new_bridge, &stage_root, &tx);
        }

        // 4. Write & spawn detached replacement script
        let replace_msg = if relocated_to_user_apps {
            format!(
                "{} へ配置して再起動します…",
                target_app.display()
            )
        } else {
            "アプリを差し替えて再起動します…".to_string()
        };
        emit(
            &tx,
            0.96,
            &replace_msg,
            Some(format!("Installing to {} and relaunching…", target_app.display())),
        );
        let script_path = stage_root.join("apply_update.sh");
        let script_body =
            build_macos_replace_script(std::process::id(), &target_app, &new_app, &stage_root);
        fs::write(&script_path, script_body).map_err(|e| e.to_string())?;

        Command::new("/bin/sh")
            .arg(&script_path)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| format!("Failed to launch update helper: {}", e))?;

        emit(&tx, 1.0, "再起動しています…", None);
        Ok(())
    }
}

/// Upgrade upstream `ndlocr-lite` (and its non-flet dependencies) inside the existing `venv`.
pub fn upgrade_upstream_ocr_in_venv(
    venv_python: &Path,
    tx: mpsc::Sender<UpdateProgress>,
) -> Result<(), String> {
    if !venv_python.is_file() {
        return Err(format!("Python executable not found: {}", venv_python.display()));
    }
    let venv_dir = venv_python
        .parent()
        .and_then(Path::parent)
        .unwrap_or(venv_python);

    emit(&tx, 0.08, "uv を確認中…", Some("Checking uv…".into()));
    let (boot_tx, _) = mpsc::channel();
    let uv = ensure_uv(venv_dir, &boot_tx)?;

    let upstream_source =
        env::var("NDLOCR_UPSTREAM_SOURCE").unwrap_or_else(|_| "ndlocr-lite".to_string());
    emit(
        &tx,
        0.15,
        "本家 ndlocr-lite を最新化中…",
        Some(format!("Upgrading {} (--no-deps)…", upstream_source)),
    );
    let mut cmd_up = Command::new(&uv);
    cmd_up
        .args(["pip", "install", "--python"])
        .arg(venv_python)
        .args(["--upgrade", "--no-deps"])
        .arg(&upstream_source);
    run_streamed_step(cmd_up, 0.15, 0.55, "本家 ndlocr-lite を最新化中…", &tx)?;

    emit(
        &tx,
        0.58,
        "依存ライブラリを更新中（flet 除外）…",
        Some("Updating non-flet OCR dependencies…".into()),
    );
    let mut req_cmd = Command::new(venv_python);
    req_cmd.args([
        "-c",
        "from importlib.metadata import requires\nfor r in (requires('ndlocr-lite') or []):\n    print(r)",
    ]);
    #[cfg(windows)]
    req_cmd.creation_flags(CREATE_NO_WINDOW);
    let req_out = req_cmd
        .output()
        .map_err(|e| format!("Failed to read ndlocr-lite metadata: {}", e))?;
    if req_out.status.success() {
        let raw_lines: Vec<String> = String::from_utf8_lossy(&req_out.stdout)
            .lines()
            .map(ToString::to_string)
            .collect();
        let filtered = filter_upstream_requirements(&raw_lines);
        if !filtered.is_empty() {
            let tmp_req =
                env::temp_dir().join(format!("ndlocr_upgrade_req_{}.txt", std::process::id()));
            fs::write(&tmp_req, filtered.join("\n")).map_err(|e| e.to_string())?;
            let mut cmd_deps = Command::new(&uv);
            cmd_deps
                .args(["pip", "install", "--python"])
                .arg(venv_python)
                .arg("-r")
                .arg(&tmp_req);
            let res = run_streamed_step(
                cmd_deps,
                0.60,
                0.90,
                "依存ライブラリを更新中…",
                &tx,
            );
            let _ = fs::remove_file(&tmp_req);
            res?;
        }
    }

    // Ensure py-bridge stays intact
    let exe_path = env::current_exe().unwrap_or_else(|_| PathBuf::from("."));
    if let Some(bridge_src) = find_py_bridge_source(&exe_path) {
        emit(&tx, 0.92, "ブリッジ整合性を確認中…", None);
        let mut cmd_br = Command::new(&uv);
        cmd_br
            .args(["pip", "install", "--python"])
            .arg(venv_python)
            .arg("--no-deps")
            .arg(&bridge_src);
        let _ = run_streamed_step(cmd_br, 0.92, 0.98, "ブリッジを確認中…", &tx);
    }

    emit(&tx, 1.0, "OCR 本体の更新が完了しました。再接続しています…", None);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn semver_comparison_handles_v_prefix_and_numeric_order() {
        assert!(is_newer_version("0.0.2", "v0.0.3"));
        assert!(is_newer_version("0.0.2", "0.0.10"));
        assert!(is_newer_version("2.0.0", "2.1.0"));
        assert!(!is_newer_version("0.0.2", "v0.0.2"));
        assert!(!is_newer_version("0.0.3", "v0.0.2"));
        assert!(!is_newer_version("2.0.0", "1.9.9"));
    }

    #[test]
    fn parses_github_release_and_picks_matching_asset() {
        let payload = json!({
            "tag_name": "v0.0.5",
            "html_url": "https://github.com/kh813/ndlocr-lite-gpui/releases/tag/v0.0.5",
            "assets": [
                {
                    "name": "ndlocr-lite-gpui-v0.0.5-windows-x64.zip",
                    "browser_download_url": "https://example.com/win.zip"
                },
                {
                    "name": "ndlocr-lite-gpui-v0.0.5-macos-arm64.tar.gz",
                    "browser_download_url": "https://example.com/mac.tar.gz"
                }
            ]
        });
        let info = parse_github_release(&payload, "0.0.2", "macos-arm64.tar.gz").unwrap();
        assert_eq!(info.tag_name, "v0.0.5");
        assert_eq!(info.version, "0.0.5");
        assert!(info.has_update);
        assert_eq!(
            info.asset_name.as_deref(),
            Some("ndlocr-lite-gpui-v0.0.5-macos-arm64.tar.gz")
        );
        assert_eq!(info.asset_url.as_deref(), Some("https://example.com/mac.tar.gz"));
    }

    #[test]
    fn parses_pypi_release_json() {
        let payload = json!({
            "info": {
                "version": "2.1.0",
                "project_url": "https://pypi.org/project/ndlocr-lite/"
            }
        });
        let info = parse_pypi_release(&payload, "2.0.0").unwrap();
        assert_eq!(info.latest_version, "2.1.0");
        assert!(info.has_update);
    }

    #[test]
    fn macos_replace_script_contains_rollback_and_quarantine_clear() {
        let script = build_macos_replace_script(
            12345,
            Path::new("/Applications/ndlocr-lite-alt.app"),
            Path::new("/tmp/stage/ndlocr-lite-alt.app"),
            Path::new("/tmp/stage"),
        );
        assert!(script.contains("PID=\"12345\""));
        assert!(script.contains("mkdir -p \"$(dirname \"$TARGET\")\""));
        assert!(script.contains("xattr -dr com.apple.quarantine"));
        assert!(script.contains("mv \"$BACKUP\" \"$TARGET\""));
        assert!(script.contains("open \"$TARGET\""));
    }

    #[test]
    fn windows_replace_script_waits_for_pid_preserves_venv_and_relaunches() {
        let script = build_windows_replace_script(
            4242,
            Path::new(r"C:\Apps\ndlocr-lite-alt"),
            Path::new(r"C:\Temp\stage\extracted\ndlocr-lite-alt"),
            "ndlocr-lite-alt.exe",
            Path::new(r"C:\Temp\stage"),
        );
        assert!(script.contains("$pidToWait = 4242"));
        assert!(script.contains("if ($_.Name -ieq 'venv')"));
        assert!(script.contains("Start-Process -FilePath $newExe"));
        assert!(script.contains("ndlocr-lite-alt.exe"));
    }

    /// A fresh, empty scratch folder under the system temp dir for one test.
    fn scratch(name: &str) -> PathBuf {
        let dir = env::temp_dir().join(format!("ndlocr-updater-test-{}-{}", name, std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[cfg(target_os = "macos")]
    fn fake_app(dir: &Path, marker: &str) -> PathBuf {
        let app = dir.join("ndlocr-lite-alt.app");
        let macos = app.join("Contents").join("MacOS");
        fs::create_dir_all(&macos).unwrap();
        fs::create_dir_all(app.join("Contents").join("Resources")).unwrap();
        fs::write(macos.join("ndlocr-lite-alt"), marker).unwrap();
        app
    }

    const TRANSLOCATED_EXE: &str =
        "/private/var/folders/qn/test/T/AppTranslocation/ABC/d/ndlocr-lite-alt.app/Contents/MacOS/ndlocr-lite-alt";

    /// Regression (v0.3.17): a quarantined app installed in its own folder
    /// (~/Applications/ndlocr-lite-alt/ndlocr-lite-alt.app) runs from AppTranslocation;
    /// the update must replace that copy, not create ../ndlocr-lite-alt.app next to the folder.
    #[cfg(target_os = "macos")]
    #[test]
    fn macos_translocated_update_replaces_the_original_install_in_place() {
        let root = scratch("translocated");
        let home = root.join("home");
        let install_dir = home.join("Applications").join("ndlocr-lite-alt");
        let original = fake_app(&install_dir, "old");

        let orig = original.clone();
        let (target, relocated) =
            resolve_macos_update_target_with(Path::new(TRANSLOCATED_EXE), &home, move |p| {
                assert!(p.to_string_lossy().contains("AppTranslocation"));
                Some(orig.clone())
            })
            .expect("resolve target");
        assert_eq!(target, original);
        assert!(!relocated);
        // nothing was created next to the install folder
        assert!(!home.join("Applications").join("ndlocr-lite-alt.app").exists());
        let _ = fs::remove_dir_all(&root);
    }

    /// When macOS cannot say where a translocated app came from, the update falls back to
    /// ~/Applications/ndlocr-lite-alt.app (and says so).
    #[cfg(target_os = "macos")]
    #[test]
    fn macos_translocated_update_without_original_relocates_to_user_applications() {
        let root = scratch("relocate");
        let home = root.join("home");
        let (target, relocated) =
            resolve_macos_update_target_with(Path::new(TRANSLOCATED_EXE), &home, |_| None).unwrap();
        assert!(relocated);
        assert_eq!(target, home.join("Applications").join("ndlocr-lite-alt.app"));
        let _ = fs::remove_dir_all(&root);
    }

    /// An app run from where it is installed (writable folder) is replaced in place; the
    /// translocation lookup is not even consulted.
    #[cfg(target_os = "macos")]
    #[test]
    fn macos_update_of_a_writable_install_replaces_it_in_place() {
        let root = scratch("inplace");
        let install_dir = root.join("Apps").join("ndlocr-lite-alt");
        let app = fake_app(&install_dir, "old");
        let exe = app.join("Contents").join("MacOS").join("ndlocr-lite-alt");
        let (target, relocated) = resolve_macos_update_target_with(&exe, &root.join("home"), |_| {
            panic!("not translocated: no lookup expected")
        })
        .unwrap();
        assert_eq!(target, app);
        assert!(!relocated);
        // the write probe leaves nothing behind
        let left: Vec<_> = fs::read_dir(&install_dir).unwrap().flatten().map(|e| e.file_name()).collect();
        assert_eq!(left, vec![std::ffi::OsString::from("ndlocr-lite-alt.app")]);
        let _ = fs::remove_dir_all(&root);
    }

    /// The real Security.framework lookup is safe on a path that is not translocated.
    #[cfg(target_os = "macos")]
    #[test]
    fn macos_original_path_lookup_returns_none_for_a_non_translocated_path() {
        assert_eq!(original_path_for_translocated(Path::new(TRANSLOCATED_EXE).parent().unwrap()), None);
        assert_eq!(original_path_for_translocated(Path::new("/Applications/Nope.app")), None);
    }

    /// Regression (v0.3.17): download / unpack go to the system temp folder, not next to the
    /// installed app or into ~/.ndlocr-lite-alt/tmp.
    #[test]
    fn gui_update_staging_is_in_the_system_temp_folder() {
        let stage = gui_update_stage_root(4242);
        assert!(stage.starts_with(env::temp_dir()), "{}", stage.display());
        assert!(!stage.starts_with(user_app_support_dir()));
        assert_eq!(stage.file_name().unwrap(), "ndlocr-gui-update-4242");
    }

    /// Run the generated macOS replace script for real (with `open` / `xattr` stubbed):
    /// the new app lands exactly at the target, nothing appears beside the install folder,
    /// the backup and the staging folder are gone, and the target is relaunched.
    #[cfg(unix)]
    #[test]
    fn macos_replace_script_swaps_the_app_in_place_and_cleans_up() {
        let root = scratch("script");
        let install_dir = root.join("Applications").join("ndlocr-lite-alt");
        let target = install_dir.join("ndlocr-lite-alt.app");
        fs::create_dir_all(target.join("Contents")).unwrap();
        fs::write(target.join("Contents").join("version"), "old").unwrap();
        fs::write(install_dir.join("README.md"), "keep").unwrap();
        let stage = root.join("tmp").join("ndlocr-gui-update-1");
        let new_app = stage.join("extracted").join("ndlocr-lite-alt.app");
        fs::create_dir_all(new_app.join("Contents")).unwrap();
        fs::write(new_app.join("Contents").join("version"), "new").unwrap();

        let (bin, log) = stub_bin(&root);
        let dead_pid = Command::new("true").spawn().unwrap();
        let pid = dead_pid.id();
        let mut child = dead_pid;
        child.wait().unwrap();

        let script = root.join("apply_update.sh");
        fs::write(&script, build_macos_replace_script(pid, &target, &new_app, &stage)).unwrap();
        let status = Command::new("/bin/sh")
            .arg(&script)
            .env("PATH", format!("{}:/usr/bin:/bin", bin.display()))
            .status()
            .unwrap();
        assert!(status.success());

        assert_eq!(fs::read_to_string(target.join("Contents").join("version")).unwrap(), "new");
        assert_eq!(fs::read_to_string(install_dir.join("README.md")).unwrap(), "keep");
        let mut beside: Vec<String> = fs::read_dir(&install_dir)
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        beside.sort();
        assert_eq!(beside, vec!["README.md", "ndlocr-lite-alt.app"], "backup left behind?");
        let apps: Vec<String> = fs::read_dir(root.join("Applications"))
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        assert_eq!(apps, vec!["ndlocr-lite-alt"], "an app was created outside the install folder");
        assert!(!stage.exists(), "staging folder not removed");
        let calls = fs::read_to_string(&log).unwrap();
        assert!(calls.contains(&format!("open {}", target.display())), "{}", calls);
        let _ = fs::remove_dir_all(&root);
    }

    /// If the new app cannot be moved into place, the old one is put back.
    #[cfg(unix)]
    #[test]
    fn macos_replace_script_rolls_back_when_the_new_app_is_missing() {
        let root = scratch("rollback");
        let target = root.join("Apps").join("ndlocr-lite-alt.app");
        fs::create_dir_all(target.join("Contents")).unwrap();
        fs::write(target.join("Contents").join("version"), "old").unwrap();
        let stage = root.join("stage");
        fs::create_dir_all(&stage).unwrap();
        let (bin, log) = stub_bin(&root);

        let script = root.join("apply_update.sh");
        fs::write(
            &script,
            build_macos_replace_script(999_999, &target, &stage.join("missing.app"), &stage),
        )
        .unwrap();
        let status = Command::new("/bin/sh")
            .arg(&script)
            .env("PATH", format!("{}:/usr/bin:/bin", bin.display()))
            .stderr(Stdio::null())
            .status()
            .unwrap();
        assert!(!status.success());
        assert_eq!(fs::read_to_string(target.join("Contents").join("version")).unwrap(), "old");
        let left: Vec<_> = fs::read_dir(root.join("Apps")).unwrap().flatten().collect();
        assert_eq!(left.len(), 1, "backup not restored");
        assert!(!fs::read_to_string(&log).unwrap_or_default().contains("open"));
        let _ = fs::remove_dir_all(&root);
    }

    /// `open` and `xattr` stand-ins that only record their arguments.
    #[cfg(unix)]
    fn stub_bin(root: &Path) -> (PathBuf, PathBuf) {
        use std::os::unix::fs::PermissionsExt;
        let bin = root.join("bin");
        fs::create_dir_all(&bin).unwrap();
        let log = root.join("calls.log");
        for name in ["open", "xattr"] {
            let p = bin.join(name);
            fs::write(&p, format!("#!/bin/sh\necho \"{} $*\" >> '{}'\n", name, log.display())).unwrap();
            fs::set_permissions(&p, fs::Permissions::from_mode(0o755)).unwrap();
        }
        (bin, log)
    }
}
