//! One isolated model-space partition per invocation.
use _rust_core::scene_ir::{load_or_build_scene_with_rotate, mixed_faces};
use serde_json::json;

#[derive(serde::Deserialize)]
struct BranchProbe {
    row: usize,
    span: usize,
    offset: [f64; 2],
    ends: [[f64; 2]; 2],
    net: [[f64; 2]; 4],
    eps: f64,
}

// Only axis-aligned polynomial cubics qualify. A control polygon can
// backtrack even when the actual curve never reverses.
fn branches(p: &BranchProbe, controls: &[[f64; 3]]) -> Result<serde_json::Value, String> {
    use geo::line_intersection::{line_intersection, LineIntersection};
    use kurbo::{CubicBez, ParamCurve, ParamCurveExtrema, Point};
    if controls.len() != 4 || !p.eps.is_finite() || p.eps <= 0. {
        return Err("invalid cubic probe".into());
    }
    if controls.iter().any(|c| c[2] != controls[0][2]) {
        return Ok(json!({"review":"weighted"}));
    }
    let mut pts = [Point::ZERO; 4];
    for (i, c) in controls.iter().enumerate() {
        let q = Point::new(c[0] - p.offset[0], c[1] - p.offset[1]);
        if q.distance(Point::new(p.net[i][0], p.net[i][1])) > p.eps {
            return Err("control mismatch".into());
        }
        pts[i] = q;
    }
    let [a, b, c, d] = pts;
    let vertical = pts.iter().all(|q| q.x == a.x);
    let horizontal = pts.iter().all(|q| q.y == a.y);
    if vertical == horizontal {
        return Ok(json!({"review":"non_axial_or_collapsed"}));
    }
    let curve = CubicBez::new(a, b, c, d);
    let point = |t| {
        let q = curve.eval(t);
        if vertical {
            [a.x, q.y]
        } else {
            [q.x, a.y]
        }
    };
    let line = geo::Line::new(p.ends[0], p.ends[1]);
    let mut parts = vec![];
    for range in curve.extrema_ranges() {
        let ends = [point(range.start), point(range.end)];
        if ends[0] == ends[1] {
            return Ok(json!({"review":"collapsed_branch"}));
        }
        let hit = match line_intersection(line, geo::Line::new(ends[0], ends[1])) {
            None => "disjoint",
            Some(LineIntersection::SinglePoint { .. }) => "point",
            Some(LineIntersection::Collinear { .. }) => "overlap",
        };
        parts.push(json!({"local":[range.start,range.end],"ends":ends,"geo":hit}));
    }
    Ok(json!({"row":p.row,"span":p.span,"branches":parts}))
}
fn main() -> Result<(), String> {
    let file = std::env::args()
        .nth(1)
        .ok_or("expected a local partition")?;
    let scene = load_or_build_scene_with_rotate(&file, "Model", false)?;
    let mode = std::env::args().nth(2);
    if mode.as_deref() == Some("--loop-origins") {
        let loops = scene.try_closed_loops_all()?;
        if loops.loops_incomplete || loops.degraded {
            return Err("incomplete loop snapshot".into());
        }
        let mut seen = std::collections::BTreeSet::new();
        for line in std::io::stdin().lines() {
            let id = line.map_err(|e| e.to_string())?.parse::<usize>()
                .map_err(|e| e.to_string())?;
            let ring = id.checked_sub(1).and_then(|i| loops.rows.get(i))
                .filter(|r| r.id == id).ok_or("invalid loop id")?;
            let origins = &ring.origins;
            for &row in origins.contours.iter().chain(&origins.duplicates)
                .chain(origins.edges.iter().map(|(_, s)| &s.chord[0]))
            {
                if seen.insert(row) {
                    let entity = scene.entities.get(row).ok_or("invalid loop source")?;
                    println!("{}", json!({"row":row, "document":entity.source_document_id,
                        "handle":entity.handle_hex, "path":entity.insert_handle_path,
                        "space":entity.space, "type":entity.etype, "sub_id":entity.sub_id}));
                }
            }
            // Keep failed lifts in place so repeated contributors remain aligned.
            let intervals: Vec<_> = origins.edges.iter().map(|(_, s)| {
                mixed_faces::audit_interval(&scene, *s)
                    .unwrap_or_else(|reason| json!({"error":reason}))
            }).collect();
            println!("{}", json!({"ring":ring, "total":loops.rows.len(),
                "origins":origins, "intervals":intervals}));
        }
        return Ok(());
    }
    if mode.as_deref() == Some("--intervals") {
        use _rust_core::scene_ir::EdgeSource;
        for line in std::io::stdin().lines() {
            let (chord, interval) = serde_json::from_str(&line.map_err(|e| e.to_string())?)
                .map_err(|e| e.to_string())?;
            println!("{}", mixed_faces::audit_interval(&scene, EdgeSource { chord, interval })?);
        }
        return Ok(());
    }
    if mode.as_deref() == Some("--sources") {
        for line in std::io::stdin().lines() {
            let row = line.map_err(|e| e.to_string())?.parse::<usize>()
                .map_err(|e| e.to_string())?;
            println!("{}", mixed_faces::audit_source(&scene, row)?);
        }
        return Ok(());
    }
    if mode.as_deref() == Some("--framed") {
        for line in std::io::stdin().lines() {
            let (parent, groups): (Vec<usize>, Vec<Vec<usize>>) =
                serde_json::from_str(&line.map_err(|e| e.to_string())?)
                    .map_err(|e| e.to_string())?;
            let audit = mixed_faces::audit_partition(&scene, &parent)?;
            for rows in groups {
                let outcome = audit(&rows)
                    .unwrap_or_else(|reason| json!({"status":"review","reason":reason}));
                println!("{}", json!({"rows":rows,"outcome":outcome}));
            }
        }
        return Ok(());
    }
    if mode.as_deref() == Some("--pair-scales") {
        #[derive(serde::Deserialize)]
        struct Settings {
            rows: [usize; 2],
            offset: [u64; 2],
            tol: u64,
            eps: u64,
        }
        for line in std::io::stdin().lines() {
            let p: Settings = serde_json::from_str(&line.map_err(|e| e.to_string())?)
                .map_err(|e| e.to_string())?;
            let hits = mixed_faces::audit_pair(
                &scene,
                p.rows,
                p.offset.map(f64::from_bits),
                f64::from_bits(p.tol),
                f64::from_bits(p.eps),
            )
            .unwrap_or_else(|reason| json!({"reason":reason}));
            println!("{}", json!({"rows":p.rows,"hits":hits}));
        }
        return Ok(());
    }
    if mode.as_deref() == Some("--branches") {
        for line in std::io::stdin().lines() {
            let p: BranchProbe = serde_json::from_str(&line.map_err(|e| e.to_string())?)
                .map_err(|e| e.to_string())?;
            let controls = scene
                .entities
                .get(p.row)
                .and_then(|e| e.spline_map.as_ref())
                .and_then(|m| m.spans.iter().find(|s| s.index == p.span))
                .and_then(|s| s.controls_xyw())
                .ok_or("missing cubic")?;
            println!("{}", branches(&p, &controls)?);
        }
        return Ok(());
    }
    if matches!(mode.as_deref(), Some("--groups" | "--detail")) {
        for line in std::io::stdin().lines() {
            let rows: Vec<usize> = serde_json::from_str(&line.map_err(|e| e.to_string())?)
                .map_err(|e| e.to_string())?;
            let outcome =
                mixed_faces::audit_group(&scene, &rows, mode.as_deref() == Some("--detail"))
                    .unwrap_or_else(|reason| json!({"status":"review","reason":reason}));
            println!("{}", json!({"rows":rows,"outcome":outcome}));
        }
        return Ok(());
    }
    if std::env::args().nth(2).as_deref() == Some("--review") {
        // Resume at a partition index, including open/matched rows skipped by stdout.
        let mut offset = std::env::args().nth(3).map(|v| v.parse::<usize>())
            .transpose().map_err(|_| "invalid review offset")?.unwrap_or(0);
        loop {
            let page = mixed_faces::audit_page(&scene, offset)?;
            for row in page["partitions"].as_array().ok_or("partitions")? {
                if !matches!(row["status"].as_str(), Some("open" | "matched")) {
                    println!("{row}");
                }
            }
            let Some(next) = page["next_offset"].as_u64() else {
                break;
            };
            if next as usize <= offset {
                return Err("missing progress".into());
            }
            offset = next as usize;
        }
        return Ok(());
    }
    match mixed_faces::compare(&scene) {
        Ok(report) => println!("{report}"),
        Err(reason) => {
            println!("{}", json!({"status":"review","reason":reason}));
            std::process::exit(2);
        }
    }
    Ok(())
}
