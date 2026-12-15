use crate::expander::as_insert;
use acadrust::{CadDocument, EntityType, Vector3};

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

pub(super) fn verify(doc: &CadDocument, read: &CadDocument) -> Result<(), String> {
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
