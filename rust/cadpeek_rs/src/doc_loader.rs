#![allow(unused_imports)]
use acadrust::entities::{AttachmentPoint, Entity, TextHorizontalAlignment, TextVerticalAlignment};
use acadrust::objects::ObjectType;
use acadrust::{CadDocument, Color, DwgReader, DxfReader, DxfReaderConfiguration, EntityType, Handle};
use serde::Serialize;
use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs::{self, File};
use std::io::Read;
use std::panic::{self, AssertUnwindSafe};
use std::path::Path;
use std::sync::{Arc, Mutex, OnceLock};

use crate::{
    advanced_tables, batch_frames, cad_protocol, cad_trace, ctb, curves, decode_ctx,
    expander, fidelity_ext, format_units, hatch_table, health_annotate, mcp_stdio, pdf_export,
    protocol, render, rich_ir, scene_ir, shx_font, svg_labels, symbol_match, tiles, topology,
    transform, v7_bridge,
};

use crate::{
    build_layer_states, check_block_expand, detect_declared_unit_vote_from_texts,
    ensure_domain_hooks_registered, parse_dimpost_unit_to_m, BlockExpandGuard, DeclaredUnitVote,
    LayerState, BUILD_GIT_HEAD, BUILD_ID, BUILD_SRC_HASH, CORE_VERSION, MAX_BLOCK_DEPTH,
};
use crate::text_decode::*;
use crate::geometry_core::*;
use crate::dimensions_scale::*;
use crate::inspect_engine::*;
use crate::titleblock_tables::*;
use crate::measure_search::*;

fn is_zero_usize(v: &usize) -> bool {
    *v == 0
}

#[derive(Serialize, Clone, Default)]
pub struct ProbeInfo {
    pub version_code: Option<String>,
    pub tianzheng_suspected: bool,
    pub tianzheng_markers: Vec<String>,
    pub file_size_bytes: u64,
    pub skipped_records: usize,
    pub recovered_errors: usize,
    /// Raw auxiliary records retained by the reader, with no skipped geometry.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub preserved_auxiliary_records: Option<usize>,
    pub unknown_entities: usize,
    pub extended_entities: usize,
    pub diag_count: usize,
    #[serde(default)]
    pub invalid_entities: usize,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub invalid_entity_samples: Vec<String>,
    /// Number of MINSERT arrays whose row or column count exceeded `MAX_MINSERT_DIM` and was clamped.
    #[serde(default, skip_serializing_if = "is_zero_usize")]
    pub minsert_clamped_count: usize,
    /// True when preflight ASCII DXF scan saw a `0 / GEODATA` record (avoids redundant full-file scans).
    #[serde(skip)]
    pub dxf_has_geodata_marker: bool,
}

/// Domain-registered header & custom-class probe hooks so `doc_loader` stays pure-kernel
/// with zero `domains::*` reverse imports.
#[derive(Clone, Copy)]
pub struct DocProbeDomainHooks {
    pub scan_header_markers: fn(&[u8]) -> Vec<String>,
    pub is_proprietary_class_name: fn(&str) -> bool,
}

static DOC_PROBE_DOMAIN_HOOKS: OnceLock<DocProbeDomainHooks> = OnceLock::new();

pub fn register_doc_probe_domain_hooks(hooks: DocProbeDomainHooks) {
    let _ = DOC_PROBE_DOMAIN_HOOKS.set(hooks);
}

#[inline]
fn scan_header_markers_via_hook(buf: &[u8]) -> Vec<String> {
    if cad_kernel::domain_lexicons_disabled() {
        return Vec::new();
    }
    ensure_domain_hooks_registered();
    DOC_PROBE_DOMAIN_HOOKS
        .get()
        .map(|h| (h.scan_header_markers)(buf))
        .unwrap_or_default()
}

#[inline]
fn is_proprietary_class_name_via_hook(name: &str) -> bool {
    if cad_kernel::domain_lexicons_disabled() {
        return false;
    }
    ensure_domain_hooks_registered();
    DOC_PROBE_DOMAIN_HOOKS
        .get()
        .map(|h| (h.is_proprietary_class_name)(name))
        .unwrap_or(false)
}

pub(crate) fn is_plausible_dwg_magic(buf: &[u8]) -> bool {
    buf.len() >= 6
        && (buf.starts_with(b"AC10")
            || buf.starts_with(b"AC1.")
            || buf.starts_with(b"AC2.")
            || buf.starts_with(b"MC0."))
}

pub(crate) fn scan_file_header(path: &Path) -> (Option<String>, bool, Vec<String>, u64, bool) {
    let size = fs::metadata(path).map(|m| m.len()).unwrap_or(0);
    let mut buf = vec![0u8; size.min(262_144) as usize];
    if let Ok(mut f) = File::open(path) {
        let _ = f.read_exact(&mut buf);
    }
    let dwg_magic_ok = is_plausible_dwg_magic(&buf);
    let version_code = if buf.len() >= 6 && &buf[0..4] == b"AC10" {
        Some(String::from_utf8_lossy(&buf[0..6]).into_owned())
    } else {
        None
    };
    let markers = scan_header_markers_via_hook(&buf);
    let tz = !markers.is_empty();
    (version_code, tz, markers, size, dwg_magic_ok)
}

/// Default ceiling on the number of entities that INSERT/MINSERT expansion may produce for a
/// single drawing. Real drawings stay orders of magnitude below this (largest public sample:
/// ~43k expanded entities); a few-KB nested-block "decompression bomb" (e.g. 4 inserts per block,
/// 12 levels = 16.7M leaves) would otherwise drive every expansion pipeline to unbounded memory.
/// Override with `MAIYULAO_CAD_MAX_EXPANDED=<n>` (0 disables the guard).
pub const DEFAULT_MAX_EXPANDED_ENTITIES: u64 = 2_000_000;

pub(crate) fn max_expanded_entities() -> u64 {
    std::env::var("MAIYULAO_CAD_MAX_EXPANDED")
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok())
        .unwrap_or(DEFAULT_MAX_EXPANDED_ENTITIES)
}

