//! 布局解析 provenance 与 UCS 自动检测（进程内 pub API）。
//! 被测：resolve_active_layout_with_reason / resolve_measure_layout_with_reason（$TILEMODE、活动
//! *Paper_Space 绑定、空 Model 回退、最丰富布局回退、显式 / 未知布局、并列稳定）与 detect_ucs_deg
//! （floor(45%) + 最少 3 个阈值、near_zero 严格多数、±5° 窗口、非 Model 布局、镜像 INSERT）。
//! 合成 ASCII DXF 写入每个测试独立的 TempDir；
//! 公开样本只读加载（load_cad_doc 不写文件）。
//! 避开以下已知缺陷，修复前不对其断言：UCS 旋转路径下多段线 bulge 被忽略、ARC 只取 9 个采样点（因此
//! UCS 图不含 bulge 多段线 / ARC）；顶层 INSERT 的 ATTRIB 不检查图层冻结 / 关闭与不可见标志（不用
//! ATTRIB）；文字 bbox 估计使用绝对世界单位阈值，smart bbox 在可见实体 ≤4 时丢弃顶层非 INSERT 实体、
//! 主簇并列时按 HashMap 迭代顺序取舍（不断言文字 bbox / smart bbox）；CLI measure --instances 与默认
//! 统计在 layout=auto 下解析到不同布局（直接调用解析函数）；$TILEMODE=0 且所有图纸空间为空时回落 Model
//! 却返回 reason "tilemode_1_model"；镜像 INSERT 内文字自身旋转 ≠0 时仍按 +θ 计票（只对插入旋转取负）。
//! 并列回退的具体胜者无契约，同样不断言。
use _rust_core::{
    build_layer_states, detect_ucs_deg, inspect_impl, load_cad_doc,
    resolve_active_layout_with_reason, resolve_measure_layout_with_reason,
};
use std::path::{Path, PathBuf};
use tempfile::TempDir;

/// 进程内调用直接读取本测试进程的环境变量（如 CADPEEK_NODING_BUDGET_MS、CADPEEK_DOC_CACHE_MB、
/// CADPEEK_TRACE_JSONL、MAIYULAO_CAD_MAX_EXPANDED），它们会改变结果或把文件写到临时目录之外。
/// 测试不修改进程环境，只做只读前置检查。CADPEEK_GIT_HEAD / CADPEEK_SRC_HASH / CADPEEK_BUILD_ID
/// 除外：它们由 build.rs 经 cargo:rustc-env 注入，cargo test 运行测试时也会带入进程环境，生产代码
/// 只在编译期用 env! 读取。
fn assert_no_cadpeek_env() {
    const BUILD_ENV: [&str; 3] = ["CADPEEK_GIT_HEAD", "CADPEEK_SRC_HASH", "CADPEEK_BUILD_ID"];
    let set: Vec<String> = std::env::vars_os()
        .map(|(k, _)| k.to_string_lossy().into_owned())
        .filter(|k| k.starts_with("CADPEEK_") || k.starts_with("MAIYULAO_"))
        .filter(|k| !BUILD_ENV.contains(&k.as_str()))
        .collect();
    assert!(
        set.is_empty(),
        "进程内测试要求环境中没有 CADPEEK_*/MAIYULAO_* 变量，请在未设置这些变量的环境中运行：{set:?}"
    );
}

/// $UCSXDIR 字面量：30° 与 330°（= -30°）。
const U30: (&str, &str) = ("0.8660254037844387", "0.5");
const U330: (&str, &str) = ("0.8660254037844387", "-0.5");

/// 默认 Layout1（绑定 *Paper_Space，实体用 67=1 写在 ENTITIES）之外的图纸空间布局：
/// br = 块记录句柄，lh = LAYOUT 对象句柄，块名为 *Paper_Space{suffix}，块内 lines 条 LINE。
struct ExtraLayout {
    name: &'static str,
    tab: i32,
    lines: usize,
    br: &'static str,
    lh: &'static str,
    suffix: &'static str,
}

fn line(x0: usize, y0: usize, x1: usize, y1: usize, extra: &str) -> String {
    format!("0\nLINE\n{extra}8\n0\n10\n{x0}\n20\n{y0}\n30\n0\n11\n{x1}\n21\n{y1}\n31\n0\n")
}

