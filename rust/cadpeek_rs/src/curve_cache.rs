//! One optional cache per scene/render build, released before publication.
use crate::{curves::SplinePlans, memory_budget, transform::ProjectedArc};
use std::collections::HashMap;

#[derive(Default)]
pub(crate) struct CurveCache {
    plans: Option<SplinePlans>,
    reservation: Option<memory_budget::Reservation<'static>>,
    attempted: bool,
    angles: HashMap<(u64, u64, usize), Vec<(f64, f64)>>,
    remaining: usize,
    arc_hits: usize,
}

impl CurveCache {
    fn prepare(&mut self) {
        if self.attempted {
            return;
        }
        self.attempted = true;
        const BYTES: usize = 2 << 20;
        if let Some(room) = memory_budget::try_scratch(BYTES) {
            self.reservation = Some(room);
            self.remaining = BYTES / 2;
            self.plans = Some(SplinePlans::new(BYTES / 2));
        }
    }

    pub(crate) fn splines(&mut self) -> &mut SplinePlans {
        self.prepare();
        self.plans.get_or_insert_with(SplinePlans::default)
    }

    pub(crate) fn samples(&mut self, arc: ProjectedArc, steps: usize, end: bool) -> Vec<[f64; 2]> {
        self.prepare();
        let n = steps.max(1);
        let key = (arc.start.to_bits(), arc.sweep.to_bits(), n);
        let angles = if let Some(angles) = self.angles.get(&key) {
            self.arc_hits += 1;
            angles
        } else {
            let charge = n.saturating_mul(16).saturating_add(256);
            if charge > self.remaining {
                return arc.samples(steps, end).map(Into::into).collect();
            }
            self.remaining -= charge;
            self.angles.entry(key).or_insert_with(|| {
                (0..=n)
                    .map(|i| (arc.start + arc.sweep * i as f64 / n as f64).sin_cos())
                    .collect()
            })
        };
        // Keep ProjectedArc::point's exact order of additions.
        angles[..n + usize::from(end)]
            .iter()
            .map(|&(s, c)| {
                [
                    arc.center.0 + arc.u.0 * c + arc.v.0 * s,
                    arc.center.1 + arc.u.1 * c + arc.v.1 * s,
                ]
            })
            .collect()
    }
}

impl Drop for CurveCache {
    fn drop(&mut self) {
        if let Some(plans) = &self.plans {
            crate::cad_trace!("curves.reuse", "spline_plans"=>plans.entries(),
                "spline_hits"=>plans.hits(), "angle_plans"=>self.angles.len(), "angle_hits"=>self.arc_hits);
        }
    }
}

#[test]
fn sampled_axes_and_endpoints_match_without_room() {
    let mut cache = CurveCache::default();
    let mut denied = CurveCache::default();
    memory_budget::with_test_limit(0, || denied.prepare());
    assert!(denied.reservation.is_none());
    for dx in [0., -1e10, 7.] {
        let arc = ProjectedArc {
            center: (dx, 123.),
            u: (dx.signum() * 2., -3.),
            v: (5., 1.),
            start: 0.232,
            sweep: -3.1,
        };
        for end in [false, true] {
            let expected: Vec<[f64; 2]> = arc.samples(65, end).map(Into::into).collect();
            assert_eq!(cache.samples(arc, 65, end), expected);
            assert_eq!(denied.samples(arc, 65, end), expected);
        }
    }
    assert_eq!(cache.arc_hits, 5);
    assert_eq!(denied.arc_hits, 0);
}
