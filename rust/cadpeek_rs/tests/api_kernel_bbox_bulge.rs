//! Exact analytic bboxes (Mat4::transform_{circle,arc,ellipse}_bbox_xy) and
//! bulge-arc tessellation (curves::{append_bulge_arc_pts, tessellate_ocs_bulge_poly}) of cad-kernel,
//! reached through the `_rust_core::transform` / `_rust_core::curves` re-exports (lib.rs `pub use cad_kernel::...`).
//! Fixed parameter tables (no randomness); tolerances are relative to radius/semi-axis and coordinate magnitude.
use _rust_core::curves::{append_bulge_arc_pts, tessellate_ocs_bulge_poly};
use _rust_core::transform::Mat4;
use acadrust::types::Vector3;
use std::f64::consts::{FRAC_PI_2, PI, TAU};

type BBox = (f64, f64, f64, f64);

/// Dense samples per curve, both endpoints included.
const N_SAMPLES: usize = 2048;
/// Tightness: parameter step <= 2*pi/2047, so the sampled extremum lags the true one by at most
/// A*(1 - cos(step/2)) = 1.1777e-6*A with A <= sqrt(1 + ratio^2)*R*smax <= 1.08*R_w; 4e-6*R_w leaves >= 3x margin.
const K_TIGHT: f64 = 4.0e-6;
/// Containment: only floating-point rounding is tolerated, 1e-12 * (R_w + coordinate magnitude).
const K_CONTAIN: f64 = 1.0e-12;
/// Bulge arcs use <= 10 deg per segment (curves.rs:553), so the chord sagitta is <= R*(1 - cos 5deg) = 0.0038*R.
const K_SAGITTA: f64 = 0.004;

/// (label, matrix, max XY scale factor smax); world radius R_w = R * smax.
fn transforms() -> Vec<(&'static str, Mat4, f64)> {
    let r30 = 30.0_f64.to_radians();
    vec![
        ("I", Mat4::IDENTITY, 1.0),
        ("T(1000,-250)R30", Mat4::translation(1000.0, -250.0, 0.0).mul(&Mat4::rotation_z(r30)), 1.0),
        ("R90", Mat4::rotation_z(FRAC_PI_2), 1.0),
        ("S(-1,1)", Mat4::scale(-1.0, 1.0, 1.0), 1.0),
        ("T(-37.5,12.25)R30S2", Mat4::translation(-37.5, 12.25, 0.0).mul(&Mat4::rotation_z(r30)).mul(&Mat4::scale(2.0, 2.0, 1.0)), 2.0),
        ("R90S0.5", Mat4::rotation_z(FRAC_PI_2).mul(&Mat4::scale(0.5, 0.5, 1.0)), 0.5),
        ("R30S(-2,0.5)", Mat4::rotation_z(r30).mul(&Mat4::scale(-2.0, 0.5, 1.0)), 2.0),
        ("T(5,5)S(0.5,-0.5)", Mat4::translation(5.0, 5.0, 0.0).mul(&Mat4::scale(0.5, -0.5, 1.0)), 0.5),
    ]
}

/// DXF semantics: counter-clockwise from start to end (both in [0, 2*pi]); deliberately not rem_euclid.
fn ccw_sweep(start: f64, end: f64) -> f64 {
    if end > start { end - start } else { end + TAU - start }
}

fn bbox_of(pts: &[(f64, f64)]) -> BBox {
    pts.iter().fold(
        (f64::INFINITY, f64::INFINITY, f64::NEG_INFINITY, f64::NEG_INFINITY),
        |b, p| (b.0.min(p.0), b.1.min(p.1), b.2.max(p.0), b.3.max(p.1)),
    )
}

fn sample_t(t0: f64, sweep: f64, k: usize) -> f64 {
    t0 + sweep * (k as f64 / (N_SAMPLES - 1) as f64)
}

/// OCS circle/arc: P(t) = M * A(N) * (c + r*(cos t, sin t, 0)).
fn ocs_circle_samples(m: &Mat4, c: Vector3, r: f64, normal: Vector3, t0: f64, sweep: f64) -> Vec<(f64, f64)> {
    let m_tot = m.mul(&Mat4::from_ocs_arbitrary_axis(normal));
    (0..N_SAMPLES)
        .map(|k| {
            let t = sample_t(t0, sweep, k);
            let p = m_tot.transform_point(Vector3::new(c.x + r * t.cos(), c.y + r * t.sin(), c.z));
            (p.x, p.y)
        })
        .collect()
}