/// 多布局图：Model（model_lines 条 LINE）+ Layout1/*Paper_Space（ps_lines 条 67=1 的 LINE）
/// + extra 布局；reverse_objects 把 OBJECTS 中的 LAYOUT 逆序写出。
fn layout_dxf(
    tilemode: i32,
    model_lines: usize,
    ps_lines: usize,
    extra: &[ExtraLayout],
    reverse_objects: bool,
) -> String {
    let mut s = format!(
        "0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1015\n9\n$TILEMODE\n70\n{tilemode}\n0\nENDSEC\n"
    );
    s.push_str(&format!(
        "0\nSECTION\n2\nTABLES\n0\nTABLE\n2\nBLOCK_RECORD\n70\n{}\n",
        2 + extra.len()
    ));
    s.push_str("0\nBLOCK_RECORD\n5\n17\n100\nAcDbSymbolTableRecord\n100\nAcDbBlockTableRecord\n2\n*Model_Space\n340\n1A\n");
    s.push_str("0\nBLOCK_RECORD\n5\n1B\n100\nAcDbSymbolTableRecord\n100\nAcDbBlockTableRecord\n2\n*Paper_Space\n340\n1E\n");
    for e in extra {
        s.push_str(&format!(
            "0\nBLOCK_RECORD\n5\n{}\n100\nAcDbSymbolTableRecord\n100\nAcDbBlockTableRecord\n2\n*Paper_Space{}\n340\n{}\n",
            e.br, e.suffix, e.lh
        ));
    }
    s.push_str("0\nENDTAB\n0\nENDSEC\n0\nSECTION\n2\nBLOCKS\n");
    for e in extra {
        s.push_str(&format!(
            "0\nBLOCK\n330\n{br}\n8\n0\n2\n*Paper_Space{sfx}\n70\n0\n10\n0\n20\n0\n30\n0\n3\n*Paper_Space{sfx}\n1\n\n",
            br = e.br,
            sfx = e.suffix
        ));
        for i in 0..e.lines {
            s.push_str(&line(i * 20, 200, i * 20 + 8, 208, &format!("330\n{}\n67\n1\n", e.br)));
        }
        s.push_str(&format!("0\nENDBLK\n330\n{}\n8\n0\n", e.br));
    }
    s.push_str("0\nENDSEC\n0\nSECTION\n2\nENTITIES\n");
    for i in 0..model_lines {
        s.push_str(&line(i * 10, 0, i * 10 + 5, 5, ""));
    }
    for i in 0..ps_lines {
        s.push_str(&line(i * 20, 100, i * 20 + 8, 108, "67\n1\n"));
    }
    s.push_str("0\nENDSEC\n0\nSECTION\n2\nOBJECTS\n");
    s.push_str("0\nDICTIONARY\n5\nC\n330\n0\n100\nAcDbDictionary\n3\nACAD_LAYOUT\n350\n1A0\n");
    let mut all: Vec<(&str, &str, &str, i32)> =
        vec![("Model", "1A", "17", 0), ("Layout1", "1E", "1B", 1)];
    all.extend(extra.iter().map(|e| (e.name, e.lh, e.br, e.tab)));
    s.push_str("0\nDICTIONARY\n5\n1A0\n330\nC\n100\nAcDbDictionary\n");
    for (name, lh, _, _) in &all {
        s.push_str(&format!("3\n{name}\n350\n{lh}\n"));
    }
    let mut objs: Vec<String> = all
        .iter()
        .map(|(name, lh, br, tab)| {
            format!("0\nLAYOUT\n5\n{lh}\n330\n1A0\n100\nAcDbPlotSettings\n1\n\n100\nAcDbLayout\n1\n{name}\n70\n1\n71\n{tab}\n330\n{br}\n")
        })
        .collect();
    if reverse_objects {
        objs.reverse();
    }
    for o in &objs {
        s.push_str(o);
    }
    s.push_str("0\nENDSEC\n0\nEOF\n");
    s
}

