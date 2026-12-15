use std::env;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone)]
pub struct ResolvedPython {
    pub python_path: PathBuf,
    #[allow(dead_code)]
    pub base_dir: PathBuf,
}

pub fn candidate_venv_pythons(venv_dir: &Path) -> Vec<PathBuf> {
    if cfg!(windows) {
        vec![venv_dir.join("Scripts").join("python.exe")]
    } else {
        vec![
            venv_dir.join("bin").join("python3"),
            venv_dir.join("bin").join("python"),
        ]
    }
}

/// Primary writable user directory for fallback venv, uv runtime, and build staging:
/// `~/.ndlocr-lite-alt` (or `NDLOCR_HOME` when explicitly overridden).
pub fn user_app_support_dir() -> PathBuf {
    if let Ok(custom) = env::var("NDLOCR_HOME") {
        let trimmed = custom.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    let home = env::var_os("HOME")
        .or_else(|| env::var_os("USERPROFILE"))
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."));
    home.join(".ndlocr-lite-alt")
}

/// Legacy app-support directories from v0.1.x so existing user venvs continue to work.
pub fn legacy_user_app_support_dirs() -> Vec<PathBuf> {
    let mut dirs = Vec::new();
    #[cfg(target_os = "macos")]
    {
        if let Some(home) = env::var_os("HOME").map(PathBuf::from) {
            dirs.push(
                home.join("Library")
                    .join("Application Support")
                    .join("ndlocr-lite-gpui"),
            );
        }
    }
    #[cfg(windows)]
    {
        if let Some(root) = env::var_os("LOCALAPPDATA")
            .map(PathBuf::from)
            .or_else(|| {
                env::var_os("USERPROFILE").map(|h| PathBuf::from(h).join("AppData").join("Local"))
            })
        {
            dirs.push(root.join("ndlocr-lite-gpui"));
        }
    }
    #[cfg(all(not(target_os = "macos"), not(windows)))]
    {
        if let Some(root) = env::var_os("XDG_DATA_HOME")
            .map(PathBuf::from)
            .or_else(|| env::var_os("HOME").map(|h| PathBuf::from(h).join(".local").join("share")))
        {
            dirs.push(root.join("ndlocr-lite-gpui"));
        }
    }
    dirs
}

/// Resolve the base directory alongside the executable (or alongside the `.app` bundle on macOS).
pub fn resolve_app_base_dir(exe_path: &Path) -> PathBuf {
    if cfg!(target_os = "macos") {
        if let Some(macos_dir) = exe_path.parent() {
            if macos_dir.file_name().and_then(|s| s.to_str()) == Some("MacOS") {
                if let Some(contents_dir) = macos_dir.parent() {
                    if contents_dir.file_name().and_then(|s| s.to_str()) == Some("Contents") {
                        if let Some(app_bundle) = contents_dir.parent() {
                            if app_bundle.extension().and_then(|s| s.to_str()) == Some("app") {
                                if let Some(parent) = app_bundle.parent() {
                                    return parent.to_path_buf();
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    exe_path
        .parent()
        .map(Path::to_path_buf)
        .unwrap_or_else(|| PathBuf::from("."))
}

/// Return the macOS `.app/Contents/Resources` directory when running from inside an app bundle.
pub fn resolve_bundle_resources_dir(exe_path: &Path) -> Option<PathBuf> {
    if !cfg!(target_os = "macos") {
        return None;
    }
    let macos_dir = exe_path.parent()?;
    if macos_dir.file_name().and_then(|s| s.to_str()) != Some("MacOS") {
        return None;
    }
    let contents_dir = macos_dir.parent()?;
    if contents_dir.file_name().and_then(|s| s.to_str()) != Some("Contents") {
        return None;
    }
    Some(contents_dir.join("Resources"))
}

/// Verify that a candidate Python interpreter has both upstream `ocr` and `ndlocr_gpui_bridge` installed.
pub fn is_python_environment_ready(python_path: &Path) -> bool {
    if !python_path.is_file() {
        return false;
    }
    let mut cmd = std::process::Command::new(python_path);
    cmd.args([
        "-c",
        "import importlib.util, sys; sys.exit(0 if (importlib.util.find_spec('ocr') and importlib.util.find_spec('ndlocr_gpui_bridge')) else 1)",
    ]);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000);
    }
    cmd.status().map(|s| s.success()).unwrap_or(false)
}

/// Return the installed `ndlocr_gpui_bridge.__version__` inside `python_path`, if importable.
pub fn installed_py_bridge_version(python_path: &Path) -> Option<String> {
    if !python_path.is_file() {
        return None;
    }
    let mut cmd = std::process::Command::new(python_path);
    cmd.args([
        "-c",
        "import ndlocr_gpui_bridge; print(getattr(ndlocr_gpui_bridge, '__version__', ''))",
    ]);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000);
    }
    let out = cmd.output().ok()?;
    if !out.status.success() {
        return None;
    }
    let ver = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if ver.is_empty() {
        None
    } else {
        Some(ver)
    }
}

/// Locate a ready Python interpreter in priority order:
/// 1. `NDLOCR_PYTHON` environment variable
/// 2. Sibling `venv/` next to executable or `.app` bundle
/// 3. macOS `.app/Contents/Resources/venv` fallback
/// 4. User data fallback (`~/.ndlocr-lite-alt/venv`, plus legacy v0.1.x paths)
/// 5. Dev fallback: walking up from `target/{debug,release}` or current working directory
pub fn resolve_python() -> Result<ResolvedPython, String> {
    let mut searched: Vec<PathBuf> = Vec::new();

    if let Ok(env_py) = env::var("NDLOCR_PYTHON") {
        let p = PathBuf::from(env_py.trim());
        if is_python_environment_ready(&p) {
            let base = p
                .parent()
                .and_then(Path::parent)
                .and_then(Path::parent)
                .map(Path::to_path_buf)
                .unwrap_or_else(|| PathBuf::from("."));
            return Ok(ResolvedPython {
                python_path: p,
                base_dir: base,
            });
        }
        searched.push(p);
    }

    let exe_path = env::current_exe().unwrap_or_else(|_| PathBuf::from("."));
    let base_dir = resolve_app_base_dir(&exe_path);

    // 2. Sibling venv/
    for candidate in candidate_venv_pythons(&base_dir.join("venv")) {
        if is_python_environment_ready(&candidate) {
            return Ok(ResolvedPython {
                python_path: candidate,
                base_dir,
            });
        }
        searched.push(candidate);
    }

    // 3. macOS .app/Contents/Resources/venv fallback
    if let Some(res_dir) = resolve_bundle_resources_dir(&exe_path) {
        for candidate in candidate_venv_pythons(&res_dir.join("venv")) {
            if is_python_environment_ready(&candidate) {
                return Ok(ResolvedPython {
                    python_path: candidate,
                    base_dir,
                });
            }
            searched.push(candidate);
        }
    }

    // 4. User fallback venv (`~/.ndlocr-lite-alt/venv`, then legacy paths)
    let mut fallback_roots = vec![user_app_support_dir()];
    fallback_roots.extend(legacy_user_app_support_dirs());
    for root in fallback_roots {
        let support_venv = root.join("venv");
        for candidate in candidate_venv_pythons(&support_venv) {
            if is_python_environment_ready(&candidate) {
                return Ok(ResolvedPython {
                    python_path: candidate,
                    base_dir: root,
                });
            }
            searched.push(candidate);
        }
    }

    // 5. Dev fallback: only when running from cargo target/{debug,release}
    let is_cargo_target = exe_path
        .components()
        .any(|c| c.as_os_str() == "target");
    if is_cargo_target {
        let mut ancestor_roots = vec![base_dir.clone()];
        if let Ok(cwd) = env::current_dir() {
            ancestor_roots.push(cwd);
        }
        for root in ancestor_roots {
            let mut cursor = Some(root.as_path());
            for _ in 0..5 {
                if let Some(dir) = cursor {
                    for candidate in candidate_venv_pythons(&dir.join("venv")) {
                        if is_python_environment_ready(&candidate) {
                            return Ok(ResolvedPython {
                                python_path: candidate,
                                base_dir: dir.to_path_buf(),
                            });
                        }
                        if !searched.contains(&candidate) {
                            searched.push(candidate);
                        }
                    }
                    cursor = dir.parent();
                }
            }
        }
    }

    let list = searched
        .iter()
        .map(|p| format!("  - {}", p.display()))
        .collect::<Vec<_>>()
        .join("\n");
    Err(format!(
        "Python venv not ready.\nSearched paths:\n{}",
        list
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolves_base_dir_for_plain_binary() {
        let exe = PathBuf::from("/opt/ndlocr/ndlocr-lite");
        assert_eq!(resolve_app_base_dir(&exe), PathBuf::from("/opt/ndlocr"));
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn resolves_base_dir_and_resources_for_macos_app_bundle() {
        let exe = PathBuf::from(
            "/Applications/ndlocr-bundle/ndlocr-lite.app/Contents/MacOS/ndlocr-lite",
        );
        assert_eq!(
            resolve_app_base_dir(&exe),
            PathBuf::from("/Applications/ndlocr-bundle")
        );
        assert_eq!(
            resolve_bundle_resources_dir(&exe),
            Some(PathBuf::from(
                "/Applications/ndlocr-bundle/ndlocr-lite.app/Contents/Resources"
            ))
        );
    }

    #[test]
    fn candidate_paths_match_platform() {
        let candidates = candidate_venv_pythons(Path::new("/tmp/app/venv"));
        assert!(!candidates.is_empty());
        if cfg!(windows) {
            assert!(candidates[0].ends_with("Scripts\\python.exe"));
        } else {
            assert!(candidates[0].ends_with("bin/python3"));
        }
    }
}
