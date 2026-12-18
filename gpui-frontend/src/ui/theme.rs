use gpui::{Font, FontFallbacks, Hsla, Window, WindowAppearance, font, rgb};

/// Japanese-first CJK fallback chain for all UI text (OCR results, previews, labels).
///
/// Without this, unified Han code points (e.g. 直・骨・遍・海) fall back to whatever CJK
/// font the OS picks for the user's locale: on English macOS that is PingFang SC, on
/// non-Japanese Windows Microsoft YaHei, on many Linux setups Noto Sans CJK SC — so
/// Japanese OCR text would render with *Chinese* glyph shapes. Fonts missing on the
/// running OS are skipped by every GPUI backend, so one list covers macOS/Windows/Linux.
pub const JAPANESE_FONT_FALLBACKS: &[&str] = &[
    // macOS
    "Hiragino Sans",
    "Hiragino Kaku Gothic ProN",
    // Windows
    "Yu Gothic UI",
    "Meiryo UI",
    "Meiryo",
    "MS UI Gothic",
    // Linux
    "Noto Sans CJK JP",
    "Noto Sans JP",
    "Source Han Sans JP",
    "IPAexGothic",
    "IPAGothic",
    "TakaoGothic",
    "VL Gothic",
];

/// System UI font for Latin text, with Japanese fonts prioritised for kana/kanji.
pub fn japanese_ui_font() -> Font {
    let mut f = font(".SystemUIFont");
    f.fallbacks = Some(FontFallbacks::from_fonts(
        JAPANESE_FONT_FALLBACKS.iter().map(|s| s.to_string()).collect(),
    ));
    f
}

#[derive(Debug, Clone, Copy)]
pub struct Theme {
    pub bg: Hsla,
    pub surface: Hsla,
    pub surface_alt: Hsla,
    pub border: Hsla,
    pub text: Hsla,
    pub text_muted: Hsla,
    pub accent: Hsla,
    pub accent_text: Hsla,
    pub danger: Hsla,
    pub danger_text: Hsla,
    pub success: Hsla,
    pub warning: Hsla,
    pub overlay_bg: Hsla,
    pub disabled_bg: Hsla,
    pub disabled_text: Hsla,
}

impl Theme {
    pub fn from_window(window: &Window) -> Self {
        match window.appearance() {
            WindowAppearance::Dark | WindowAppearance::VibrantDark => Self::dark(),
            _ => Self::light(),
        }
    }

    pub fn light() -> Self {
        Self {
            bg: rgb(0xf5f6f8).into(),
            surface: rgb(0xffffff).into(),
            surface_alt: rgb(0xeef1f5).into(),
            border: rgb(0xd4dae3).into(),
            text: rgb(0x1b2230).into(),
            text_muted: rgb(0x5b667a).into(),
            accent: rgb(0x2563eb).into(),
            accent_text: rgb(0xffffff).into(),
            danger: rgb(0xdc2626).into(),
            danger_text: rgb(0xffffff).into(),
            success: rgb(0x15803d).into(),
            warning: rgb(0xb45309).into(),
            overlay_bg: gpui::rgba(0x00000077).into(),
            disabled_bg: rgb(0xe5e7eb).into(),
            disabled_text: rgb(0x9ca3af).into(),
        }
    }

    pub fn dark() -> Self {
        Self {
            bg: rgb(0x161920).into(),
            surface: rgb(0x1f2430).into(),
            surface_alt: rgb(0x282f3e).into(),
            border: rgb(0x374151).into(),
            text: rgb(0xf3f4f6).into(),
            text_muted: rgb(0x9ca3af).into(),
            accent: rgb(0x3b82f6).into(),
            accent_text: rgb(0xffffff).into(),
            danger: rgb(0xef4444).into(),
            danger_text: rgb(0xffffff).into(),
            success: rgb(0x22c55e).into(),
            warning: rgb(0xf59e0b).into(),
            overlay_bg: gpui::rgba(0x00000099).into(),
            disabled_bg: rgb(0x2c3342).into(),
            disabled_text: rgb(0x6b7280).into(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ui_font_prioritises_japanese_cjk_fallbacks() {
        let f = japanese_ui_font();
        assert_eq!(f.family.as_ref(), ".SystemUIFont");
        let list = f.fallbacks.expect("fallbacks set").fallback_list().to_vec();
        assert_eq!(list.first().map(String::as_str), Some("Hiragino Sans"));
        for jp in ["Yu Gothic UI", "Meiryo", "Noto Sans CJK JP"] {
            assert!(list.iter().any(|n| n == jp), "missing {jp}");
        }
        // Never let a Chinese-first family sneak into the chain.
        for zh in ["PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", "SimSun"] {
            assert!(!list.iter().any(|n| n == zh), "unexpected {zh}");
        }
    }

    /// Regression (v0.3.11): every top-level screen (bootstrap, fatal error, main root)
    /// must apply the Japanese-first font, or kanji fall back to Chinese glyph shapes on
    /// non-Japanese system locales.
    #[test]
    fn every_root_screen_applies_the_japanese_ui_font() {
        let src = include_str!("app_view.rs");
        let applied = src.matches(".font(japanese_ui_font())").count();
        assert!(applied >= 3, "japanese_ui_font() applied on {applied} roots, expected >= 3");
        let root = src.find("\"ndlocr-root\"").expect("main root element");
        let window = &src[root..(root + 600).min(src.len())];
        assert!(window.contains(".font(japanese_ui_font())"), "main root lacks the font");
    }
}
