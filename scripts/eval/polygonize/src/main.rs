//! Replay open chords exported by scene_ir::layer_probe, separated by space.
use geo_polygonize_core::{
    polygonize_with_execution_policy, Coord3D, ExecutionPolicy, Line3D, PolygonizerOptions,
    PolygonizerResult, ProvenanceOptions, ZOptions, ZPolicy,
};
use serde::{de::IgnoredAny, Deserialize};
use serde_json::json;
use std::{collections::BTreeMap, error::Error, time::Instant};

#[derive(Deserialize)]
struct SceneRow {
    space: String,
}
#[derive(Deserialize)]
struct Segment(
    [f64; 2],
    [f64; 2],
    IgnoredAny,
    IgnoredAny,
    IgnoredAny,
    [usize; 2],
);
#[derive(Deserialize)]
struct Ring {
    source: String,
    area: f64,
}
#[derive(Deserialize)]
struct Loops {
    loops: Vec<Ring>,
    loops_incomplete: bool,
}
#[derive(Deserialize)]
struct Capture {
    schema: u32,
    scene: Vec<SceneRow>,
    open: Vec<Segment>,
    closed: Vec<IgnoredAny>,
    loops: Loops,
}

fn line(id: u32, [a, b]: [f64; 2], [c, d]: [f64; 2]) -> Line3D {
    Line3D::new(Coord3D::new(a, b, 0.), Coord3D::new(c, d, 0.), id)
}

const DEFAULT_PAIRS: usize = 6_000_000;

fn run_limited(
    lines: Vec<Line3D>,
    shells: bool,
    pairs: usize,
) -> Result<PolygonizerResult, Box<dyn Error>> {
    let options = PolygonizerOptions {
        z: ZOptions {
            policy: ZPolicy::ErrorOnConflict,
            conflict_tolerance: 0.,
        },
        node_input: true,
        extract_only_polygonal: shells,
        provenance: ProvenanceOptions {
            enabled: true,
            include_boundary_line_ids: true,
        },
        ..Default::default()
    };
    let limits = ExecutionPolicy {
        max_input_segments: Some(1_500_000),
        max_noded_segments: Some(3_000_000),
        max_candidate_pairs: Some(pairs),
        max_split_events: Some(1_500_000),
        ..Default::default()
    };
    Ok(polygonize_with_execution_policy(lines, &options, &limits)?)
}

/// One local partition per record. Retain source indices through noding,
/// including independent input records for coincident or reversed segments.
fn local_partitions() -> Result<(), Box<dyn Error>> {
    use std::io::BufRead;
    for record in std::io::stdin().lock().lines() {
        let edges: Vec<[[f64; 2]; 2]> = serde_json::from_str(&record?)?;
        if edges.is_empty() || edges.len() > 4096 {
            return Err("invalid partition size".into());
        }
        let lines = edges
            .iter()
            .enumerate()
            .map(|(i, &[a, b])| line(i as u32 + 1, a, b))
            .collect();
        let result = run_limited(lines, false, DEFAULT_PAIRS)?;
        let mut faces = Vec::new();
        for face in result.polygons {
            let area = face.unsigned_area_2d();
            let source = face.provenance.ok_or("missing source")?.boundary_line_ids;
            if source.is_empty()
                || source.iter().any(|&i| i == 0 || i > edges.len() as u64)
                || !area.is_finite()
                || area <= 0.
            {
                return Err("invalid local face".into());
            }
            faces.push(json!({"area":area, "source":source, "holes":face.interiors.len()}));
        }
        println!(
            "{}",
            json!({"faces":faces, "invalid":result.invalid_rings.len()})
        );
    }
    Ok(())
}