/// UCS 合成图：8 条 LINE（无 bulge/ARC，见文件头已知缺陷）+ 默认对齐 TEXT/MTEXT（组码 50 为度）
/// + 可选块 BLK（块内 TEXT）及其 INSERT（mirrored => 210/220/230 = 0/0/-1）
/// + 图纸空间 TEXT（67=1）。
fn ucs_dxf(
    tilemode: i32,
    ucs: (&str, &str),
    texts: &[i32],
    mtexts: &[i32],
    ps_texts: &[i32],
    block_texts: &[i32],
    inserts: &[(i32, bool)],
) -> String {
    let (ux, uy) = ucs;
    let mut s = format!(
        "0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1015\n9\n$TILEMODE\n70\n{tilemode}\n9\n$UCSXDIR\n10\n{ux}\n20\n{uy}\n30\n0.0\n0\nENDSEC\n"
    );
    s.push_str("0\nSECTION\n2\nBLOCKS\n");
    if !block_texts.is_empty() {
        s.push_str("0\nBLOCK\n8\n0\n2\nBLK\n70\n0\n10\n0\n20\n0\n30\n0\n3\nBLK\n1\n\n");
        for (k, r) in block_texts.iter().enumerate() {
            s.push_str(&format!(
                "0\nTEXT\n8\n0\n10\n{}\n20\n0\n30\n0\n40\n2.5\n1\nB{k}\n50\n{r}\n",
                k * 10
            ));
        }
        s.push_str("0\nLINE\n8\n0\n10\n0\n20\n-5\n30\n0\n11\n30\n21\n-5\n31\n0\n0\nENDBLK\n8\n0\n");
    }
    s.push_str("0\nENDSEC\n0\nSECTION\n2\nENTITIES\n");
    for i in 0..8usize {
        s.push_str(&format!(
            "0\nLINE\n8\n0\n10\n{}\n20\n0\n30\n0\n11\n{}\n21\n40\n31\n0\n",
            i * 10,
            i * 10 + 5
        ));
    }
    for (k, r) in texts.iter().enumerate() {
        s.push_str(&format!(
            "0\nTEXT\n8\n0\n10\n{}\n20\n{}\n30\n0\n40\n2.5\n1\nT{k}\n50\n{r}\n",
            5 + k * 12,
            60 + k * 3
        ));
    }
    for (k, r) in mtexts.iter().enumerate() {
        s.push_str(&format!(
            "0\nMTEXT\n8\n0\n10\n{}\n20\n{}\n30\n0\n40\n2.5\n1\nM{k}\n50\n{r}\n",
            5 + k * 12,
            160 + k * 3
        ));
    }
    for (rot, mirrored) in inserts {
        s.push_str(&format!("0\nINSERT\n8\n0\n2\nBLK\n10\n100\n20\n100\n30\n0\n50\n{rot}\n"));
        if *mirrored {
            s.push_str("210\n0\n220\n0\n230\n-1\n");
        }
    }
    for (k, r) in ps_texts.iter().enumerate() {
        s.push_str(&format!(
            "0\nTEXT\n67\n1\n8\n0\n10\n{}\n20\n{}\n30\n0\n40\n2.5\n1\nP{k}\n50\n{r}\n",
            5 + k * 12,
            60 + k * 3
        ));
    }
    s.push_str("0\nENDSEC\n0\nEOF\n");
    s
}

fn write_dxf(dir: &TempDir, name: &str, body: &str) -> PathBuf {
    let p = dir.path().join(name);
    std::fs::write(&p, body).expect("write synthetic DXF");
    p
}

struct Resolved {
    name: String,
    reason: String,
    ents: usize,
    summary: Vec<(String, usize)>,
}

fn resolve(path: &Path, arg: &str) -> Resolved {
    let (doc, _probe) = load_cad_doc(path).expect("load_cad_doc");
    let ls = build_layer_states(&doc);
    let (name, _handle, ents, summaries, reason) =
        resolve_active_layout_with_reason(&doc, arg, &ls).expect("resolve_active_layout_with_reason");
    Resolved {
        name,
        reason,
        ents: ents.len(),
        summary: summaries.iter().map(|s| (s.raw_name.clone(), s.entities)).collect(),
    }
}

fn measure(path: &Path, arg: &str) -> (String, String, Option<String>) {
    let (doc, _probe) = load_cad_doc(path).expect("load_cad_doc");
    let ls = build_layer_states(&doc);
    resolve_measure_layout_with_reason(&doc, arg, &ls).expect("resolve_measure_layout_with_reason")
}

fn owned(a: &str, b: &str, c: Option<&str>) -> (String, String, Option<String>) {
    (a.to_string(), b.to_string(), c.map(str::to_string))
}

fn summary(v: &[(&str, usize)]) -> Vec<(String, usize)> {
    v.iter().map(|(n, c)| (n.to_string(), *c)).collect()
}

fn sample(name: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/public_dwgs")
        .join(name)
}

