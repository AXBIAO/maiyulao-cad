//! Native curve and solid fill constructors.
use super::{entities::point, schema::Point};
use acadrust::{
    entities::{
        hatch::{BoundaryEdge, BoundaryPath, BoundaryPathFlags, PolylineEdge},
        Ellipse, Hatch, Spline,
    },
    EntityType, Vector2,
};
use geo::{LineString, Polygon, Validation};

pub(super) fn ellipse(center: Point, axis: Point, ratio: f64) -> Result<EntityType, String> {
    let radius = axis[0].hypot(axis[1]);
    if !radius.is_finite() || radius * ratio <= 0. || ratio > 1. {
        return Err("ellipse needs nonzero semi-major vector and 0 < ratio <= 1".into());
    }
    Ok(EntityType::Ellipse(Ellipse::from_center_axes(
        point(center),
        point(axis),
        ratio,
    )))
}

pub(super) fn spline(degree: i32, points: Vec<Point>) -> Result<EntityType, String> {
    if !(1..=10).contains(&degree)
        || points.len() <= degree as usize
        || points.len() > 4096
        || points.windows(2).any(|p| p[0] == p[1])
    {
        return Err("spline needs degree 1..10 and degree+1..4096 control points without consecutive duplicates".into());
    }
    Ok(EntityType::Spline(Spline::from_control_points(
        degree,
        points.into_iter().map(point).collect(),
    )))
}

pub(super) fn hatch(points: Vec<Point>, holes: Vec<Vec<Point>>) -> Result<EntityType, String> {
    if holes.len() > 256
        || points.len() + holes.iter().map(Vec::len).sum::<usize>() > 4096
        || std::iter::once(&points)
            .chain(&holes)
            .any(|r| r.len() < 3 || r.first() == r.last() || r.windows(2).any(|v| v[0] == v[1]))
    {
        return Err("invalid hatch ring or too many vertices".into());
    }
    let polygon = Polygon::new(
        LineString::from(points.clone()),
        holes.iter().cloned().map(LineString::from).collect(),
    );
    if !polygon.is_valid() {
        return Err("invalid hatch polygon or hole".into());
    }
    let mut hatch = Hatch::solid();
    for (i, ring) in std::iter::once(points).chain(holes).enumerate() {
        let mut flags = BoundaryPathFlags::POLYLINE;
        flags.set_external(i == 0);
        let mut path = BoundaryPath::with_flags(flags);
        path.add_edge(BoundaryEdge::Polyline(PolylineEdge::new(
            ring.into_iter().map(|[x, y]| Vector2::new(x, y)).collect(),
            true,
        )));
        hatch.add_path(path);
    }
    Ok(EntityType::Hatch(Box::new(hatch)))
}
