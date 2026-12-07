mod article_images;

use ab_glyph::{point, Font, FontRef, ScaleFont};
use serde::Deserialize;
use std::{env, error::Error, fs, io::{BufReader, Write}, path::Path};
use tiny_skia::{Paint, Pixmap, PremultipliedColorU8, Rect, Transform};

const WIDTH: u32 = 1280;
const PADDING: f32 = 48.0;
const CELL_PADDING: f32 = 14.0;
const GRID_WIDTH: f32 = WIDTH as f32 - 2.0 * PADDING;
const NO_LINE_START: &str = "、。，．・：；？！ー」』）】〉》’”ぁぃぅぇぉっゃゅょゎァィゥェォッャュョヮヵヶ";
const NO_LINE_END: &str = "「『（【〈《‘“";

#[derive(Deserialize)]
struct Table {
    caption: String,
    header: Vec<String>,
    rows: Vec<Vec<String>>,
}

fn text_width<F: Font>(font: &impl ScaleFont<F>, text: &str) -> f32 {
    let mut previous = None;
    let mut width = 0.0;
    for glyph in text.chars().map(|character| font.glyph_id(character)) {
        if let Some(left) = previous {
            width += font.kern(left, glyph);
        }
        width += font.h_advance(glyph);
        previous = Some(glyph);
    }
    width
}

fn wrap<F: Font>(font: &impl ScaleFont<F>, text: &str, width: f32, max_lines: usize) -> Vec<String> {
    let chars: Vec<_> = text.char_indices().collect();
    let mut lines = Vec::new();
    let mut start = 0;
    let offset = |index: usize| chars.get(index).map_or(text.len(), |pair| pair.0);
    while start < chars.len() {
        let begin = offset(start);
        let mut end = start + 1;
        while end < chars.len() && text_width(font, &text[begin..offset(end + 1)]) <= width {
            end += 1;
        }
        while end > start + 1 && end < chars.len()
            && (NO_LINE_START.contains(chars[end].1) || NO_LINE_END.contains(chars[end - 1].1))
        {
            end -= 1;
        }
        let mut line = text[begin..offset(end)].trim().to_owned();
        if lines.len() + 1 == max_lines && end < chars.len() {
            line.push('…');
            while text_width(font, &line) > width && line.chars().count() > 1 {
                line.pop();
                line.pop();
                line.push('…');
            }
            lines.push(line);
            break;
        }
        lines.push(line);
        start = end;
    }
    lines
}

fn draw_text<F: Font>(image: &mut Pixmap, font: &impl ScaleFont<F>, text: &str, mut x: f32, y: f32) {
    let mut previous = None;
    let width = image.width() as i32;
    let height = image.height() as i32;
    for id in text.chars().map(|character| font.glyph_id(character)) {
        if let Some(left) = previous {
            x += font.kern(left, id);
        }
        if let Some(outline) = font.outline_glyph(id.with_scale_and_position(font.scale(), point(x, y + font.ascent()))) {
            let bounds = outline.px_bounds();
            outline.draw(|dx, dy, coverage| {
                let px = bounds.min.x as i32 + dx as i32;
                let py = bounds.min.y as i32 + dy as i32;
                if (0..width).contains(&px) && (0..height).contains(&py) {
                    let pixel = &mut image.pixels_mut()[(py * width + px) as usize];
                    let grey = (pixel.red() as f32 * (1.0 - coverage) + 34.0 * coverage).round() as u8;
                    *pixel = PremultipliedColorU8::from_rgba(grey, grey, grey, 255).unwrap();
                }
            });
        }
        x += font.h_advance(id);
        previous = Some(id);
    }
}

fn fill(image: &mut Pixmap, x: f32, y: f32, width: f32, height: f32, grey: u8) {
    let mut paint = Paint::default();
    paint.set_color_rgba8(grey, grey, grey, 255);
    image.fill_rect(Rect::from_xywh(x, y, width, height).unwrap(), &paint, Transform::identity(), None);
}

