use crate::ui::theme::Theme;
use gpui::{AnyElement, FontWeight, SharedString, div, prelude::*, px};

/// Unescape CommonMark backslash-escaped ASCII punctuation (e.g. `\!`, `\-`, `\*`, `\_`)
/// so the formatted Markdown preview displays natural prose without stray backslashes.
fn unescape_markdown_inline(text: &str) -> String {
    if !text.contains('\\') {
        return text.to_string();
    }
    let mut out = String::with_capacity(text.len());
    let mut chars = text.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\\' {
            if let Some(&next) = chars.peek() {
                if next.is_ascii_punctuation() {
                    out.push(next);
                    chars.next();
                    continue;
                }
            }
        }
        out.push(ch);
    }
    out
}

/// Parse a markdown link of the form `[label](url)` if it makes up or appears in a line.
fn extract_markdown_link(line: &str) -> Option<(String, String)> {
    let trimmed = line.trim();
    if trimmed.starts_with('[') && trimmed.ends_with(')') {
        if let Some(mid) = trimmed.find("](") {
            let label = &trimmed[1..mid];
            let url = &trimmed[mid + 2..trimmed.len() - 1];
            if !label.is_empty() && !url.is_empty() {
                return Some((label.to_string(), url.to_string()));
            }
        }
    }
    None
}

/// Render plain OCR text or lightly structured Markdown (headings, lists, blockquotes,
/// horizontal rules, and clickable `file://` / `http(s)://` links for table HTML previews).
pub fn render_result_text(
    plain_text: &str,
    markdown_text: &str,
    use_markdown: bool,
    theme: Theme,
) -> AnyElement {
    if !use_markdown {
        if plain_text.is_empty() {
            return div()
                .text_sm()
                .text_color(theme.text_muted)
                .child("")
                .into_any_element();
        }
        let mut container = div().flex().flex_col().gap_1().w_full();
        for line in plain_text.lines() {
            container = container.child(
                div()
                    .text_sm()
                    .text_color(theme.text)
                    .child(SharedString::from(line.to_string())),
            );
        }
        return container.into_any_element();
    }

    let source = if markdown_text.is_empty() {
        plain_text
    } else {
        markdown_text
    };

    let mut container = div().flex().flex_col().gap_1().w_full();
    for (idx, raw_line) in source.lines().enumerate() {
        let trimmed = raw_line.trim();
        if trimmed.is_empty() {
            container = container.child(div().h(px(6.0)));
            continue;
        }

        if trimmed == "---" || trimmed == "***" {
            container = container.child(div().w_full().h(px(1.0)).my_1().bg(theme.border));
            continue;
        }

        if let Some((label, url)) = extract_markdown_link(trimmed) {
            let open_url = url.clone();
            container = container.child(
                div()
                    .id(SharedString::from(format!("md-link-{}", idx)))
                    .cursor_pointer()
                    .text_sm()
                    .text_color(theme.accent)
                    .underline()
                    .on_click(move |_, _, _| {
                        let target = if let Some(path) = open_url.strip_prefix("file://") {
                            path.to_string()
                        } else {
                            open_url.clone()
                        };
                        let _ = open::that(target);
                    })
                    .child(SharedString::from(format!("↗ {}", label))),
            );
            continue;
        }

        if let Some(rest) = trimmed.strip_prefix("# ") {
            container = container.child(
                div()
                    .text_xl()
                    .font_weight(FontWeight::BOLD)
                    .text_color(theme.text)
                    .mt_1()
                    .child(SharedString::from(unescape_markdown_inline(rest))),
            );
        } else if let Some(rest) = trimmed.strip_prefix("## ") {
            container = container.child(
                div()
                    .text_lg()
                    .font_weight(FontWeight::BOLD)
                    .text_color(theme.text)
                    .mt_1()
                    .child(SharedString::from(unescape_markdown_inline(rest))),
            );
        } else if let Some(rest) = trimmed.strip_prefix("### ") {
            container = container.child(
                div()
                    .text_base()
                    .font_weight(FontWeight::BOLD)
                    .text_color(theme.text)
                    .mt_1()
                    .child(SharedString::from(unescape_markdown_inline(rest))),
            );
        } else if let Some(rest) = trimmed
            .strip_prefix("#### ")
            .or_else(|| trimmed.strip_prefix("##### "))
            .or_else(|| trimmed.strip_prefix("###### "))
        {
            container = container.child(
                div()
                    .text_sm()
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_color(theme.text)
                    .child(SharedString::from(unescape_markdown_inline(rest))),
            );
        } else if let Some(rest) = trimmed.strip_prefix("> ") {
            container = container.child(
                div()
                    .pl_3()
                    .border_l_2()
                    .border_color(theme.border)
                    .text_sm()
                    .text_color(theme.text_muted)
                    .child(SharedString::from(unescape_markdown_inline(rest))),
            );
        } else if let Some(rest) = trimmed
            .strip_prefix("- ")
            .or_else(|| trimmed.strip_prefix("* "))
        {
            container = container.child(
                div()
                    .pl_3()
                    .text_sm()
                    .text_color(theme.text)
                    .child(SharedString::from(format!(
                        "• {}",
                        unescape_markdown_inline(rest)
                    ))),
            );
        } else {
            container = container.child(
                div()
                    .text_sm()
                    .text_color(theme.text)
                    .child(SharedString::from(unescape_markdown_inline(raw_line))),
            );
        }
    }

    container.into_any_element()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_markdown_links_including_japanese_file_uris() {
        assert_eq!(
            extract_markdown_link("[表 1 をHTMLで開く](file:///tmp/%E8%A1%A8_00001.html)"),
            Some((
                "表 1 をHTMLで開く".to_string(),
                "file:///tmp/%E8%A1%A8_00001.html".to_string()
            ))
        );
        assert_eq!(
            extract_markdown_link("  [Link](https://example.com/a)  "),
            Some(("Link".to_string(), "https://example.com/a".to_string()))
        );
        assert_eq!(extract_markdown_link("plain text"), None);
        assert_eq!(extract_markdown_link("[](https://example.com)"), None);
        assert_eq!(extract_markdown_link("[label]()"), None);
    }

    #[test]
    fn unescapes_commonmark_punctuation_escapes_for_preview() {
        assert_eq!(
            unescape_markdown_inline(r"« Ah \! c’est vous, Dantès \! » est\-il"),
            "« Ah ! c’est vous, Dantès ! » est-il"
        );
        assert_eq!(
            unescape_markdown_inline(r"a \* b \_ c \[1\] \\ path"),
            r"a * b _ c [1] \ path"
        );
        assert_eq!(unescape_markdown_inline("普通の日本語テキスト"), "普通の日本語テキスト");
    }
}
