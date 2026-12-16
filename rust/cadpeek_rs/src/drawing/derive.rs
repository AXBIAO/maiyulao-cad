//! Native XY edits. Curves unsupported by an operation are never tessellated.
use super::{
    batch::{handle, hex, Batch},
    entities::{point, positive},
    properties::{self, Weight},
    schema::Point,
    snap::{coords, hit, line},
    transforms::validate,
};
use acadrust::{CadDocument, EntityType, Handle, LwPolyline, Vector2};
use kurbo::{Line, ParamCurve, ParamCurveNearest, Point as P};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashSet;

mod construction;

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Command {
    Break {
        handle_hex: String,
        #[serde(alias = "from")]
        at: Point,
        to: Option<Point>,
    },
    Fillet {
        #[serde(alias = "refs")]
        handles: [String; 2],
        radius: f64,
        picks: Option<[Point; 2]>,
    },
    Chamfer {
        #[serde(alias = "refs")]
        handles: [String; 2],
        distance: f64,
        distance2: Option<f64>,
        picks: Option<[Point; 2]>,
    },
    Mirror {
        #[serde(alias = "refs")]
        handles: Vec<String>,
        axis: [Point; 2],
        keep_source: Option<bool>,
    },
    Array {
        handle_hex: String,
        rows: usize,
        cols: usize,
        spacing: Point,
    },
    Offset {
        handle_hex: String,
        distance: f64,
        side: String,
    },
    Trim {
        handle_hex: String,
        against: Vec<String>,
        pick: Point,
    },
    Extend {
        handle_hex: String,
        to: String,
        end: Option<String>,
    },
    Join {
        #[serde(alias = "refs")]
        handles: Vec<String>,
        #[serde(default)]
        tolerance: f64,
    },
    Set {
        handle_hex: String,
        attributes: Option<super::attributes::Values>,
        layer: Option<String>,
        lineweight: Option<Weight>,
        color: Option<u8>,
        linetype: Option<String>,
        value: Option<String>,
        text_override: Option<String>,
        offset: Option<f64>,
        from: Option<Point>,
        to: Option<Point>,
    },
}

fn target(doc: &CadDocument, h: Handle) -> Result<&EntityType, String> {
    let e = doc.get_entity(h).ok_or("unknown edit target")?;
    validate(
        doc,
        e,
        e.as_entity().entity_type(),
        cad_kernel::as_insert(e).map(|b| b.block_name.as_str()),
    )?;
    Ok(e)
}

fn replace(doc: &mut CadDocument, h: Handle, mut e: EntityType) -> Result<(), String> {
    e.common_mut().raw_record = None;
    if crate::text_decode::entity_has_invalid_coords(&e) {
        return Err("invalid derived coordinates".into());
    }
    *doc.get_entity_mut(h).ok_or("lost edit target")? = e;
    Ok(())
}

fn segment(source: &EntityType, l: Line) -> Result<EntityType, String> {
    if !l.is_finite() || !l.length().is_finite() || l.length() == 0. {
        return Err("invalid derived line".into());
    }
    let mut e = source.clone();
    let EntityType::Line(ref mut v) = e else {
        return Err("expected LINE".into());
    };
    v.start = point(coords(l.p0));
    v.end = point(coords(l.p1));
    Ok(e)
}

fn insert(doc: &mut CadDocument, mut e: EntityType) -> Result<Handle, String> {
    if crate::text_decode::entity_has_invalid_coords(&e) {
        return Err("invalid generated coordinates".into());
    }
    if !e.common().extended_data.is_empty() {
        return Err("cannot duplicate source XDATA".into());
    }
    if let Some(ins) = crate::expander::as_insert_mut(&mut e) {
        super::attributes::fresh_identity(doc, ins);
    } else {
        e.common_mut().handle = Handle::NULL;
    }
    doc.add_entity(e).map_err(|e| e.to_string())
}

