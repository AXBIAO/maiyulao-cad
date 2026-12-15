use super::{
    entities::{add_item, block_record, point, positive, valid_name},
    schema::{Axis, Drawing, Item, Shape},
};
use acadrust::{CadDocument, Color, DxfVersion, Layer, Vector2};

pub(super) fn build(d: Drawing) -> Result<CadDocument, String> {
    let mut doc = CadDocument::with_version(DxfVersion::AC1027);
    doc.header.insertion_units = match d.units.as_str() {
        "mm" => 4,
        "cm" => 5,
        "m" => 6,
        "in" => 1,
        "ft" => 2,
        _ => return Err("units must be mm, cm, m, in or ft".into()),
    };
    if d.dimension_styles.len() > 128
        || d.layouts.len() > 64
        || d.layouts.iter().map(|s| s.viewports.len()).sum::<usize>() > 256
    {
        return Err("maximum 128 dimension styles, 64 layouts and 256 viewports".into());
    }
    if d.entities.is_empty()
        || d.blocks.len() > 1024
        || d.layers.len() > 1024
        || d.entities.len() + d.blocks.iter().map(|b| b.entities.len()).sum::<usize>() > 50000
    {
        return Err(
            "need at least one model entity, max 50000 entities, 1024 blocks and 1024 layers"
                .into(),
        );
    }
    {
        let h = d.dimension_height.unwrap_or_else(|| {
            // Choose a legible default relative to the shortest dimension in the requested units.
            d.entities
                .iter()
                .filter_map(|item| match &item.shape {
                    Shape::Dimension { from, to, axis, .. } => {
                        let i = match axis {
                            Axis::X => 0,
                            Axis::Y => 1,
                        };
                        Some((from[i] - to[i]).abs() / 24.)
                    }
                    _ => None,
                })
                .reduce(f64::min)
                .unwrap_or(2.5)
        });
        let style = doc
            .dim_styles
            .get_mut("Standard")
            .ok_or("missing Standard dimension style")?;
        style.dimtxt = positive(h, "dimension_height")?;
        style.dimzin = 10;
        style.dimdec = 3;
        style.dimasz = h * 0.7;
        style.dimexe = h * 0.5;
        style.dimexo = h * 0.25;
        style.dimgap = 0.;
    }
    super::dimensions::styles(&mut doc, d.dimension_styles)?;
    // Bound actual expansion work, including repeated inserts of vertex-heavy blocks.
    let weight = |item: &Item| match &item.shape {
        Shape::Polyline { points, .. } => points.len(),
        Shape::Dimension { .. } => 10,
        Shape::Spline { control_points, .. } => control_points.len() * 8,
        Shape::Hatch { points, holes } => points.len() + holes.iter().map(Vec::len).sum::<usize>(),
        Shape::Mtext { value, .. } => value.len(),
        _ => 1,
    };
    let costs: std::collections::HashMap<_, usize> = d
        .blocks
        .iter()
        .map(|b| (b.name.to_lowercase(), b.entities.iter().map(weight).sum()))
        .collect();
    let mut budget = 500_000usize;
    for item in &d.entities {
        let cost = match &item.shape {
            Shape::Insert { block, .. } => costs
                .get(&block.to_lowercase())
                .copied()
                .ok_or_else(|| format!("unknown block {block}"))?,
            _ => weight(item),
        };
        budget = budget
            .checked_sub(cost)
            .ok_or("expanded drawing exceeds geometry budget")?;
    }
    for layer in d.layers {
        if !valid_name(&layer.name) || doc.layers.contains(&layer.name) || layer.color == 0 {
            return Err(format!(
                "invalid or duplicate layer '{}' (color must be 1..255)",
                layer.name
            ));
        }
        let mut l = Layer::with_color(layer.name, Color::from_index(layer.color.into()));
        l.handle = doc.allocate_handle();
        doc.layers.add(l).map_err(|e| e.to_string())?;
    }
    for block in d.blocks {
        if !valid_name(&block.name)
            || doc.block_records.contains(&block.name)
            || block.entities.is_empty()
        {
            return Err(format!("invalid, empty or duplicate block {}", block.name));
        }
        let owner = block_record(&mut doc, &block.name, false)?;
        for (i, item) in block.entities.into_iter().enumerate() {
            add_item(&mut doc, item, Some(owner), i)
                .map_err(|e| format!("block {} entities[{i}]: {e}", block.name))?;
        }
    }
    // Each dimension owns a distinct display block. DWG may renumber it on read.
    let mut dimension_count = 0;
    for (i, item) in d.entities.into_iter().enumerate() {
        crate::cache_version::check_cancelled()?;
        if matches!(item.shape, Shape::Dimension { .. }) {
            dimension_count += 1;
            if dimension_count > 1024 {
                return Err("maximum 1024 dimensions".into());
            }
        }
        add_item(&mut doc, item, None, dimension_count)
            .map_err(|e| format!("entities[{i}]: {e}"))?;
    }
    if let Some(style) = doc.text_styles.get_mut("Standard") {
        style.font_file = "msyh.ttc".into();
    }
    let [x0, y0, x1, y1] = model_extents(&doc)?;
    if let Some(view) = doc.vports.get_mut("*Active") {
        view.view_center = Vector2::new(x0 * 0.5 + x1 * 0.5, y0 * 0.5 + y1 * 0.5);
        view.view_height = (x1 - x0).max(y1 - y0) * 1.12;
    }
    doc.header.model_space_extents_min = point([x0, y0]);
    doc.header.model_space_extents_max = point([x1, y1]);
    super::layouts::create(&mut doc, d.layouts)?;
    Ok(doc)
}

pub(super) fn model_extents(doc: &CadDocument) -> Result<[f64; 4], String> {
    let scene = crate::scene_ir::build_normalized_scene(doc, "Model", &[])?;
    if scene.truncated || scene.invalid_entities_skipped != 0 || scene.entities.is_empty() {
        return Err("incomplete or invalid Model geometry".into());
    }
    let [x0, y0, x1, y1] = scene
        .entities
        .iter()
        .map(|e| e.bbox)
        .reduce(|a, b| {
            [
                a[0].min(b[0]),
                a[1].min(b[1]),
                a[2].max(b[2]),
                a[3].max(b[3]),
            ]
        })
        .ok_or("missing Model extents")?;
    let span = (x1 - x0).max(y1 - y0);
    if !span.is_finite() || span <= 0. {
        return Err("Model has no representable extent".into());
    }
    Ok([x0, y0, x1, y1])
}