/// Upper-bound estimate of the entities produced by fully expanding every layout's INSERT /
/// MINSERT tree (memoized per block, cycle-safe, saturating, using the unified `check_block_expand`
/// depth & cycle guard and the same `MAX_MINSERT_DIM` clamping applied by every expansion pipeline).
/// Returns `(total_estimated_entities, non_pageable_model_expanded, clamped_minsert_count)`.
pub(crate) fn estimate_expanded_entities_with_clamped(doc: &CadDocument) -> (u64, u64, usize) {
    const MAX_ESTIMATOR_STEPS: usize = 250_000;
    const SATURATED_ESTIMATE: u64 = u64::MAX / 4;

    fn entity_cost(
        doc: &CadDocument,
        e: &EntityType,
        depth: usize,
        memo: &mut HashMap<(String, usize), (u64, usize)>,
        stack: &mut Vec<String>,
        steps: &mut usize,
    ) -> (u64, usize, Option<usize>) {
        if *steps >= MAX_ESTIMATOR_STEPS {
            return (SATURATED_ESTIMATE, 0, None);
        }
        *steps += 1;
        match e {
            other if cad_kernel::is_insert(other) => {
                let ins = cad_kernel::as_insert(other).unwrap();
                let (rows, cols, clamped) =
                    cad_kernel::minsert_grid_dims(ins, cad_kernel::MAX_MINSERT_DIM);
                let reps = (rows as u64).saturating_mul(cols as u64);
                let (per, inner_clamped, cycle_idx) =
                    block_cost(doc, &ins.block_name, depth, memo, stack, steps);
                let cost = 1u64
                    .saturating_add(reps.saturating_mul(per))
                    .saturating_add(ins.attributes.len() as u64);
                let clamped_total = usize::from(clamped).saturating_add(inner_clamped);
                (cost, clamped_total, cycle_idx)
            }
            _ => (1, 0, None),
        }
    }
    fn block_cost(
        doc: &CadDocument,
        name: &str,
        depth: usize,
        memo: &mut HashMap<(String, usize), (u64, usize)>,
        stack: &mut Vec<String>,
        steps: &mut usize,
    ) -> (u64, usize, Option<usize>) {
        if name.is_empty() {
            return (0, 0, None);
        }
        if depth >= MAX_BLOCK_DEPTH {
            // Depth truncation depends purely on `remaining_depth == 0`, never on ancestor
            // identity; keep memoization enabled for all `(block_key, remaining_depth)` ancestors.
            return (1, 0, None);
        }
        let key = name.to_ascii_lowercase();
        if let Some(cycle_idx) = stack.iter().position(|s| s == &key) {
            return (1, 0, Some(cycle_idx));
        }
        let rem = MAX_BLOCK_DEPTH - depth;
        if let Some(&(v, c)) = memo.get(&(key.clone(), rem)) {
            return (v, c, None);
        }
        if *steps >= MAX_ESTIMATOR_STEPS {
            return (SATURATED_ESTIMATE, 0, None);
        }
        let my_idx = stack.len();
        stack.push(key.clone());
        let mut total: u64 = 0;
        let mut clamped_total: usize = 0;
        let mut min_cycle: Option<usize> = None;
        if let Some(br) = doc.block_records.get(name) {
            for &h in &br.entity_handles {
                if let Some(be) = doc.get_entity(h) {
                    let (c, cl, cyc) = entity_cost(doc, be, depth + 1, memo, stack, steps);
                    total = total.saturating_add(c);
                    clamped_total = clamped_total.saturating_add(cl);
                    if let Some(idx) = cyc {
                        min_cycle = Some(min_cycle.map_or(idx, |cur| cur.min(idx)));
                    }
                }
            }
        }
        stack.pop();
        if *steps < MAX_ESTIMATOR_STEPS && min_cycle.is_none_or(|idx| idx >= my_idx) {
            memo.insert((key, rem), (total, clamped_total));
        }
        (total, clamped_total, min_cycle.filter(|&idx| idx < my_idx))
    }
    let mut memo: HashMap<(String, usize), (u64, usize)> = HashMap::new();
    let mut stack: Vec<String> = Vec::with_capacity(MAX_BLOCK_DEPTH + 1);
    let mut steps: usize = 0;
    let mut total: u64 = 0;
    let mut model_total: u64 = 0;
    let mut model_has_entities = false;
    let mut model_all_single_child_inserts = true;
    let mut clamped_total: usize = 0;
    for br in doc.block_records.iter() {
        let up = br.name.to_ascii_uppercase();
        let is_model = up.starts_with("*MODEL_SPACE");
        if !(is_model || up.starts_with("*PAPER_SPACE")) {
            continue;
        }
        for &h in &br.entity_handles {
            if let Some(e) = doc.get_entity(h) {
                let (c, cl, _) = entity_cost(doc, e, 0, &mut memo, &mut stack, &mut steps);
                total = total.saturating_add(c);
                clamped_total = clamped_total.saturating_add(cl);
                if is_model {
                    model_has_entities = true;
                    model_total = model_total.saturating_add(c);
                    if model_all_single_child_inserts {
                        let single_child_grid = cad_kernel::as_insert(e)
                            .and_then(|ins| cad_kernel::resolve_insert_block(doc, ins))
                            .is_some_and(|target| {
                                target.entity_handles.len() == 1
                                    && doc
                                        .get_entity(target.entity_handles[0])
                                        .is_some_and(|ce| !cad_kernel::is_insert(ce))
                            });
                        if !single_child_grid {
                            model_all_single_child_inserts = false;
                        }
                    }
                }
            }
        }
    }
    let non_pageable_model = if model_has_entities && model_all_single_child_inserts {
        0
    } else {
        model_total
    };
    (total, non_pageable_model, clamped_total)
}

/// Upper-bound estimate of the entities produced by fully expanding every layout's INSERT /
/// MINSERT tree (memoized per block, cycle-safe, saturating, using the unified `check_block_expand`
/// depth & cycle guard). Cost is O(entities + blocks), running before any geometry materialization.
pub fn estimate_expanded_entities(doc: &CadDocument) -> u64 {
    estimate_expanded_entities_with_clamped(doc).0
}

