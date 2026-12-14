//! 注释性实体在 ANNOALLVISIBLE 显式 "0" / "1" 下的可见性语义
//! （cad_enablers::evaluate_annotative_visibility_and_transform，进程内 pub API）。
//! 基线：显式 "0" 且目标比例未命中 → 隐藏；命中比例 → 可见；显式 "1" → 回退到默认表示且可见。
//! 已知缺陷：ANNOALLVISIBLE 缺失时被当作显式 0（AutoCAD 初值为 1），不含当前比例的注释性实体会被静默
//! 隐藏；修复前不断言“变量缺失 → 隐藏”。
//! 公共样本不含注释性对象，夹具为代码构造，与 rust/crates/cad-enablers/tests/enablers_tests.rs 同构。
//! 放置理由：本文件只调用兄弟 crate cad_enablers 的 pub API，但刻意放在 maiyulao-cad 包内。(1) 本包生产代码
//! 经 src/scene_ir.rs 调用 evaluate_annotative_visibility_and_transform，这里固定的是本包依赖的行为；
//! (2) 文档化的快速循环 `cd rust/cadpeek_rs && cargo +1.98.0 test --no-default-features --features cli`
//! 只运行本包（workspace default-members = ["."]），CI 中也由 `-p maiyulao-cad` 那条命令运行，迁到
//! cad-enablers 的 tests/ 后快速循环跑不到；(3) 与 rust/crates/cad-enablers/tests/enablers_tests.rs 的部分
//! 重叠是有意的，修改 cad-enablers 时须同时运行本包测试。

use acadrust::entities::{EntityCommon, EntityType, MText};
use acadrust::objects::{
    Dictionary, MTextContext, ObjectContextData, ObjectContextKind, ObjectType, Scale,
};
use acadrust::types::Vector3;
use acadrust::CadDocument;
use cad_enablers::evaluate_annotative_visibility_and_transform;

/// 单个注释性 MTEXT，唯一表示为默认的 1:50 比例
/// （xdict → AcDbContextDataManager → ACDB_ANNOTATIONSCALES → *A1），
/// 构造方式取自 rust/crates/cad-enablers/tests/enablers_tests.rs 的注释性夹具。
/// ObjectContextData / MTextContext 用全字段字面量构造（两者都没有 Default 或构造器），字面量与 Cargo.lock
/// 锁定的 acadrust 修订绑定；acadrust 提供 Default 后改用 `..Default::default()`。
fn annotative_mtext_doc() -> (CadDocument, EntityCommon) {
    let mut doc = CadDocument::new();
    let s50_h = doc.allocate_handle();
    let mut s50 = Scale::new("1:50", 1.0, 50.0);
    s50.handle = s50_h;
    doc.objects.insert(s50_h, ObjectType::Scale(s50));

    let mt_h = doc
        .add_entity(EntityType::MText(Box::new(MText::new())))
        .expect("add mtext");
    let xdict_h = doc.allocate_handle();
    let mgr_h = doc.allocate_handle();
    let scales_h = doc.allocate_handle();
    let leaf_h = doc.allocate_handle();
    let ctx = ObjectContextData {
        handle: leaf_h,
        owner_handle: scales_h,
        reactors: vec![scales_h],
        xdictionary_handle: None,
        class_version: 4,
        has_file_to_extension_dictionary: true,
        uses_legacy_mleader_context_base: false,
        is_default: true,
        scale: s50_h,
        kind: ObjectContextKind::MText(MTextContext {
            attachment: 1,
            x_axis_dir: Vector3::new(1.0, 0.0, 0.0),
            insertion: Vector3::new(10.0, 20.0, 0.0),
            rect_width: 50.0,
            rect_height: 10.0,
            extents_width: 40.0,
            extents_height: 8.0,
            column_type: 0,
            columns: None,
        }),
    };
    doc.objects
        .insert(leaf_h, ObjectType::ObjectContextData(Box::new(ctx)));

    let mut scales = Dictionary::new();
    scales.handle = scales_h;
    scales.owner = mgr_h;
    scales.add_entry("*A1", leaf_h);
    doc.objects.insert(scales_h, ObjectType::Dictionary(scales));

    let mut mgr = Dictionary::new();
    mgr.handle = mgr_h;
    mgr.owner = xdict_h;
    mgr.add_entry("ACDB_ANNOTATIONSCALES", scales_h);
    doc.objects.insert(mgr_h, ObjectType::Dictionary(mgr));

    let mut xdict = Dictionary::new();
    xdict.handle = xdict_h;
    xdict.owner = mt_h;
    xdict.add_entry("AcDbContextDataManager", mgr_h);
    doc.objects.insert(xdict_h, ObjectType::Dictionary(xdict));

    doc.get_entity_mut(mt_h)
        .expect("mtext")
        .common_mut()
        .xdictionary_handle = Some(xdict_h);
    let common = doc.get_entity(mt_h).expect("mtext").common().clone();
    (doc, common)
}

#[test]
fn annoallvisible_explicit_zero_hides_unmatched_scale_and_one_restores_fallback() {
    let (mut doc, common) = annotative_mtext_doc();
    assert!(doc.set_drawing_variable("ANNOALLVISIBLE", "0"));
    let hidden = evaluate_annotative_visibility_and_transform(&doc, &common, "1:200");
    assert!(hidden.is_annotative, "{hidden:?}");
    assert!(!hidden.visible, "{hidden:?}");
    assert!(!hidden.anno_all_visible_fallback, "{hidden:?}");
    assert_eq!(hidden.scale_matched, None);
    assert_eq!(hidden.available_scales, vec!["1:50".to_string()]);

    // 同文档命中 1:50：证明注释性链有效，隐藏仅由“未命中 + 显式 0”导致。
    let matched = evaluate_annotative_visibility_and_transform(&doc, &common, "1:50");
    assert!(matched.visible, "{matched:?}");
    assert_eq!(matched.scale_matched.as_deref(), Some("1:50"));

    // 同夹具改为显式 "1"：未命中比例也回退可见，证明上面的隐藏断言不是恒真。
    assert!(doc.set_drawing_variable("ANNOALLVISIBLE", "1"));
    let shown = evaluate_annotative_visibility_and_transform(&doc, &common, "1:200");
    assert!(shown.visible && shown.anno_all_visible_fallback, "{shown:?}");
}
