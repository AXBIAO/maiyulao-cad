//! Typed coordinate/unit primitives (`CadUnits`, `PhysicalMm`) and scale-adaptive
//! tolerance policy (`ScalePolicy`).
//!
//! Prevents accidental mixing of dimensionless drawing-space CAD coordinates with
//! physical millimeters and centralizes scale-adaptive tolerance formulas so geometry,
//! topology, table, and text pipelines never hardcode mm/px floors.

use serde::{Deserialize, Serialize};

/// A length expressed in raw drawing-space CAD units (meters, inches, mm, km, etc.).
#[derive(Debug, Clone, Copy, Default, PartialEq, PartialOrd, Serialize, Deserialize)]
pub struct CadUnits(pub f64);

impl CadUnits {
    #[inline]
    pub fn value(self) -> f64 {
        self.0
    }

    #[inline]
    pub fn abs(self) -> Self {
        Self(self.0.abs())
    }

    #[inline]
    pub fn scale(self, factor: f64) -> Self {
        Self(self.0 * factor)
    }

    #[inline]
    pub fn max_with(self, other: Self) -> Self {
        Self(self.0.max(other.0))
    }
}

/// A physical length strictly expressed in millimeters (mm).
#[derive(Debug, Clone, Copy, Default, PartialEq, PartialOrd, Serialize, Deserialize)]
pub struct PhysicalMm(pub f64);

impl PhysicalMm {
    #[inline]
    pub fn value(self) -> f64 {
        self.0
    }
}

/// Scale-adaptive sheet & unit context shared across geometry, table, text, and diff engines.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ScaleContext {
    pub sheet_w: f64,
    pub sheet_h: f64,
    pub sheet_diag: f64,
    pub median_text_h: f64,
    pub insunits_code: i16,
    pub insunits_to_mm: Option<f64>,
}

impl ScaleContext {
    /// Construct a normalized [`ScaleContext`] from sheet span, observed text heights,
    /// and optional verified `insunits_to_mm` conversion factor.
    pub fn new(
        span_w: f64,
        span_h: f64,
        text_heights: &[f64],
        insunits_code: i16,
        insunits_to_mm: Option<f64>,
    ) -> Self {
        let w = span_w.abs().max(1e-12);
        let h = span_h.abs().max(1e-12);
        let diag = w.hypot(h).max(1e-12);
        let mut hs: Vec<f64> = text_heights
            .iter()
            .copied()
            .filter(|v| v.is_finite() && *v > 1e-12 && *v < 1e7)
            .collect();
        let median_text_h = if !hs.is_empty() {
            hs.sort_by(|a, b| a.total_cmp(b));
            hs[hs.len() / 2]
        } else if diag.is_finite() && diag > 1e-9 {
            (diag * 0.004).max(1e-12)
        } else {
            insunits_to_mm.map(|s| 3.5 / s).unwrap_or(1e-3)
        };
        Self {
            sheet_w: w,
            sheet_h: h,
            sheet_diag: diag,
            median_text_h,
            insunits_code,
            insunits_to_mm,
        }
    }

    /// Convert a physical millimeter tolerance into CAD units when a verified unit factor exists.
    #[inline]
    pub fn mm_to_cad(&self, mm: PhysicalMm) -> Option<CadUnits> {
        self.insunits_to_mm
            .filter(|&f| f.is_finite() && f > 1e-12)
            .map(|f| CadUnits(mm.0 / f))
    }

    /// Convert a CAD-space length into physical millimeters when a verified unit factor exists.
    #[inline]
    pub fn cad_to_mm(&self, cad: CadUnits) -> Option<PhysicalMm> {
        self.insunits_to_mm
            .filter(|&f| f.is_finite() && f > 1e-12)
            .map(|f| PhysicalMm(cad.0 * f))
    }

    /// Convert physical mm to CAD units if unit-known; otherwise fall back to `sheet_diag * diag_frac`.
    #[inline]
    pub fn mm_or_rel_diag(&self, mm: PhysicalMm, diag_frac: f64) -> CadUnits {
        self.mm_to_cad(mm)
            .unwrap_or_else(|| CadUnits((self.sheet_diag * diag_frac).max(1e-12)))
    }