/// 经 Model 布局调用 detect_ucs_deg（与 inspect_engine.rs 的 resolve → detect_ucs_deg 同一调用链）。
fn ucs_of(path: &Path) -> f64 {
    let (doc, _probe) = load_cad_doc(path).expect("load_cad_doc");
    let ls = build_layer_states(&doc);
    let (name, _handle, ents, _summaries, _reason) =
        resolve_active_layout_with_reason(&doc, "Model", &ls).expect("resolve Model");
    detect_ucs_deg(&doc, &name, &ents, &ls)
}

/// ucs_deg 为无量纲角度（函数内已按 0.01° 取整），非 CAD 长度单位，故用绝对 1e-9 比较。
fn assert_deg(actual: f64, expected: f64, what: &str) {
    assert!((actual - expected).abs() < 1e-9, "{what}: ucs_deg={actual}, expected {expected}");
}

#[test]
fn layout_tilemode0_bound_paperspace_beats_richer_layout() {
    assert_no_cadpeek_env();
    let dir = TempDir::new().expect("tempdir");
    let l2 = ExtraLayout { name: "Layout2", tab: 2, lines: 5, br: "31", lh: "34", suffix: "0" };
    let p = write_dxf(&dir, "bound.dxf", &layout_dxf(0, 2, 1, &[l2], false));
    let r = resolve(&p, "auto");
    // 活动 *Paper_Space 只有 1 个实体，仍优先于 5 个实体的 Layout2：协议绑定优先，而非“最丰富”。
    assert_eq!(
        (r.name.as_str(), r.reason.as_str()),
        ("Layout1", "tilemode_0_active_paperspace"),
        "chosen layout"
    );
    assert_eq!(r.ents, 1, "entities of chosen layout");
    assert_eq!(
        r.summary,
        summary(&[("Model", 2), ("Layout1", 1), ("Layout2", 5)]),
        "layout summary"
    );
    assert_eq!(
        measure(&p, "auto"),
        owned("Model", "measure_defaults_to_model_space", Some("Layout1")),
        "measure layout"
    );
    let ins = inspect_impl(p.to_str().expect("utf-8 temp path"), "auto", true).expect("inspect_impl");
    assert_eq!(
        (ins.raw_layout.as_str(), ins.layout_selection_reason.as_str()),
        ("Layout1", "tilemode_0_active_paperspace"),
        "inspect_impl provenance"
    );
}

#[test]
fn layout_tilemode0_empty_bound_paperspace_falls_back_to_richest() {
    assert_no_cadpeek_env();
    let dir = TempDir::new().expect("tempdir");
    let extra = [
        ExtraLayout { name: "Layout2", tab: 2, lines: 5, br: "31", lh: "34", suffix: "0" },
        ExtraLayout { name: "Layout3", tab: 3, lines: 3, br: "41", lh: "44", suffix: "1" },
    ];
    let p = write_dxf(&dir, "fallback.dxf", &layout_dxf(0, 2, 0, &extra, false));
    let r = resolve(&p, "auto");
    // 活动 *Paper_Space（Layout1）为空：取实体最多的图纸空间布局，而不是最后一个 tab。
    assert_eq!(
        (r.name.as_str(), r.reason.as_str()),
        ("Layout2", "tilemode_0_fallback_paperspace"),
        "chosen layout"
    );
    assert_eq!(r.ents, 5, "entities of chosen layout");
    assert_eq!(
        r.summary,
        summary(&[("Model", 2), ("Layout1", 0), ("Layout2", 5), ("Layout3", 3)]),
        "layout summary"
    );
    assert_eq!(
        measure(&p, "auto"),
        owned("Model", "measure_defaults_to_model_space", Some("Layout2")),
        "measure layout"
    );

    // 较丰富的布局位于靠后 tab（Layout2=3、Layout3=5）：仍取实体最多者，而不是第一个非空的 tab。
    let later = [
        ExtraLayout { name: "Layout2", tab: 2, lines: 3, br: "31", lh: "34", suffix: "0" },
        ExtraLayout { name: "Layout3", tab: 3, lines: 5, br: "41", lh: "44", suffix: "1" },
    ];
    let q = write_dxf(&dir, "fallback_later.dxf", &layout_dxf(0, 2, 0, &later, false));
    let r = resolve(&q, "auto");
    assert_eq!(
        (r.name.as_str(), r.reason.as_str()),
        ("Layout3", "tilemode_0_fallback_paperspace"),
        "richer later tab: chosen layout"
    );
    assert_eq!(r.ents, 5, "richer later tab: entities of chosen layout");
    assert_eq!(
        r.summary,
        summary(&[("Model", 2), ("Layout1", 0), ("Layout2", 3), ("Layout3", 5)]),
        "richer later tab: layout summary"
    );
    assert_eq!(
        measure(&q, "auto"),
        owned("Model", "measure_defaults_to_model_space", Some("Layout3")),
        "richer later tab: measure layout"
    );
}

