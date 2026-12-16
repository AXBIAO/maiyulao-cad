//! Restore entire spline runs only after noding. Proportional division of
//! an area correction at an intersection on a display chord is not valid.
use super::{NormalizedScene, StitchedCycleLocal};
use crate::scene_ir::{polyline_perimeter, shallow};

pub(in crate::scene_ir) fn integrate_walk(
    scene: &NormalizedScene,
    face: &mut StitchedCycleLocal,
    offset: [f64; 2],
) -> Option<()> {
    let edges = &face.origins.edges;
    let n = face.pts.len();
    if !face.used_approx
        || (face.exact_area.is_some() || face.exact_perim.is_some())
            && face.curve_segments.is_none()
        || face.origins.cluster.is_some()
        || n < 3
        || edges.len() != n
    {
        return None;
    }
    // A face walk can start in the middle of a run, in either direction.
    let start = (0..n).find(|&i| edges[i].1.chord[0] != edges[(i + n - 1) % n].1.chord[0])?;
    let [ox, oy] = face.pts[start];
    let mut area = 0.;
    let chord = |i: usize, j: usize| {
        let [x, y] = face.pts[i];
        let [u, v] = face.pts[j];
        ((x - ox) * (v - oy) - (u - ox) * (y - oy)) * 0.5
    };
    let mut length = 0.;
    let mut runs = 0;
    let mut k = 0;
    while k < n {
        let i = (start + k) % n;
        let (index, src) = edges[i];
        let row = src.chord[0];
        let e = scene.entities.get(row)?;
        if index != i {
            return None;
        }
        if e.spline_map.is_none() && e.projected_arc.is_none() {
            if !matches!(e.etype.as_str(), "LINE" | "LWPOLYLINE" | "POLYLINE")
                || !e.seg_curvatures.is_empty()
                || e.curve_segments.is_some()
            {
                return None;
            }
            let [x, y] = face.pts[i];
            let [u, v] = face.pts[(i + 1) % n];
            area += chord(i, (i + 1) % n);
            length += (u - x).hypot(v - y);
            k += 1;
            continue;
        }
        let (count, delta) = if let Some(map) = e.spline_map.as_deref() {
            runs += 1;
            (map.ends.len(), map.signed_chord_area()?)
        } else {
            let arc = e.projected_arc.as_deref()?;
            if arc.full() || !matches!(e.etype.as_str(), "ARC" | "ELLIPSE") {
                return None;
            }
            (
                e.seg_curvatures.len(),
                shallow::segment_area(arc.det(), arc.sweep),
            )
        };
        let forward = src.interval == [0., 1.];
        if count == 0
            || count > n - k
            || e.points.len() != count + 1
            || (!forward && src.interval != [1., 0.])
        {
            return None;
        }
        for j in 0..=count {
            let id = (i + j) % n;
            let p = if forward { j } else { count - j };
            let [x, y] = e.points[p];
            // A trigonometric endpoint, e.g. sin(pi), need not be bitwise
            // zero. Only allow roundoff at the two joins, never a moved node
            // or a displaced interior vertex.
            let expected = [x - offset[0], y - offset[1]];
            if face.pts[id] != expected {
                if j != 0 && j != count {
                    return None;
                }
                let tolerance = 8. * f64::EPSILON * x.abs().max(y.abs()).max(e.length);
                if (face.pts[id][0] - expected[0]).hypot(face.pts[id][1] - expected[1]) > tolerance
                {
                    return None;
                }
            }
            if j < count {
                let (index, edge) = edges[id];
                let chord = if forward { p } else { p - 1 };
                if index != id || edge.chord != [row, chord] || edge.interval != src.interval {
                    return None;
                }
            }
        }
        area += chord(i, (i + count) % n) + if forward { delta } else { -delta };
        length += e.length * scene.space_scale(&e.space);
        k += count;
    }
    if runs == 0 || !area.is_finite() || area <= 0. || !length.is_finite() || length <= 0. {
        return None;
    }
    crate::cad_trace!("topo.source_integral", "runs" => runs, "area" => area,
        "length" => length, "sampled_length" => polyline_perimeter(&face.pts, true));
    face.exact_area = Some(area);
    face.exact_perim = Some(length);
    Some(())
}
