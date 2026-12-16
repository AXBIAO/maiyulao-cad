//! A signature selects candidates; only a verified boundary can replace another.
use super::{
    arc_overlap, canonical_contour_signature, same_ring_bounds, ContourNode, PolyCurveSeg,
};
use crate::transform::ProjectedArc;
use geo::Relate;
use nalgebra::{Matrix2, Vector2};

pub(super) fn support(
    arc: Option<ProjectedArc>,
    segments: Option<&[PolyCurveSeg]>,
) -> Option<ProjectedArc> {
    arc.filter(ProjectedArc::full)
        .or_else(|| arc_overlap::full_conic(segments?))
}

impl ContourNode {
    // A certificate, not a replacement for the original edges or error ledger.
    pub(super) fn support(&self) -> Option<ProjectedArc> {
        support(self.arc, self.curve_segments.as_deref())
    }

    pub(super) fn candidate_key(&self, eps: f64) -> (u128, usize) {
        if self.support().is_some() {
            // A different parameter origin may move every sampled vertex.
            let [x, y, xx, yy] = self.bbox;
            let (hash, _) = canonical_contour_signature(&[[x, y], [xx, yy]], eps);
            (hash, usize::MAX)
        } else {
            canonical_contour_signature(&self.pts, eps)
        }
    }

    pub(super) fn same_boundary(&self, other: &Self) -> bool {
        match (self.support(), other.support()) {
            (Some(a), Some(b)) => {
                let scale = a.u.0.hypot(a.u.1).max(a.v.0.hypot(a.v.1));
                return scale > 0. && arc_overlap::same_conic(a, b, scale);
            }
            (None, None) => {}
            _ => return false,
        }
        if !same_ring_bounds(self.bbox, other.bbox) {
            return false;
        }
        match (&self.curve_segments, &other.curve_segments) {
            (Some(a), Some(b)) => return same_walk(a, b),
            (None, None) => {}
            _ => return false,
        }
        if self.pts == other.pts && self.area == other.area {
            return true;
        }
        if self.is_curved || other.is_curved {
            return false;
        }
        // Retain the original coordinates. Relate accepts reversed, cyclically
        // shifted and collinearly subdivided rings without a drafting epsilon.
        let polygon = |node: &Self| {
            geo::Polygon::new(geo::LineString::from_iter(node.pts.iter().copied()), vec![])
        };
        polygon(self).relate(&polygon(other)).is_equal_topo()
    }
}

fn same_walk(a: &[PolyCurveSeg], b: &[PolyCurveSeg]) -> bool {
    if a.len() != b.len() || a.is_empty() {
        return false;
    }
    // An edge of a simple closed boundary occurs once. Align it with the
    // same directed interval, not just the same pair of endpoints.
    [false, true].into_iter().any(|reverse| {
        let Some(start) = b.iter().position(|&edge| same_edge(a[0], edge, reverse)) else {
            return false;
        };
        a.iter().enumerate().all(|(i, &edge)| {
            let offset = if reverse { b.len() - i } else { i };
            same_edge(edge, b[(start + offset) % b.len()], reverse)
        })
    })
}

fn same_edge(a: PolyCurveSeg, b: PolyCurveSeg, reverse: bool) -> bool {
    use PolyCurveSeg::{Arc, Line, Shallow};
    let orient = |[p, q]: [[f64; 2]; 2]| if reverse { [q, p] } else { [p, q] };
    let (a, b) = match (a, b) {
        (Line(p, q), Line(r, s)) => return [p, q] == orient([r, s]),
        (Shallow(a, p), Shallow(b, q)) if p == orient(q) => (a, b),
        (Arc(a), Arc(b)) => (a, b),
        _ => return false,
    };
    let Some((_, scale)) = a.crossing_frame() else {
        return false;
    };
    let signed = |x: ProjectedArc| x.det().signum() * x.sweep;
    let direction = if reverse { -1. } else { 1. };
    let tolerance = 128. * f64::EPSILON;
    if (signed(a) - direction * signed(b)).abs() > tolerance * a.sweep.abs()
        || !arc_overlap::same_conic(a, b, scale)
    {
        return false;
    }
    let p = a.point(a.start + a.sweep / 2.);
    let q = b.point(b.start + b.sweep / 2.);
    (p.0 - q.0).hypot(p.1 - q.1) <= tolerance * scale
}

fn axes(arc: ProjectedArc) -> Matrix2<f64> {
    Matrix2::new(arc.u.0, arc.v.0, arc.u.1, arc.v.1)
}

pub(super) fn contains_point(arc: ProjectedArc, [x, y]: [f64; 2]) -> bool {
    axes(arc).try_inverse().is_some_and(|inv| {
        let p = inv * Vector2::new(x - arc.center.0, y - arc.center.1);
        p.norm_squared() <= 1. + 64. * f64::EPSILON
    })
}

pub(super) fn contains_polygon(arc: ProjectedArc, points: &[[f64; 2]]) -> Option<bool> {
    // The inverse affine image is a convex disk: if both endpoints are
    // covered then so is every point of the segment between them.
    let basis = axes(arc);
    let inv = basis.try_inverse()?;
    let guard = 32. * f64::EPSILON * inv.norm() * basis.norm();
    if !guard.is_finite() || guard >= 1. {
        return None;
    }
    let mut inside = Some(true);
    for &[x, y] in points {
        let radius = (inv * Vector2::new(x - arc.center.0, y - arc.center.1)).norm();
        if radius > 1. + guard {
            return Some(false);
        }
        if !radius.is_finite() || radius >= 1. - guard {
            inside = None;
        }
    }
    inside
}

/// Work in the outer unit disk. Neither the area ratio nor a vertex of an
/// inscribed polygon is evidence of containment on the supporting curves.
pub(super) fn inside_conic(inner: ProjectedArc, outer: ProjectedArc) -> Option<bool> {
    let basis = axes(outer);
    let inv = basis.try_inverse()?;
    let delta = inv
        * Vector2::new(
            inner.center.0 - outer.center.0,
            inner.center.1 - outer.center.1,
        );
    let map = inv * axes(inner);
    let guard = 32. * f64::EPSILON * inv.norm() * basis.norm();
    if !guard.is_finite() || !map.iter().chain(delta.iter()).all(|x| x.is_finite()) {
        return None;
    }
    let radii = map.singular_values();
    let d = delta.norm();
    if d + radii.max() < 1. - guard {
        return Some(true);
    }
    if radii.max() > 1. + guard || d + radii.min() > 1. + guard {
        return Some(false);
    }
    // For eccentric, off-centre ellipses the disk bounds can be inconclusive.
    // Every intervening arc lies within sigma_max * sagitta of its chord.
    for n in [16, 64, 256, 1024, 4096] {
        let step = std::f64::consts::TAU / n as f64;
        let mut max_radius = 0_f64;
        for i in 0..n {
            let (s, c) = (step * i as f64).sin_cos();
            max_radius = max_radius.max((delta + map * Vector2::new(c, s)).norm());
            if max_radius > 1. + guard {
                return Some(false);
            }
        }
        if max_radius + radii.max() * (1. - (step * 0.5).cos()) < 1. - guard {
            return Some(true);
        }
    }
    None
}