#[test]
fn layout_tilemode1_model_and_empty_model_fallbacks() {
    assert_no_cadpeek_env();
    let dir = TempDir::new().expect("tempdir");
    // (a) Model 为空，活动 *Paper_Space 有实体。
    let a = write_dxf(&dir, "a.dxf", &layout_dxf(1, 0, 3, &[], false));
    let r = resolve(&a, "auto");
    assert_eq!(
        (r.name.as_str(), r.reason.as_str()),
        ("Layout1", "empty_model_fallback_active_paperspace"),
        "(a) chosen layout"
    );
    assert_eq!(r.ents, 3, "(a) entities of chosen layout");
    assert_eq!(
        measure(&a, "auto"),
        owned("Layout1", "measure_fallback_empty_model", Some("Layout1")),
        "(a) measure layout"
    );

    // (b) Model 与活动 *Paper_Space 均为空，只有 Layout2 有实体。
    let b_extra = [ExtraLayout { name: "Layout2", tab: 2, lines: 3, br: "31", lh: "34", suffix: "0" }];
    let b = write_dxf(&dir, "b.dxf", &layout_dxf(1, 0, 0, &b_extra, false));
    let r = resolve(&b, "auto");
    assert_eq!(
        (r.name.as_str(), r.reason.as_str()),
        ("Layout2", "empty_model_fallback_paperspace"),
        "(b) chosen layout"
    );
    assert_eq!(r.ents, 3, "(b) entities of chosen layout");
    assert_eq!(
        measure(&b, "auto"),
        owned("Layout2", "measure_fallback_empty_model", Some("Layout2")),
        "(b) measure layout"
    );

    // (c) Model 有实体：不被实体更多的图纸空间布局覆盖。
    let c_extra = [ExtraLayout { name: "Layout2", tab: 2, lines: 4, br: "31", lh: "34", suffix: "0" }];
    let c = write_dxf(&dir, "c.dxf", &layout_dxf(1, 2, 3, &c_extra, false));
    let r = resolve(&c, "auto");
    assert_eq!(
        (r.name.as_str(), r.reason.as_str()),
        ("Model", "tilemode_1_model"),
        "(c) chosen layout"
    );
    assert_eq!(r.ents, 2, "(c) entities of chosen layout");
    assert_eq!(
        measure(&c, "auto"),
        owned("Model", "measure_defaults_to_model_space", Some("Model")),
        "(c) measure layout"
    );

    // (d) Model 与活动 *Paper_Space 均为空，较丰富的 Layout3 位于靠后 tab：取实体最多者，而不是第一个非空 tab。
    let d_extra = [
        ExtraLayout { name: "Layout2", tab: 2, lines: 3, br: "31", lh: "34", suffix: "0" },
        ExtraLayout { name: "Layout3", tab: 3, lines: 5, br: "41", lh: "44", suffix: "1" },
    ];
    let d = write_dxf(&dir, "d.dxf", &layout_dxf(1, 0, 0, &d_extra, false));
    let r = resolve(&d, "auto");
    assert_eq!(
        (r.name.as_str(), r.reason.as_str()),
        ("Layout3", "empty_model_fallback_paperspace"),
        "(d) chosen layout"
    );
    assert_eq!(r.ents, 5, "(d) entities of chosen layout");
    assert_eq!(
        measure(&d, "auto"),
        owned("Layout3", "measure_fallback_empty_model", Some("Layout3")),
        "(d) measure layout"
    );
}