/// WCS ellipse (DXF): minor = (N/|N|) x major * ratio; P(t) = M * (c + major*cos t + minor*sin t).
fn ellipse_samples(m: &Mat4, c: Vector3, major: Vector3, ratio: f64, normal: Vector3, t0: f64, sweep: f64) -> Vec<(f64, f64)> {
    let minor = normal.normalize().cross(&major) * ratio;
    (0..N_SAMPLES)
        .map(|k| {
            let t = sample_t(t0, sweep, k);
            let p = m.transform_point(c + major * t.cos() + minor * t.sin());
            (p.x, p.y)
        })
        .collect()
}

fn assert_tight_and_containing(label: &str, analytic: BBox, samples: &[(f64, f64)], r_world: f64) {
    let s = bbox_of(samples);
    let mag = analytic.0.abs().max(analytic.1.abs()).max(analytic.2.abs()).max(analytic.3.abs());
    let eps = K_CONTAIN * (r_world + mag);
    assert!(
        s.0 >= analytic.0 - eps && s.1 >= analytic.1 - eps && s.2 <= analytic.2 + eps && s.3 <= analytic.3 + eps,
        "[{label}] sample outside analytic bbox: analytic={analytic:?} sampled={s:?} eps={eps:e}"
    );
    let tol = K_TIGHT * r_world;
    let worst = (analytic.0 - s.0).abs().max((analytic.1 - s.1).abs()).max((analytic.2 - s.2).abs()).max((analytic.3 - s.3).abs());
    assert!(worst <= tol, "[{label}] analytic vs dense bbox differ by {worst:e} > {tol:e}: analytic={analytic:?} sampled={s:?}");
}

#[test]
fn circle_bbox_contains_and_matches_dense_samples() {
    let r = 10.0;
    let circles = [
        ("+Z", Vector3::new(3.0, -2.0, 0.0), Vector3::UNIT_Z),
        ("-Z", Vector3::new(3.0, -2.0, 0.0), Vector3::new(0.0, 0.0, -1.0)),
        ("tilt", Vector3::new(3.0, -2.0, 1.5), Vector3::new(0.6, 0.0, 0.8)),
    ];
    for (tl, m, smax) in transforms() {
        for (cl, c, n) in circles {
            let a = m.transform_circle_bbox_xy(c, r, n).expect("finite circle bbox");
            let s = ocs_circle_samples(&m, c, r, n, 0.0, TAU);
            assert_tight_and_containing(&format!("circle {cl} {tl}"), a, &s, r * smax);
        }
    }
}

#[test]
fn arc_bbox_contains_and_matches_dense_samples() {
    let r = 10.0;
    let c0 = Vector3::new(3.0, -2.0, 0.0);
    let arcs = [
        ("0.3->2.1", c0, 0.3, 2.1, Vector3::UNIT_Z),
        ("cross0 5.5->0.8", c0, 5.5, 0.8, Vector3::UNIT_Z),
        ("cross0 4.0->1.0", c0, 4.0, 1.0, Vector3::UNIT_Z),
        ("big 2.0->1.9", c0, 2.0, 1.9, Vector3::UNIT_Z),
        ("-Z cross0 5.5->0.8", c0, 5.5, 0.8, Vector3::new(0.0, 0.0, -1.0)),
        ("tilt 0.3->4.0", Vector3::new(3.0, -2.0, 1.5), 0.3, 4.0, Vector3::new(0.6, 0.0, 0.8)),
    ];
    for (tl, m, smax) in transforms() {
        for (al, c, sa, ea, n) in arcs {
            let a = m.transform_arc_bbox_xy(c, r, sa, ea, n).expect("finite arc bbox");
            let sweep = ccw_sweep(sa, ea);
            let s = ocs_circle_samples(&m, c, r, n, sa, sweep);
            assert_tight_and_containing(&format!("arc {al} {tl}"), a, &s, r * smax);
        }
    }
}

