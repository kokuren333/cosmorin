use image::{imageops::FilterType, DynamicImage, ImageDecoder, ImageFormat, ImageReader, Limits};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{error::Error, fs, io::BufReader};

fn read_png(path: &str, max_dimensions: u32, min_dimensions: u32) -> Result<DynamicImage, Box<dyn Error>> {
    let source = BufReader::new(fs::File::open(path)?);
    let mut reader = ImageReader::with_format(source, ImageFormat::Png);
    let mut limits = Limits::default();
    limits.max_image_width = Some(max_dimensions);
    limits.max_image_height = Some(max_dimensions);
    reader.limits(limits);
    let mut decoder = reader.into_decoder()?;
    let (width, height) = decoder.dimensions();
    if width.min(height) < min_dimensions {
        return Err("character image dimensions must be 64–4096 pixels".into());
    }
    let orientation = decoder.orientation()?;
    let mut image = DynamicImage::from_decoder(decoder)?;
    if min_dimensions != 0 {
        image.apply_orientation(orientation);
    }
    Ok(image)
}

pub fn normalize_character() -> Result<(), Box<dyn Error>> {
    let image = DynamicImage::ImageRgba8(read_png("/work/in/character", 4096, 64)?.to_rgba8());
    let resized = if image.width().max(image.height()) > 1024 {
        image.resize(1024, 1024, FilterType::Lanczos3)
    } else {
        image
    };
    resized.save_with_format("/work/out/png", ImageFormat::Png)?;
    Ok(())
}

pub fn fit_thumbnail() -> Result<(), Box<dyn Error>> {
    let image = DynamicImage::ImageRgb8(read_png("/work/in/raw", 8192, 0)?.to_rgb8());
    let (width, height) = (image.width(), image.height());
    let fit_width = width.min((height as f64 * 1280.0 / 670.0).round_ties_even() as u32).max(1);
    let fit_height = height.min((width as f64 * 670.0 / 1280.0).round_ties_even() as u32).max(1);
    let (x, y) = ((width - fit_width) / 2, (height - fit_height) / 2);
    let output = image.crop_imm(x, y, fit_width, fit_height).resize_exact(1280, 670, FilterType::Lanczos3);
    output.save_with_format("/work/out/thumbnail", ImageFormat::Png)?;
    let character = fs::read("/work/in/character")?;
    let mut metadata = json!({
        "width": 1280, "height": 670, "raw_width": width, "raw_height": height,
        "crop": [x, y, x + fit_width, y + fit_height],
        "character_sha256": format!("{:x}", Sha256::digest(character))
    });
    if let Ok(body) = fs::read("/work/in/meta") {
        let previous: Value = serde_json::from_slice(&body)?;
        metadata["title"] = previous["title"].clone();
        metadata["text_overlay"] = "disabled".into();
    }
    serde_json::to_writer(fs::File::create("/work/out/meta")?, &metadata)?;
    Ok(())
}
