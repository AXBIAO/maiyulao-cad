//! Evaluate original DWG/DXF spline definitions, before INSERT expansion.
use _rust_core::{curves::trace_spline, load_cad_doc};
use acadrust::{entities::Spline, EntityType};
use curvo::prelude::*;
use nalgebra::Point3;
use serde_json::json;
use std::{collections::BTreeMap, path::Path};

fn candidate(sp: &Spline) -> Result<NurbsCurve2D<f64>, &'static str> {
    let n = sp.control_points.len();
    if n == 0 {
        return Err("fit_points");
    }
    if sp.flags.periodic {
        return Err("periodic");
    }
    let degree = usize::try_from(sp.degree).map_err(|_| "degree")?;
    let k = &sp.knots;
    if !(1..=16).contains(&degree)
        || n <= degree
        || k.len() != n + degree + 1
        || !k.iter().all(|v| v.is_finite())
        || !k.is_sorted()
        || k[degree] >= k[n]
    {
        return Err("invalid_knots");
    }
    // Curvo #104 and #122. Only compare clamped spans and avoid discontinuity_iter.
    if k[0] != k[degree] || k[n] != k[n + degree] {
        return Err("unclamped");
    }
    if k[1..k.len() - 1]
        .windows(degree + 1)
        .any(|w| w[0] == w[degree])
    {
        return Err("discontinuous");
    }
    if !sp.weights.is_empty() && sp.weights.len() != n {
        return Err("invalid_weights");
    }
    let mut pts = Vec::with_capacity(n);
    for (i, p) in sp.control_points.iter().enumerate() {
        let w = sp.weights.get(i).copied().unwrap_or(1.);
        let q = Point3::new(p.x * w, p.y * w, w);
        if w <= 0. || !q.coords.iter().all(|x| x.is_finite()) {
            return Err("invalid_control");
        }
        pts.push(q);
    }
    NurbsCurve2D::try_new(degree, pts, k.clone()).map_err(|_| "constructor")
}

#[derive(Default)]
struct Comparison {
    samples: usize,
    projected: usize,
    max_direct: f64,
    max_projected: f64,
    length: f64,
}

fn compare(sp: &Spline) -> Result<Comparison, &'static str> {
    let curve = candidate(sp)?;
    let trace = trace_spline(sp, |p| p)?;
    let [part] = trace.parts.as_slice() else {
        return Err("split");
    };
    let map = &part.parameters;
    let mut stats = Comparison {
        samples: part.points.len(),
        length: part.length_xy,
        ..Default::default()
    };
    if stats.samples < 2 || map.projected.len() + 1 != stats.samples {
        return Err("missing_samples");
    }
    for (i, p) in part.points.iter().enumerate() {
        let t = if i == 0 {
            curve.knots_domain().0
        } else {
            map.interval(i - 1, [0., 1.])
                .ok_or("missing_interval")?
                .parameters[1]
        };
        let q = curve.point_at(t);
        let d = (q.x - p.x).hypot(q.y - p.y);
        if !d.is_finite() {
            return Err("nonfinite");
        }
        // Interval.projected also includes the previous point. Here only
        // the provenance of the current endpoint matters.
        if i > 0 && map.projected[i - 1] {
            stats.projected += 1;
            stats.max_projected = stats.max_projected.max(d);
        } else {
            stats.max_direct = stats.max_direct.max(d);
        }
    }
    Ok(stats)
}

fn main() -> Result<(), String> {
    let path = std::env::args_os().nth(1).ok_or("expected DWG or DXF")?;
    let (doc, _) = load_cad_doc(Path::new(&path))?;
    let mut skipped = BTreeMap::new();
    let (mut total, mut checked, mut samples, mut weighted) = (0, 0, 0, 0);
    let mut max_distance = 0f64;
    let (mut projected, mut max_direct, mut max_projected) = (0usize, 0f64, 0f64);
    let mut max_relative = 0f64;
    let mut worst = None;
    for e in doc.entities() {
        let EntityType::Spline(s) = e else { continue };
        total += 1;
        match compare(s) {
            Err(reason) => *skipped.entry(reason).or_insert(0usize) += 1,
            Ok(stats) => {
                let d = stats.max_direct.max(stats.max_projected);
                projected += stats.projected;
                max_direct = max_direct.max(stats.max_direct);
                max_projected = max_projected.max(stats.max_projected);
                checked += 1;
                samples += stats.samples;
                weighted += usize::from(s.weights.iter().any(|&w| w != 1.));
                if d > max_distance {
                    max_distance = d;
                    worst = Some(format!("{:X}", e.common().handle.value()));
                }
                if stats.length > 0. {
                    max_relative = max_relative.max(d / stats.length);
                }
            }
        }
    }
    println!(
        "{}",
        json!({"definitions":total,"checked":checked,"weighted":weighted,
        "samples":samples,"skipped":skipped,"max_xy_distance":max_distance,
        "projected_samples":projected,"max_direct":max_direct,"max_projected":max_projected,
        "max_distance_over_length":max_relative,"worst_handle":worst})
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use acadrust::types::Vector3;
    use nalgebra::{Point2, Vector2};
    #[test]
    fn official_intersection_and_repeatable_tessellation() {
        // Headless version of Curvo's examples/intersect_curves.rs, see #105.
        let data = [
            (-1., -1.),
            (1., -1.),
            (1., 0.),
            (-1., 0.),
            (-1., 1.),
            (1., 1.),
        ];
        let points = data.map(|(x, y)| Point2::new(x, y)).to_vec();
        let curve = NurbsCurve2D::<f64>::interpolate(&points, 3).unwrap();
        let circle =
            NurbsCurve2D::try_circle(&Point2::origin(), &Vector2::x(), &Vector2::y(), 1.).unwrap();
        let hits = curve.find_intersection(&circle, None).unwrap();
        assert!(!hits.is_empty());
        for hit in hits {
            assert!((hit.a().0 - hit.b().0).norm() < 1e-5);
        }
        let pts = curve.tessellate(Some(1e-5));
        assert_eq!(pts, curve.tessellate(Some(1e-5)));
    }
    #[test]
    fn weighted_quarter_and_unclamped_knots() {
        let mut s = Spline::from_control_points(
            2,
            vec![
                Vector3::new(1., 0., 0.),
                Vector3::new(1., 1., 0.),
                Vector3::new(0., 1., 0.),
            ],
        );
        s.weights = vec![1., 0.5f64.sqrt(), 1.];
        let stats = compare(&s).unwrap();
        assert!(stats.samples > 2 && stats.max_direct.max(stats.max_projected) < 1e-12);
        s.knots = vec![0., 1., 2., 3., 4., 5.];
        assert!(matches!(compare(&s), Err("unclamped")));
    }
}
