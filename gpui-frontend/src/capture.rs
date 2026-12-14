use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, Copy)]
pub struct CaptureRect {
    pub x: u32,
    pub y: u32,
    pub width: u32,
    pub height: u32,
}

fn temp_capture_path(prefix: &str) -> PathBuf {
    let ts = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let dir = std::env::temp_dir().join("ndlocr-lite-gpui-captures");
    let _ = std::fs::create_dir_all(&dir);
    dir.join(format!("{}_{}.png", prefix, ts))
}

/// Capture the primary screen into a temporary PNG file.
/// On macOS, uses native `screencapture -x` (no sound).
/// On Windows/Linux, uses `xcap`.
pub fn capture_fullscreen() -> Result<PathBuf, String> {
    let out = temp_capture_path("screen");
    #[cfg(target_os = "macos")]
    {
        let status = std::process::Command::new("screencapture")
            .arg("-x")
            .arg(&out)
            .status()
            .map_err(|e| format!("Failed to invoke screencapture: {}", e))?;
        if !status.success() || !out.is_file() {
            return Err(
                "Screen capture failed. Please grant Screen Recording permission in macOS System Settings."
                    .to_string(),
            );
        }
        Ok(out)
    }

    #[cfg(not(target_os = "macos"))]
    {
        let monitors = xcap::Monitor::all().map_err(|e| format!("Failed to list monitors: {}", e))?;
        let monitor = monitors
            .into_iter()
            .find(|m| m.is_primary().unwrap_or(false))
            .or_else(|| xcap::Monitor::all().ok()?.into_iter().next())
            .ok_or_else(|| "No monitor available for screen capture".to_string())?;
        let img = monitor
            .capture_image()
            .map_err(|e| format!("Screen capture failed: {}", e))?;
        img.save(&out)
            .map_err(|e| format!("Failed to save captured screen image: {}", e))?;
        Ok(out)
    }
}

/// Crop a captured fullscreen PNG using pixel coordinates and save to a new PNG.
pub fn crop_captured_image(full_path: &PathBuf, rect: CaptureRect) -> Result<PathBuf, String> {
    if rect.width <= 5 || rect.height <= 5 {
        return Err("Capture region is too small.".to_string());
    }
    let img = image::open(full_path).map_err(|e| format!("Failed to open capture image: {}", e))?;
    let max_w = img.width();
    let max_h = img.height();
    let x = rect.x.min(max_w.saturating_sub(1));
    let y = rect.y.min(max_h.saturating_sub(1));
    let w = rect.width.min(max_w.saturating_sub(x));
    let h = rect.height.min(max_h.saturating_sub(y));
    if w <= 5 || h <= 5 {
        return Err("Capture region is out of bounds.".to_string());
    }
    let cropped = img.crop_imm(x, y, w, h);
    let out = temp_capture_path("capture_crop");
    cropped
        .save(&out)
        .map_err(|e| format!("Failed to save cropped capture: {}", e))?;
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn crop_captured_image_crops_and_clamps_bounds() {
        let src = temp_capture_path("test_src");
        let img = image::RgbImage::from_pixel(200, 120, image::Rgb([10, 20, 30]));
        img.save(&src).expect("save test png");

        let cropped = crop_captured_image(
            &src,
            CaptureRect {
                x: 50,
                y: 20,
                width: 300, // intentionally exceeds image width to verify clamping
                height: 60,
            },
        )
        .expect("crop should succeed");

        let (w, h) = image::image_dimensions(&cropped).expect("read cropped dimensions");
        assert_eq!((w, h), (150, 60));

        let _ = std::fs::remove_file(&src);
        let _ = std::fs::remove_file(&cropped);
    }

    #[test]
    fn crop_captured_image_rejects_tiny_regions() {
        let src = temp_capture_path("test_tiny");
        let img = image::RgbImage::from_pixel(100, 100, image::Rgb([0, 0, 0]));
        img.save(&src).expect("save test png");

        let err = crop_captured_image(
            &src,
            CaptureRect {
                x: 10,
                y: 10,
                width: 4,
                height: 4,
            },
        )
        .unwrap_err();
        assert!(err.contains("too small"));

        let _ = std::fs::remove_file(&src);
    }
}
