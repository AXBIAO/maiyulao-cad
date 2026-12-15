//! Partition independently for each requested scope. Only identical sets of
//! original segment indices may share a noding result and its local tolerance.
use super::{
    partition_by_bounds,
    snap_open_segments_with_tol_local, OpenSeg, PolyCurveSeg, StitchedCycleLocal,
};
use rayon::prelude::*;
use std::collections::{BTreeMap, HashSet};

#[derive(Default)]
pub(super) struct SpaceOpenStitchSummary {
    pub(super) stitched: Vec<StitchedCycleLocal>,
    pub(super) processed: usize,
    pub(super) gap_snapped: usize,
    pub(super) reasons: Vec<String>,
    pub(super) any_step_trunc: bool,
    pub(super) used_approx: bool,
    pub(super) approximate_layers: HashSet<String>,
    pub(super) isolated: BTreeMap<String, Vec<StitchedCycleLocal>>,
    pub(super) restitch_segs: usize,
}

enum LayerJob {
    Whole,
    Reuse(String),
    Isolated(String),
}

fn components(segs: &[&OpenSeg], indices: &[usize], min_margin: f64) -> Vec<Vec<usize>> {
    let mut lengths: Vec<_> = indices
        .iter()
        .map(|&i| {
            let s = segs[i];
            (s.b.0 - s.a.0).hypot(s.b.1 - s.a.1)
        })
        .collect();
    let mid = lengths.len() / 2;
    let median = *lengths.select_nth_unstable_by(mid, f64::total_cmp).1;
    let local_margin = min_margin.max(median * 1e-3);
    drop(lengths);
    let mut groups = partition_by_bounds(indices.len(), 1e-4, |i| {
        let s = segs[indices[i]];
        [
            s.a.0.min(s.b.0) - local_margin,
            s.a.1.min(s.b.1) - local_margin,
            s.a.0.max(s.b.0) + local_margin,
            s.a.1.max(s.b.1) + local_margin,
        ]
    });
    for id in groups.iter_mut().flatten() {
        *id = indices[*id];
    }
    groups
}

fn plan(segs: &[&OpenSeg], margin: f64, per_layer: bool) -> Vec<(Vec<usize>, LayerJob)> {
    let all: Vec<_> = (0..segs.len()).collect();
    let mut jobs: Vec<_> = components(segs, &all, margin)
        .into_iter()
        .map(|group| (group, LayerJob::Whole))
        .collect();
    if !per_layer {
        return jobs;
    }
    if segs
        .iter()
        .all(|s| s.layer.eq_ignore_ascii_case(&segs[0].layer))
    {
        for (_, job) in &mut jobs {
            *job = LayerJob::Reuse(segs[0].layer.to_ascii_lowercase());
        }
        return jobs;
    }
    let mut by_layer = BTreeMap::<String, Vec<usize>>::new();
    for i in all {
        by_layer
            .entry(segs[i].layer.to_ascii_lowercase())
            .or_default()
            .push(i);
    }
    let mut owner = vec![0; segs.len()];
    for (j, (ids, _)) in jobs.iter().enumerate() {
        for &i in ids {
            owner[i] = j;
        }
    }
    for (key, indices) in by_layer {
        if indices.len() < 3 {
            continue;
        }
        for group in components(segs, &indices, margin) {
            if group.len() < 3 {
                continue;
            }
            let j = owner[group[0]];
            if jobs[j].0 == group {
                jobs[j].1 = LayerJob::Reuse(key.clone());
            } else {
                jobs.push((group, LayerJob::Isolated(key.clone())));
            }
        }
    }
    jobs
}

pub(super) fn stitch_open_segments_for_space(
    scene: &super::NormalizedScene,
    open_segments: &[OpenSeg],
    scale: f64,
    med_text_h_world: f64,
    gap_tol_opt: Option<f64>,
    per_layer: bool,
) -> SpaceOpenStitchSummary {
    stitch(scene, open_segments, scale, med_text_h_world, gap_tol_opt, per_layer, false, None)
}

