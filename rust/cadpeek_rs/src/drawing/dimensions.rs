use super::{
    entities::{block_record, point},
    schema::{Axis, Point},
};
use acadrust::{
    entities::{Dimension, DimensionLinear},
    CadDocument, EntityType, Handle, Vector3,
};

pub(super) fn dimension(
    doc: &mut CadDocument,
    from: Point,
    to: Point,
    axis: Axis,
    offset: f64,
    index: usize,
    layer: &str,
    style: &str,
    text_override: Option<String>,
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
    let style = doc.dim_styles.get(style).ok_or("missing dimension style")?;
    dim.base.style_name = style.name.clone();
    let height = style.dimtxt;
    end[across] += offset.signum()
        * height
        * match axis {
            Axis::X => 1.0,
            Axis::Y => 2.0,
        };
    dim.base.text_user_positioned = true;
    dim.base.text_middle_point = point(end);
    dim.base.common.layer = layer.into();
    if let Some(text) = text_override {
        super::properties::check_text(&text)?;
        dim.base.set_text_override(Some(text));
    }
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

pub(super) fn styles(
    doc: &mut CadDocument,
    styles: Vec<super::schema::Style>,
) -> Result<(), String> {
    use super::entities::{positive, valid_name};
    for s in styles {
        if !valid_name(&s.name)
            || doc.dim_styles.contains(&s.name)
            || !(0..=8).contains(&s.decimals.unwrap_or(3))
        {
            return Err("invalid dimension style name or decimals".into());
        }
        let mut style = doc
            .dim_styles
            .get("Standard")
            .ok_or("missing Standard")?
            .clone();
        style.handle = doc.allocate_handle();
        style.name = s.name;
        let h = positive(s.text_height, "text_height")?;
        style.dimtxt = h;
        style.dimasz = positive(s.arrow_size.unwrap_or(h * 0.7), "arrow_size")?;
        style.dimdec = s.decimals.unwrap_or(3);
        style.dimexe = h * 0.5;
        style.dimexo = h * 0.25;
        doc.dim_styles.add(style).map_err(|e| e.to_string())?;
    }
    Ok(())
}

/// Preserve handles of the original, private, style-generated DIMENSION graphics.
/// Never replace a shared block or overwrite hand-edited graphics.
pub(super) fn update(
    doc: &mut CadDocument,
    batch: &mut super::batch::Batch,
    h: Handle,
    text: Option<String>,
    offset: Option<f64>,
    from: Option<Point>,
    to: Option<Point>,
) -> Result<(), String> {
    let src = doc.get_entity_arc(h).ok_or("missing dimension")?;
    let mut next = (*src).clone();
    let EntityType::Dimension(dim) = &mut next else {
        return Err("expected DIMENSION".into());
    };
    let Dimension::Linear(d) = dim.as_mut() else {
        return Err("expected linear dimension".into());
    };
    let c = &d.base.common;
    if c.owner_handle
        != doc
            .block_records
            .get("*Model_Space")
            .ok_or("missing model")?
            .handle
        || doc.layers.get(&c.layer).is_none_or(|l| l.is_locked())
        || c.xdictionary_handle.is_some()
        || !c.reactors.is_empty()
        || d.base.normal != Vector3::UNIT_Z
        || d.first_point.z != 0.
        || d.second_point.z != 0.
    {
        return Err("expected independent XY model dimension".into());
    }
    let name = &d.base.block_name;
    let b = doc
        .block_records
        .get(name)
        .filter(|b| b.is_anonymous() && name.starts_with("*D"))
        .ok_or("missing private display block")?;
    if doc.entities().any(|e| match e {
        EntityType::Dimension(other) => {
            other.base().common.handle != h && other.base().block_name.eq_ignore_ascii_case(name)
        }
        _ => cad_kernel::as_insert(e).is_some_and(|v| v.block_name.eq_ignore_ascii_case(name)),
    }) {
        return Err("shared dimension block".into());
    }
    let ids = b.entity_handles.clone();
    if let Some(s) = text {
        super::properties::check_text(&s)?;
        d.base.set_text_override(Some(s));
    }
    if offset.is_some() || from.is_some() || to.is_some() {
        let old = d.definition_point - d.first_point;
        if let Some(p) = from {
            d.first_point = point(p);
        }
        if let Some(p) = to {
            d.second_point = point(p);
        }
        d.refresh_measurement();
        let (axis, f, t) = if d.rotation == 0. {
            (Axis::X, d.first_point.y, d.second_point.y)
        } else if (d.rotation - std::f64::consts::FRAC_PI_2).abs() < 1e-12 {
            (Axis::Y, d.first_point.x, d.second_point.x)
        } else {
            return Err("offset requires X or Y dimension".into());
        };
        let v = offset.unwrap_or(match axis {
            Axis::X => old.y,
            Axis::Y => old.x,
        });
        let new = f + v;
        if !new.is_finite() || new == f || new == t {
            return Err("invalid dimension offset".into());
        }
        let height = doc
            .dim_styles
            .get(&d.base.style_name)
            .ok_or("unknown dimension style")?
            .dimtxt;
        match axis {
            Axis::X => {
                if d.first_point.x == d.second_point.x {
                    return Err("zero projection".into());
                }
                d.definition_point.x = d.second_point.x;
                d.definition_point.y = new;
                d.base.text_middle_point.x = (d.first_point.x + d.second_point.x) * 0.5;
                d.base.text_middle_point.y = new + v.signum() * height;
            }
            Axis::Y => {
                if d.first_point.y == d.second_point.y {
                    return Err("zero projection".into());
                }
                d.definition_point.y = d.second_point.y;
                d.definition_point.x = new;
                d.base.text_middle_point.y = (d.first_point.y + d.second_point.y) * 0.5;
                d.base.text_middle_point.x = new + v.signum() * 2. * height;
            }
        }
    }
    // acadrust explodes an existing *D block verbatim. Regenerate both
    // graphics sets from their witnesses and style, not that cached block.
    let mut regenerate = |e: &EntityType| {
        let mut detached = e.clone();
        if let EntityType::Dimension(dim) = &mut detached {
            dim.base_mut().block_name.clear();
        }
        doc.explode_entity(&detached)
    };
    let old = regenerate(&src);
    let parts = regenerate(&next);
    if ids.is_empty() || ids.len() != old.len() || ids.len() != parts.len() {
        return Err("dimension graphics topology changed".into());
    }
    for ((id, before), mut part) in ids.into_iter().zip(old).zip(parts) {
        let actual = doc.get_entity(id).ok_or("missing graphics")?;
        if !crate::writeback::same_geometry_payload(actual, &before)
            || actual.as_entity().entity_type() != part.as_entity().entity_type()
            || actual.common().xdictionary_handle.is_some()
            || !actual.common().reactors.is_empty()
        {
            return Err(format!("nonstandard dimension graphics at {id}"));
        }
        *part.common_mut() = actual.common().clone();
        part.common_mut().raw_record = None;
        *doc.get_entity_mut(id).ok_or("lost graphics")? = part;
        batch.modified.insert(id);
    }
    next.common_mut().raw_record = None;
    *doc.get_entity_mut(h).ok_or("lost dimension")? = next;
    Ok(())
}
