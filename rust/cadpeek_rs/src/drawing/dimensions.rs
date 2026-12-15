use super::{
    entities::{block_record, point},
    schema::{Axis, Point},
};
use acadrust::{
    entities::{Dimension, DimensionLinear},
    CadDocument, EntityType,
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
