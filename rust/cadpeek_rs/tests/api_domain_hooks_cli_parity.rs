#![cfg(feature = "cli")]
//! 进程内直接调用内核入口（不手动注册任何 domain hook）得到的 title_block / frames 与
//! CLI `inspect --json` 逐值一致；并在 CLI 子进程上用 titleblock 消融开关做敏感性对照，
//! 证明所比较的字段确实由 domain hook 产生（不是 hook 无关字段上的恒真比较）。
//! 样本 blocks_and_tables_-_metric.dwg：单图框、无 sub_views，避开标题栏 / 图框并列的跨进程非确定性
//! （已知缺陷：标题栏线段簇、sub_views 连通分量与网格表格单元在并列时按 HashMap 迭代顺序取舍），也不触发
//! 多图框共用标题栏（已知缺陷：多图框时 attrib 标题栏在整个布局中选取）；
//! 只使用 titleblock 消融开关的已验证差异（已知缺陷：统一消融开关并未覆盖全部已注册 hook）。
//! 只比较 title_block / frames / multi_frame / active_layout / layout_selection_reason：
//! 不比较嵌入绝对路径的字段，也不比较 CLI 追加的 v7 enrichment 键。
use _rust_core::batch_frames::detect_frames_rs;
use _rust_core::{attach_frames_to_inspect_obj, inspect_impl};
use serde_json::Value;
use std::path::{Path, PathBuf};
use std::process::Command;
use tempfile::TempDir;

/// 测试临时目录：根部放一个空的 .git 目录。CLI 与 MCP 会从图纸所在目录逐级向上查找
/// .maiyulao-context.toml，遇到含 .git 的目录即停止；没有这个边界时，系统临时目录的祖先
/// 目录（如 /tmp）里的规则包会被加载，改写或打断测试结果。
fn hermetic_tempdir() -> tempfile::TempDir {
    let tmp = tempfile::TempDir::new().expect("tempdir");
    std::fs::create_dir(tmp.path().join(".git")).expect("create .git discovery boundary");
    tmp
}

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

const SAMPLE: &str = "blocks_and_tables_-_metric.dwg";

/// 先把公开样本复制进 TempDir（CLI 除 annotate 外的写文件路径都不防护“输出 == 输入”，只在副本上运行）；
/// 进程内与 CLI 两侧读同一副本路径
fn sample_copy(tmp: &TempDir) -> PathBuf {
    let src = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/public_dwgs")
        .join(SAMPLE);
    let dst = tmp.path().join(SAMPLE);
    std::fs::copy(&src, &dst).expect("copy public sample into TempDir");
    dst
}

/// CLI `inspect <path> --json`（默认 layout=auto、自动 UCS 旋转），返回 `inspect` 对象。
/// 环境封闭：清除全部 CADPEEK_* / MAIYULAO_*；只有消融对照在子进程上显式开启
/// MAIYULAO_DISABLE_TITLEBLOCK_DOMAIN（不改本测试进程的环境）。
fn cli_inspect(path: &Path, ablate_titleblock: bool) -> Value {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_maiyulao-cad"));
    for (key, _) in std::env::vars_os() {
        let k = key.to_string_lossy();
        if k.starts_with("CADPEEK_") || k.starts_with("MAIYULAO_") {
            cmd.env_remove(&key);
        }
    }
    if ablate_titleblock {
        cmd.env("MAIYULAO_DISABLE_TITLEBLOCK_DOMAIN", "1");
    }
    let out = cmd
        .arg("inspect")
        .arg(path)
        .arg("--json")
        .output()
        .expect("spawn maiyulao-cad");
    assert!(
        out.status.success(),
        "CLI inspect failed with {:?}: {}",
        out.status.code(),
        String::from_utf8_lossy(&out.stderr)
    );
    let v: Value = serde_json::from_slice(&out.stdout).expect("CLI stdout is JSON");
    v.get("inspect").cloned().expect("CLI JSON has an `inspect` object")
}

/// serde_json 序列化→解析往返：与 CLI 侧（序列化到 stdout 再解析）走同一路径，
/// 同源 f64 的文本表示一致，因此两侧可以直接做相等比较
fn rt(v: &Value) -> Value {
    serde_json::from_str(&serde_json::to_string(v).expect("serialize")).expect("parse")
}

