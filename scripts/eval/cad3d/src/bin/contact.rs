//! Compare a LINE and a trimmed conic from the same insertion before/after placement.
//! Also accepts mixed_native_depth --export-sources and its report via --native.
use acadrust::types::Vector3 as V;
use cad_kernel::transform::{Mat4, PlacedConic};
use curvo::prelude::{CurveIntersectionSolverOptions, HasIntersection, Intersects, NurbsCurve3D};
use nalgebra::{Point3, Vector3};
use parry3d_f64::{math::Vector, query::PointQuery, shape::Segment};
use serde_json::{json, Value};
use std::{
    collections::{HashMap, HashSet},
    fs::File,
    io::{BufRead, BufReader},
};
type Check<T> = Result<T, Box<dyn std::error::Error>>;
type P = Point3<f64>;
type Curve = NurbsCurve3D<f64>;

fn vec3([x, y, z]: [f64; 3]) -> V {
    V::new(x, y, z)
}
fn point(p: V) -> P {
    P::new(p.x, p.y, p.z)
}
fn conic(g: &Value, m: Mat4) -> Check<PlacedConic> {
    let vector = |k: &str| serde_json::from_value(g[k].clone()).map(vec3);
    let c = vector("center")?;
    let n = vector("normal")?;
    match g["kind"].as_str() {
        Some("circular") => {
            let [a, b] = serde_json::from_value(g["angles"].clone())?;
            m.place_circle(c, g["radius"].as_f64().ok_or("radius")?, n, a, b)
        }
        Some("ellipse") => {
            let [a, b] = serde_json::from_value(g["parameters"].clone())?;
            m.place_ellipse_axes(
                c,
                vector("major")?,
                g["ratio"].as_f64().ok_or("ratio")?,
                n,
                a,
                b,
            )
        }
        _ => None,
    }
    .ok_or("invalid conic".into())
}

// Transform a unit circle's homogeneous controls so nonuniform scales and shears survive.
fn nurbs(c: &PlacedConic) -> Check<Curve> {
    let mut arc = Curve::try_arc(
        &P::origin(),
        &Vector3::x(),
        &Vector3::y(),
        1.,
        c.start,
        c.start + c.sweep,
    )?;
    for p in arc.control_points_iter_mut() {
        let v = c.u * p.x + c.v * p.y;
        p.x = v.x;
        p.y = v.y;
        p.z = v.z;
    }
    Ok(arc)
}

fn measure(ends: [V; 2], c: PlacedConic, eps: f64, native: bool) -> Check<Value> {
    let cp = [c.point(c.start), c.point(c.start + c.sweep)];
    let (d, i, j) = (0..2)
        .flat_map(|i| (0..2).map(move |j| ((ends[i] - cp[j]).length(), i, j)))
        .min_by(|a, b| a.0.total_cmp(&b.0))
        .unwrap();
    // Work around the conic center. Compare native and NURBS evaluations separately.
    let pts = ends.map(|v| point(v - c.center));
    let curve = nurbs(&c)?;
    let line = Curve::polyline(&pts, true);
    let t = [c.start, c.start + c.sweep][j];
    let q = curve.point_at(t);
    let parry = |p: P| Vector::new(p.x, p.y, p.z);
    let seg = Segment::new(parry(pts[0]), parry(pts[1]));
    let proj = seg.project_local_point(parry(q), false).point;
    let gap = proj.distance(parry(q));
    let closest = curve.find_closest_parameter(&pts[i]);
    let u = closest
        .as_ref()
        .ok()
        .copied()
        .filter(|v| (c.start..=c.start + c.sweep).contains(v));
    let reverse = u
        .map(|v| (curve.point_at(v) - pts[i]).norm())
        .filter(|v| v.is_finite());
    // Curvo scales its relative distance internally. Keep the old mode reproducible.
    let options = CurveIntersectionSolverOptions::default()
        .with_minimum_distance(if native { 1e-10 } else { eps })
        .with_step_size_tolerance(1e-13)
        .with_cost_tolerance(1e-25);
    let hits = curve.find_intersection(&line, Some(options))?;
    let mut evidence = vec![];
    for hit in hits {
        let (a, b) = (hit.a().1, hit.b().1);
        let r = (curve.point_at(a) - line.point_at(b)).norm();
        if !r.is_finite() || !(c.start..=c.start + c.sweep).contains(&a) || !(0.0..=1.).contains(&b)
        {
            return Err("invalid hit".into());
        }
        let mut hit = json!({"nurbs_t":a,"line_t":b,"residual":r});
        if native {
            hit["line_endpoint_delta"] = json!((line.point_at(b) - pts[i]).norm());
            hit["conic_endpoint_delta"] = json!((curve.point_at(a) - q).norm());
        }
        evidence.push(hit);
    }
    let eval = (q - point(cp[j] - c.center)).norm();
    let residual = (q - pts[i]).norm();
    if ![d, eval, residual, gap].iter().all(|x| x.is_finite()) || eval > eps {
        return Err("unverified conic evaluation".into());
    }
    Ok(
        json!({"endpoint_gap":d,"line_end":i,"conic_end":j,"angle":t,"evaluation_delta":eval,
      "curvo_endpoint_gap":residual,"parry_point_to_segment":gap,"curvo_point_to_arc":reverse,
      "closest_nurbs_t":u,"closest_error":closest.err().map(|e|e.to_string()),"hits":evidence,"witness_within_epsilon":
       d.min(residual).min(gap)<=eps||reverse.is_some_and(|v|v<=eps)||evidence.iter().any(|v|v["residual"].as_f64().unwrap()<=eps)}),
    )
}

