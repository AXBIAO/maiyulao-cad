//! 内核 getter 自行惰性注册 domain hook（独立测试二进制，只含 1 个测试函数）。
//!
//! 约束：本文件只能有这一个测试函数，且它的首个调用即被测 getter
//! `protocol::classify_custom_class_via_hook`。同一测试二进制内的测试共享进程与 `std::sync::Once`，
//! 若再加入别的测试或别的内核调用，它们可能先完成领域钩子挂载，使首个断言变成恒真。
use _rust_core::protocol::{classify_custom_class_via_hook, TarchEntityKind};

#[test]
fn classify_custom_class_hook_registers_lazily() {
    // 本进程对内核的第一次调用，此前没有任何手动挂载；
    // 若 getter 不自行挂载，分类器槽位为空，返回 None（protocol.rs:112-123）
    assert_eq!(
        classify_custom_class_via_hook("TCH_WALL"),
        Some(TarchEntityKind::Wall),
        "内核 getter 必须自行惰性注册 domain hook"
    );
    assert_eq!(
        classify_custom_class_via_hook("TDBOPENING"),
        Some(TarchEntityKind::Opening)
    );
    // 分类器不越界：非天正类名不归类
    assert_eq!(classify_custom_class_via_hook("AcDbLine"), None);
}