    /// Round a CAD measurement/coordinate to 12 significant digits (scale-invariant, avoids
    /// destroying sub-centimeter values on meter/kilometer drawings).
    #[inline]
    pub fn round_sig12(v: f64) -> f64 {
        if !v.is_finite() || v == 0.0 {
            return 0.0;
        }
        let mag = v.abs().log10().floor();
        let scale = 10f64.powf(11.0 - mag);
        if scale.is_finite() && scale > 0.0 {
            (v * scale).round() / scale
        } else {
            v
        }
    }

    /// Near-identity translation threshold for similarity alignment (`#9.6`).
    /// Strictly tied to the unchanged comparison threshold rather than the wide diff search radius.
    #[inline]
    pub fn near_identity_trans_tol(&self, unchanged_tol: f64) -> CadUnits {
        CadUnits(
            (self.sheet_diag * 1e-6)
                .max(unchanged_tol * 0.25)
                .max(1e-12),
        )
    }

    /// Scale-adaptive text deduplication grid cell size (`#9.15`).
    #[inline]
    pub fn text_dedup_grid(&self) -> CadUnits {
        CadUnits((self.median_text_h * 0.25).max(1e-12))
    }

    /// Scale-adaptive text row clustering vertical tolerance (`#9.10`).
    #[inline]
    pub fn text_row_y_tol(&self) -> CadUnits {
        CadUnits((self.median_text_h * 0.6).max(1e-12))
    }

    /// Scale-adaptive table cell boundary padding (`#9.12`).
    #[inline]
    pub fn table_cell_pad(&self, cell_min_dim: f64) -> CadUnits {
        CadUnits((cell_min_dim * 0.04).max(self.median_text_h * 0.1).max(1e-12))
    }

    /// Scale-adaptive WIPEOUT occlusion margin (`#9.9`).
    #[inline]
    pub fn wipeout_pad(&self) -> CadUnits {
        CadUnits((self.median_text_h * 0.05).max(self.sheet_diag * 1e-5).max(1e-12))
    }

    /// Upper cap for recovered proxy/annotation text heights (`#9.7`, `#9.14`).
    #[inline]
    pub fn proxy_text_height_cap(&self) -> CadUnits {
        CadUnits((self.sheet_diag * 0.08).max(self.median_text_h * 10.0).max(1e-12))
    }

    #[inline]
    pub fn leader_text_max_dist(&self) -> f64 {
        (self.median_text_h * 8.0)
            .max(self.sheet_diag * 0.03)
            .max(1e-9)
    }

    #[inline]
    pub fn leader_geom_max_dist(&self) -> f64 {
        (self.median_text_h * 25.0)
            .max(self.sheet_diag * 0.08)
            .max(1e-9)
    }

    #[inline]
    pub fn default_diff_tol(&self) -> f64 {
        (self.sheet_diag * 0.002)
            .max(self.median_text_h * 0.5)
            .max(1e-9)
    }

    #[inline]
    pub fn default_gap_tol(&self) -> f64 {
        let hi = (self.median_text_h * 0.25).max(1e-9);
        (self.sheet_diag * 2e-4).clamp(1e-9, hi)
    }

    #[inline]
    pub fn min_area_eps(&self) -> f64 {
        (self.sheet_diag * 1e-4).powi(2).max(1e-16)
    }

    #[inline]
    pub fn text_search_radius(&self) -> f64 {
        (self.median_text_h * 20.0)
            .max(self.sheet_diag * 0.06)
            .max(1e-9)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scale_context_is_linearly_invariant_across_mm_m_km() {
        let ctx_mm = ScaleContext::new(18_000.0, 12_000.0, &[250.0], 4, Some(1.0));
        let ctx_m = ScaleContext::new(18.0, 12.0, &[0.25], 6, Some(1000.0));
        let ctx_km = ScaleContext::new(0.018, 0.012, &[0.00025], 7, Some(1_000_000.0));

        assert!((ctx_mm.text_dedup_grid().value() / ctx_m.text_dedup_grid().value() - 1000.0).abs() < 1e-6);
        assert!((ctx_m.text_dedup_grid().value() / ctx_km.text_dedup_grid().value() - 1000.0).abs() < 1e-6);
        assert!((ctx_mm.default_diff_tol() / ctx_m.default_diff_tol() - 1000.0).abs() < 1e-6);
        assert!((ctx_m.mm_to_cad(PhysicalMm(200.0)).unwrap().value() - 0.2).abs() < 1e-9);
        assert_eq!(ScaleContext::round_sig12(0.0125), 0.0125);
    }
}