/// Fail fast (before any pipeline expands blocks) when the expansion estimate exceeds the budget.
pub fn check_expansion_budget(doc: &CadDocument) -> Result<u64, String> {
    let est = estimate_expanded_entities(doc);
    let budget = max_expanded_entities();
    if budget > 0 && est > budget {
        return Err(format!(
            "ExpansionBudgetExceeded: block (INSERT/MINSERT) expansion would produce ~{est} entities, \
             above the safety budget of {budget}; the file may be a nested-block bomb. \
             Set MAIYULAO_CAD_MAX_EXPANDED to raise or 0 to disable."
        ));
    }
    Ok(est)
}

pub(crate) fn max_ole_bytes() -> usize {
    std::env::var("MAIYULAO_CAD_MAX_OLE_BYTES")
        .ok()
        .and_then(|v| v.trim().parse::<usize>().ok())
        .unwrap_or(DEFAULT_MAX_OLE_BYTES)
}

/// Fail fast when an embedded OLE2FRAME payload exceeds the safety byte budget.
pub fn check_ole_budget(doc: &CadDocument) -> Result<(), String> {
    let limit = max_ole_bytes();
    if limit == 0 {
        return Ok(());
    }
    for e in doc.entities() {
        if let EntityType::Ole2Frame(ole) = e {
            let n = ole.encoded_payload().len();
            if n > limit {
                return Err(format!(
                    "ResourceLimitExceeded: OLE2FRAME payload size ({n} bytes) exceeds safety budget ({limit} bytes). \
                     Set MAIYULAO_CAD_MAX_OLE_BYTES to raise or 0 to disable."
                ));
            }
        }
    }
    Ok(())
}

/// Fast pre-flight scan of ASCII DXF files to block known upstream `acadrust-0.6.9` crashers /
/// allocation bombs before handing the file to `DxfReader`:
/// - Negative LTYPE group 73 (#864 panic via `i16 as usize` capacity overflow)
/// - Absurd declared counts on LTYPE / ACAD_TABLE / TABLECONTENT / ACDBASSOC* (#862 / #866)
/// - Oversized OLE2FRAME declared lengths or hex payloads (#980 / #1047)
///
/// Uses byte-based `read_until(b'\n')` so legacy non-UTF-8 (e.g. GBK) DXF lines never truncate
/// the scan, and returns `Ok(saw_geodata)` so downstream callers skip full-file GEODATA scans
/// on ordinary DXF drawings.
pub(crate) fn check_dxf_preflight_limits(path: &Path) -> Result<bool, String> {
    use std::io::{BufRead, BufReader};

    const MAX_LTYPE_ELEMS: i64 = 100_000;
    const MAX_DXF_FILE_BYTES: u64 = 512 * 1024 * 1024;
    let f = File::open(path).map_err(|e| format!("DxfReadError: {e}"))?;
    if let Ok(meta) = f.metadata() {
        if meta.len() > MAX_DXF_FILE_BYTES {
            return Err(format!(
                "ResourceLimitExceeded: DXF file size ({} bytes) exceeds safety limit ({MAX_DXF_FILE_BYTES})",
                meta.len()
            ));
        }
    }

    let mut reader = BufReader::with_capacity(64 * 1024, f);
    let mut code_buf = Vec::with_capacity(64);
    let n = reader.read_until(b'\n', &mut code_buf).unwrap_or(0);
    if n == 0 || code_buf.starts_with(b"AutoCAD Binary DXF") {
        return Ok(false);
    }

    let ole_limit = max_ole_bytes();

    let mut cur_kind = String::new();
    let mut cur_ole_bytes: usize = 0;
    let mut saw_geodata = false;
    let mut val_buf = Vec::with_capacity(256);

    loop {
        val_buf.clear();
        let vn = match reader.read_until(b'\n', &mut val_buf) {
            Ok(v) => v,
            Err(_) => break,
        };
        if vn == 0 {
            break;
        }
        let code_str = std::str::from_utf8(&code_buf).unwrap_or("").trim();
        if let Ok(code) = code_str.parse::<i32>() {
            let val_cow = String::from_utf8_lossy(&val_buf);
            let val = val_cow.trim();
            if code == 0 {
                cur_kind.clear();
                cur_kind.push_str(&val.to_ascii_uppercase());
                cur_ole_bytes = 0;
                if cur_kind == "GEODATA" {
                    saw_geodata = true;
                }
            } else if cur_kind == "LTYPE" && code == 73 {
                if let Ok(cnt) = val.parse::<i64>() {
                    if cnt < 0 {
                        return Err(format!(
                            "DxfReadError: invalid negative LTYPE element count (group 73 = {cnt})"
                        ));
                    }
                    if cnt > MAX_LTYPE_ELEMS {
                        return Err(format!(
                            "ResourceLimitExceeded: declared LTYPE element count ({cnt}) exceeds safety limit ({MAX_LTYPE_ELEMS})"
                        ));
                    }
                }
            } else if cur_kind == "OLE2FRAME" {
                if ole_limit > 0 {
                    if code == 90 {
                        if let Ok(declared) = val.parse::<i64>() {
                            if declared < 0 || (declared as usize) > ole_limit {
                                return Err(format!(
                                    "ResourceLimitExceeded: OLE2FRAME declared data length ({declared}) exceeds safety budget ({ole_limit} bytes)"
                                ));
                            }
                        }
                    } else if code == 310 {
                        cur_ole_bytes = cur_ole_bytes.saturating_add(val.len() / 2);
                        if cur_ole_bytes > ole_limit {
                            return Err(format!(
                                "ResourceLimitExceeded: OLE2FRAME hex payload exceeds safety budget ({ole_limit} bytes)"
                            ));
                        }
                    }
                }
            } else if cur_kind.starts_with("ACDBASSOC")
                && cur_kind != "ACDBASSOCPERSSUBENTMANAGER"
                && code == 90
            {
                // Guard against associative-network count bombs (e.g. 500M) without ever rejecting
                // legitimate `ACAD_TABLE` / `TABLECONTENT` integer cell values (group 91/92),
                // AutoCAD's `ACDBASSOCPERSSUBENTMANAGER` base subentity-ID sentinel (10^9), or
                // `AcDbAssocDependency::order` default sentinel (`i32::MAX` = 2147483647).
                const MAX_ASSOC_COUNT: i64 = 50_000_000;
                if let Ok(cnt) = val.parse::<i64>() {
                    let is_dep_order_sentinel =
                        cur_kind.ends_with("DEPENDENCY") && cnt == i32::MAX as i64;
                    if cnt > MAX_ASSOC_COUNT && !is_dep_order_sentinel {
                        return Err(format!(
                            "ResourceLimitExceeded: {cur_kind} declared count ({cnt}) exceeds safety limit ({MAX_ASSOC_COUNT})"
                        ));
                    }
                }
            }
        }
        code_buf.clear();
        match reader.read_until(b'\n', &mut code_buf) {
            Ok(0) | Err(_) => break,
            Ok(_) => {}
        }
    }
    Ok(saw_geodata)
}

