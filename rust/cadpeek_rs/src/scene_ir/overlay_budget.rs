//! One cumulative allowance for curve unions across layers and components.
use std::sync::atomic::{AtomicUsize, Ordering::Relaxed};

pub(super) struct OverlayBudget {
    pub(super) limit: usize,
    used: AtomicUsize,
}

impl Default for OverlayBudget {
    fn default() -> Self {
        let limit = std::env::var("CADPEEK_OVERLAY_POINT_BUDGET")
            .ok()
            .and_then(|s| s.trim().parse::<usize>().ok())
            .unwrap_or(128 * super::MAX_OVERLAY_CONIC_POINTS)
            .min(usize::MAX - 1);
        Self {
            limit,
            used: AtomicUsize::new(0),
        }
    }
}

impl OverlayBudget {
    pub(super) fn exhausted(&self) -> bool {
        self.used.load(Relaxed) > self.limit
    }

    pub(super) fn charge(&self, points: usize) -> bool {
        // This component cannot fit even in an empty allowance. Refuse it
        // before spending anything, leaving independent layers intact.
        if points > self.limit {
            crate::cad_trace!("area.overlay_budget","limit"=>self.limit,
                "used"=>self.used.load(Relaxed),"requested"=>points,
                "exceeded"=>true,"reason"=>"component_exceeds_limit");
            return false;
        }
        // Keep the exhausted sentinel sticky across concurrent component charges.
        let mut before = self.used.load(Relaxed);
        loop {
            if before > self.limit {
                return false;
            }
            let next = before.saturating_add(points).min(self.limit + 1);
            match self.used.compare_exchange_weak(before, next, Relaxed, Relaxed) {
                Ok(_) => break,
                Err(observed) => before = observed,
            }
        }
        let fits = points <= self.limit - before;
        if !fits || points > super::MAX_OVERLAY_CONIC_POINTS {
            crate::cad_trace!("area.overlay_budget","limit"=>self.limit,"used"=>before,
                "requested"=>points,"exceeded"=>!fits);
        }
        fits
    }
}

#[test]
fn concurrent_charges_share_one_allowance() {
    let budget = OverlayBudget {
        limit: 1024,
        used: AtomicUsize::new(0),
    };
    let accepted: usize = std::thread::scope(|scope| {
        let workers: Vec<_> = (0..4)
            .map(|_| scope.spawn(|| (0..512).filter(|_| budget.charge(1)).count()))
            .collect();
        workers.into_iter().map(|w| w.join().unwrap()).sum()
    });
    assert_eq!(accepted, budget.limit);
    assert!(budget.exhausted());
}

#[test]
fn cumulative_and_overflow() {
    let b = OverlayBudget {
        limit: 12,
        used: AtomicUsize::new(0),
    };
    assert!(b.charge(7));
    assert!(!b.charge(usize::MAX));
    assert!(b.charge(5));
    assert!(!b.exhausted());
    assert!(!b.charge(1));
    assert!(b.exhausted() && !b.charge(0));
}
