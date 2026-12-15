//! New Model-space drawings. Both front ends use the same strict JSON contract.
use crate::expander::{as_insert, insert_entity, resolve_block_record};
use acadrust::{
    entities::{Dimension, DimensionLinear},
    tables::BlockRecord,
    CadDocument, Color, DwgWriter, DxfVersion, DxfWriter, EntityType, Handle, Layer, LwPolyline,
    Vector2, Vector3,
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{io::Read, path::Path};

type Point = [f64; 2];

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Drawing {
    units: String,
    #[serde(default)]
    layers: Vec<LayerSpec>,
    #[serde(default)]
    blocks: Vec<Block>,
    entities: Vec<Item>,
    dimension_height: Option<f64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct LayerSpec {
    name: String,
    color: u8,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Block {
    name: String,
    entities: Vec<Item>,
}

#[derive(Deserialize)]
struct Item {
    layer: Option<String>,
    #[serde(flatten)]
    shape: Shape,
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum Shape {
    Line {
        from: Point,
        to: Point,
    },
    Rect {
        from: Point,
        to: Point,
    },
    Polyline {
        points: Vec<Point>,
        #[serde(default)]
        closed: bool,
    },
    Circle {
        center: Point,
        radius: f64,
    },
    Arc {
        center: Point,
        radius: f64,
        start_deg: f64,
        end_deg: f64,
    },
    Text {
        at: Point,
        value: String,
        height: f64,
        #[serde(default)]
        rotation_deg: f64,
    },
    Insert {
        block: String,
        at: Point,
        #[serde(default)]
        rotation_deg: f64,
        scale: Option<f64>,
    },
    Dimension {
        from: Point,
        to: Point,
        axis: Axis,
        offset: f64,
    },
}

#[derive(Deserialize, Clone, Copy)]
#[serde(rename_all = "lowercase")]
enum Axis {
    X,
    Y,
}

fn point([x, y]: Point) -> Vector3 {
    Vector3::new(x, y, 0.)
}

fn positive(v: f64, field: &str) -> Result<f64, String> {
    if v > 0. && v.is_finite() {
        Ok(v)
    } else {
        Err(format!("{field} must be positive"))
    }
}

fn valid_name(name: &str) -> bool {
    !name.is_empty()
        && name.trim() == name
        && name.encode_utf16().count() <= 255
        && !name.contains(|c: char| c.is_control() || r#"<>/\":;?*|,=`"#.contains(c))
}

fn block_record(doc: &mut CadDocument, name: &str, anonymous: bool) -> Result<Handle, String> {
    let mut record = BlockRecord::new(name);
    record.handle = doc.allocate_handle();
    record.block_entity_handle = doc.allocate_handle();
    record.block_end_handle = doc.allocate_handle();
    record.flags.anonymous = anonymous;
    record.units = doc.header.insertion_units;
    let handle = record.handle;
    doc.block_records.add(record).map_err(|e| e.to_string())?;
    Ok(handle)
}

fn polyline(points: Vec<Point>, closed: bool) -> Result<EntityType, String> {
    if points.len() < if closed { 3 } else { 2 }
        || points.windows(2).any(|p| p[0] == p[1])
        || (closed && points.first() == points.last())
    {
        return Err(
            "invalid polyline vertices (use closed instead of repeating the first point)".into(),
        );
    }
    let mut poly = LwPolyline::from_points(
        points
            .into_iter()
            .map(|[x, y]| Vector2::new(x, y))
            .collect(),
    );
    if closed {
        poly.close();
    }
    Ok(EntityType::LwPolyline(poly))
}

fn dimension(
    doc: &mut CadDocument,
    from: Point,
    to: Point,
    axis: Axis,
    offset: f64,
    index: usize,
    layer: &str,
) -> Result<EntityType, String> {
    let a = point(from);
    let b = point(to);
    let mut dim = match axis {
        Axis::X => DimensionLinear::horizontal(a, b),
        Axis::Y => DimensionLinear::vertical(a, b),
    };
    let (along, across) = match axis {
        Axis::X => (0, 1),
        Axis::Y => (1, 0),
    };
    let mut end = to;
    end[across] = from[across] + offset;
    if from[along] == to[along]
        || !end[across].is_finite()
        || end[across] == from[across]
        || end[across] == to[across]
    {
        return Err("dimension needs a nonzero projection and a separate dimension line".into());
    }
    dim.definition_point = point(end);
    end[along] = from[along] * 0.5 + to[along] * 0.5;
    let height = doc
        .dim_styles
        .get("Standard")
        .ok_or("missing dimension style")?
        .dimtxt;
    end[across] += offset.signum()
        * height
        * match axis {
            Axis::X => 1.0,
            Axis::Y => 2.0,
        };
    dim.base.text_user_positioned = true;
    dim.base.text_middle_point = point(end);
    dim.base.common.layer = layer.into();
    dim.base.block_name = format!("*D{index}");
    let owner = block_record(doc, &dim.base.block_name, true)?;
    let entity = EntityType::Dimension(Box::new(Dimension::Linear(dim)));
    // Keep the editable DIMENSION and cache its style-derived display geometry for CAD viewers.
    let parts = doc.explode_entity(&entity);
    if parts.is_empty() {
        return Err("failed to generate dimension graphics".into());
    }
    for mut part in parts {
        part.common_mut().owner_handle = owner;
        doc.add_entity(part).map_err(|e| e.to_string())?;
    }
    Ok(entity)
}

fn add_item(
    doc: &mut CadDocument,
    item: Item,
    owner: Option<Handle>,
    index: usize,
) -> Result<(), String> {
    let layer = item.layer.unwrap_or_else(|| "0".into());
    let layer = doc
        .layers
        .get(&layer)
        .ok_or_else(|| format!("unknown layer {layer}"))?
        .name
        .clone();
    use Shape::*;
    let mut e = match item.shape {
        Line { from, to } => {
            if from == to {
                return Err("zero-length line".into());
            }
            EntityType::Line(acadrust::Line::from_points(point(from), point(to)))
        }
        Rect {
            from: [x, y],
            to: [u, v],
        } => polyline(vec![[x, y], [u, y], [u, v], [x, v]], true)?,
        Polyline { points, closed } => polyline(points, closed)?,
        Circle { center, radius } => {
            EntityType::Circle(acadrust::entities::Circle::from_center_radius(
                point(center),
                positive(radius, "radius")?,
            ))
        }
        Arc {
            center,
            radius,
            start_deg,
            end_deg,
        } => {
            let sweep = (end_deg - start_deg).abs();
            if !(sweep > 0. && sweep < 360.) {
                return Err(
                    "arc angles must differ by less than one turn (use circle for 360 degrees)"
                        .into(),
                );
            }
            EntityType::Arc(acadrust::entities::Arc::from_center_radius_angles(
                point(center),
                positive(radius, "radius")?,
                start_deg.rem_euclid(360.).to_radians(),
                end_deg.rem_euclid(360.).to_radians(),
            ))
        }
        Text {
            at,
            value,
            height,
            rotation_deg,
        } => {
            if value.trim().is_empty()
                || value.contains(char::is_control)
                || value.encode_utf16().count() > 255
            {
                return Err("text requires 1..255 printable UTF-16 units".into());
            }
            EntityType::Text(
                acadrust::Text::with_value(value, point(at))
                    .with_height(positive(height, "height")?)
                    .with_rotation(rotation_deg.rem_euclid(360.).to_radians()),
            )
        }
        Insert {
            block,
            at,
            rotation_deg,
            scale,
        } => {
            if owner.is_some() || !valid_name(&block) {
                return Err(format!("unknown or nested block {block}"));
            }
            let name = &resolve_block_record(doc, &block)
                .ok_or("unknown block")?
                .name;
            let scale = positive(scale.unwrap_or(1.), "scale")?;
            let reference = acadrust::entities::Insert::new(name, point(at))
                .with_uniform_scale(scale)
                .with_rotation(rotation_deg.rem_euclid(360.).to_radians());
            if reference.x_scale() != scale {
                return Err("scale is below the CAD writer minimum".into());
            }
            insert_entity(reference)
        }
        Dimension {
            from,
            to,
            axis,
            offset,
        } => {
            if owner.is_some() {
                return Err("dimensions must be in Model".into());
            }
            dimension(doc, from, to, axis, offset, index, &layer)?
        }
    };
    e.common_mut().layer = layer;
    if let Some(h) = owner {
        e.common_mut().owner_handle = h;
    }
    doc.add_entity(e).map_err(|e| e.to_string())?;
    Ok(())
}

fn build(d: Drawing) -> Result<CadDocument, String> {
    let mut doc = CadDocument::with_version(DxfVersion::AC1027);
    doc.header.insertion_units = match d.units.as_str() {
        "mm" => 4,
        "cm" => 5,
        "m" => 6,
        "in" => 1,
        "ft" => 2,
        _ => return Err("units must be mm, cm, m, in or ft".into()),
    };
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
    // Bound actual expansion work, including repeated inserts of vertex-heavy blocks.
    let weight = |item: &Item| match &item.shape {
        Shape::Polyline { points, .. } => points.len(),
        Shape::Dimension { .. } => 10,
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
    let scene = crate::scene_ir::build_normalized_scene(&doc, "Model", &[])?;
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
    if let Some(view) = doc.vports.get_mut("*Active") {
        view.view_center = Vector2::new(x0 * 0.5 + x1 * 0.5, y0 * 0.5 + y1 * 0.5);
        view.view_height = span * 1.12;
    }
    doc.header.model_space_extents_min = point([x0, y0]);
    doc.header.model_space_extents_max = point([x1, y1]);
    Ok(doc)
}

fn same_geometry(doc: &CadDocument, read: &CadDocument, a: &EntityType, b: &EntityType) -> bool {
    use EntityType::*;
    let near = |x: f64, y: f64| (x - y).abs() <= 1e-10 * x.abs().max(y.abs()).max(1.);
    let pt = |x: Vector3, y: Vector3| near(x.x, y.x) && near(x.y, y.y);
    if let (Some(x), Some(y)) = (as_insert(a), as_insert(b)) {
        return x.block_name == y.block_name
            && pt(x.insert_point, y.insert_point)
            && near(x.rotation, y.rotation)
            && near(x.x_scale(), y.x_scale())
            && near(x.y_scale(), y.y_scale());
    }
    match (a, b) {
        (Line(x), Line(y)) => pt(x.start, y.start) && pt(x.end, y.end),
        (Circle(x), Circle(y)) => pt(x.center, y.center) && near(x.radius, y.radius),
        (Arc(x), Arc(y)) => {
            pt(x.center, y.center)
                && near(x.radius, y.radius)
                && near(x.start_angle, y.start_angle)
                && near(x.end_angle, y.end_angle)
        }
        (LwPolyline(x), LwPolyline(y)) => {
            x.is_closed == y.is_closed
                && x.vertices.len() == y.vertices.len()
                && x.vertices.iter().zip(&y.vertices).all(|(p, q)| {
                    near(p.location.x, q.location.x) && near(p.location.y, q.location.y)
                })
        }
        (Text(x), Text(y)) => {
            x.value == y.value
                && pt(x.insertion_point, y.insertion_point)
                && near(x.height, y.height)
                && near(x.rotation, y.rotation)
        }
        (Dimension(x), Dimension(y)) => match (x.as_ref(), y.as_ref()) {
            (
                acadrust::entities::Dimension::Linear(x),
                acadrust::entities::Dimension::Linear(y),
            ) => {
                doc.block_records
                    .get(&x.base.block_name)
                    .zip(read.block_records.get(&y.base.block_name))
                    .is_some_and(|(a, b)| a.handle == b.handle)
                    && pt(x.base.text_middle_point, y.base.text_middle_point)
                    && pt(x.first_point, y.first_point)
                    && pt(x.second_point, y.second_point)
                    && pt(x.definition_point, y.definition_point)
                    && near(x.rotation, y.rotation)
            }
            _ => false,
        },
        (MText(x), MText(y)) => {
            x.value == y.value
                && pt(x.insertion_point, y.insertion_point)
                && near(x.height, y.height)
        }
        (Solid(x), Solid(y)) => {
            pt(x.first_corner, y.first_corner)
                && pt(x.second_corner, y.second_corner)
                && pt(x.third_corner, y.third_corner)
                && pt(x.fourth_corner, y.fourth_corner)
        }
        _ => false,
    }
}

fn verify(doc: &CadDocument, read: &CadDocument) -> Result<(), String> {
    if read.version != doc.version
        || read.header.insertion_units != doc.header.insertion_units
        || doc
            .layers
            .iter()
            .any(|l| read.layers.get(&l.name).map(|r| r.color) != Some(l.color))
    {
        return Err("Drawing readback changed version, units or layers".into());
    }
    let by_handle: std::collections::HashMap<_, _> =
        read.block_records.iter().map(|b| (b.handle, b)).collect();
    for block in doc
        .block_records
        .iter()
        .filter(|b| !b.entity_handles.is_empty())
    {
        let other = by_handle
            .get(&block.handle)
            .filter(|b| {
                if block.flags.anonymous {
                    b.name.starts_with("*D")
                } else {
                    b.name == block.name
                }
            })
            .ok_or_else(|| format!("Missing block {}", block.name))?;
        if block.entity_handles.len() != other.entity_handles.len() {
            return Err(format!("Changed entity count in {}", block.name));
        }
        for &h in &block.entity_handles {
            let a = doc.get_entity(h).ok_or("missing source entity")?;
            let b = read
                .get_entity(h)
                .ok_or_else(|| format!("Missing entity {h}"))?;
            if b.common().owner_handle != other.handle
                || a.common().layer != b.common().layer
                || !same_geometry(doc, read, a, b)
            {
                return Err(format!(
                    "Drawing readback mismatch at {h} in {}",
                    block.name
                ));
            }
        }
    }
    Ok(())
}

pub fn create_from_file(input: &str, out: &str) -> Result<Value, String> {
    let reader: Box<dyn Read> = if input == "-" {
        Box::new(std::io::stdin())
    } else {
        Box::new(std::fs::File::open(input).map_err(|e| format!("Read {input}: {e}"))?)
    };
    let mut data = Vec::new();
    reader
        .take(16 * 1024 * 1024 + 1)
        .read_to_end(&mut data)
        .map_err(|e| e.to_string())?;
    if data.len() > 16 * 1024 * 1024 {
        return Err("InvalidArgs: drawing JSON exceeds 16 MiB".into());
    }
    let spec =
        serde_json::from_slice(&data).map_err(|e| format!("InvalidArgs: drawing JSON: {e}"))?;
    create(&spec, out)
}

pub fn create(spec: &Value, out: &str) -> Result<Value, String> {
    let target = Path::new(out);
    let format = target
        .extension()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    if !matches!(format.as_str(), "dwg" | "dxf") {
        return Err("InvalidArgs: specify a .dwg or .dxf output".into());
    }
    if target.symlink_metadata().is_ok() {
        return Err(format!("InvalidArgs: output already exists: {out}"));
    }
    let drawing = Drawing::deserialize(spec).map_err(|e| format!("InvalidArgs: drawing: {e}"))?;
    let result = json!({
        "ok":true, "mode":"create", "out_path":out, "format":format, "units":drawing.units,
        "entities_created":drawing.entities.len(), "blocks_created":drawing.blocks.len(),
        "layers_created":drawing.layers.len(), "readback_verified":true
    });
    let doc = build(drawing).map_err(|e| format!("InvalidArgs: {e}"))?;
    let dwg = format == "dwg";
    let path = crate::health_annotate::stage_drawing(
        target,
        dwg,
        |writer| {
            if dwg {
                DwgWriter::write_to_writer(writer, &doc).map_err(|e| e.to_string())
            } else {
                DxfWriter::new(&doc)
                    .write_to_writer(writer)
                    .map_err(|e| e.to_string())
            }
        },
        |read| verify(&doc, read),
    )?;
    path.persist_noclobber(target)
        .map_err(|e| format!("Drawing publication failed: {}", e.error))?;
    Ok(result)
}