fn render(table: &Table, regular: &FontRef, bold: &FontRef) -> Result<Pixmap, Box<dyn Error>> {
    let columns = table.header.len();
    if !(2..=5).contains(&columns) || table.rows.len() > 12
        || table.rows.iter().any(|row| row.len() != columns)
    {
        return Err("expected 2–5 columns and at most 12 rows of equal width".into());
    }

    let body = regular.as_scaled(28.0);
    let header = bold.as_scaled(28.0);
    let title = bold.as_scaled(30.0);
    let rows = std::iter::once(&table.header).chain(&table.rows);
    let weights: Vec<f32> = (0..columns).map(|col| {
        table.rows.iter().map(|row| text_width(&body, &row[col]))
            .fold(text_width(&header, &table.header[col]).max(1.0), f32::max)
    }).collect();
    let total = weights.iter().sum::<f32>();
    let extra = GRID_WIDTH - 120.0 * columns as f32;
    let mut widths: Vec<_> = weights.iter().map(|weight| 120.0 + (extra * weight / total).floor()).collect();
    let remainder = GRID_WIDTH - widths.iter().sum::<f32>();
    widths[columns - 1] += remainder;

    let cells: Vec<Vec<Vec<String>>> = rows.enumerate().map(|(index, row)| {
        let font = if index == 0 { &header } else { &body };
        row.iter().zip(&widths).map(|(cell, width)| wrap(font, cell, width - 2.0 * CELL_PADDING, 3)).collect()
    }).collect();
    let caption = wrap(&title, &table.caption, GRID_WIDTH, usize::MAX);
    let heights: Vec<f32> = cells.iter().map(|row| {
        row.iter().map(Vec::len).max().unwrap_or(1).max(1) as f32 * 36.0 + 2.0 * CELL_PADDING
    }).collect();
    let top = PADDING + caption.len() as f32 * 38.0 + 18.0;
    let height = (top + heights.iter().sum::<f32>() + PADDING) as u32;
    if height > 2400 {
        return Err("image_too_tall".into());
    }
    let mut image = Pixmap::new(WIDTH, height).ok_or("could not allocate table PNG")?;
    fill(&mut image, 0.0, 0.0, WIDTH as f32, height as f32, 255);

    for (index, line) in caption.iter().enumerate() {
        draw_text(&mut image, &title, line, PADDING, PADDING + index as f32 * 38.0);
    }
    let mut y = top;
    for (index, (row, height)) in cells.iter().zip(heights).enumerate() {
        let font = if index == 0 { &header } else { &body };
        let grey = if index == 0 { 242 } else if index % 2 == 0 { 250 } else { 255 };
        let mut x = PADDING;
        for (lines, width) in row.iter().zip(&widths) {
            fill(&mut image, x, y, *width + 1.0, height + 1.0, 208);
            fill(&mut image, x + 1.0, y + 1.0, *width - 1.0, height - 1.0, grey);
            for (line_index, line) in lines.iter().enumerate() {
                draw_text(&mut image, font, line, x + CELL_PADDING, y + CELL_PADDING + 36.0 * line_index as f32);
            }
            x += width;
        }
        y += height;
    }
    Ok(image)
}

#[derive(Deserialize)]
struct Placement {
    index: usize,
    table: Table,
}

#[derive(Deserialize)]
struct Layout {
    placements: Vec<Placement>,
}

fn batch(input: &Path, output: &Path, regular: &FontRef, bold: &FontRef) -> Result<(), Box<dyn Error>> {
    let file = fs::File::open(input)?;
    if file.metadata()?.len() > 8 * 1024 * 1024 {
        return Err("article layout exceeds 8 MiB".into());
    }
    let layout: Layout = serde_json::from_reader(BufReader::new(file))?;
    if layout.placements.len() > 10 || layout.placements.iter().any(|item| !(1..=10).contains(&item.index)) {
        return Err("expected up to ten numbered proposals".into());
    }
    let mut errors = std::collections::BTreeMap::new();
    let mut archive = zip::ZipWriter::new(fs::File::create(output)?);
    for Placement { index, table } in layout.placements {
        match render(&table, regular, bold) {
            Ok(image) => {
                archive.start_file(format!("proposal-{index}.png"), zip::write::SimpleFileOptions::default())?;
                archive.write_all(&image.encode_png()?)?;
            }
            Err(error) => {
                errors.insert(index, error.to_string());
            }
        }
    }
    archive.start_file("errors.json", zip::write::SimpleFileOptions::default())?;
    serde_json::to_writer(&mut archive, &errors)?;
    archive.finish()?;
    Ok(())
}

fn run() -> Result<(), Box<dyn Error>> {
    env::set_current_dir("/work")?;
    let arguments: Vec<_> = env::args_os().skip(1).collect();
    match arguments.as_slice() {
        [command] if command == "--character" => return article_images::normalize_character(),
        [command] if command == "--thumbnail" => return article_images::fit_thumbnail(),
        _ => {}
    }
    let fonts = Path::new("/assets/fonts");
    let regular = fs::read(fonts.join("Koruri-Regular.ttf"))?;
    let bold = fs::read(fonts.join("Koruri-Bold.ttf"))?;
    let regular = FontRef::try_from_slice(&regular)?;
    let bold = FontRef::try_from_slice(&bold)?;
    match arguments.as_slice() {
        [command, input, output] if command == "--batch" => {
            batch(Path::new(input), Path::new(output), &regular, &bold)?;
        }
        [input, output] => {
            let input = fs::File::open(input)?;
            if input.metadata()?.len() > 1024 * 1024 {
                return Err("table JSON exceeds 1 MiB".into());
            }
            let table: Table = serde_json::from_reader(BufReader::new(input))?;
            render(&table, &regular, &bold)?.save_png(output)?;
        }
        _ => return Err("usage: orch_table_render [--batch] INPUT OUTPUT | --character | --thumbnail".into()),
    }
    Ok(())
}

fn main() {
    if let Err(error) = run() {
        eprintln!("table renderer: {error}");
        std::process::exit(1);
    }
}