// A ball with this radius maps inside the world tolerance in every direction.
// Failure of this sufficient test leaves the pair for review.
fn local_tolerance(m: Mat4, eps: f64) -> Check<f64> {
    if !m.0.iter().all(|v| v.is_finite())
        || m.0[12..] != [0., 0., 0., 1.]
        || !eps.is_finite()
        || eps <= 0.
    {
        return Err("invalid affine frame or tolerance".into());
    }
    let matrix = nalgebra::Matrix4::from_row_slice(&m.0);
    let linear = matrix.fixed_view::<3, 3>(0, 0);
    if linear.is_orthogonal(32. * f64::EPSILON) {
        return Ok(eps);
    }
    let s = linear.singular_values();
    let local = eps / s.max();
    if !s.iter().all(|v| v.is_finite())
        || s.min() <= 32. * f64::EPSILON * s.max()
        || !local.is_finite()
        || local <= 0.
    {
        return Err("unresolved affine tolerance".into());
    }
    Ok(local)
}

fn endpoint_agreement(r: &Value, eps: f64) -> Check<bool> {
    let [w] = r["endpoints"]
        .as_array()
        .ok_or("missing endpoints")?
        .as_slice()
    else {
        return Ok(false);
    };
    let local = r["local_tolerance"].as_f64().unwrap_or(eps);
    Ok(w["gap"]
        .as_f64()
        .is_some_and(|v| (0.0..=local).contains(&v))
        && ["local", "world"].iter().all(|&k| {
            let m = &r[k];
            let limit = if k == "local" { local } else { eps };
            let within = |n: &Value| n.as_f64().is_some_and(|v| (0.0..=limit).contains(&v));
            m["line_end"] == w["line_end"]
                && m["conic_end"] == w["conic_end"]
                && [
                    "endpoint_gap",
                    "curvo_endpoint_gap",
                    "parry_point_to_segment",
                    "curvo_point_to_arc",
                ]
                .iter()
                .all(|&field| within(&m[field]))
                && m["hits"].as_array().is_some_and(|hits| {
                    hits.len() == 1
                        && ["residual", "line_endpoint_delta", "conic_endpoint_delta"]
                            .iter()
                            .all(|&field| within(&hits[0][field]))
                })
        }))
}

