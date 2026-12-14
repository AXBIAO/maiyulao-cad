//! AutoLISP 只读沙箱（cad_sidecar::eval_autolisp，进程内 pub API）的 I/O 禁用与深度上限。
//! 覆盖：14 个 I/O / 外部命令 / 改库原语一律 ForbiddenOperation(大写名)；文件与环境查询原语不存在
//! （UndefinedFunction）；(apply 'open ...) 与 ((quote command) ...) 间接调用同样被拒且不产生文件；
//! 解析嵌套上限 256（复用 CallDepthExceeded(256)，不是 ParseError）、求值深度上限 128；
//! 深层嵌套与 500 层用户递归均返回 Err，而不是 panic / 栈溢出。
//! 刻意不覆盖（已知缺陷，修复前不断言）：内存预算可被绕过（LAMBDA / ENTGET 结果不计费、setq 快速路径只计
//! 1 个 cons）与步数预算不约束 CPU（WCMATCH 回溯匹配只计 1 步）；以引用形式 '(lambda ...) 传给 mapcar /
//! apply 时报 not callable（直接写 (lambda ...) 求值后可调用）。
//! 放置理由：本文件只调用兄弟 crate cad_sidecar 的 pub API，但刻意放在 maiyulao-cad 包内。(1) 本包生产代码经
//! src/v7_bridge.rs 调用 eval_autolisp（CLI `audit --lisp` 与 MCP cad_audit 的 `lisp` 参数），这里固定的是
//! 本包依赖的行为；(2) 文档化的快速循环 `cd rust/cadpeek_rs && cargo +1.98.0 test --no-default-features
//! --features cli` 只运行本包（workspace default-members = ["."]），CI 中也由 `-p maiyulao-cad` 那条命令运行，
//! 迁到 cad-sidecar 的 tests/ 后快速循环跑不到；(3) 与 rust/crates/cad-sidecar/tests/sidecar_integration.rs
//! 的部分重叠是有意的，修改 cad-sidecar 时须同时运行本包测试。

use acadrust::CadDocument;
use cad_sidecar::{eval_autolisp, LispError, LispValue};

/// 8 MiB 栈的依据只限两类生产调用线程：MCP worker 线程（src/mcp_stdio.rs 中 `stack_size(8 * 1024 * 1024)`，
/// cad_audit 的 `lisp` 参数）与 Linux / macOS 上 CLI `audit --lisp` 的主线程（默认 ulimit -s 8192）。
/// Windows（MSVC）CLI 主线程默认只有 1 MiB 栈，而 src/bin/cadpeek_rs.rs 的 main 直接在主线程调用 run，
/// 该情形不在本测试覆盖范围。test profile 下 cad-sidecar 作为 workspace 成员按 opt-level 0 编译，求值栈帧
/// 很大（每层内建嵌套约 16 KB、每层用户递归约 60 KB），128 层求值上限约需 2.0–2.5 MiB 栈，超过 libtest
/// 默认的 2 MiB 测试线程，因此深度用例在 8 MiB 命名线程中执行（不改进程环境、不调小 max_call_depth）。
const PRODUCTION_STACK_BYTES: usize = 8 * 1024 * 1024;

fn eval_err(code: &str) -> LispError {
    let doc = CadDocument::new();
    match eval_autolisp(&doc, code) {
        Ok(rep) => panic!("expected an error for {code}, got {:?}", rep.value),
        Err(err) => err,
    }
}

/// 在 8 MiB 命名线程中求值并 join：线程 panic → 测试失败；栈溢出 → 进程 abort → 测试失败。
fn eval_on_production_stack(code: String) -> Result<LispValue, LispError> {
    std::thread::Builder::new()
        .name("lisp-eval-8mib-stack".to_string())
        .stack_size(PRODUCTION_STACK_BYTES)
        .spawn(move || {
            let doc = CadDocument::new();
            eval_autolisp(&doc, &code).map(|rep| rep.value)
        })
        .expect("spawn evaluation thread")
        .join()
        .expect("evaluation thread must not panic")
}

/// `(+ 1 (+ 1 ... 0))`，嵌套 `depth` 层，合法求值结果为 `depth`。
fn nested_plus(depth: usize) -> String {
    format!("{}0{}", "(+ 1 ".repeat(depth), ")".repeat(depth))
}

#[test]
fn io_and_command_primitives_are_forbidden() {
    // 带路径的探针一律指向本测试 TempDir 内的绝对路径（不依赖 CWD）；startapp 用不存在的程序名。
    let dir = tempfile::tempdir().expect("tempdir");
    let (read_target, lsp, arx) =
        (dir.path().join("x.txt"), dir.path().join("evil.lsp"), dir.path().join("evil.arx"));
    let lisp_path = |p: &std::path::Path| p.to_string_lossy().replace('\\', "/");
    let cases = [
        (format!("(Open \"{}\" \"r\")", lisp_path(&read_target)), "OPEN"),
        ("(close nil)".to_string(), "CLOSE"),
        ("(write-line \"x\" nil)".to_string(), "WRITE-LINE"),
        ("(write-char 65 nil)".to_string(), "WRITE-CHAR"),
        (format!("(load \"{}\")", lisp_path(&lsp)), "LOAD"),
        (format!("(arxload \"{}\")", lisp_path(&arx)), "ARXLOAD"),
        ("(command \"_LINE\" \"0,0\" \"100,0\" \"\")".to_string(), "COMMAND"),
        ("(command-s \"_ERASE\")".to_string(), "COMMAND-S"),
        ("(startapp \"maiyulao-no-such-program\")".to_string(), "STARTAPP"),
        ("(setvar \"CLAYER\" \"0\")".to_string(), "SETVAR"),
        ("(entmake (list (cons 0 \"LINE\")))".to_string(), "ENTMAKE"),
        ("(entmakex (list (cons 0 \"LINE\")))".to_string(), "ENTMAKEX"),
        ("(entmod nil)".to_string(), "ENTMOD"),
        ("(entdel nil)".to_string(), "ENTDEL"),
    ];
    for (code, op) in &cases {
        assert_eq!(eval_err(code), LispError::ForbiddenOperation(op.to_string()), "{code}");
    }
    // 被拒的 open / load / arxload 不得在 TempDir 中留下目标文件。
    for target in [&read_target, &lsp, &arx] {
        assert!(!target.exists(), "sandbox must not create {}", target.display());
    }

    // 真实可写路径：被拒后目标文件不得出现（沙箱零 I/O）。
    let target = dir.path().join("probe.txt");
    let code = format!("(open \"{}\" \"w\")", target.to_string_lossy().replace('\\', "/"));
    assert_eq!(eval_err(&code), LispError::ForbiddenOperation("OPEN".to_string()));
    assert!(!target.exists(), "sandbox must not create {}", target.display());
}

