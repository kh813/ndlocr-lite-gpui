use crate::bootstrap::{ensure_uv, filter_upstream_requirements, find_py_bridge_source};
#[allow(unused_imports)]
use crate::venv::{resolve_app_base_dir, resolve_bundle_resources_dir};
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
/// atomically swaps the `.app` bundle (with rollback on error), clears quarantine,
/// and relaunches the updated app while keeping the sibling `venv/` untouched.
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

mv "$TARGET" "$BACKUP"
if mv "$NEW_APP" "$TARGET"; then
  xattr -dr com.apple.quarantine "$TARGET" 2>/dev/null || true
  rm -rf "$BACKUP" "$STAGE"
  open "$TARGET"
else
  mv "$BACKUP" "$TARGET" || true
  exit 1
fi
"#
    )
}

/// Download the latest macOS `.app` release archive, update bundled `py-bridge` in `venv` if present,
/// and schedule detached replacement + relaunch. Caller must quit the app upon `Ok(())`.
pub fn download_and_schedule_gui_update(
    release: &GuiReleaseInfo,
    venv_python: Option<&Path>,
    tx: mpsc::Sender<UpdateProgress>,
) -> Result<(), String> {
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (release, venv_python, tx);
        return Err(
            "In-app GUI self-update is currently supported on macOS .app bundles. Please download the latest release from GitHub."
                .to_string(),
        );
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
        let target_app = current_macos_app_bundle(&exe_path).ok_or_else(|| {
            "Self-update requires running from ndlocr-lite-alt.app bundle (not cargo run)."
                .to_string()
        })?;
        let parent_dir = resolve_app_base_dir(&exe_path);

        // Verify target parent directory is writable before downloading
        let probe = parent_dir.join(format!(".ndlocr_update_probe_{}", std::process::id()));
        fs::write(&probe, b"ok").map_err(|_| {
            format!(
                "Cannot write to {} to replace ndlocr-lite.app. Move the app to a writable folder or update manually.",
                parent_dir.display()
            )
        })?;
        let _ = fs::remove_file(&probe);

        let stage_root =
            env::temp_dir().join(format!("ndlocr-gui-update-{}", std::process::id()));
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

        // 3. Also refresh ndlocr-gpui-bridge in existing venv if bundled inside the new .app
        if let Some(py) = venv_python {
            let new_bridge = new_app.join("Contents").join("Resources").join("py-bridge");
            if py.is_file() && new_bridge.join("pyproject.toml").is_file() {
                emit(
                    &tx,
                    0.82,
                    "Python ブリッジを更新中…",
                    Some("Updating ndlocr-gpui-bridge in existing venv…".into()),
                );
                let (dummy_tx, _) = mpsc::channel();
                if let Ok(uv) = ensure_uv(py.parent().unwrap_or(py), &dummy_tx) {
                    let mut br_cmd = Command::new(&uv);
                    br_cmd
                        .args(["pip", "install", "--python"])
                        .arg(py)
                        .arg("--no-deps")
                        .arg(&new_bridge);
                    let _ = run_streamed_step(br_cmd, 0.82, 0.92, "Python ブリッジを更新中…", &tx);
                }
            }
        }

        // 4. Write & spawn detached replacement script
        emit(
            &tx,
            0.96,
            "アプリを差し替えて再起動します…",
            Some(format!("Replacing {} and relaunching…", target_app.display())),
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
            Path::new("/Applications/ndlocr-lite.app"),
            Path::new("/tmp/stage/ndlocr-lite.app"),
            Path::new("/tmp/stage"),
        );
        assert!(script.contains("PID=\"12345\""));
        assert!(script.contains("xattr -dr com.apple.quarantine"));
        assert!(script.contains("mv \"$BACKUP\" \"$TARGET\""));
        assert!(script.contains("open \"$TARGET\""));
    }
}
