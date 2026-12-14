use std::env;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone)]
pub struct ResolvedPython {
    pub python_path: PathBuf,
    #[allow(dead_code)]
    pub base_dir: PathBuf,
}

fn candidate_venv_pythons(venv_dir: &Path) -> Vec<PathBuf> {
    if cfg!(windows) {
        vec![venv_dir.join("Scripts").join("python.exe")]
    } else {
        vec![
            venv_dir.join("bin").join("python3"),
            venv_dir.join("bin").join("python"),
        ]
    }
}

/// Resolve the base directory alongside the executable (or alongside the `.app` bundle on macOS).
pub fn resolve_app_base_dir(exe_path: &Path) -> PathBuf {
    // On macOS, an app bundle runs from `<dir>/Foo.app/Contents/MacOS/<bin>`.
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

/// Locate the Python interpreter in priority order:
/// 1. `NDLOCR_PYTHON` environment variable
/// 2. Sibling `venv/` next to executable or `.app` bundle
/// 3. macOS `.app/Contents/Resources/venv` fallback (App Translocation safeguard)
/// 4. Dev fallback: walking up from `target/{debug,release}` or current working directory
pub fn resolve_python() -> Result<ResolvedPython, String> {
    let mut searched: Vec<PathBuf> = Vec::new();

    if let Ok(env_py) = env::var("NDLOCR_PYTHON") {
        let p = PathBuf::from(env_py.trim());
        if p.is_file() {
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
        if candidate.is_file() {
            return Ok(ResolvedPython {
                python_path: candidate,
                base_dir,
            });
        }
        searched.push(candidate);
    }

    // 3. macOS .app/Contents/Resources/venv fallback
    if cfg!(target_os = "macos") {
        if let Some(contents_dir) = exe_path.parent().and_then(Path::parent) {
            if contents_dir.file_name().and_then(|s| s.to_str()) == Some("Contents") {
                for candidate in
                    candidate_venv_pythons(&contents_dir.join("Resources").join("venv"))
                {
                    if candidate.is_file() {
                        return Ok(ResolvedPython {
                            python_path: candidate,
                            base_dir,
                        });
                    }
                    searched.push(candidate);
                }
            }
        }
    }

    // 4. Dev fallback: check ancestor directories (e.g. cargo run from gpui-frontend/target/debug)
    let mut ancestor_roots = vec![base_dir.clone()];
    if let Ok(cwd) = env::current_dir() {
        ancestor_roots.push(cwd);
    }
    for root in ancestor_roots {
        let mut cursor = Some(root.as_path());
        for _ in 0..5 {
            if let Some(dir) = cursor {
                for candidate in candidate_venv_pythons(&dir.join("venv")) {
                    if candidate.is_file() {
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

    let list = searched
        .iter()
        .map(|p| format!("  - {}", p.display()))
        .collect::<Vec<_>>()
        .join("\n");
    Err(format!(
        "Python venv not found alongside the application.\nSearched paths:\n{}\n\nRun `./scripts/setup_venv.sh` to create `venv/` alongside the app, or set `NDLOCR_PYTHON`.",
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
    fn resolves_base_dir_outside_macos_app_bundle() {
        let exe = PathBuf::from("/Applications/ndlocr-bundle/ndlocr-lite.app/Contents/MacOS/ndlocr-lite");
        assert_eq!(
            resolve_app_base_dir(&exe),
            PathBuf::from("/Applications/ndlocr-bundle")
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