fn split(
    doc: &mut CadDocument,
    batch: &mut Batch,
    h: Handle,
    a: f64,
    b: f64,
    result: &mut Value,
) -> Result<Vec<Handle>, String> {
    let source = target(doc, h)?;
    let l = line(source)?;
    if !(0.0..=1.0).contains(&a) || !(a..=1.0).contains(&b) || (a == 0. && b == 1.) {
        return Err("invalid split interval".into());
    }
    let first = segment(
        source,
        if a > 0. {
            l.subsegment(0.0..a)
        } else {
            l.subsegment(b..1.0)
        },
    )?;
    let mut out = vec![h];
    if a > 0. && b < 1. {
        batch.reserve(1, 1)?;
        out.push(insert(doc, segment(source, l.subsegment(b..1.0))?)?);
    }
    replace(doc, h, first)?;
    batch.modified.insert(h);
    result["removed_length"] = json!((b - a) * l.length());
    Ok(out)
}

pub(super) fn apply(
    doc: &mut CadDocument,
    batch: &mut Batch,
    raw: Value,
) -> Result<(Value, Vec<Handle>, usize), String> {
    let mut result = json!({"op":raw["op"]});
    if let Some(v) = raw.get("handle_hex") {
        result["handle_hex"] = v.clone();
    }
    let cmd: Command = serde_json::from_value(raw).map_err(|e| e.to_string())?;
    let bevel = match &cmd {
        Command::Chamfer {
            distance,
            distance2,
            ..
        } => Some(distance2.unwrap_or(*distance)),
        _ => None,
    };
    let mut existing = 1;
    let handles = match cmd {
        Command::Array {
            handle_hex,
            rows,
            cols,
            spacing,
        } => construction::array(doc, batch, handle(&handle_hex)?, rows, cols, spacing)?,
        Command::Mirror {
            handles,
            axis,
            keep_source,
        } => {
            let keep = keep_source.unwrap_or(true);
            existing = if keep { 0 } else { handles.len() };
            let ids = handles
                .iter()
                .map(|s| batch.reference(s))
                .collect::<Result<Vec<_>, _>>()?;
            result["source_handles"] = json!(ids.iter().copied().map(hex).collect::<Vec<_>>());
            construction::mirror(doc, batch, ids, axis, keep)?
        }
        Command::Break { handle_hex, at, to } => {
            let h = handle(&handle_hex)?;
            let l = line(target(doc, h)?)?;
            let param = |[x, y]: Point| l.nearest(P::new(x, y), 0.).t;
            let a = param(at);
            let b = to.map(param).unwrap_or(a);
            if a <= 0. || a >= 1. || b <= 0. || b >= 1. || (to.is_some() && a == b) {
                return Err(
                    "break requires distinct interior projections; omit to for a single cut".into(),
                );
            }
            split(doc, batch, h, a.min(b), a.max(b), &mut result)?
        }
        Command::Fillet {
            handles,
            radius,
            picks,
        }
        | Command::Chamfer {
            handles,
            distance: radius,
            distance2: _,
            picks,
        } => {
            let ids = [batch.reference(&handles[0])?, batch.reference(&handles[1])?];
            result["source_handles"] = json!(ids.map(hex));
            let connector = construction::corner(doc, batch, ids, picks, radius, bevel)?;
            if let Some(h) = connector {
                existing = 0;
                result["new_handle_hex"] = json!(hex(h));
                vec![h]
            } else {
                existing = 2;
                ids.to_vec()
            }
        }
        Command::Offset {
            handle_hex,
            distance,
            side,
        } => {
            existing = 0;
            batch.reserve(1, 1)?;
            let source = target(doc, handle(&handle_hex)?)?;
            let l = line(source)?;
            let sign = match side.as_str() {
                "left" => 1.,
                "right" => -1.,
                _ => return Err("side must be left or right".into()),
            };
            let delta =
                (l.p1 - l.p0).normalize().turn_90() * (sign * positive(distance, "distance")?);
            let shifted = Line::new(l.p0 + delta, l.p1 + delta);
            if shifted.p0 == l.p0 || shifted.p1 == l.p1 {
                return Err("offset below coordinate resolution".into());
            }
            let h = insert(doc, segment(source, shifted)?)?;
            result["new_handle_hex"] = json!(hex(h));
            vec![h]
        }
        Command::Trim {
            handle_hex,
            against,
            pick,
        } => {
            let h = handle(&handle_hex)?;
            let source = target(doc, h)?;
            let l = line(source)?;
            if against.is_empty() || against.len() > 1024 {
                return Err("expected 1..1024 cutting edges".into());
            }
            let mut cuts = vec![0., 1.];
            for key in against {
                let p = hit(l, line(batch.source(doc, &key)?)?)?
                    .ok_or_else(|| format!("cutting edge {key} misses target"))?;
                cuts.push(l.nearest(p, 0.).t);
            }
            cuts.sort_by(f64::total_cmp);
            cuts.dedup();
            let t = l.nearest(P::new(pick[0], pick[1]), 0.).t;
            if cuts.len() < 3 || cuts.iter().any(|c| (c - t).abs() <= 64. * f64::EPSILON) {
                return Err("trim needs an interior cut and a pick away from cuts".into());
            }
            let i = cuts.partition_point(|v| *v < t);
            let (a, b) = (cuts[i - 1], cuts[i]);
            split(doc, batch, h, a, b, &mut result)?
        }
        Command::Extend {
            handle_hex,
            to,
            end,
        } => {
            let h = handle(&handle_hex)?;
            let source = target(doc, h)?;
            let l = line(source)?;
            let bound = line(batch.source(doc, &to)?)?;
            let p = l
                .crossing_point(bound)
                .filter(|v| v.is_finite())
                .ok_or("no unique intersection")?;
            let t = (p - bound.p0).dot(bound.p1 - bound.p0) / (bound.p1 - bound.p0).hypot2();
            if !(0.0..=1.0).contains(&t) {
                return Err("extension misses boundary segment".into());
            }
            let d = l.p1 - l.p0;
            let extended = match end.as_deref() {
                None | Some("start") if (p - l.p0).dot(d) < 0. => Line::new(p, l.p1),
                None | Some("end") if (p - l.p1).dot(d) > 0. => Line::new(l.p0, p),
                _ => return Err("intersection does not extend the selected end".into()),
            };
            replace(doc, h, segment(source, extended)?)?;
            batch.modified.insert(h);
            vec![h]
        }
        Command::Join { handles, tolerance } => {
            existing = 0;
            batch.reserve(1, handles.len())?;
            if !(2..=1024).contains(&handles.len()) || tolerance < 0. {
                return Err("join needs 2..1024 ordered lines and nonnegative tolerance".into());
            }
            let ids = handles
                .iter()
                .map(|k| batch.reference(k))
                .collect::<Result<Vec<_>, _>>()?;
            if ids.iter().collect::<HashSet<_>>().len() != ids.len() {
                return Err("duplicate join target".into());
            }
            let mut common = target(doc, ids[0])?.common().clone();
            let mut points: Vec<P> = Vec::new();
            for &id in &ids {
                let e = target(doc, id)?;
                let c = e.common();
                let mut l = line(e)?;
                if c.layer != common.layer
                    || c.line_weight != common.line_weight
                    || c.linetype != common.linetype
                    || c.linetype_scale != common.linetype_scale
                    || c.invisible != common.invisible
                    || c.material_handle != common.material_handle
                    || c.plotstyle_handle != common.plotstyle_handle
                    || c.color != common.color
                    || c.transparency != common.transparency
                    || !c.extended_data.is_empty()
                    || crate::geometry_core::extrusion_thickness(e) != 0.
                {
                    return Err("join requires compatible independent line properties".into());
                }
                if points.len() == 2
                    && points[0].distance(l.p0).min(points[0].distance(l.p1)) <= tolerance
                    && points[1].distance(l.p0).min(points[1].distance(l.p1)) > tolerance
                {
                    points.reverse();
                }
                if let Some(last) = points.last() {
                    match (
                        last.distance(l.p0) <= tolerance,
                        last.distance(l.p1) <= tolerance,
                    ) {
                        (true, false) => {}
                        (false, true) => l = l.reversed(),
                        _ => {
                            return Err(
                                "join needs an ordered chain with unique matching endpoints".into(),
                            )
                        }
                    }
                } else {
                    points.push(l.p0);
                }
                points.push(l.p1);
            }
            let closed = points[0].distance(*points.last().unwrap()) <= tolerance;
            if closed {
                points.pop();
            }
            if points.len() < if closed { 3 } else { 2 }
                || points
                    .iter()
                    .enumerate()
                    .any(|(i, p)| points[..i].iter().any(|q| p.distance(*q) <= tolerance))
            {
                return Err("ambiguous or degenerate join".into());
            }
            let mut poly =
                LwPolyline::from_points(points.iter().map(|p| Vector2::new(p.x, p.y)).collect());
            if closed {
                poly.close();
            }
            common.handle = Handle::NULL;
            poly.common = common;
            let h = insert(doc, EntityType::LwPolyline(poly))?;
            for &id in &ids {
                doc.remove_entity(id).ok_or("missing join source")?;
                batch.deleted.insert(id);
                batch.modified.insert(id);
            }
            result["removed_handles"] = json!(ids.into_iter().map(hex).collect::<Vec<_>>());
            result["new_handle_hex"] = json!(hex(h));
            vec![h]
        }
        Command::Set {
            handle_hex,
            attributes,
            layer,
            lineweight,
            color,
            linetype,
            value,
            text_override,
            offset,
            from,
            to,
        } => {
            let h = handle(&handle_hex)?;
            if let Some(attributes) = attributes {
                if layer.is_some()
                    || lineweight.is_some()
                    || color.is_some()
                    || linetype.is_some()
                    || value.is_some()
                    || text_override.is_some()
                    || offset.is_some()
                    || from.is_some()
                    || to.is_some()
                {
                    return Err("set attributes separately from other properties".into());
                }
                let next = super::attributes::updated(doc, h, attributes)?;
                replace(doc, h, next)?;
            } else if matches!(doc.get_entity(h), Some(EntityType::Dimension(_))) {
                if layer.is_some()
                    || lineweight.is_some()
                    || color.is_some()
                    || linetype.is_some()
                    || value.is_some()
                {
                    return Err("dimension set accepts text_override and offset only".into());
                }
                if text_override.is_none() && offset.is_none() && from.is_none() && to.is_none() {
                    return Err("empty dimension set".into());
                }
                super::dimensions::update(doc, batch, h, text_override, offset, from, to)?;
            } else {
                if text_override.is_some() || offset.is_some() {
                    return Err("expected DIMENSION".into());
                }
                let mut e = target(doc, h)?.clone();
                if from.is_some() || to.is_some() {
                    let l = line(&e)?;
                    let at = |[x, y]: Point| P::new(x, y);
                    e = segment(
                        &e,
                        Line::new(from.map(at).unwrap_or(l.p0), to.map(at).unwrap_or(l.p1)),
                    )?;
                }
                if let Some(name) = layer {
                    let layer = doc
                        .layers
                        .get(&name)
                        .filter(|l| !l.is_locked())
                        .ok_or("unknown or locked layer")?;
                    e.common_mut().layer = layer.name.clone();
                    e.common_mut().layer_handle = Some(layer.handle);
                }
                if let Some(text) = value {
                    properties::check_text(&text)?;
                    let EntityType::Text(t) = &mut e else {
                        return Err("value requires TEXT".into());
                    };
                    t.value = text;
                }
                properties::apply(doc, &mut e, lineweight, color, linetype)?;
                if doc.get_entity(h) == Some(&e) {
                    return Err("set requires a change".into());
                }
                replace(doc, h, e)?;
            }
            batch.modified.insert(h);
            vec![h]
        }
    };
    result["result_handles"] = json!(handles.iter().copied().map(hex).collect::<Vec<_>>());
    Ok((result, handles, existing))
}
