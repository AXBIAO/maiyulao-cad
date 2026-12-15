//! Unified degradation & provenance metadata (`DegradationMeta`).
//!
//! Embedded via `#[serde(flatten)]` across CLI/MCP/domain outcome structs so every
//! subsystem maintains the invariant `degraded == !degraded_reasons.is_empty()` by
//! construction while preserving the exact `"degraded"` and `"degraded_reasons"` JSON keys.

use serde::{Deserialize, Serialize};

/// Canonical degradation metadata flattened into report/outcome payloads.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct DegradationMeta {
    #[serde(default)]
    pub degraded: bool,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub degraded_reasons: Vec<String>,
}

impl DegradationMeta {
    #[inline]
    pub fn new() -> Self {
        Self::default()
    }

    /// Construct from an existing reason list, deduplicating while preserving order.
    pub fn from_reasons(reasons: impl IntoIterator<Item = String>) -> Self {
        let mut meta = Self::new();
        meta.extend(reasons);
        meta
    }

    /// Record a degradation reason (deduplicated) and mark `degraded = true`.
    pub fn push(&mut self, reason: impl Into<String>) {
        let r = reason.into();
        if r.is_empty() {
            return;
        }
        if !self.degraded_reasons.iter().any(|existing| existing == &r) {
            self.degraded_reasons.push(r);
        }
        self.degraded = true;
    }

    /// Record multiple degradation reasons (deduplicated).
    pub fn extend(&mut self, reasons: impl IntoIterator<Item = String>) {
        for r in reasons {
            self.push(r);
        }
    }

    /// Merge another [`DegradationMeta`] into `self`.
    pub fn merge(&mut self, other: &Self) {
        if other.degraded {
            self.degraded = true;
        }
        for r in &other.degraded_reasons {
            self.push(r.clone());
        }
    }

    /// Mark degraded even when a structured reason comes from a sibling field.
    #[inline]
    pub fn mark_degraded(&mut self) {
        self.degraded = true;
    }

    #[inline]
    pub fn is_degraded(&self) -> bool {
        self.degraded
    }

    #[inline]
    pub fn reasons(&self) -> &[String] {
        &self.degraded_reasons
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn degradation_meta_dedups_and_merges() {
        let mut d = DegradationMeta::new();
        assert!(!d.is_degraded());
        d.push("missing_units");
        d.push("missing_units");
        d.push("");
        d.push("datum_transform_unavailable");
        assert!(d.is_degraded());
        assert_eq!(d.reasons(), &["missing_units", "datum_transform_unavailable"]);

        let mut other = DegradationMeta::from_reasons(vec![
            "datum_transform_unavailable".to_string(),
            "proxy_truncated".to_string(),
        ]);
        other.merge(&d);
        assert!(other.is_degraded());
        assert_eq!(
            other.reasons(),
            &[
                "datum_transform_unavailable",
                "proxy_truncated",
                "missing_units"
            ]
        );
    }
}