pub fn load_cad_doc(path: &Path) -> Result<(CadDocument, ProbeInfo), String> {
    if !path.exists() {
        return Err(format!("FileNotFound: {}", path.display()));
    }
    let (ver, tz, markers, size, dwg_magic_ok) = scan_file_header(path);
    if size == 0 {
        return Err(format!("EmptyFile: {}", path.display()));
    }
    let ext = path
        .extension()
        .and_then(|s| s.to_str())
        .map(|s| s.to_ascii_lowercase())
        .unwrap_or_default();

    if ext == "dwg" && !dwg_magic_ok {
        return Err(
            "DwgReadError: unrecognized or encrypted DWG header (expected AC10xx signature)"
                .to_string(),
        );
    }

    let dxf_has_geodata_marker = if ext == "dxf" {
        check_dxf_preflight_limits(path)?
    } else {
        false
    };

    let _reading = crate::memory_budget::reading(size, ext == "dwg")?;
    let mut preserved_auxiliary_records = None;
    let res = panic::catch_unwind(AssertUnwindSafe(|| -> Result<(CadDocument, usize, usize, usize), String> {
        if ext == "dwg" {
            let max_dwg_bytes = parse_cache_budget_bytes("CADPEEK_MAX_DWG_DECOMPRESSED_MB", 512);
            let opts = acadrust::io::dwg::DwgReadOptions::failsafe()
                .with_max_decompressed_bytes(max_dwg_bytes);
            let mut r = DwgReader::from_file_with_options(path, opts).map_err(|e| format!("{e}"))?;
            let out = r.read_with_stats().map_err(|e| format!("{e}"))?;
            if out.stats.skipped_source_records > 0 || out.stats.recovered_errors > 0 {
                // Route damaged DWGs through `acadrust::io::recover::RecoverOutcome` so native
                // conservative database repair fixes broken handles, owners, and tables.
                let rec = acadrust::RecoverOutcome::from_read_outcome(out).map_err(|e| {
                    format!("DwgRecoveryFailed: {e}")
                })?;
                let stats = &rec.stats;
                if stats.stream_completed
                    && stats.record_stream_read
                    && stats.skipped_source_records == 0
                    && stats.recovered_errors > 0
                    && rec.repair.actions.is_empty()
                    && stats.recovered_errors == stats.diagnostics.len()
                    && stats.diagnostics.iter().all(|d| {
                        d.code == "auxiliary-object-preserved"
                            && matches!(d.record_type.as_deref(), Some(
                                "ACDBVIEWREP" | "ACDBVIEWREPMODELSPACESOURCE" | "ACDBASSOCEDGEACTIONPARAM"
                            ))
                    })
                {
                    preserved_auxiliary_records = Some(stats.recovered_errors);
                }
                Ok((
                    rec.document,
                    rec.stats.skipped_source_records,
                    rec.stats.recovered_errors.saturating_add(rec.repair.actions.len()),
                    rec.stats.diagnostics.len(),
                ))
            } else {
                Ok((
                    out.document,
                    out.stats.skipped_source_records,
                    out.stats.recovered_errors,
                    out.stats.diagnostics.len(),
                ))
            }
        } else if ext == "dxf" {
            let r = DxfReader::from_file(path)
                .map_err(|e| format!("{e}"))?
                .with_configuration(DxfReaderConfiguration {
                    failsafe: true,
                    ..Default::default()
                });
            let out = r.read_with_stats().map_err(|e| format!("{e}"))?;
            if out.stats.skipped_source_records > 0 || out.stats.recovered_errors > 0 {
                if let Ok(rec) = acadrust::RecoverOutcome::from_read_outcome(out) {
                    return Ok((
                        rec.document,
                        rec.stats.skipped_source_records,
                        rec.stats.recovered_errors.saturating_add(rec.repair.actions.len()),
                        rec.stats.diagnostics.len(),
                    ));
                }
                return Err("DxfRecoveryFailed: no usable drawing data after recovery".to_string());
            }
            Ok((
                out.document,
                out.stats.skipped_source_records,
                out.stats.recovered_errors,
                out.stats.diagnostics.len(),
            ))
        } else {
            Err(format!("Unsupported extension: .{ext}"))
        }
    }));

    match res {
        Err(_) => Err("acadrust panicked while reading CAD file".to_string()),
        Ok(Err(e)) => Err(e),
        Ok(Ok((doc, skipped, recovered, diag_count))) => {
            let mut tz = tz;
            let mut markers = markers;
            let mut seen_markers: HashSet<String> = markers.iter().cloned().collect();
            let mut unknown_entities = 0usize;
            let mut extended_entities = 0usize;
            let mut invalid_entities = 0usize;
            let mut invalid_entity_samples: Vec<String> = Vec::new();
            cad_trace!(
                "dwg.recover",
                "ext" => &ext,
                "skipped_records" => skipped,
                "recovered_errors" => recovered,
                "diagnostics" => diag_count
            );
            for e in doc.entities() {
                if entity_has_invalid_coords(e) {
                    invalid_entities += 1;
                    if invalid_entity_samples.len() < 16 {
                        invalid_entity_samples.push(format!(
                            "{:X}:{}",
                            e.common().handle.value(),
                            dxftype_name(e)
                        ));
                    }
                }
                match e {
                    EntityType::Table(table) => {
                        let columns = table.rows.iter().map(|r| r.cells.len()).max()
                            .unwrap_or(0).max(table.columns.len());
                        if table.rows.len().saturating_mul(columns) > hatch_table::MAX_TABLE_LAYOUT_CELLS {
                            return Err("ResourceLimitExceeded: table exceeds cell budget".into());
                        }
                    }
                    EntityType::Unknown(u) => {
                        unknown_entities += 1;
                        if is_proprietary_class_name_via_hook(&u.dxf_name) {
                            tz = true;
                            if seen_markers.insert(u.dxf_name.clone()) && markers.len() < 16 {
                                markers.push(u.dxf_name.clone());
                            }
                        }
                    }
                    EntityType::Extended(ext) => {
                        extended_entities += 1;
                        if let acadrust::entities::ExtendedEntityData::Proxy(ref p) = ext.data {
                            if is_proprietary_class_name_via_hook(&p.dxf_subclass) {
                                tz = true;
                                if seen_markers.insert(p.dxf_subclass.clone()) && markers.len() < 16 {
                                    markers.push(p.dxf_subclass.clone());
                                }
                            }
                        }
                    }
                    _ => {}
                }
            }
            let (est, _non_pageable_model_expanded, minsert_clamped_count) =
                estimate_expanded_entities_with_clamped(&doc);
            let budget = max_expanded_entities();
            if budget > 0 && est > budget {
                return Err(format!(
                    "ExpansionBudgetExceeded: block (INSERT/MINSERT) expansion would produce ~{est} entities, \
                     above the safety budget of {budget}; the file may be a nested-block bomb. \
                     Set MAIYULAO_CAD_MAX_EXPANDED to raise or 0 to disable."
                ));
            }
            let probe = ProbeInfo {
                version_code: ver,
                tianzheng_suspected: tz,
                tianzheng_markers: markers,
                file_size_bytes: size,
                skipped_records: skipped,
                recovered_errors: recovered,
                preserved_auxiliary_records,
                unknown_entities,
                extended_entities,
                diag_count,
                invalid_entities,
                invalid_entity_samples,
                minsert_clamped_count,
                dxf_has_geodata_marker,
            };
            check_ole_budget(&doc)?;
            if size >= TRIM_EVICT_THRESHOLD_BYTES as u64 {
                crate::maybe_trim_heap(60_000);
            }
            Ok((doc, probe))
        }
    }
}