fn records(path: &str) -> Check<impl Iterator<Item = Check<Value>>> {
    Ok(BufReader::new(File::open(path)?)
        .lines()
        .map(|s| Ok(serde_json::from_str(&s?)?)))
}
fn main() -> Check<()> {
    let mut args: Vec<_> = std::env::args().collect();
    let native = args.get(1).is_some_and(|arg| arg == "--native");
    if native {
        args.remove(1);
    }
    if args.len() != 4 {
        return Err("expected [--native] sources.jsonl depth.jsonl drawing.dwg".into());
    }
    let mut pairs = vec![];
    let mut wanted = HashSet::new();
    let mut seen = HashSet::new();
    use sha2::{Digest, Sha256};
    let mut digest = Sha256::new();
    std::io::copy(&mut File::open(&args[3])?, &mut digest)?;
    let sha = format!("{:x}", digest.finalize());
    for r in records(&args[2])? {
        let r = r?;
        if r["sha256"] != sha {
            return Err("mixed drawing".into());
        }
        let state = &r[if native { "state" } else { "status" }];
        let ids: [usize; 2] = serde_json::from_value(r["rows"].clone())?;
        let mut key = ids;
        key.sort_unstable();
        if ids[0] == ids[1] || !seen.insert((r["index"].as_u64().ok_or("index")?, key)) {
            return Err("self or duplicate pair".into());
        }
        if state == "separated" {
            if native && r["endpoints"].as_array().is_none_or(|e| !e.is_empty()) {
                return Err("unverified separation".into());
            }
            continue;
        }
        if !matches!(
            (native, state.as_str()),
            (true, Some("candidate" | "unresolved" | "nonrigid"))
                | (false, Some("near_endpoint" | "review"))
        ) {
            return Err("unexpected status".into());
        }
        wanted.extend(ids);
        pairs.push((ids, r));
    }
    if pairs.is_empty() {
        return Err("empty selection".into());
    }
    let mut scene = HashMap::new();
    for s in records(&args[1])? {
        let s = s?;
        let i = s["row"].as_u64().ok_or("missing row")? as usize;
        if wanted.contains(&i) && scene.insert(i, s).is_some() {
            return Err("duplicate row".into());
        }
    }
    if scene.len() != wanted.len() {
        return Err("missing scene rows".into());
    }
    for (ids, mut r) in pairs {
        let mut pair = ids.map(|i| &scene[&i]);
        let instances = &r[if native { "sources" } else { "instances" }];
        for (i, s) in pair.iter().enumerate() {
            let identity = if native {
                json!([s["document"], s["path"], s["handle"]])
            } else {
                let e = &s["item"];
                json!([
                    e["source_document_id"],
                    e["insert_handle_path"],
                    e["handle_hex"]
                ])
            };
            if identity != instances[i]
                || !identity[0].is_u64()
                || !identity[1].is_array()
                || !identity[2].is_string()
            {
                return Err("source mismatch".into());
            }
        }
        if pair[1]["spatial"]["geometry"]["kind"] == "line" {
            pair.swap(0, 1)
        }
        let [a, b] = pair.map(|s| &s["spatial"]);
        if a["geometry"]["kind"] != "line"
            || (native
                && (b["geometry"]["kind"] != "circular"
                    || pair[0]["type"] != "LINE"
                    || pair[1]["type"] != "ARC"))
        {
            return Err("wrong geometry types".into());
        }
        if a["placement"] != b["placement"]
            || instances[0][1] != instances[1][1]
            || instances[0][0] != instances[1][0]
        {
            return Err("different frames".into());
        }
        let m = serde_json::from_value::<Option<[f64; 16]>>(a["placement"].clone())?
            .map(Mat4)
            .unwrap_or_default();
        let ends =
            serde_json::from_value::<[[f64; 3]; 2]>(a["geometry"]["ends"].clone())?.map(vec3);
        let eps = r[if native { "tol" } else { "epsilon" }]
            .as_f64()
            .filter(|v| *v > 0.)
            .ok_or("epsilon")?;
        let local = local_tolerance(m, eps)?;
        if local != eps {
            r["local_tolerance"] = json!(local);
        }
        r["local"] = measure(ends, conic(&b["geometry"], Mat4::IDENTITY)?, local, native)?;
        r["world"] = measure(
            ends.map(|p| m.transform_point(p)),
            conic(&b["geometry"], m)?,
            eps,
            native,
        )?;
        if native {
            r["endpoint_agreement"] =
                json!(r["state"] != "nonrigid" && endpoint_agreement(&r, eps)?);
        } else if r["endpoint_gap"] != r["world"]["endpoint_gap"]
            && (r["endpoint_gap"].as_f64().ok_or("gap")?
                - r["world"]["endpoint_gap"].as_f64().unwrap())
            .abs()
                > eps * f64::EPSILON * 8.
        {
            return Err("stale depth record".into());
        }
        r["decision"] = if native {
            json!(if r["endpoint_agreement"] == true {
                "within_tolerance"
            } else {
                "review"
            })
        } else {
            json!(if ["local", "world"].iter().all(|&k| {
                let limit = if k == "local" { local } else { eps };
                r[k]["parry_point_to_segment"]
                    .as_f64()
                    .is_some_and(|d| d <= limit)
                    && r[k]["hits"].as_array().is_some_and(|hits| {
                        hits.iter()
                            .any(|v| v["residual"].as_f64().is_some_and(|d| d <= limit))
                    })
            }) {
                "within_tolerance"
            } else {
                "review"
            })
        };
        println!("{r}");
    }
    Ok(())
}