fn horizontal(edges: &[[[f64; 3]; 2]]) -> Result<serde_json::Value, Box<dyn Error>> {
    if edges.is_empty() || edges.len() > 4096 {
        return Err("invalid partition size".into());
    }
    let mut lines = Vec::new();
    for (i, &[[x, y, z], [u, v, w]]) in edges.iter().enumerate() {
        if z != w || ![x, y, z, u, v, w].iter().all(|k| k.is_finite()) || (x == u && y == v) {
            return Err("requires finite horizontal segments".into());
        }
        lines.push(Line3D::new(
            Coord3D::new(x, y, z),
            Coord3D::new(u, v, w),
            i as u32 + 1,
        ));
    }
    lines.sort_by(|a, b| a.start.z.total_cmp(&b.start.z));
    let mut out = Vec::new();
    for group in lines.chunk_by(|a, b| a.start.z == b.start.z) {
        let z = group[0].start.z;
        let result = run_limited(group.to_vec(), false, DEFAULT_PAIRS)?;
        if !result.invalid_rings.is_empty() {
            return Err("invalid rings".into());
        }
        for face in result.polygons {
            let area = face.unsigned_area_2d();
            let ids = face
                .provenance
                .ok_or("missing provenance")?
                .boundary_line_ids;
            if !area.is_finite()
                || area <= 0.
                || ids.is_empty()
                || ids
                    .iter()
                    .any(|&id| id == 0 || edges.get(id as usize - 1).is_none_or(|e| e[0][2] != z))
            {
                return Err("invalid plane provenance".into());
            }
            out.push(json!({"z":z,"area":area,"source":ids,"holes":face.interiors.len()}));
        }
    }
    Ok(json!({"faces":out}))
}