#[test]
fn inprocess_inspect_and_frames_match_cli_without_manual_registration() {
    // 前置（只读检查）：进程内一侧读取本进程的 CADPEEK_*/MAIYULAO_* 变量（含 titleblock 消融开关
    // MAIYULAO_DISABLE_*），存在时进程内与（已清除这些变量的）CLI 子进程结果可能不同。
    assert_no_cadpeek_env();
    let tmp = hermetic_tempdir();
    let p = sample_copy(&tmp);
    let ps = p.to_str().expect("utf-8 temp path");

    // 进程内：不调用任何注册函数，参数与 CLI 默认一致（layout=auto、auto_rotate=true）
    let res = inspect_impl(ps, "auto", true).expect("in-process inspect");
    let fr = detect_frames_rs(ps, "auto", true).expect("in-process frames");
    // 与 CLI 组装 inspect.frames / multi_frame 的同一 pub 函数（bin/cadpeek_rs.rs:2941）
    let mut fobj = serde_json::Map::new();
    attach_frames_to_inspect_obj(&mut fobj, &fr);

    let cli = cli_inspect(&p, false);

    assert_eq!(
        rt(&serde_json::to_value(&res.title_block).expect("serialize title_block")),
        cli["title_block"],
        "进程内 title_block 必须与 CLI inspect --json 逐值一致"
    );
    assert_eq!(
        rt(&fobj["frames"]),
        cli["frames"],
        "进程内 frames 必须与 CLI inspect --json 逐值一致"
    );
    assert_eq!(fobj["multi_frame"], cli["multi_frame"]);
    assert_eq!(cli["multi_frame"], false);
    assert_eq!(res.active_layout, "ISO A1");
    assert_eq!(cli["active_layout"], res.active_layout);
    assert_eq!(res.layout_selection_reason, "tilemode_0_active_paperspace");
    assert_eq!(cli["layout_selection_reason"], res.layout_selection_reason);

    // hook 依赖字段的显式值（消融下全部为 null，见 titleblock_domain_ablation_changes_cli_output）
    let tb = res
        .title_block
        .as_ref()
        .expect("in-process title_block present");
    assert_eq!(tb.source, "attrib_attdef_schema");
    assert_eq!(tb.drawing_title.as_deref(), Some("FLOOR PLANS"));
    assert_eq!(tb.project.as_deref(), Some("ADDA"));
    assert_eq!(fr.frame_count, 1);
    assert_eq!(fr.frames[0].drawing_title.as_deref(), Some("FLOOR PLANS"));
}

#[test]
fn titleblock_domain_ablation_changes_cli_output() {
    assert_no_cadpeek_env();
    let tmp = hermetic_tempdir();
    let p = sample_copy(&tmp);
    // 敏感性对照只施加在 CLI 子进程上
    let default = cli_inspect(&p, false);
    let ablated = cli_inspect(&p, true);

    let tb_default = &default["title_block"];
    let tb_ablated = &ablated["title_block"];
    assert_eq!(tb_default["drawing_title"], "FLOOR PLANS");
    assert_eq!(tb_default["project"], "ADDA");
    assert_eq!(tb_default["scale"], "1/4\" =1'");

    // 结构化槽位依赖 domain hook：消融后必须是显式 JSON null（缺键不算通过）
    for key in ["drawing_title", "project", "scale"] {
        assert_eq!(
            tb_ablated.get(key),
            Some(&Value::Null),
            "消融后 title_block.{key} 应为 null"
        );
    }
    // 原始属性仍在，只是结构化槽位不再由 domain hook 填充
    assert_eq!(tb_ablated["fields"]["TITLE"], "FLOOR PLANS");

    assert_eq!(
        default["frames"]["frames"][0]["drawing_title"],
        "FLOOR PLANS"
    );
    assert_eq!(
        ablated.pointer("/frames/frames/0/drawing_title"),
        Some(&Value::Null),
        "消融后 frames[0].drawing_title 应为 null"
    );

    // inprocess_inspect_and_frames_match_cli_without_manual_registration 比较的 title_block 确实依赖 domain hook
    assert_ne!(tb_default, tb_ablated);
}