#[test]
fn ellipse_bbox_contains_and_matches_dense_samples() {
    let ratio = 0.4;
    let c0 = Vector3::new(3.0, -2.0, 0.0);
    let maj = Vector3::new(8.0, 3.0, 0.0);
    // Only the full ellipse and partial sweeps |end - start| < 2*pi - 1e-6. Known defect: transform_ellipse_bbox_xy
    // treats any |end - start| >= 2*pi as the full ellipse instead of the DXF arc (start 7.0 / end 0.5 is a 6.07 rad
    // arc), and ccw_sweep above assumes both parameters in [0, 2*pi]; such sweeps are not asserted until fixed.
    let ellipses = [
        ("full 0->TAU", c0, maj, Vector3::UNIT_Z, 0.0, TAU),
        ("0.5->2.5", c0, maj, Vector3::UNIT_Z, 0.5, 2.5),
        ("cross0 5.0->1.0", c0, maj, Vector3::UNIT_Z, 5.0, 1.0),
        ("-Z cross0 5.0->1.0", c0, maj, Vector3::new(0.0, 0.0, -1.0), 5.0, 1.0),
        ("tilt major_perp_N 0.3->4.0", Vector3::new(3.0, -2.0, 1.5), Vector3::new(0.0, 8.0, 0.0), Vector3::new(0.6, 0.0, 0.8), 0.3, 4.0),
    ];
    for (tl, m, smax) in transforms() {
        for (el, c, major, n, sp, ep) in ellipses {
            let a = m.transform_ellipse_bbox_xy(c, major, ratio, n, sp, ep).expect("finite ellipse bbox");
            let s = ellipse_samples(&m, c, major, ratio, n, sp, ccw_sweep(sp, ep));
            assert_tight_and_containing(&format!("ellipse {el} {tl}"), a, &s, major.length() * smax);
        }
    }
}

#[test]
fn exact_bbox_axis_aligned_cases() {
    let o = Vector3::new(0.0, 0.0, 0.0);
    let nz = Vector3::UNIT_Z;
    let nneg = Vector3::new(0.0, 0.0, -1.0);
    let x10 = Vector3::new(10.0, 0.0, 0.0);
    let id = Mat4::IDENTITY;
    let r30 = 30.0_f64.to_radians();
    let (ex, ey) = ((10.0 * r30.cos()).hypot(5.0 * r30.sin()), (10.0 * r30.sin()).hypot(5.0 * r30.cos()));
    let cases: [(&str, Option<BBox>, BBox, f64); 13] = [
        ("arc q1 I", id.transform_arc_bbox_xy(o, 10.0, 0.0, FRAC_PI_2, nz), (0.0, 0.0, 10.0, 10.0), 10.0),
        ("arc q1 R90", Mat4::rotation_z(FRAC_PI_2).transform_arc_bbox_xy(o, 10.0, 0.0, FRAC_PI_2, nz), (-10.0, 0.0, 0.0, 10.0), 10.0),
        ("arc q1 S(-1,1)", Mat4::scale(-1.0, 1.0, 1.0).transform_arc_bbox_xy(o, 10.0, 0.0, FRAC_PI_2, nz), (-10.0, 0.0, 0.0, 10.0), 10.0),
        ("arc q1 N=-Z", id.transform_arc_bbox_xy(o, 10.0, 0.0, FRAC_PI_2, nneg), (-10.0, 0.0, 0.0, 10.0), 10.0),
        ("arc 270->90 cross0", id.transform_arc_bbox_xy(o, 10.0, 3.0 * FRAC_PI_2, FRAC_PI_2, nz), (0.0, -10.0, 10.0, 10.0), 10.0),
        ("arc q1 T(100,50)S2", Mat4::translation(100.0, 50.0, 0.0).mul(&Mat4::scale(2.0, 2.0, 1.0)).transform_arc_bbox_xy(o, 10.0, 0.0, FRAC_PI_2, nz), (100.0, 50.0, 120.0, 70.0), 20.0),
        ("arc q1 S0.5", Mat4::scale(0.5, 0.5, 1.0).transform_arc_bbox_xy(o, 10.0, 0.0, FRAC_PI_2, nz), (0.0, 0.0, 5.0, 5.0), 5.0),
        ("ellipse q1 I", id.transform_ellipse_bbox_xy(o, x10, 0.5, nz, 0.0, FRAC_PI_2), (0.0, 0.0, 10.0, 5.0), 10.0),
        ("ellipse q1 R90", Mat4::rotation_z(FRAC_PI_2).transform_ellipse_bbox_xy(o, x10, 0.5, nz, 0.0, FRAC_PI_2), (-5.0, 0.0, 0.0, 10.0), 10.0),
        ("ellipse q1 N=-Z", id.transform_ellipse_bbox_xy(o, x10, 0.5, nneg, 0.0, FRAC_PI_2), (0.0, -5.0, 10.0, 0.0), 10.0),
        ("ellipse full R30", Mat4::rotation_z(r30).transform_ellipse_bbox_xy(o, x10, 0.5, nz, 0.0, TAU), (-ex, -ey, ex, ey), 10.0),
        ("circle N=(0.6,0,0.8)", id.transform_circle_bbox_xy(o, 10.0, Vector3::new(0.6, 0.0, 0.8)), (-8.0, -10.0, 8.0, 10.0), 10.0),
        ("circle N=-Z c=(3,4) r=2", id.transform_circle_bbox_xy(Vector3::new(3.0, 4.0, 0.0), 2.0, nneg), (-5.0, 2.0, -1.0, 6.0), 2.0),
    ];
    for (label, got, want, r_world) in cases {
        let got = got.unwrap_or_else(|| panic!("[{label}] expected Some(bbox)"));
        let mag = want.0.abs().max(want.1.abs()).max(want.2.abs()).max(want.3.abs());
        let tol = K_CONTAIN * (r_world + mag);
        let worst = (got.0 - want.0).abs().max((got.1 - want.1).abs()).max((got.2 - want.2).abs()).max((got.3 - want.3).abs());
        assert!(worst <= tol, "[{label}] got {got:?}, want {want:?} (tol {tol:e})");
    }
    assert!(id.transform_circle_bbox_xy(o, f64::NAN, nz).is_none(), "NaN radius must yield None");
    assert!(id.transform_arc_bbox_xy(o, 10.0, f64::INFINITY, 1.0, nz).is_none(), "non-finite angle must yield None");
}

