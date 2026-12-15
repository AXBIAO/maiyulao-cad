//! Single workspace source of truth for domain-lexicon ablation (`MAIYULAO_DISABLE_DOMAIN_LEXICONS`).
//!
//! All domain hook registries (`cad_protocol`, `doc_loader`, `decode_ctx`, `protocol`,
//! `render`, `batch_frames`, `format_units`) consult [`domain_lexicons_disabled`] at the
//! registry/dispatch boundary so individual domain provider implementations stay free of
//! scattered ablation checks and cannot forget to honor ablation.

use std::sync::OnceLock;

/// Returns `true` when domain-lexicon ablation is active via
/// `MAIYULAO_DISABLE_DOMAIN_LEXICONS=1` (or legacy aliases
/// `MAIYULAO_DISABLE_TITLEBLOCK_DOMAIN=1` / `MAIYULAO_NO_TITLEBLOCK_LEXICON=1`).
///
/// Cached once via `OnceLock` so hot cell-level loops avoid repeated `getenv` calls
/// and POSIX `environ` races under concurrent MCP / PyO3 threads.
#[inline]
pub fn domain_lexicons_disabled() -> bool {
    static CACHED: OnceLock<bool> = OnceLock::new();
    *CACHED.get_or_init(|| {
        for var in [
            "MAIYULAO_DISABLE_DOMAIN_LEXICONS",
            "MAIYULAO_DISABLE_TITLEBLOCK_DOMAIN",
            "MAIYULAO_NO_TITLEBLOCK_LEXICON",
        ] {
            if std::env::var(var)
                .ok()
                .is_some_and(|v| {
                    let s = v.trim();
                    s == "1"
                        || s.eq_ignore_ascii_case("true")
                        || s.eq_ignore_ascii_case("yes")
                        || s.eq_ignore_ascii_case("on")
                })
            {
                return true;
            }
        }
        false
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ablation_flag_defaults_false_when_unset() {
        if std::env::var_os("MAIYULAO_DISABLE_DOMAIN_LEXICONS").is_none()
            && std::env::var_os("MAIYULAO_DISABLE_TITLEBLOCK_DOMAIN").is_none()
            && std::env::var_os("MAIYULAO_NO_TITLEBLOCK_LEXICON").is_none()
        {
            assert!(!domain_lexicons_disabled());
        }
    }
}