pub(super) fn line_faces(
    scene: &super::NormalizedScene,
    lines: &[OpenSeg],
    scale: f64,
    med_text_h_world: f64,
) -> SpaceOpenStitchSummary {
    stitch(scene, lines, scale, med_text_h_world, None, false, true, None)
}

#[derive(Default)]
pub(super) struct Skips {
    pub log: std::sync::Mutex<Vec<(super::EdgeSource, f64, f64)>>,
    pub retain: bool,
}

#[allow(clippy::too_many_arguments)]
pub(super) fn stitch(
    scene: &super::NormalizedScene,
    open_segments: &[OpenSeg],
    scale: f64,
    med_text_h_world: f64,
    gap_tol_opt: Option<f64>,
    per_layer: bool,
    line_faces: bool,
    skips: Option<&Skips>,
) -> SpaceOpenStitchSummary {
    let finite_segs: Vec<&OpenSeg> = open_segments
        .iter()
        .filter(|s| {
            s.a.0.is_finite()
                && s.a.1.is_finite()
                && s.b.0.is_finite()
                && s.b.1.is_finite()
                && (s.b.0 - s.a.0).hypot(s.b.1 - s.a.1) > 0.0
        })
        .collect();
    if finite_segs.len() < 3 {
        return SpaceOpenStitchSummary {
            processed: finite_segs.len(),
            ..Default::default()
        };
    }
    let margin = gap_tol_opt
        .filter(|gt| gt.is_finite() && *gt > 0.0)
        .map(|gt| gt * scale)
        .unwrap_or(0.0)
        .max(med_text_h_world * scale * 1e-2)
        .max(1e-6);
    // A pair of crossings can fall between adjacent samples, even in
    // different chord components. Resolve them before partitioning.
    let mut radial = std::collections::BTreeSet::new();
    let mut replacements = if !line_faces && skips.is_none()
        && !gap_tol_opt.is_some_and(|g| g > 0.) {
        let mut parts = super::spline_nodes::line_contacts(scene, &finite_segs);
        super::curve_nodes::recover_lenses(scene, &finite_segs, &mut parts, &mut radial);
        parts
    } else {
        BTreeMap::new()
    };
    let previous_precision = !replacements.is_empty();
    super::radial::align(scene, &finite_segs, radial, &mut replacements);
    let radial_keys: std::collections::BTreeSet<_> = replacements.keys()
        .filter_map(|&i| finite_segs[i].origin.map(|o| o.chord)).collect();
    let finite_segs = if replacements.is_empty() {
        finite_segs
    } else {
        let mut expanded = Vec::with_capacity(finite_segs.len());
        for (i, seg) in finite_segs.into_iter().enumerate() {
            match replacements.get(&i) {
                Some(parts) => expanded.extend(parts),
                None => expanded.push(seg),
            }
        }
        expanded
    };
    let cluster_jobs = plan(&finite_segs, margin, per_layer);
    struct ClusterStitchResult {
        processed: usize,
        gap_snapped: usize,
        stitched: Vec<StitchedCycleLocal>,
        reasons: Vec<String>,
        step_trunc: bool,
        used_approx: bool,
        layer_job: LayerJob,
    }
    let run_cluster = |(comp, layer_job): (Vec<usize>, LayerJob)| -> ClusterStitchResult {
        let mut min_x = f64::INFINITY;
        let mut min_y = f64::INFINITY;
        let mut max_x = f64::NEG_INFINITY;
        let mut max_y = f64::NEG_INFINITY;
        for &si in &comp {
            let s = finite_segs[si];
            for p in [s.a, s.b] {
                min_x = min_x.min(p.0);
                min_y = min_y.min(p.1);
                max_x = max_x.max(p.0);
                max_y = max_y.max(p.1);
            }
        }
        let cluster_ox = 0.5 * (min_x + max_x);
        let cluster_oy = 0.5 * (min_y + max_y);
        let cluster_diag = (max_x - min_x).hypot(max_y - min_y);
        if !cluster_ox.is_finite()
            || !cluster_oy.is_finite()
            || !cluster_diag.is_finite()
            || cluster_diag <= 0.0
        {
            return ClusterStitchResult {
                processed: 0,
                gap_snapped: 0,
                stitched: Vec::new(),
                reasons: Vec::new(),
                step_trunc: false,
                used_approx: false,
                layer_job,
            };
        }
        let open_eps_len = super::local_length_tolerance(cluster_diag);
        let open_eps_area = open_eps_len * open_eps_len;
        let snap_tol_space = open_eps_len;
        let min_length = if line_faces {
            super::local_roundoff(open_eps_len)
        } else {
            open_eps_len * 0.01
        };

        let local_open: Vec<OpenSeg> = comp
            .iter()
            .map(|&si| finite_segs[si])
            .filter(|s| {
                let len = (s.b.0 - s.a.0).hypot(s.b.1 - s.a.1);
                if len <= min_length {
                    if let (Some(log), Some(src)) = (skips, s.origin) {
                        log.log.lock().unwrap_or_else(|e| e.into_inner()).push((src, len, min_length));
                        return log.retain;
                    }
                }
                len > min_length
            })
            .map(|s| OpenSeg {
                origin: s.origin,
                a: (s.a.0 - cluster_ox, s.a.1 - cluster_oy),
                b: (s.b.0 - cluster_ox, s.b.1 - cluster_oy),
                layer: s.layer.clone(),
                delta_area: s.delta_area,
                exact_len: s.exact_len,
                is_approx: s.is_approx,
                src_arc: s.src_arc.map(|mut arc| {
                    arc.center.0 -= cluster_ox;
                    arc.center.1 -= cluster_oy;
                    arc
                }),
            })
            .collect();

        let processed = local_open.len();
        if processed < 3 {
            return ClusterStitchResult {
                processed,
                gap_snapped: 0,
                stitched: Vec::new(),
                reasons: Vec::new(),
                step_trunc: false,
                used_approx: false,
                layer_job,
            };
        }

        let mut reasons = Vec::new();
        let mut gap_snapped = 0usize;
        let snapped_open: Vec<OpenSeg>;
        let seg_slice: &[OpenSeg] = match gap_tol_opt {
            Some(gt) if gt.is_finite() && gt * scale > snap_tol_space => {
                let (snapped, sn_cnt, snap_budget_err) =
                    snap_open_segments_with_tol_local(&local_open, gt * scale, open_eps_len);
                gap_snapped += sn_cnt;
                if let Some(reason) = snap_budget_err {
                    reasons.push(reason);
                }
                snapped_open = snapped;
                &snapped_open
            }
            _ => &local_open,
        };

        let mut policy = if line_faces {
            super::FacePolicy::LINE
        } else {
            super::FacePolicy::measurement()
        };
        if skips.is_none() && !gap_tol_opt.is_some_and(|gap| gap > 0.) {
            match super::polygonize::source_plane(scene, seg_slice) {
                height @ (Ok(_) | Err("different_planes" | "non_horizontal")) => {
                    policy.polygon_plane = Some((scene, height));
                }
                Err(reason) => crate::cad_trace!("topo.polygonizer", "used"=>"legacy",
                    "edges"=>seg_slice.len(), "reason"=>reason),
            }
        }
        let precision = if replacements.is_empty() { None } else {
            let keys: std::collections::BTreeSet<_> = seg_slice.iter()
                .filter(|s| s.is_approx && s.exact_len > 0. && s.src_arc.is_none())
                .filter_map(|s| s.origin.map(|o| o.chord))
                .filter(|key| previous_precision || radial_keys.contains(key)).collect();
            (!keys.is_empty()).then(|| super::spline_nodes::Precision {
                keys, already_noded: false, tol: (open_eps_len * 1e-5).max(
                    64. * f64::EPSILON * cluster_ox.abs().max(cluster_oy.abs())),
            })
        };
        // In a radially aligned strip the separation can be smaller than
        // the snap tolerance of the entire connected component.
        let open_eps_area = if let Some(ref p) = precision {
            if seg_slice.iter().all(|s| p.contains(s) || s.src_arc.is_some()) && seg_slice.iter().any(|s| p.contains(s) && s.origin.is_some_and(|o|
                scene.entities[o.chord[0]].projected_arc.is_some())) {
                p.tol.powi(2).min(open_eps_area)
            } else { open_eps_area }
        } else { open_eps_area };
        let (mut stitched_local, step_trunc, noding_budget_err) =
            super::extract_cycles_from_open_segments_local_with_limits(
                seg_slice, snap_tol_space, open_eps_len, open_eps_area,
                Some(super::noding_budget_ms()), 1_500_000, None, policy, precision.as_ref(),
            );
        if let Some(reason) = noding_budget_err {
            reasons.push(reason);
        } else if !line_faces && !step_trunc && !gap_tol_opt.is_some_and(|gt| gt > 0.) {
            if let Some(rebuilt) = super::spline_nodes::refine(
                scene, seg_slice, &stitched_local, [cluster_ox, cluster_oy], open_eps_len,
            ) {
                stitched_local = rebuilt;
            } else if let Some(rebuilt) = super::curve_nodes::refine(
                scene, seg_slice, &stitched_local, [cluster_ox, cluster_oy], open_eps_len,
            ) {
                stitched_local = rebuilt;
            }
        }
        let used_approx = !stitched_local.is_empty()
            && (seg_slice.iter().any(|s| s.is_approx)
                || stitched_local.iter().any(|c| c.used_approx));
        let is_pure_cluster = matches!(layer_job, LayerJob::Reuse(_));
        for cyc in &mut stitched_local {
            cyc.reuse_for_layer = is_pure_cluster;
            if line_faces {
                cyc.line_resolution = min_length;
            }
            for pt in &mut cyc.pts {
                pt[0] += cluster_ox;
                pt[1] += cluster_oy;
            }
            if let Some(ref mut segs) = cyc.curve_segments {
                for seg in segs {
                    match seg {
                        PolyCurveSeg::Line(p0, p1) => {
                            p0[0] += cluster_ox;
                            p0[1] += cluster_oy;
                            p1[0] += cluster_ox;
                            p1[1] += cluster_oy;
                        }
                        PolyCurveSeg::Arc(arc) => {
                            arc.center.0 += cluster_ox;
                            arc.center.1 += cluster_oy;
                        }
                    }
                }
            }
        }
        ClusterStitchResult {
            processed,
            gap_snapped,
            stitched: stitched_local,
            reasons,
            step_trunc,
            used_approx,
            layer_job,
        }
    };

    let cluster_results: Vec<ClusterStitchResult> =
        if cluster_jobs.len() >= 2 && finite_segs.len() >= 256 {
            cluster_jobs.into_par_iter().map(run_cluster).collect()
        } else {
            cluster_jobs.into_iter().map(run_cluster).collect()
        };

    let mut summary = SpaceOpenStitchSummary::default();
    let mut seen_reasons = HashSet::new();
    for res in cluster_results {
        for reason in res.reasons {
            if seen_reasons.insert(reason.clone()) {
                summary.reasons.push(reason);
            }
        }
        summary.any_step_trunc |= res.step_trunc;
        if let LayerJob::Reuse(key) | LayerJob::Isolated(key) = &res.layer_job {
            if res.used_approx || res.gap_snapped > 0 {
                summary.approximate_layers.insert(key.clone());
            }
        }
        if let LayerJob::Isolated(key) = res.layer_job {
            summary.restitch_segs += res.processed;
            summary
                .isolated
                .entry(key)
                .or_default()
                .extend(res.stitched);
        } else {
            summary.processed += res.processed;
            summary.gap_snapped += res.gap_snapped;
            summary.used_approx |= res.used_approx;
            summary.stitched.extend(res.stitched);
        }
    }
    summary
}
