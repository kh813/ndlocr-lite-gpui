use gpui::{Hsla, Window, WindowAppearance, rgb};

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