#[test]
fn layout_explicit_arg_and_unknown_layout_error() {
    assert_no_cadpeek_env();
    let dir = TempDir::new().expect("tempdir");
    let extra = [ExtraLayout { name: "Layout2", tab: 2, lines: 4, br: "31", lh: "34", suffix: "0" }];
    let p = write_dxf(&dir, "explicit.dxf", &layout_dxf(1, 2, 3, &extra, false));
    let r = resolve(&p, "Layout2");
    assert_eq!(
        (r.name.as_str(), r.reason.as_str()),
        ("Layout2", "explicit_arg"),
        "explicit layout"
    );
    assert_eq!(r.ents, 4, "entities of explicit layout");
    // 第三项是 $TILEMODE 自动选择的结果，不随显式参数改变。
    assert_eq!(
        measure(&p, "Layout2"),
        owned("Layout2", "explicit_arg", Some("Model")),
        "explicit measure layout"
    );

    let (doc, _probe) = load_cad_doc(&p).expect("load_cad_doc");
    let ls = build_layer_states(&doc);
    // LayoutSummary 未实现 Debug，不能用 expect_err / unwrap_err。
    let err = resolve_active_layout_with_reason(&doc, "NoSuchLayout", &ls)
        .err()
        .expect("unknown layout must be rejected");
    assert!(err.contains("Layout 'NoSuchLayout' not found"), "active layout error: {err}");
    assert!(err.contains("Layout2"), "error must list available layouts: {err}");
    let err = resolve_measure_layout_with_reason(&doc, "NoSuchLayout", &ls)
        .err()
        .expect("unknown layout must be rejected by measure resolution");
    assert!(err.contains("Layout 'NoSuchLayout' not found"), "measure layout error: {err}");
}

#[test]
fn layout_tied_fallback_independent_of_object_order_and_handles() {
    assert_no_cadpeek_env();
    let dir = TempDir::new().expect("tempdir");
    let tied = [
        ExtraLayout { name: "Layout2", tab: 2, lines: 3, br: "31", lh: "34", suffix: "0" },
        ExtraLayout { name: "Layout3", tab: 3, lines: 3, br: "41", lh: "44", suffix: "1" },
    ];
    // 变体 C：两布局的块记录句柄、LAYOUT 句柄与块名互换，tab 不变。
    let swapped = [
        ExtraLayout { name: "Layout2", tab: 2, lines: 3, br: "41", lh: "44", suffix: "1" },
        ExtraLayout { name: "Layout3", tab: 3, lines: 3, br: "31", lh: "34", suffix: "0" },
    ];
    let pa = write_dxf(&dir, "a.dxf", &layout_dxf(0, 2, 0, &tied, false));
    let a = resolve(&pa, "auto");
    let b = resolve(&write_dxf(&dir, "b.dxf", &layout_dxf(0, 2, 0, &tied, true)), "auto");
    let c = resolve(&write_dxf(&dir, "c.dxf", &layout_dxf(0, 2, 0, &swapped, false)), "auto");
    assert_eq!(
        a.summary,
        summary(&[("Model", 2), ("Layout1", 0), ("Layout2", 3), ("Layout3", 3)]),
        "tie precondition"
    );
    for (variant, r) in [("A", &a), ("B", &b), ("C", &c)] {
        assert_eq!(r.reason, "tilemode_0_fallback_paperspace", "variant {variant} reason");
    }
    // 不固化并列胜者（tie-break 策略无契约）：只要求与对象顺序 / 句柄分配无关且跨调用稳定。
    assert!(matches!(a.name.as_str(), "Layout2" | "Layout3"), "tied winner: {}", a.name);
    assert_eq!(b.name, a.name, "object order");
    assert_eq!(c.name, a.name, "handle assignment");
    assert_eq!(resolve(&pa, "auto").name, a.name, "repeat resolve");

    // $TILEMODE=1 且 Model 为空：并列回退同样与 OBJECTS 中的 LAYOUT 顺序无关。
    let d = resolve(&write_dxf(&dir, "d.dxf", &layout_dxf(1, 0, 0, &tied, false)), "auto");
    let e = resolve(&write_dxf(&dir, "e.dxf", &layout_dxf(1, 0, 0, &tied, true)), "auto");
    for (variant, r) in [("D", &d), ("E", &e)] {
        assert_eq!(r.reason, "empty_model_fallback_paperspace", "variant {variant} reason");
    }
    assert!(matches!(d.name.as_str(), "Layout2" | "Layout3"), "tied winner: {}", d.name);
    assert_eq!(e.name, d.name, "object order (empty Model)");
}

