//! Compare directed spline portions at the same station on a graph edge.
use super::{lerp_parameter, SpanGeometry, SplineSpan};
use kurbo::{common::solve_itp, CubicBez, ParamCurve, PathSeg, Point};

#[derive(Debug, Clone, Copy, serde::Serialize)]
pub struct SplineSection {
    pub local: f64,
    pub parameter: f64,
    pub offset: f64,
}

impl SplineSpan {
    /// Apply an affine map before weighting. Elevate both coordinates and
    /// weights with the same parameterization, including degree-one spans.
    pub(super) fn homogeneous(
        &self,
        map: impl Fn(Point) -> Point,
    ) -> Result<(CubicBez, CubicBez), &'static str> {
        let mut points = [Point::ZERO; 4];
        let mut weights = [Point::ZERO; 4];
        let mut put = |i: usize, p: Point, w: f64| {
            points[i] = (map(p).to_vec2() * w).to_point();
            weights[i] = Point::new(w, 0.);
        };
        let n = match &self.geometry {
            SpanGeometry::Polynomial(seg) => {
                let c = match seg {
                    PathSeg::Line(l) => CubicBez::new(l.p0, l.eval(1. / 3.), l.eval(2. / 3.), l.p1),
                    s => s.to_cubic(),
                };
                for (i, p) in [c.p0, c.p1, c.p2, c.p3].into_iter().enumerate() {
                    put(i, p, 1.);
                }
                4
            }
            SpanGeometry::Weighted(net) => {
                let scale = net.iter().map(|p| p[2]).fold(0., f64::max);
                if !(2..=4).contains(&net.len()) || !scale.is_finite() || scale <= 0. {
                    return Err("unsupported_span");
                }
                for (i, &[x, y, w]) in net.iter().enumerate() {
                    if !(w / scale > 0.) {
                        return Err("ill_conditioned");
                    }
                    put(i, Point::new(x, y), w / scale);
                }
                net.len()
            }
            SpanGeometry::Unavailable => return Err("unsupported_span"),
        };
        let cubic = |[a, b, c, d]: [Point; 4]| match n {
            2 => CubicBez::new(a, a.lerp(b, 1. / 3.), a.lerp(b, 2. / 3.), b),
            3 => kurbo::QuadBez::new(a, b, c).raise(),
            _ => CubicBez::new(a, b, c, d),
        };
        Ok((cubic(points), cubic(weights)))
    }

    /// Signed distance along the left normal. Reject an unbracketed or
    /// non-monotone numerator instead of choosing a branch by proximity.
    pub fn section(
        &self,
        local: [f64; 2],
        edge: [[f64; 2]; 2],
        station: f64,
    ) -> Result<SplineSection, &'static str> {
        let [a, b] = edge.map(|[x, y]| Point::new(x, y));
        let length = a.distance(b);
        if !(length.is_finite() && length > 0. && station > 0. && station < 1.)
            || !local.iter().all(|x| (0.0..=1.).contains(x))
            || local[0] == local[1]
        {
            return Err("invalid_section");
        }
        let axis = (b - a) / length;
        let (num, den) = self.homogeneous(|p| {
            let v = p - a;
            Point::new(axis.dot(v) - station * length, axis.cross(v))
        })?;
        let num = num.subsegment(local[0]..local[1]);
        let den = den.subsegment(local[0]..local[1]);
        if !num.is_finite() || !den.is_finite() {
            return Err("nonfinite_section");
        }
        let (lo, hi) = (num.p0.x, num.p3.x);
        if !(lo <= num.p1.x && num.p1.x <= num.p2.x && num.p2.x <= hi && lo < hi) {
            return Err("ambiguous_direction");
        }
        if lo > 0. || hi < 0. {
            return Err("outside_interval");
        }
        let t = if lo == 0. {
            0.
        } else if hi == 0. {
            1.
        } else {
            solve_itp(
                |t| num.eval(t).x,
                0.,
                1.,
                32. * f64::EPSILON,
                0,
                0.2,
                lo,
                hi,
            )
        };
        let p = num.eval(t);
        let w = den.eval(t).x;
        let offset = p.y / w;
        if !(w > 0. && offset.is_finite() && (p.x / w).abs() <= length * 1e-8) {
            return Err("section_residual");
        }
        let u = lerp_parameter(local[0], local[1], t);
        Ok(SplineSection {
            local: u,
            parameter: lerp_parameter(self.domain[0], self.domain[1], u),
            offset,
        })
    }
}

#[cfg(test)]
mod tests {
    use crate::curves::trace_spline;
    use acadrust::{entities::Spline, types::Vector3};

    #[test]
    fn weighted_sections_reverse_and_respect_cuts() {
        let mut s = Spline::from_control_points(
            2,
            vec![
                Vector3::new(1., 0., 0.),
                Vector3::new(1., 1., 0.),
                Vector3::new(0., 1., 0.),
            ],
        );
        s.weights = vec![1., 0.5f64.sqrt(), 1.];
        let trace = trace_spline(&s, |p| p).unwrap();
        let span = &trace.parts[0].parameters.spans[0];
        let [a, b] = [[1., 0.], [0., 1.]];
        let f = span.section([0., 1.], [a, b], 0.5).unwrap();
        let r = span.section([1., 0.], [b, a], 0.5).unwrap();
        assert!((f.offset + 1. - 0.5f64.sqrt()).abs() < 1e-12);
        assert!((f.offset + r.offset).abs() < 1e-12);
        assert!((r.local - 0.5).abs() < 1e-12);
        assert_eq!(
            span.section([0., 0.2], [a, b], 0.5).unwrap_err(),
            "outside_interval"
        );
        assert!(span.section([0., 1.], [b, a], 0.5).is_err());
        assert!(span.section([0., 1.], [a, a], 0.5).is_err());
        assert!(span.polynomial().is_none());
    }
}
