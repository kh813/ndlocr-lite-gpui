#![cfg_attr(all(not(debug_assertions), not(test)), windows_subsystem = "windows")]

mod backend;
mod bootstrap;
mod capture;
mod mcp;
mod protocol;
mod shortcuts;
mod ui;
mod updater;
mod venv;

use crate::backend::BackendClient;
use crate::ui::app_view::AppView;
use gpui::{
    App, Bounds, KeyBinding, TitlebarOptions, WindowBounds, WindowOptions, actions, prelude::*,
    px, size,
};
use gpui_platform::application;
use std::sync::{Arc, Mutex};

actions!(ndlocr, [QuitApp]);

fn main() {
    let raw_args: Vec<String> = std::env::args().skip(1).collect();

    if let Some(first) = raw_args.first().map(String::as_str) {
        if matches!(first, "--mcp" | "mcp") {
            let code = mcp::run_mcp_server(raw_args[1..].to_vec());
            std::process::exit(code);
        }
        if matches!(first, "--version" | "-V") {
            println!("ndlocr-lite-gpui {}", env!("CARGO_PKG_VERSION"));
            return;
        }
    }

    let cli_args = raw_args;
    let backend_slot: Arc<Mutex<Option<Arc<BackendClient>>>> = Arc::new(Mutex::new(None));

    application().run(move |cx: &mut App| {
        cx.bind_keys([KeyBinding::new("cmd-q", QuitApp, None)]);
        cx.on_action::<QuitApp>({
            let slot = Arc::clone(&backend_slot);
            move |_, cx| {
                if let Ok(mut guard) = slot.lock() {
                    if let Some(client) = guard.take() {
                        client.shutdown();
                    }
                }
                cx.quit();
            }
        });

        let close_slot = Arc::clone(&backend_slot);
        cx.on_window_closed(move |cx, _window_id| {
            if cx.windows().is_empty() {
                if let Ok(mut guard) = close_slot.lock() {
                    if let Some(client) = guard.take() {
                        client.shutdown();
                    }
                }
                cx.quit();
            }
        })
        .detach();

        let bounds = Bounds::centered(None, size(px(1080.0), px(900.0)), cx);
        let open_slot = Arc::clone(&backend_slot);
        cx.open_window(
            WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(bounds)),
                window_min_size: Some(size(px(1024.0), px(820.0))),
                titlebar: Some(TitlebarOptions {
                    title: Some("NDLOCR-Lite-GUI".into()),
                    ..Default::default()
                }),
                ..Default::default()
            },
            move |window, cx| {
                let args = cli_args.clone();
                let slot = Arc::clone(&open_slot);
                cx.new(|cx| AppView::new(args, slot, window, cx))
            },
        )
        .detach_and_log_err(cx);

        cx.activate(true);
    });
}
