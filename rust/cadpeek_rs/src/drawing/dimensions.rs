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