#[test]
fn layout_public_samples_bound_paperspace_selection() {
    assert_no_cadpeek_env();
    for (file, bound) in [
        ("blocks_and_tables_-_metric.dwg", "ISO A1"),
        ("lineweights.dwg", "Letter Size"),
        ("plot_screening_and_fill_patterns.dwg", "Screening 100%"),
    ] {
        let p = sample(file);
        let r = resolve(&p, "auto");
        assert_eq!(
            (r.name.as_str(), r.reason.as_str()),
            (bound, "tilemode_0_active_paperspace"),
            "{file}: chosen layout"
        );
        assert_eq!(
            measure(&p, "auto"),
            owned("Model", "measure_defaults_to_model_space", Some(bound)),
            "{file}: measure layout"
        );
    }

    // 并列前提：所有图纸空间布局实体数相同，且 tab 最后者不是被选中的布局，
    // 证明选择来自 *Paper_Space 绑定而不是并列 tie-break。
    let ps = resolve(&sample("plot_screening_and_fill_patterns.dwg"), "auto");
    let paper: Vec<usize> = ps
        .summary
        .iter()
        .filter(|(n, _)| !n.eq_ignore_ascii_case("Model"))
        .map(|(_, c)| *c)
        .collect();
    assert!(
        paper.len() >= 2 && paper.iter().all(|&c| c == paper[0]),
        "tie precondition: paper-space entity counts {paper:?}"
    );
    assert_ne!(
        ps.summary.last().map(|(n, _)| n.as_str()),
        Some("Screening 100%"),
        "last tab must differ from the bound layout"
    );

    let r = resolve(&sample("sample_AC1015.dwg"), "auto");
    assert_eq!(
        (r.name.as_str(), r.reason.as_str()),
        ("Model", "tilemode_1_model"),
        "sample_AC1015.dwg: chosen layout"
    );
}

#[test]
fn ucs_majority_threshold_and_minimum_three() {
    assert_no_cadpeek_env();
    let dir = TempDir::new().expect("tempdir");
    // (a) n=5：near_ucs=4 ≥ max(floor(0.45·5), 3)=3 且 4 > near_zero=1；含 MTEXT 分支。
    let a = write_dxf(&dir, "a.dxf", &ucs_dxf(1, U30, &[30, 0], &[30, 30, 30], &[], &[], &[]));
    assert_deg(ucs_of(&a), 30.0, "(a)");
    let a_str = a.to_str().expect("utf-8 temp path");
    let rotated = inspect_impl(a_str, "auto", true).expect("inspect_impl auto_rotate");
    assert_deg(rotated.ucs_deg, 30.0, "(a) inspect_impl auto_rotate=true");
    let plain = inspect_impl(a_str, "auto", false).expect("inspect_impl no rotate");
    assert_deg(plain.ucs_deg, 0.0, "(a) inspect_impl auto_rotate=false");

    // (b) n=20：floor(0.45·20)=9，9/20 = 45% 恰好达阈。
    let texts = [vec![30; 9], vec![90; 11]].concat();
    let b = write_dxf(&dir, "b.dxf", &ucs_dxf(1, U30, &texts, &[], &[], &[], &[]));
    assert_deg(ucs_of(&b), 30.0, "(b)");

    // (c) 8/20 = 40% < 阈值 9。
    let texts = [vec![30; 8], vec![90; 12]].concat();
    let c = write_dxf(&dir, "c.dxf", &ucs_dxf(1, U30, &texts, &[], &[], &[], &[]));
    assert_deg(ucs_of(&c), 0.0, "(c)");

    // (d) near_ucs=2 < 最小值 3（尽管占 100%）；(e) 3 个即达阈。
    let d = write_dxf(&dir, "d.dxf", &ucs_dxf(1, U30, &[30, 30], &[], &[], &[], &[]));
    assert_deg(ucs_of(&d), 0.0, "(d)");
    let e = write_dxf(&dir, "e.dxf", &ucs_dxf(1, U30, &[30, 30, 30], &[], &[], &[], &[]));
    assert_deg(ucs_of(&e), 30.0, "(e)");
}

#[test]
fn ucs_near_zero_competition_requires_strict_majority() {
    assert_no_cadpeek_env();
    let dir = TempDir::new().expect("tempdir");
    let cases: [(&str, &[i32], f64); 5] = [
        // near_ucs=3 达阈 3，但 3 ≤ near_zero=4。
        ("(a)", &[30, 30, 30, 0, 0, 0, 0], 0.0),
        // 4 == 4 并列：要求严格大于。
        ("(b)", &[30, 30, 30, 30, 0, 0, 0, 0], 0.0),
        // 5 > 4。
        ("(c)", &[30, 30, 30, 30, 30, 0, 0, 0, 0], 30.0),
        // 角度环绕：两个 355 按 min(r, 360−r)=5 计入 near_zero，连同 5 共 3 个，near_ucs=3 不再严格大于 → 0；
        // 355 若不计入则 near_zero=1、结果为 30。
        ("(d)", &[30, 30, 30, 355, 355, 5], 0.0),
        // 5.0 为闭区间：两个 5 与一个 355 都恰在 5° 边界上，全部计入 near_zero=3 → 0；
        // 边界若改为开区间则 near_zero=0、结果为 30。
        ("(e)", &[30, 30, 30, 355, 5, 5], 0.0),
    ];
    for (i, (what, texts, expected)) in cases.into_iter().enumerate() {
        let p = write_dxf(&dir, &format!("case{i}.dxf"), &ucs_dxf(1, U30, texts, &[], &[], &[], &[]));
        assert_deg(ucs_of(&p), expected, what);
    }
}