// ---------------------------------------------------------------------------
// Thread-safe 8-slot + byte-budgeted LRU CadDocument cache (keyed by path + mtime + size)
// ---------------------------------------------------------------------------
pub(crate) const DEFAULT_DOC_CACHE_MB: usize = 192;
pub(crate) const TRIM_EVICT_THRESHOLD_BYTES: usize = 16 * 1024 * 1024;

#[derive(Clone)]
pub struct CachedCadDoc {
    pub doc: Arc<CadDocument>,
    pub probe: ProbeInfo,
    pub decode_ctx: Arc<crate::decode_ctx::DocDecodeCtx>,
    pub(crate) _mem_lease: Arc<crate::memory_budget::Lease>,
}

pub(crate) fn parse_cache_budget_bytes(env_var: &str, default_mb: usize) -> usize {
    let mb = std::env::var(env_var)
        .ok()
        .and_then(|v| v.trim().parse::<usize>().ok())
        .unwrap_or(default_mb);
    mb.saturating_mul(1024 * 1024)
}

/// Structural resident-memory estimate for a loaded `CadDocument`.
/// Accounts for tables, entities, text/attribute strings, dense hatches, polyline vertices,
/// proxy/raw payloads, objects, and handle/stream indices without inflating large low-density DWGs by 20x.
pub(crate) fn estimate_doc_bytes_for_doc(file_size_bytes: u64, doc: &CadDocument) -> usize {
    let is_dwg = doc.dwg_source_version.is_some();
    let by_file_floor = usize::try_from(file_size_bytes)
        .unwrap_or(usize::MAX)
        .saturating_mul(if is_dwg { 3 } else { 2 });
    let mut structural = doc
        .entities()
        .count()
        .saturating_mul(std::mem::size_of::<EntityType>() + 448)
        .saturating_add(doc.objects.len().saturating_mul(768))
        .saturating_add(doc.object_xdata.len().saturating_mul(160))
        .saturating_add(doc.block_records.len().saturating_mul(256))
        .saturating_add(doc.layers.len().saturating_mul(256))
        .saturating_add(doc.text_styles.len().saturating_mul(128))
        .saturating_add(doc.dim_styles.len().saturating_mul(256))
        .saturating_add(doc.line_types.len().saturating_mul(128));
    for e in doc.entities() {
        structural = structural.saturating_add(e.common().layer.capacity());
        if let Some(ref gd) = e.common().graphic_data {
            structural = structural.saturating_add(gd.len());
        }
        if let Some(ins) = cad_kernel::as_insert(e) {
            structural = structural
                .saturating_add(ins.block_name.capacity())
                .saturating_add(ins.attributes.len().saturating_mul(320));
            continue;
        }
        match e {
            EntityType::Hatch(h) => {
                structural = structural.saturating_add(h.paths.len().saturating_mul(256));
            }
            EntityType::LwPolyline(lp) => {
                structural = structural.saturating_add(lp.vertices.len().saturating_mul(40));
            }
            EntityType::Polyline2D(p) => {
                structural = structural.saturating_add(p.vertices.len().saturating_mul(48));
            }
            EntityType::Polyline3D(p) => {
                structural = structural.saturating_add(p.vertices.len().saturating_mul(48));
            }
            EntityType::Spline(sp) => {
                structural = structural.saturating_add(
                    sp.control_points
                        .len()
                        .saturating_add(sp.fit_points.len())
                        .saturating_add(sp.knots.len())
                        .saturating_mul(32),
                );
            }
            EntityType::Text(t) => {
                structural = structural.saturating_add(t.value.capacity());
            }
            EntityType::MText(m) => {
                structural = structural.saturating_add(m.value.capacity());
            }
            EntityType::Unknown(u) => {
                structural = structural.saturating_add(u.raw_dwg_data.as_ref().map_or(0, Vec::len));
            }
            EntityType::Extended(ex) => {
                if let acadrust::entities::ExtendedEntityData::Arch(a) = &ex.data {
                    structural =
                        structural.saturating_add(a.raw_dwg_data.as_ref().map_or(0, Vec::len));
                }
            }
            _ => {}
        }
    }
    for o in doc.objects.values() {
        match o {
            acadrust::objects::ObjectType::Unknown { raw_dwg_data, .. } => {
                structural = structural.saturating_add(raw_dwg_data.as_ref().map_or(0, Vec::len));
            }
            acadrust::objects::ObjectType::Arch(a) => {
                structural = structural.saturating_add(a.raw_dwg_data.as_ref().map_or(0, Vec::len));
            }
            _ => {}
        }
    }
    by_file_floor.max(structural)
}