#[test]
fn affine_crossings_recover_both_native_roots_and_spatial_gaps() {
    let shear = Mat4([
        1., 0.5, 0., 10., 0., 1., 0., -4., 0., 0., 1., 3., 0., 0., 0., 1.,
    ]);
    let scale = Mat4::scale(-2., 3., 4.);
    let eps = 1e-8;
    assert_eq!(local_tolerance(scale, eps).unwrap(), eps / 4.);
    assert!(local_tolerance(Mat4::scale(1., 0., 1.), eps).is_err());
    assert!(local_tolerance(Mat4::scale(1., 1., f64::NAN), eps).is_err());
    for m in [
        Mat4::IDENTITY,
        scale,
        shear.mul(&scale),
        Mat4::rotation_z(0.4).mul(&shear).mul(&scale),
    ] {
        let c = m
            .place_circle(V::ZERO, 1., V::new(0., 0., 1.), 0., std::f64::consts::PI)
            .unwrap();
        let line = |y, z| [-2., 2.].map(|x| m.transform_point(V::new(x, y, z)));
        for y in [0.6_f64, 1. - 1e-5] {
            let r = measure(line(y, 0.), c, eps, true).unwrap();
            let mut hits = r["hits"].as_array().unwrap().clone();
            hits.sort_by(|a, b| {
                a["line_t"]
                    .as_f64()
                    .unwrap()
                    .total_cmp(&b["line_t"].as_f64().unwrap())
            });
            assert_eq!(hits.len(), 2, "{r}");
            let x = (1. - y * y).sqrt();
            for (hit, native_x) in hits.iter().zip([-x, x]) {
                let t = hit["line_t"].as_f64().unwrap();
                let angle = y.atan2(native_x);
                let p = m.transform_point(V::new(4. * t - 2., y, 0.));
                assert!((p - c.point(angle)).length() < eps, "{r}");
                assert!(hit["residual"].as_f64().unwrap() < eps);
                assert!(t > 0. && t < 1.);
            }
        }
        let r = measure(line(1. + 1e-5, 0.), c, eps, true).unwrap();
        assert!(r["hits"].as_array().unwrap().is_empty());
        let raised = measure(line(0., 0.125), c, eps, true).unwrap();
        assert_eq!(raised["witness_within_epsilon"], false);
        assert!(
            (raised["parry_point_to_segment"].as_f64().unwrap()
                - m.transform_vector(V::new(0., 0., 0.125)).length())
            .abs()
                < eps
        );
    }
}

#[test]
fn reject_other_hit_reversed_endpoint_and_ambiguous_witness() {
    let c = Mat4::IDENTITY
        .place_circle(
            V::new(0., 0., 0.),
            1.,
            V::new(0., 0., 1.),
            0.,
            std::f64::consts::FRAC_PI_2,
        )
        .unwrap();
    let result = measure([V::new(1., 0., 0.), V::new(2., 0., 0.)], c, 1e-9, true).unwrap();
    let w = json!({"line_end":0,"conic_end":0,"gap":0.});
    let mut r = json!({"local":result,"world":result,"endpoints":[w]});
    assert!(endpoint_agreement(&r, 1e-9).unwrap());
    r["world"]["hits"][0]["line_endpoint_delta"] = json!(0.5);
    assert!(!endpoint_agreement(&r, 1e-9).unwrap());
    r["world"] = result;
    r["endpoints"][0]["conic_end"] = json!(1);
    assert!(!endpoint_agreement(&r, 1e-9).unwrap());
    r["endpoints"] = json!([w, w]);
    assert!(!endpoint_agreement(&r, 1e-9).unwrap());
    r["endpoints"] = Value::Null;
    assert!(endpoint_agreement(&r, 1e-9).is_err());
}

#[test]
fn trimmed_arc_and_segment() {
    let c = Mat4::IDENTITY
        .place_circle(
            V::new(0., 0., 0.),
            1.,
            V::new(0., 0., 1.),
            0.,
            std::f64::consts::FRAC_PI_2,
        )
        .unwrap();
    for (z, want) in [(0., true), (1., false)] {
        let r = measure([V::new(0., 0., z), V::new(2., 0., z)], c, 1e-9, true).unwrap();
        assert_eq!(r["witness_within_epsilon"], want);
        assert!(r["endpoint_gap"].as_f64().unwrap() > 0.);
    }
}