#[test]
fn file_env_lookups_and_indirect_calls_are_refused() {
    // 沙箱不提供文件 / 环境查询原语；删除探针指向 TempDir 中真实存在的文件，被拒后该文件必须仍在。
    let dir = tempfile::tempdir().expect("tempdir");
    let victim = dir.path().join("x.txt");
    std::fs::write(&victim, "keep").expect("create delete-probe target");
    let delete_probe = format!("(vl-file-delete \"{}\")", victim.to_string_lossy().replace('\\', "/"));
    for (code, name) in [
        ("(findfile \"acad.lsp\")", "FINDFILE"),
        (delete_probe.as_str(), "VL-FILE-DELETE"),
        ("(getenv \"PATH\")", "GETENV"),
    ] {
        assert_eq!(eval_err(code), LispError::UndefinedFunction(name.to_string()), "{code}");
    }
    assert!(victim.exists(), "sandbox must not delete {}", victim.display());

    // 间接调用：两种拒绝变体都接受（不把实现细节固化为契约），但被拒的名字必须是原语本身。
    let target = dir.path().join("indirect.txt");
    let indirect_open = format!(
        "(apply 'open (list \"{}\" \"w\"))",
        target.to_string_lossy().replace('\\', "/")
    );
    for (code, name) in [
        (indirect_open.as_str(), "OPEN"),
        ("((quote command) \"_LINE\")", "COMMAND"),
    ] {
        match eval_err(code) {
            LispError::ForbiddenOperation(op) | LispError::UndefinedFunction(op) => {
                assert_eq!(op, name, "{code}")
            }
            other => panic!("{code}: primitive must be refused, got {other:?}"),
        }
    }
    assert!(!target.exists(), "sandbox must not create {}", target.display());
}

/// 在 libtest 默认测试线程直接运行（线程栈大小取 RUST_MIN_STACK，未设置时为 2 MiB）。解析器递归 256 层
/// （每层 parse_expr + parse_list），实测（debug 构建）本用例约需 0.9 MiB 栈，默认栈下余量约 2 倍；
/// RUST_MIN_STACK 低于约 0.9 MiB 时会栈溢出，abort 整个测试进程并使测试失败，不会被吞掉。
#[test]
fn parse_depth_cap_256_returns_clean_error() {
    let parens = format!("{}1{}", "(".repeat(300), ")".repeat(300));
    assert_eq!(eval_err(&parens), LispError::CallDepthExceeded(256));
    assert_eq!(eval_err(&format!("{}x", "'".repeat(300))), LispError::CallDepthExceeded(256));
    assert_eq!(eval_err(&nested_plus(256)), LispError::CallDepthExceeded(256));
    // 边界：255 层引号仍可解析，确认解析上限恰为 256。
    let doc = CadDocument::new();
    assert!(
        eval_autolisp(&doc, &format!("{}x", "'".repeat(255))).is_ok(),
        "255 nested quotes are within the parse cap"
    );
}

#[test]
fn eval_depth_cap_128_returns_clean_error_on_production_stack() {
    // 正对照：深但合法的嵌套可正确求值。
    assert_eq!(eval_on_production_stack(nested_plus(100)), Ok(LispValue::Int(100)));
    // 精确边界：第 k 层 (+ ...) 在 call_depth=k 下求值其实参，每次求值前检查 call_depth >= 128。
    // 127 层时最深一次检查为 127（通过）；128 层时最内层实参求值检查到 128 即被拒。
    assert_eq!(eval_on_production_stack(nested_plus(127)), Ok(LispValue::Int(127)));
    assert_eq!(
        eval_on_production_stack(nested_plus(128)),
        Err(LispError::CallDepthExceeded(128))
    );
    assert_eq!(
        eval_on_production_stack(nested_plus(200)),
        Err(LispError::CallDepthExceeded(128))
    );
    // 255 层可解析但超出求值上限：区分解析上限 256 与求值上限 128。
    assert_eq!(
        eval_on_production_stack(nested_plus(255)),
        Err(LispError::CallDepthExceeded(128))
    );
}

#[test]
fn user_recursion_500_returns_clean_error_on_production_stack() {
    let def = "(defun f (n) (if (> n 0) (f (- n 1)) 0))";
    // 正对照：用户递归本身可用。
    assert_eq!(eval_on_production_stack(format!("{def} (f 10)")), Ok(LispValue::Int(0)));
    assert_eq!(
        eval_on_production_stack(format!("{def} (f 500)")),
        Err(LispError::CallDepthExceeded(128))
    );
}