use crate::cache_version::{FileVersion, KeyLocks, MAX_LOAD_ATTEMPTS};

pub(crate) struct DocCacheEntry {
    pub(crate) canon_path: String,
    pub(crate) raw_path: String,
    pub(crate) version: FileVersion,
    pub(crate) est_bytes: usize,
    pub(crate) cached: Arc<CachedCadDoc>,
}

pub(crate) type DocLruCache = crate::cache_version::BudgetCache<DocCacheEntry>;

impl crate::cache_version::CacheEntry for DocCacheEntry {
    fn conflicts(&self, other: &Self) -> bool {
        self.canon_path == other.canon_path || self.raw_path == other.raw_path
    }

    fn estimated_bytes(&self) -> usize {
        self.est_bytes
    }
}

impl DocLruCache {
    pub(crate) fn get_matching(
        &mut self,
        raw_path: &str,
        canon_path: &str,
        version: FileVersion,
    ) -> Option<Arc<CachedCadDoc>> {
        // Decode context can depend on the directory used to open a symlink.
        let entry = self.promote(|e| {
            e.canon_path == canon_path && e.raw_path == raw_path && e.version.same_content(version)
        })?;
        entry.version = version;
        Some(Arc::clone(&entry.cached))
    }
}

pub(crate) static CORE_DOC_CACHE: OnceLock<Mutex<DocLruCache>> = OnceLock::new();

static DOC_INFLIGHT_LOCKS: KeyLocks = KeyLocks::new();

fn lock_doc_cache(m: &Mutex<DocLruCache>) -> std::sync::MutexGuard<'_, DocLruCache> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

#[cfg(test)]
pub(crate) fn doc_cache_contains_path_for_test(path_str: &str) -> bool {
    let canon = fs::canonicalize(path_str)
        .map(|p| p.to_string_lossy().into_owned())
        .unwrap_or_else(|_| path_str.to_string());
    CORE_DOC_CACHE
        .get()
        .map(|m| {
            let g = lock_doc_cache(m);
            g.entries
                .iter()
                .any(|e| e.raw_path == path_str || e.canon_path == canon)
        })
        .unwrap_or(false)
}

pub fn clear_cad_doc_cache() {
    let evicted = CORE_DOC_CACHE
        .get()
        .map(|m| lock_doc_cache(m).clear())
        .unwrap_or_default();
    let large_evicted = evicted
        .iter()
        .any(|e| e.est_bytes >= TRIM_EVICT_THRESHOLD_BYTES);
    drop(evicted);
    if large_evicted {
        maybe_trim_heap(60_000);
    }
}

pub fn load_cad_doc_cached_with_hit(path_str: &str) -> Result<(Arc<CachedCadDoc>, bool), String> {
    load_versioned_doc(path_str, None).map(|(doc, hit, _)| (doc, hit))
}

struct RequestSnapshot {
    path: String,
    loaded: Option<(Arc<CachedCadDoc>, FileVersion)>,
}

thread_local! {
    static REQUEST_SNAPSHOT: std::cell::RefCell<Option<RequestSnapshot>> = const { std::cell::RefCell::new(None) };
}

/// Reuse one host document during synchronous layout selection, query, measurement and
/// result enrichment. XREFs and other requests retain normal LRU semantics.
pub fn with_request_snapshot<T>(path: &str, run: impl FnOnce() -> T) -> T {
    struct Restore(Option<RequestSnapshot>);
    impl Drop for Restore {
        fn drop(&mut self) {
            REQUEST_SNAPSHOT.replace(self.0.take());
        }
    }
    let _restore = Restore(REQUEST_SNAPSHOT.replace(Some(RequestSnapshot {
        path: path.to_owned(),
        loaded: None,
    })));
    run()
}

pub(crate) fn load_versioned_doc(
    path_str: &str,
    known: Option<FileVersion>,
) -> Result<(Arc<CachedCadDoc>, bool, FileVersion), String> {
    let scoped = REQUEST_SNAPSHOT.with_borrow(|slot| {
        slot.as_ref().filter(|s| s.path == path_str).map(|s| s.loaded.clone())
    });
    if let Some(Some((doc, version))) = scoped {
        crate::cache_version::check_cancelled()?;
        if !version.unchanged(Path::new(path_str)) {
            return Err("InputChanged: drawing changed during request".into());
        }
        return Ok((doc, true, version));
    }
    let result = load_versioned_doc_inner(path_str, known)?;
    if scoped.is_some() {
        REQUEST_SNAPSHOT.with_borrow_mut(|slot| {
            if let Some(s) = slot {
                s.loaded = Some((Arc::clone(&result.0), result.2));
            }
        });
    }
    Ok(result)
}

