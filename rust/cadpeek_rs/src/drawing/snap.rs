//! One-shot point expressions in native Model coordinates, never display chords.
use super::{batch::Batch, schema::Point};
use acadrust::{CadDocument, EntityType, Vector3};
use geo::line_intersection::{line_intersection, LineIntersection};
use kurbo::{Line, ParamCurve, ParamCurveNearest, Point as P};
use serde::Deserialize;
use serde_json::{json, Value};

pub(super) fn xy(p: Vector3) -> P {
    P::new(p.x, p.y)
}
pub(super) fn coords(p: P) -> Point {
    [p.x, p.y]
}
pub(super) fn line(e: &EntityType) -> Result<Line, String> {
    if let EntityType::Line(l) = e {
        if l.start.z == 0. && l.end.z == 0. && l.normal == Vector3::UNIT_Z {
            let segment = Line::new(xy(l.start), xy(l.end));
            if segment.length() > 0. && segment.length().is_finite() {
                return Ok(segment);
            }
        }
    }
    Err("expected a nondegenerate XY LINE".into())
}
pub(super) fn hit(a: Line, b: Line) -> Result<Option<P>, String> {
    let edge = |l: Line| geo::Line::new(coords(l.p0), coords(l.p1));
    match line_intersection(edge(a), edge(b)) {
        Some(LineIntersection::SinglePoint { intersection, .. }) => {
            Ok(Some(P::new(intersection.x, intersection.y)))
        }
        Some(LineIntersection::Collinear { .. }) => Err("AMBIGUOUS_SNAP: overlapping lines".into()),
        None => Ok(None),
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Snap {
    snap: String,
    of: Value,
    end: Option<String>,
    index: Option<usize>,
    near: Option<Point>,
    base: Option<Point>,
    #[serde(default)]
    offset: Point,
}

fn resolve(
    doc: &CadDocument,
    batch: &Batch,
    s: Snap,
    from: Option<Point>,
) -> Result<Point, String> {
    let entity = |id: &str| batch.source(doc, id);
    let at = |[x, y]: Point| P::new(x, y);
    let endpoint = |a: P, b: P| match s.end.as_deref() {
        Some("start") => Ok(a),
        Some("end") => Ok(b),
        None => match s
            .near
            .map(at)
            .map(|p| p.distance(a).total_cmp(&p.distance(b)))
        {
            Some(std::cmp::Ordering::Less) => Ok(a),
            Some(std::cmp::Ordering::Greater) => Ok(b),
            _ => Err("AMBIGUOUS_SNAP: specify end=start/end or a unique near point"),
        },
        _ => Err("invalid endpoint selector"),
    };
    let mode = s.snap.as_str();
    if (s.end.is_some() && mode != "endpoint")
        || (s.index.is_some() && !matches!(mode, "vertex" | "quadrant"))
        || (s.base.is_some() && mode != "perpendicular")
    {
        return Err("invalid selector for snap mode".into());
    }
    let p = if mode == "intersection" {
        let [a, b]: [String; 2] =
            serde_json::from_value(s.of).map_err(|_| "intersection needs two references")?;
        hit(line(entity(&a)?)?, line(entity(&b)?)?)?.ok_or("no intersection on finite lines")?
    } else {
        let e = entity(s.of.as_str().ok_or("expected snap reference")?)?;
        match e {
            EntityType::Line(_) => {
                let l = line(e)?;
                match mode {
                    "midpoint" => l.midpoint(),
                    "endpoint" => endpoint(l.p0, l.p1)?,
                    "nearest" | "perpendicular" => {
                        let base = if mode == "nearest" {
                            s.near
                        } else {
                            s.base.or(from)
                        }
                        .ok_or("missing near or perpendicular base")?;
                        let base = at(base);
                        let nearest = l.eval(l.nearest(base, 0.).t);
                        let d = l.p1 - l.p0;
                        if mode == "perpendicular"
                            && ((base - l.p0).dot(d) < 0. || (base - l.p1).dot(d) > 0.)
                        {
                            return Err("perpendicular foot outside segment".into());
                        }
                        nearest
                    }
                    _ => return Err("unsupported LINE snap".into()),
                }
            }
            EntityType::Arc(a) if a.normal == Vector3::UNIT_Z && a.center.z == 0. => match mode {
                "center" => xy(a.center),
                "midpoint" => xy(a.midpoint()),
                "endpoint" => endpoint(xy(a.start_point()), xy(a.end_point()))?,
                _ => return Err("unsupported ARC snap".into()),
            },
            EntityType::Circle(c) if c.normal == Vector3::UNIT_Z && c.center.z == 0. => {
                match mode {
                    "center" => xy(c.center),
                    "quadrant" => {
                        let d = [(1., 0.), (0., 1.), (-1., 0.), (0., -1.)];
                        let (x, y) = d
                            .get(s.index.ok_or("quadrant requires index 0..3")?)
                            .ok_or("invalid quadrant")?;
                        xy(c.center) + kurbo::Vec2::new(*x, *y) * c.radius
                    }
                    "nearest" => {
                        let d = at(s.near.ok_or("nearest requires near")?) - xy(c.center);
                        if d.hypot() == 0. {
                            return Err("AMBIGUOUS_SNAP: near is the center".into());
                        }
                        xy(c.center) + d.normalize() * c.radius
                    }
                    _ => return Err("unsupported CIRCLE snap".into()),
                }
            }
            EntityType::LwPolyline(p) if p.normal == Vector3::UNIT_Z && p.elevation == 0. => {
                let vertex = |i: usize| {
                    p.vertices
                        .get(i)
                        .map(|v| P::new(v.location.x, v.location.y))
                        .ok_or("invalid vertex index")
                };
                match mode {
                    "vertex" => vertex(s.index.ok_or("vertex requires index")?)?,
                    "endpoint" if !p.is_closed => {
                        endpoint(vertex(0)?, vertex(p.vertices.len() - 1)?)?
                    }
                    _ => return Err("specify a polyline vertex".into()),
                }
            }
            _ => return Err("unsupported source for XY snap".into()),
        }
    };
    let result = p + kurbo::Vec2::new(s.offset[0], s.offset[1]);
    if !result.is_finite() {
        return Err("non-finite snap".into());
    }
    Ok(coords(result))
}

pub(super) fn points(doc: &CadDocument, batch: &Batch, item: &mut Value) -> Result<(), String> {
    let mut from = None;
    let visit = |v: &mut Value, base: Option<Point>| -> Result<(), String> {
        if v.is_object() {
            let s = serde_json::from_value(v.take()).map_err(|e| e.to_string())?;
            *v = json!(resolve(doc, batch, s, base)?);
        }
        Ok(())
    };
    for key in ["from", "to", "at", "center", "origin", "pick"] {
        if let Some(v) = item.get_mut(key) {
            visit(v, if key == "to" { from } else { None })?;
            if key == "from" {
                from = serde_json::from_value(v.clone()).ok();
            }
        }
    }
    for key in ["points", "control_points", "axis", "picks"] {
        if let Some(list) = item.get_mut(key).and_then(Value::as_array_mut) {
            for v in list {
                visit(v, None)?;
            }
        }
    }
    Ok(())
}