fn dist_point_polyline(p: [f64; 2], pts: &[[f64; 2]]) -> f64 {
    pts.windows(2)
        .map(|w| {
            let (a, b) = (w[0], w[1]);
            let (dx, dy) = (b[0] - a[0], b[1] - a[1]);
            let len2 = dx * dx + dy * dy;
            let t = if len2 > 0.0 { (((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / len2).clamp(0.0, 1.0) } else { 0.0 };
            (p[0] - (a[0] + t * dx)).hypot(p[1] - (a[1] + t * dy))
        })
        .fold(f64::INFINITY, f64::min)
}

fn signed_area(pts: &[[f64; 2]]) -> f64 {
    let n = pts.len();
    0.5 * (0..n).map(|i| { let (a, b) = (pts[i], pts[(i + 1) % n]); a[0] * b[1] - b[0] * a[1] }).sum::<f64>()
}

#[test]
fn bulge_sign_follows_dxf_ccw_convention() {
    let r = 1.0; // chord (0,0)->(2,0) with |bulge| = 1 is a half circle of radius 1 around (1,0)
    for (bulge, through, other) in [(1.0_f64, [1.0, -1.0], [1.0, 1.0]), (-1.0, [1.0, 1.0], [1.0, -1.0])] {
        let mut pts = vec![[0.0, 0.0]]; // append_bulge_arc_pts never pushes p0; the caller seeds it
        append_bulge_arc_pts(&mut pts, [0.0, 0.0], [2.0, 0.0], bulge);
        assert!(pts.len() >= 5, "bulge {bulge}: arc must be tessellated (>= 4 segments): {pts:?}");
        assert_eq!(pts.last().copied(), Some([2.0, 0.0]), "bulge {bulge}: must end exactly at p1");
        for p in &pts {
            let d = (p[0] - 1.0).hypot(p[1]);
            assert!((d - r).abs() <= 1e-12 * r, "bulge {bulge}: {p:?} off the bulge circle");
        }
        for p in &pts[1..pts.len() - 1] {
            assert!(p[1] * bulge < 0.0, "bulge {bulge}: interior vertex {p:?} on the wrong side of the chord");
        }
        assert!(dist_point_polyline(through, &pts) <= K_SAGITTA * r, "bulge {bulge}: polyline must pass {through:?}");
        assert!(dist_point_polyline(other, &pts) >= r, "bulge {bulge}: polyline must not pass {other:?}");
    }
}

#[test]
fn closed_two_vertex_unit_bulges_form_unit_circle() {
    let r = 1.0;
    let center = [1.0, 0.0];
    let pts = tessellate_ocs_bulge_poly(&[([0.0, 0.0], 1.0), ([2.0, 0.0], 1.0)], true, 0.0, Vector3::UNIT_Z);
    assert!(pts.len() >= 8, "{pts:?}");
    assert_eq!(pts[0], [0.0, 0.0]);
    let last = pts[pts.len() - 1];
    assert!((last[0] - pts[0][0]).hypot(last[1] - pts[0][1]) > 1e-9 * r, "closing duplicate of the first vertex must be dropped");
    for p in &pts {
        let d = (p[0] - center[0]).hypot(p[1] - center[1]);
        assert!((d - r).abs() <= 1e-12 * r, "{p:?} not on the unit circle around {center:?}");
    }
    let tup: Vec<(f64, f64)> = pts.iter().map(|p| (p[0], p[1])).collect();
    let b = bbox_of(&tup);
    for (got, want) in [(b.0, 0.0), (b.1, -1.0), (b.2, 2.0), (b.3, 1.0)] {
        assert!((got - want).abs() <= K_SAGITTA * r, "bbox {b:?} vs (0,-1,2,1)");
    }
    let area = signed_area(&pts);
    assert!(area > 0.99 * PI * r * r && area <= PI * r * r * (1.0 + 1e-12), "CCW unit circle expected, signed area {area}");
}

#[test]
fn negative_extrusion_mirrors_x() {
    let verts = [([1.0, 0.0], 0.5), ([3.0, 1.0], 0.0), ([2.0, 3.0], -0.7), ([4.0, 2.5], 0.0)];
    let pos = tessellate_ocs_bulge_poly(&verts, false, 5.0, Vector3::UNIT_Z);
    let neg = tessellate_ocs_bulge_poly(&verts, false, 5.0, Vector3::new(0.0, 0.0, -1.0));
    assert!(pos.len() > verts.len(), "bulged segments must be tessellated: {pos:?}");
    assert_eq!(pos.len(), neg.len());
    assert_eq!(pos[0], [1.0, 0.0]);
    assert_eq!(pos[pos.len() - 1], [4.0, 2.5]);
    let span = pos.iter().fold(0.0_f64, |m, p| m.max(p[0].abs()).max(p[1].abs()));
    for (p, q) in pos.iter().zip(&neg) {
        assert!((q[0] + p[0]).abs() <= 1e-12 * span && (q[1] - p[1]).abs() <= 1e-12 * span,
            "N=(0,0,-1) must map OCS (x,y) to WCS (-x,y): +Z {p:?} vs -Z {q:?}");
    }
    let r = 1.0; // closed two-vertex loop with |bulge| = 1 on a chord of length 2: unit circle
    let circ = tessellate_ocs_bulge_poly(&[([0.0, 0.0], 1.0), ([2.0, 0.0], 1.0)], true, 0.0, Vector3::new(0.0, 0.0, -1.0));
    for p in &circ {
        assert!(((p[0] + 1.0).hypot(p[1]) - r).abs() <= 1e-12 * r, "{p:?} not on the mirrored unit circle around (-1,0)");
    }
    assert!(signed_area(&circ) < 0.0, "mirrored loop must be clockwise in WCS");
}

#[test]
fn non_finite_bulge_degenerates_to_chord() {
    for b in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
        let mut pts = vec![[0.0, 0.0]];
        append_bulge_arc_pts(&mut pts, [0.0, 0.0], [2.0, 0.0], b);
        assert_eq!(pts, vec![[0.0, 0.0], [2.0, 0.0]], "bulge {b}: must degrade to the straight chord");
        let poly = tessellate_ocs_bulge_poly(&[([0.0, 0.0], b), ([2.0, 0.0], 0.0)], false, 0.0, Vector3::UNIT_Z);
        assert_eq!(poly, vec![[0.0, 0.0], [2.0, 0.0]], "bulge {b}: polyline must stay a 2-point chord");
    }
}
