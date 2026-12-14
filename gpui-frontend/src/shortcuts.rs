/// Main-screen actions matching upstream `resolve_main_shortcut`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MainShortcutAction {
    SelectInputFile,
    SelectInputDirectory,
    SelectOutputDirectory,
    RunOcr,
    CropOcr,
    StopOcr,
    CustomizeOutput,
    CaptureOcr,
    PreviewPrevious,
    PreviewNext,
    ToggleMarkdown,
}

pub fn resolve_main_shortcut(
    key: &str,
    ctrl: bool,
    meta: bool,
    shift: bool,
    alt: bool,
) -> Option<MainShortcutAction> {
    let normalized = key.trim().to_lowercase().replace(' ', "");
    let primary = ctrl || meta;

    if matches!(normalized.as_str(), "escape" | "esc") && !primary && !shift && !alt {
        return Some(MainShortcutAction::StopOcr);
    }

    if primary {
        if normalized == "o" {
            if shift && !alt {
                return Some(MainShortcutAction::SelectInputDirectory);
            }
            if alt && !shift {
                return Some(MainShortcutAction::SelectOutputDirectory);
            }
            if !shift && !alt {
                return Some(MainShortcutAction::SelectInputFile);
            }
        }
        if matches!(normalized.as_str(), "enter" | "return" | "numpadenter") && !alt {
            return Some(if shift {
                MainShortcutAction::CropOcr
            } else {
                MainShortcutAction::RunOcr
            });
        }
        if matches!(normalized.as_str(), "," | "comma") && !shift && !alt {
            return Some(MainShortcutAction::CustomizeOutput);
        }
        return None;
    }

    if alt && !shift {
        return match normalized.as_str() {
            "c" => Some(MainShortcutAction::CaptureOcr),
            "p" => Some(MainShortcutAction::PreviewPrevious),
            "n" => Some(MainShortcutAction::PreviewNext),
            "m" => Some(MainShortcutAction::ToggleMarkdown),
            _ => None,
        };
    }

    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shortcuts_match_upstream() {
        assert_eq!(
            resolve_main_shortcut("o", false, true, false, false),
            Some(MainShortcutAction::SelectInputFile)
        );
        assert_eq!(
            resolve_main_shortcut("o", false, true, true, false),
            Some(MainShortcutAction::SelectInputDirectory)
        );
        assert_eq!(
            resolve_main_shortcut("o", false, true, false, true),
            Some(MainShortcutAction::SelectOutputDirectory)
        );
        assert_eq!(
            resolve_main_shortcut("enter", true, false, false, false),
            Some(MainShortcutAction::RunOcr)
        );
        assert_eq!(
            resolve_main_shortcut("enter", true, false, true, false),
            Some(MainShortcutAction::CropOcr)
        );
        assert_eq!(
            resolve_main_shortcut("escape", false, false, false, false),
            Some(MainShortcutAction::StopOcr)
        );
        assert_eq!(
            resolve_main_shortcut(",", false, true, false, false),
            Some(MainShortcutAction::CustomizeOutput)
        );
        assert_eq!(
            resolve_main_shortcut("c", false, false, false, true),
            Some(MainShortcutAction::CaptureOcr)
        );
        assert_eq!(
            resolve_main_shortcut("p", false, false, false, true),
            Some(MainShortcutAction::PreviewPrevious)
        );
        assert_eq!(
            resolve_main_shortcut("n", false, false, false, true),
            Some(MainShortcutAction::PreviewNext)
        );
        assert_eq!(
            resolve_main_shortcut("m", false, false, false, true),
            Some(MainShortcutAction::ToggleMarkdown)
        );
        // Plain keys without modifiers (except Escape) must never trigger actions
        assert_eq!(resolve_main_shortcut("o", false, false, false, false), None);
        assert_eq!(resolve_main_shortcut("enter", false, false, false, false), None);
        assert_eq!(resolve_main_shortcut("c", false, false, false, false), None);
        // Escape with modifiers should not trigger stop_ocr
        assert_eq!(resolve_main_shortcut("escape", true, false, false, false), None);
        // Case and whitespace normalization
        assert_eq!(
            resolve_main_shortcut("  Enter ", false, true, false, false),
            Some(MainShortcutAction::RunOcr)
        );
    }
}