#[test]
fn ucs_plus_minus_five_degree_window() {
    assert_no_cadpeek_env();
    let dir = TempDir::new().expect("tempdir");
    // 刻意不用恰好 ±5° 的 35/25：U30 的 atan2 结果为 29.999999999999996，|35−ang| 略大于 5（浮点边界）；
    // 只取窗口内外各留 ≥1° 余量的值。
    let cases: [(&str, (&str, &str), &[i32], f64); 4] = [
        ("(a)", U30, &[34, 34, 34, 26], 30.0),
        ("(b)", U30, &[36, 36, 36, 24], 0.0),
        // 负 y 的 $UCSXDIR 经 rem_euclid 归一到 330°。
        ("(c)", U330, &[326, 334, 330], 330.0),
        ("(d)", U330, &[324, 336, 336], 0.0),
    ];
    for (i, (what, ucs, texts, expected)) in cases.into_iter().enumerate() {
        let p = write_dxf(&dir, &format!("case{i}.dxf"), &ucs_dxf(1, ucs, texts, &[], &[], &[], &[]));
        assert_deg(ucs_of(&p), expected, what);
    }
}

#[test]
fn ucs_non_model_layout_returns_zero() {
    assert_no_cadpeek_env();
    let dir = TempDir::new().expect("tempdir");
    let fours = [30, 30, 30, 30];
    let p = write_dxf(&dir, "paper.dxf", &ucs_dxf(0, U30, &fours, &[], &fours, &[], &[]));
    let (doc, _probe) = load_cad_doc(&p).expect("load_cad_doc");
    let ls = build_layer_states(&doc);
    let (name, _handle, ps_ents, _summaries, reason) =
        resolve_active_layout_with_reason(&doc, "auto", &ls).expect("resolve auto");
    assert_eq!(
        (name.as_str(), reason.as_str()),
        ("Layout1", "tilemode_0_active_paperspace"),
        "chosen layout"
    );
    assert_deg(detect_ucs_deg(&doc, "Layout1", &ps_ents, &ls), 0.0, "paper-space layout");
    let (_model, _handle, model_ents, _summaries, _reason) =
        resolve_active_layout_with_reason(&doc, "Model", &ls).expect("resolve Model");
    // 同一 doc 的 Model 可检出 30°，证明上一条不是恒为 0。
    assert_deg(detect_ucs_deg(&doc, "Model", &model_ents, &ls), 30.0, "Model layout");
    // 布局名门控（geometry_core.rs detect_ucs_deg 开头的 eq_ignore_ascii_case("Model")）。
    assert_deg(detect_ucs_deg(&doc, "Layout1", &model_ents, &ls), 0.0, "non-Model name gate");
    assert_deg(detect_ucs_deg(&doc, "MODEL", &model_ents, &ls), 30.0, "case-insensitive Model name");
}

#[test]
fn ucs_mirrored_insert_negates_insert_rotation() {
    assert_no_cadpeek_env();
    let dir = TempDir::new().expect("tempdir");
    // 块 BLK 内 3 个 TEXT 旋转 0°，INSERT 旋转 30°；法向 −Z 的镜像 INSERT 取负插入旋转（−30° = 330°）。
    // 块内文字旋转一律为 0。已知缺陷：镜像 INSERT 只对插入旋转取负，块内文字自身旋转 ≠0 时仍按 +θ 计票，
    // 修复前不对此断言。
    let cases = [
        ("u330_mirrored.dxf", U330, true, 330.0),
        ("u330_plain.dxf", U330, false, 0.0),
        ("u30_plain.dxf", U30, false, 30.0),
        ("u30_mirrored.dxf", U30, true, 0.0),
    ];
    for (file, ucs, mirrored, expected) in cases {
        let p = write_dxf(&dir, file, &ucs_dxf(1, ucs, &[], &[], &[], &[0, 0, 0], &[(30, mirrored)]));
        assert_deg(ucs_of(&p), expected, file);
    }
}