fn load_versioned_doc_inner(
    path_str: &str,
    known: Option<FileVersion>,
) -> Result<(Arc<CachedCadDoc>, bool, FileVersion), String> {
    let path = Path::new(path_str);
    let budget = parse_cache_budget_bytes("CADPEEK_DOC_CACHE_MB", DEFAULT_DOC_CACHE_MB);
    let cache = CORE_DOC_CACHE.get_or_init(|| Mutex::new(DocLruCache::new()));
    let generation = lock_doc_cache(cache).generation;

    for _ in 0..MAX_LOAD_ATTEMPTS {
        let canonical = fs::canonicalize(path)
            .map_err(|_| format!("FileNotFound: {}", path.display()))?;
        let canon_path = canonical.to_string_lossy().into_owned();
        let key_lock = DOC_INFLIGHT_LOCKS.acquire(&canon_path);
        let _guard = crate::cache_version::wait_for_key(&key_lock)?;
        if fs::canonicalize(path).ok().as_ref() != Some(&canonical) {
            continue;
        }
        let previous = lock_doc_cache(cache).entries.iter()
            .find(|e| e.canon_path == canon_path && e.raw_path == path_str)
            .map(|e| e.version);
        let version = FileVersion::read(path, known.or(previous))?;
        if budget != 0 {
            let mut lru = lock_doc_cache(cache);
            if let Some(hit) = lru.get_matching(path_str, &canon_path, version) {
                return Ok((hit, true, version));
            }
        }

        let loaded = load_cad_doc(path);
        crate::cache_version::check_cancelled()?;
        if !version.unchanged(path) || fs::canonicalize(path).ok().as_ref() != Some(&canonical) {
            continue;
        }
        let (doc, probe) = loaded?;
        let est_bytes = estimate_doc_bytes_for_doc(probe.file_size_bytes, &doc);
        let mem_lease = Arc::new(crate::memory_budget::reserve_shared("cached document", est_bytes)?);
        let non_pageable_model_expanded = estimate_expanded_entities_with_clamped(&doc).1;
        if non_pageable_model_expanded > 0 {
            // Pre-flight admission for full Model materialization (`SceneEntity` + spatial R-trees)
            // so non-pageable high-expansion drawings fail fast before allocating >1.5 GiB of rows.
            let ws_bytes = usize::try_from(non_pageable_model_expanded)
                .unwrap_or(usize::MAX)
                .saturating_mul(1408);
            let _ws_guard = crate::memory_budget::reserve("expanded scene workspace", ws_bytes)?;
        }
        let decode_ctx = crate::decode_ctx::DocDecodeCtx::from_doc(&doc, Some(path));
        let cached = Arc::new(CachedCadDoc {
            doc: Arc::new(doc),
            probe,
            decode_ctx,
            _mem_lease: mem_lease,
        });
        let evicted = {
            let mut lru = lock_doc_cache(cache);
            if generation != lru.generation {
                Vec::new()
            } else {
                lru.insert_with_budget(DocCacheEntry {
                    canon_path,
                    raw_path: path_str.to_owned(),
                    version,
                    est_bytes,
                    cached: Arc::clone(&cached),
                }, budget)
            }
        };
        drop(_guard);
        let large_evicted = evicted.iter().any(|e| e.est_bytes >= TRIM_EVICT_THRESHOLD_BYTES);
        drop(evicted);
        if large_evicted {
            maybe_trim_heap(60_000);
        }
        return Ok((cached, false, version));
    }
    Err("InputChanged: file changed repeatedly during CAD loading".to_owned())
}

pub fn load_cad_doc_cached(path: &str) -> Result<Arc<CachedCadDoc>, String> {
    load_cad_doc_cached_with_hit(path).map(|(c, _)| c)
}

// ---------------------------------------------------------------------------
// Layer states, layout resolution, UCS rotation & OCS helpers
// (LayerState & build_layer_states live in `cad_kernel::expander`.)
// ---------------------------------------------------------------------------

/// Zero-alloc stack-buffer ASCII case-insensitive lookup in a lowercase-keyed `HashMap`.
#[inline]
pub(crate) fn get_ascii_ci<'a, V>(map: &'a HashMap<String, V>, key: &str) -> Option<&'a V> {
    if key.len() <= 128 && key.is_ascii() {
        let mut buf = [0u8; 128];
        for (dst, &src) in buf.iter_mut().zip(key.as_bytes()) {
            *dst = src.to_ascii_lowercase();
        }
        // SAFETY: ASCII lowercase transformation preserves valid UTF-8.
        let low = unsafe { std::str::from_utf8_unchecked(&buf[..key.len()]) };
        map.get(low)
    } else if !key.bytes().any(|b| b.is_ascii_uppercase()) {
        map.get(key)
    } else {
        map.get(&key.to_ascii_lowercase())
    }
}

pub fn entity_is_visible(e: &EntityType, layer_states: &HashMap<String, LayerState>) -> bool {
    let c = e.common();
    if c.invisible {
        return false;
    }
    get_ascii_ci(layer_states, &c.layer)
        .map(|ls| ls.visible)
        .unwrap_or(true)
}

pub fn entity_aci_rs(e: &EntityType, layer_states: &HashMap<String, LayerState>) -> u16 {
    let c = e.common();
    match c.color {
        Color::ByLayer => get_ascii_ci(layer_states, &c.layer)
            .map(|ls| ls.aci)
            .unwrap_or(7),
        Color::ByBlock => 7,
        _ => c.color.index().unwrap_or(7),
    }
}

pub fn rot_xy(x: f64, y: f64, cos_a: f64, sin_a: f64) -> (f64, f64) {
    (x * cos_a - y * sin_a, x * sin_a + y * cos_a)
}

/// Canonical 2D affine matrix composition for an `Insert` entity inside a parent `[a, b, c, d, tx, ty]`
/// frame, delegated directly to the single SE(3) `transform::Mat4` chain.
#[inline]
pub(crate) fn compose_insert_mat_2d(
    parent: [f64; 6],
    ins: &acadrust::entities::Insert,
    br: &acadrust::tables::BlockRecord,
) -> [f64; 6] {
    crate::transform::Mat4::from_affine2d(parent)
        .child_insert_matrix(ins, br.base_point, 0, 0, None)
        .to_affine2d()
}

