fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed=../assets/icon.ico");

    #[cfg(windows)]
    {
        let mut res = winresource::WindowsResource::new();
        let ico = std::path::Path::new("../assets/icon.ico");
        if ico.is_file() {
            res.set_icon(ico.to_str().unwrap());
        }
        res.set("ProductName", "NDLOCR-Lite Alt");
        res.set(
            "FileDescription",
            "NDLOCR-Lite Alt (Unofficial GPUI Frontend & MCP Server)",
        );
        res.compile().expect("Failed to embed Windows icon resource");
    }
}