fn main() -> Result<(), Box<dyn Error>> {
    if std::env::args_os()
        .nth(1)
        .is_some_and(|arg| arg == "--horizontal")
    {
        use std::io::BufRead;
        for line in std::io::stdin().lock().lines() {
            let edges: Vec<[[f64; 3]; 2]> = serde_json::from_str(&line?)?;
            println!("{}", horizontal(&edges)?);
        }
        return Ok(());
    }
    if std::env::args_os()
        .nth(1)
        .is_some_and(|arg| arg == "--partitions")
    {
        return local_partitions();
    }
    let file = std::env::args_os()
        .nth(1)
        .ok_or("expected layer_review raw JSON")?;
    let pairs = std::env::args_os()
        .nth(2)
        .map(|s| s.to_string_lossy().parse::<usize>())
        .transpose()?
        .unwrap_or(DEFAULT_PAIRS);
    if !(1..=48_000_000).contains(&pairs) {
        return Err("candidate pair budget must be in 1..=48000000".into());
    }
    let capture: Capture = serde_json::from_slice(&std::fs::read(file)?)?;
    if capture.schema < 4 || capture.loops.loops_incomplete {
        return Err("incomplete capture".into());
    }
    let mut spaces = BTreeMap::<_, Vec<Line3D>>::new();
    for (i, Segment(a, b, _, _, _, [row, _])) in capture.open.iter().enumerate() {
        let key = &capture.scene.get(*row).ok_or("unknown scene row")?.space;
        spaces
            .entry(key)
            .or_default()
            .push(line(u32::try_from(i + 1)?, *a, *b));
    }
    let start = Instant::now();
    let mut counts = [0usize; 6];
    let mut area = 0.;
    let mut smallest = f64::INFINITY;
    for (space, lines) in spaces {
        let r = run_limited(lines, false, pairs)?;
        counts[0] += r.polygons.len();
        counts[1] += r.dangles.len();
        counts[2] += r.cut_edges.len();
        counts[3] += r.invalid_rings.len();
        for p in r.polygons {
            let a = p.unsigned_area_2d();
            if !a.is_finite() || a <= 0. {
                return Err("invalid face area".into());
            }
            area += a;
            smallest = smallest.min(a);
            counts[4] += p.interiors.len();
            let ids = p.provenance.ok_or("missing provenance")?.boundary_line_ids;
            if ids.is_empty() {
                return Err("missing boundary".into());
            }
            for id in ids {
                let idx = usize::try_from(id)?.checked_sub(1).ok_or("zero source")?;
                let seg = capture.open.get(idx).ok_or("unknown line")?;
                if &capture.scene[seg.5[0]].space != space {
                    return Err("cross-space source".into());
                }
                counts[5] += 1;
            }
        }
    }
    let baseline: Vec<_> = capture
        .loops
        .loops
        .iter()
        .filter(|x| x.source == "stitched_segments")
        .collect();
    println!(
        "{}",
        json!({"input":capture.open.len(),"max_pairs_per_space":pairs,"excluded_closed":capture.closed.len(),
        "scene_stitched_count":baseline.len(),"scene_stitched_area_sum":baseline.iter().map(|x|x.area).sum::<f64>(),
        "faces":counts[0],"dangles":counts[1],"cuts":counts[2],"invalid":counts[3],
        "holes":counts[4],"source_links":counts[5],"chord_face_area_sum":area,
        "smallest":smallest.is_finite().then_some(smallest),"polygonize_ms":start.elapsed().as_millis()})
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    fn run(lines: Vec<Line3D>, shells: bool) -> Result<PolygonizerResult, Box<dyn Error>> {
        run_limited(lines, shells, DEFAULT_PAIRS)
    }
    #[test]
    fn official_readme_square() {
        let ring =
            geo_types::LineString::from(vec![(0., 0.), (10., 0.), (10., 10.), (0., 10.), (0., 0.)]);
        let result =
            geo_polygonize_core::polygonize_line_strings([&ring], &PolygonizerOptions::default())
                .unwrap();
        assert_eq!(result.polygons.len(), 1);
        assert_eq!(result.polygons[0].unsigned_area_2d(), 100.);
    }
    #[test]
    fn nearly_coincident_chords_can_form_slivers() {
        let mut lines = Vec::new();
        for (i, y) in [1., 1. + 8. * f64::EPSILON].into_iter().enumerate() {
            lines.push(line(1 + 2 * i as u32, [0., 0.], [1., y]));
            lines.push(line(2 + 2 * i as u32, [1., y], [2., 0.]));
        }
        let r = run(lines, false).unwrap();
        assert_eq!(r.polygons.len(), 1);
        assert!((0.0..1e-13).contains(&r.polygons[0].unsigned_area_2d()));
    }
    fn square(lo: f64, hi: f64, base: u32) -> Vec<Line3D> {
        let pts = [[lo, lo], [hi, lo], [hi, hi], [lo, hi], [lo, lo]];
        pts.windows(2)
            .enumerate()
            .map(|(i, s)| line(i as u32 + base, s[0], s[1]))
            .collect()
    }
    #[test]
    fn different_planes_do_not_close() {
        let mut square = square(0., 10., 1);
        square[0].start.z = 3.;
        square[0].end.z = 3.;
        let error = run(square.clone(), false).unwrap_err();
        assert!(matches!(
            error.downcast_ref::<geo_polygonize_core::PolygonizeError>(),
            Some(geo_polygonize_core::PolygonizeError::ZConflict { .. })
        ));
        let mut edges = square
            .iter()
            .map(|s| [s.start, s.end].map(|p| [p.x, p.y, p.z]))
            .collect::<Vec<_>>();
        assert_eq!(horizontal(&edges).unwrap()["faces"], json!([]));
        edges[0][0][2] = 0.;
        assert!(horizontal(&edges).is_err());
        edges[0][1][2] = 0.;
        let upper = edges
            .iter()
            .map(|e| e.map(|[x, y, _]| [x, y, 3.]))
            .collect::<Vec<_>>();
        edges.extend(upper);
        let r = horizontal(&edges).unwrap();
        assert_eq!(r["faces"].as_array().unwrap().len(), 2);
        assert_eq!(r["faces"][1]["source"], json!([5, 6, 7, 8]));
    }
    #[test]
    fn nested_rings_are_not_additive() {
        let mut set = square(0., 10., 1);
        set.extend(square(2., 4., 5));
        let faces = run(set.clone(), false).unwrap();
        assert_eq!(faces.polygons.len(), 2);
        let shells = run(set, true).unwrap();
        assert_eq!(shells.polygons.len(), 1);
        assert_eq!(shells.polygons[0].unsigned_area_2d(), 96.);
    }
    #[test]
    fn reverse_duplicate_keeps_both_face_sources() {
        let mut set = square(0., 10., 1);
        set.push(line(5, [5., 0.], [5., 10.]));
        set.push(line(6, [5., 10.], [5., 0.]));
        let r = run(set, false).unwrap();
        assert_eq!(r.polygons.len(), 2);
        for p in r.polygons {
            assert_eq!(p.unsigned_area_2d(), 50.);
            let ids = p.provenance.unwrap().boundary_line_ids;
            assert!(ids.contains(&5) && ids.contains(&6));
            // The per-edge ID is representative only, even with provenance on.
            assert_ne!(p.exterior_ids.contains(&5), p.exterior_ids.contains(&6));
        }
    }
    #[test]
    fn narrow_gap_survives_floating_noding() {
        let mut set = square(0., 10., 1);
        for (id, x) in [(5, 5.), (6, 5.00001)] {
            set.push(line(id, [x, 0.], [x, 10.]));
        }
        let r = run(set, false).unwrap();
        assert_eq!(r.polygons.len(), 3);
        assert!(r
            .polygons
            .iter()
            .any(|p| (p.unsigned_area_2d() - 0.0001).abs() < 1e-12));
    }
}