/// Compute scale-adaptive GD&T `TOLERANCE` (FCF) text height from `$DIMTXT * $DIMSCALE`
/// (falling back to `$INSUNITS`-scaled 2.5 mm without any hardcoded millimeter floor).
#[inline]
pub(crate) fn tolerance_text_height_world(doc: &CadDocument) -> f64 {
    let raw_txt = doc.header.dim_text_height.abs();
    let raw_scale = doc.header.dim_scale.abs();
    let dim_scale = if raw_scale.is_finite() && raw_scale > 1e-9 {
        raw_scale
    } else {
        1.0
    };
    if raw_txt.is_finite() && raw_txt > 1e-6 {
        return (raw_txt * dim_scale).max(1e-5);
    }
    let unit_default = DrawingScaleContext::insunits_scale_to_mm(doc.header.insertion_units)
        .map(|mm_per_unit| 2.5 / mm_per_unit)
        .unwrap_or(2.5);
    (unit_default * dim_scale).max(1e-5)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dwg_magic_accepts_ac10_and_legacy_headers_and_rejects_opaque_containers() {
        assert!(is_plausible_dwg_magic(b"AC1015\x00\x00"));
        assert!(is_plausible_dwg_magic(b"AC1032\x00\x00"));
        assert!(is_plausible_dwg_magic(b"AC1.40\x00\x00"));
        assert!(is_plausible_dwg_magic(b"MC0.0\x00\x00\x00"));
        assert!(!is_plausible_dwg_magic(b"AC10"));
        assert!(!is_plausible_dwg_magic(&[0xDE, 0xAD, 0xBE, 0xEF, 0x00, 0x01, 0x02]));
        assert!(!is_plausible_dwg_magic(b"\x89PNG\r\n\x1a\n"));
    }

    #[test]
    fn non_pageable_model_expansion_exempts_pure_single_child_grids_only() {
        // 1. Pure single-child MINSERT grid: array_page can materialize a single page, so
        //    non_pageable_model_expanded must be 0 even when total expanded count is large.
        let grid_dxf = concat!(
            "0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1015\n0\nENDSEC\n",
            "0\nSECTION\n2\nBLOCKS\n",
            "0\nBLOCK\n8\n0\n2\nCELL1\n70\n0\n10\n0\n20\n0\n30\n0\n3\nCELL1\n1\n\n",
            "0\nLINE\n8\n0\n10\n0\n20\n0\n30\n0\n11\n1\n21\n0\n31\n0\n",
            "0\nENDBLK\n8\n0\n",
            "0\nENDSEC\n0\nSECTION\n2\nENTITIES\n",
            "0\nINSERT\n8\n0\n2\nCELL1\n10\n0\n20\n0\n30\n0\n70\n50\n71\n40\n44\n2\n45\n2\n",
            "0\nENDSEC\n0\nEOF\n",
        );
        let dir = tempfile::tempdir().unwrap();
        let grid_path = dir.path().join("pure_grid.dxf");
        fs::write(&grid_path, grid_dxf).unwrap();
        let (grid_doc, _) = load_cad_doc(&grid_path).unwrap();
        let (total_g, non_pageable_g, _) = estimate_expanded_entities_with_clamped(&grid_doc);
        assert!(total_g >= 2000, "expected >=2000 expanded cells, got {total_g}");
        assert_eq!(non_pageable_g, 0, "pure single-child grid must remain pageable");

        // 2. Adding a non-grid top-level LINE disables pure array paging -> full model count charged.
        let mixed_dxf = concat!(
            "0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1015\n0\nENDSEC\n",
            "0\nSECTION\n2\nBLOCKS\n",
            "0\nBLOCK\n8\n0\n2\nCELL1\n70\n0\n10\n0\n20\n0\n30\n0\n3\nCELL1\n1\n\n",
            "0\nLINE\n8\n0\n10\n0\n20\n0\n30\n0\n11\n1\n21\n0\n31\n0\n",
            "0\nENDBLK\n8\n0\n",
            "0\nENDSEC\n0\nSECTION\n2\nENTITIES\n",
            "0\nINSERT\n8\n0\n2\nCELL1\n10\n0\n20\n0\n30\n0\n70\n50\n71\n40\n44\n2\n45\n2\n",
            "0\nLINE\n8\n0\n10\n0\n20\n5\n30\n0\n11\n10\n21\n5\n31\n0\n",
            "0\nENDSEC\n0\nEOF\n",
        );
        let mixed_path = dir.path().join("mixed_grid.dxf");
        fs::write(&mixed_path, mixed_dxf).unwrap();
        let (mixed_doc, _) = load_cad_doc(&mixed_path).unwrap();
        let (total_m, non_pageable_m, _) = estimate_expanded_entities_with_clamped(&mixed_doc);
        assert_eq!(non_pageable_m, total_m);
        assert!(non_pageable_m >= 2001);
    }

    #[test]
    fn deep_branching_block_dag_estimator_memoizes_past_max_block_depth() {
        let mut dxf = String::from(
            "0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1015\n0\nENDSEC\n0\nSECTION\n2\nBLOCKS\n",
        );
        dxf.push_str(
            "0\nBLOCK\n8\n0\n2\nL0\n70\n0\n10\n0\n20\n0\n30\n0\n3\nL0\n1\n\n\
             0\nLINE\n8\n0\n10\n0\n20\n0\n30\n0\n11\n1\n21\n0\n31\n0\n0\nENDBLK\n8\n0\n",
        );
        for i in 1..=70 {
            let prev = i - 1;
            dxf.push_str(&format!(
                "0\nBLOCK\n8\n0\n2\nL{i}\n70\n0\n10\n0\n20\n0\n30\n0\n3\nL{i}\n1\n\n\
                 0\nINSERT\n8\n0\n2\nL{prev}\n10\n0\n20\n0\n30\n0\n\
                 0\nINSERT\n8\n0\n2\nL{prev}\n10\n5\n20\n0\n30\n0\n\
                 0\nENDBLK\n8\n0\n"
            ));
        }
        dxf.push_str(
            "0\nENDSEC\n0\nSECTION\n2\nENTITIES\n\
             0\nINSERT\n8\n0\n2\nL70\n10\n0\n20\n0\n30\n0\n\
             0\nENDSEC\n0\nEOF\n",
        );
        let dir = tempfile::tempdir().unwrap();
        let p = dir.path().join("neg_dag_d70_f2.dxf");
        fs::write(&p, dxf).unwrap();
        let t0 = std::time::Instant::now();
        let err = load_cad_doc(&p).err().expect("must fail expansion budget");
        assert!(
            t0.elapsed().as_millis() < 1000,
            "estimator took too long: {:?}",
            t0.elapsed()
        );
        assert!(err.contains("ExpansionBudgetExceeded"), "unexpected err: {err}");
    }

    #[test]
    fn binary_dxf_enforces_512mib_preflight_size_cap() {
        let dir = tempfile::tempdir().unwrap();
        let p = dir.path().join("sparse_bomb_bin.dxf");
        let f = File::create(&p).unwrap();
        use std::io::Write;
        let mut f = f;
        f.write_all(b"AutoCAD Binary DXF\r\n\x1a\x00").unwrap();
        f.set_len(512 * 1024 * 1024 + 4096).unwrap();
        drop(f);
        let err = check_dxf_preflight_limits(&p)
            .err()
            .expect("oversized binary DXF must be rejected by preflight");
        assert!(
            err.contains("ResourceLimitExceeded") && err.contains("DXF file size"),
            "unexpected preflight error: {err}"
        );
    }
}

