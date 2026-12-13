//! search 系 pub API（进程内）的游标分页、TEXT 规范排序、正则防护与
//! 大小写折叠，以及跨图目录检索（search_catalog_rs）的 snippet 截断。
//! 单图检索 search_file_rs / search_file_rs_paged 建在 inspect 输出之上，与 query <file> --text 的
//! NormalizedScene 管线是两套实现。同一引擎服务隐藏的 search 子命令与 MCP 工具 cad_search 的单图模式；
//! 目录（含其 .cadpeek_catalog 子目录）没有 catalog_search.jsonl 索引时，公开的 query <dir> --text、
//! MCP cad_query 的目录文本模式（以及 search / cad_search 的目录模式）经 search_dir_or_catalog_rs
//! 对每张图调用 search_file_rs（offset 0、limit 32），因此本文件断言的 TEXT 排序、大小写折叠与 CJK
//! 子串匹配也作用于这条公开路径。offset / next_offset 分页目前只经进程内 pub API 使用；公开路径
//! query <file> --text 的分页 / 排序不在本文件覆盖范围。
//! 覆盖：search_file_rs_paged 的 offset/limit/next_offset 分页无损、页间互不相交、next_offset 链可终止；
//! TEXT 命中遵循 inspect.texts 的 (y desc, x asc, handle) 规范顺序；正则 2048 字节上限（含边界、按字节计）
//! 与非法正则报错；全角字母 / CJK 子串匹配；长 CJK 文本的 160 字窗口与省略号；折叠变长字符不 panic。
//! 夹具全部为测试内合成：AC1021 ASCII DXF（按 UTF-8 读取；显式句柄、默认对齐 TEXT，无 ATTRIB/INSERT）
//! 与由 CatalogSearchRecord 序列化的 JSONL，均写入各测试独立的 TempDir（doc 缓存按路径缓存）。
//! 刻意不覆盖：与 query 入口交叉比较排序（已知缺陷：inspect.texts 与 query --type ANY_TEXT 的排序不一致）；
//! 越界 offset 时回显的 offset 值；子串模式下大小写折叠改变字节长度（如 'İ'）时 snippet 是否含命中词
//! （已知缺陷：此时 find_range 退化为整段范围，snippet 可能不含命中词）。

use _rust_core::batch_frames::{search_catalog_rs, CatalogSearchRecord};
use _rust_core::{inspect_impl, search_file_rs, search_file_rs_paged, SearchOutput};
use std::collections::HashSet;
use std::path::Path;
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

/// (handle, x, y, text)：文件中刻意乱序，含同 y 并列与同 (x, y) 的 1C0/1C1 并列；
/// 1AD "LOBBY"、1AE "STAIR" 不含 "room"，其余 14 条 TEXT 与 MTEXT 1B0 共 15 条命中 "ROOM"。
const ROOM_TEXTS: &[(&str, i32, i32, &str)] = &[
    ("1A1", 600, 500, "ROOM 105"),
    ("1A2", 100, 900, "ROOM 101"),
    ("1A3", 900, 100, "ROOM 112"),
    ("1A4", 350, 900, "room 102"),
    ("1A5", 100, 300, "ROOM 108"),
    ("1A6", 800, 700, "Room 104"),
    ("1A7", 250, 700, "ROOM 103"),
    ("1A8", 450, 300, "ROOM 109"),
    ("1A9", 700, 300, "ROOM 110"),
    ("1AA", 50, 100, "ROOM 111"),
    ("1AB", 950, 500, "ROOM 106"),
    ("1AC", 300, 500, "ROOMS 1-12"),
    ("1AD", 500, 800, "LOBBY"),
    ("1AE", 500, 200, "STAIR"),
    ("1C1", 200, 400, "ROOM 107A"),
    ("1C0", 200, 400, "ROOM 107B"),
];

/// 按构造坐标显式写出的期望顺序：y 降序 → 同 y 时 x 升序 → 同 (x, y) 时 handle 字符串升序
/// （1C0 "ROOM 107B" 在 1C1 "ROOM 107A" 之前，与文件出现顺序、文字内容顺序都相反）。
const EXPECTED_ORDER: [&str; 15] = [
    "1A2", "1A4", // y=900
    "1A7", "1A6", // y=700
    "1B0", // y=600（MTEXT）
    "1AC", "1A1", "1AB", // y=500
    "1C0", "1C1", // y=400，同 (200, 400)
    "1A5", "1A8", "1A9", // y=300
    "1AA", "1A3", // y=100
];

const CATALOG_QUERY: &str = "抗渗混凝土";
const ELLIPSIS: char = '\u{2026}';

/// 默认对齐（无 72/73 组码）、带显式句柄（组码 5）的 TEXT。
fn text_entity(h: &str, x: i32, y: i32, s: &str) -> String {
    format!("0\nTEXT\n5\n{h}\n8\n0\n10\n{x}\n20\n{y}\n30\n0\n40\n2.5\n1\n{s}\n")
}

fn write_dxf(dir: &Path, name: &str, entities: &str) -> String {
    // AC1021 => DXF 按 UTF-8 读取（CJK / 全角文字无需 \U+ 转义）
    let body = format!(
        "0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1021\n9\n$INSUNITS\n70\n4\n0\nENDSEC\n\
         0\nSECTION\n2\nENTITIES\n{entities}0\nENDSEC\n0\nEOF\n"
    );
    let p = dir.join(name);
    std::fs::write(&p, body).expect("write dxf");
    p.to_str().expect("utf-8 temp path").to_string()
}

fn rooms_dxf(dir: &Path) -> String {
    let mut ents: String = ROOM_TEXTS
        .iter()
        .map(|&(h, x, y, s)| text_entity(h, x, y, s))
        .collect();
    // 附着点 71=1（左上），x/y = 插入点
    ents.push_str("0\nMTEXT\n5\n1B0\n8\n0\n10\n500\n20\n600\n30\n0\n40\n2.5\n71\n1\n1\nMTEXT ROOM NOTE\n");
    write_dxf(dir, "rooms.dxf", &ents)
}

fn cjk_dxf(dir: &Path) -> String {
    let rows = [
        ("2A1", 100, 500, "\u{FF21}\u{FF22}\u{FF23}-会议室-101"),
        ("2A2", 100, 300, "abc-办公室-102"),
        ("2A3", 400, 300, "XYZ-会议厅-103"),
        ("2A4", 400, 100, "ROOM 104"),
        ("2A5", 100, 100, "STAIR"),
    ];
    let ents: String = rows
        .iter()
        .map(|&(h, x, y, s)| text_entity(h, x, y, s))
        .collect();
    write_dxf(dir, "cjk.dxf", &ents)
}

fn handles(out: &SearchOutput) -> Vec<String> {
    out.hits
        .iter()
        .map(|h| h.handle.clone().unwrap_or_default())
        .collect()
}

fn catalog_record(rel: &str, texts: Vec<String>) -> CatalogSearchRecord {
    CatalogSearchRecord {
        file: rel.to_string(),
        rel_path: rel.to_string(),
        drawing_no: None,
        drawing_title: None,
        ok: true,
        title_block_fields: vec![],
        tables: vec![],
        design_notes: vec![],
        texts,
    }
}

/// 每条记录一行写入 `<dir>/catalog_search.jsonl`，返回目录路径。
fn write_catalog(dir: &Path, recs: &[CatalogSearchRecord]) -> String {
    let mut s = String::new();
    for r in recs {
        s.push_str(&serde_json::to_string(r).expect("serialize record"));
        s.push('\n');
    }
    std::fs::write(dir.join("catalog_search.jsonl"), s).expect("write jsonl");
    dir.to_str().expect("utf-8 temp path").to_string()
}

/// 去掉 make_snippet 加在首尾的省略号（各至多一个）。
fn strip_ellipses(snippet: &str) -> &str {
    let s = snippet.strip_prefix(ELLIPSIS).unwrap_or(snippet);
    s.strip_suffix(ELLIPSIS).unwrap_or(s)
}

#[test]
fn offset_pages_partition_full_result() {
    assert_no_cadpeek_env();
    let tmp = TempDir::new().expect("tempdir");
    let p = rooms_dxf(tmp.path());
    // limit 0 = 不限
    let full = search_file_rs_paged(&p, "ROOM", false, "Model", false, 0, 0).expect("full search");
    assert_eq!(full.total, 15);
    assert_eq!(full.hit_count, 15);
    assert_eq!(full.returned, 15);
    assert!(!full.truncated);
    assert_eq!(full.next_offset, None);

    let mut joined: Vec<String> = Vec::new();
    // 最后一页恰好取满到 total：必须 truncated=false、next_offset=None
    for (offset, expected_next) in [(0, Some(5)), (5, Some(10)), (10, None)] {
        let page = search_file_rs_paged(&p, "ROOM", false, "Model", false, offset, 5).expect("page search");
        assert_eq!(page.total, 15, "offset={offset}");
        assert_eq!(page.offset, offset, "offset={offset}");
        assert_eq!(page.returned, 5, "offset={offset}");
        assert_eq!(page.returned_hits, 5, "offset={offset}");
        assert_eq!(page.hits.len(), 5, "offset={offset}");
        assert_eq!(page.entities.len(), 5, "offset={offset}");
        assert_eq!(page.truncated, expected_next.is_some(), "offset={offset}");
        assert_eq!(page.next_offset, expected_next, "offset={offset}");
        joined.extend(handles(&page));
    }
    // 三页依次拼接 == 全量（无损且顺序一致），且页间互不相交
    assert_eq!(joined, handles(&full));
    let distinct: HashSet<&String> = joined.iter().collect();
    assert_eq!(distinct.len(), 15, "pages overlap: {joined:?}");
}

#[test]
fn next_offset_chain_reaches_end() {
    assert_no_cadpeek_env();
    let tmp = TempDir::new().expect("tempdir");
    let p = rooms_dxf(tmp.path());
    let mut offsets: Vec<usize> = Vec::new();
    let mut returned: Vec<usize> = Vec::new();
    let mut seen: Vec<String> = Vec::new();
    let mut cursor = Some(0);
    while let Some(offset) = cursor {
        assert!(
            offsets.len() < 16,
            "next_offset chain did not terminate within 16 pages: offsets {offsets:?}"
        );
        let page = search_file_rs_paged(&p, "ROOM", false, "Model", false, offset, 4).expect("page search");
        offsets.push(page.offset);
        returned.push(page.returned);
        seen.extend(handles(&page));
        if let Some(next) = page.next_offset {
            assert!(next > offset, "next_offset {next} must advance past offset {offset}");
        }
        cursor = page.next_offset;
    }
    assert_eq!(offsets, [0, 4, 8, 12]);
    assert_eq!(returned, [4, 4, 4, 3]);
    assert_eq!(seen, EXPECTED_ORDER);
}

#[test]
fn offset_at_or_past_total_returns_empty_page() {
    assert_no_cadpeek_env();
    let tmp = TempDir::new().expect("tempdir");
    let p = rooms_dxf(tmp.path());
    // 不断言越界时回显的 page.offset（实现把它钳到 total，契约未写明）
    for (offset, limit) in [(15, 5), (16, 5), (1000, 5), (15, 0)] {
        let page = search_file_rs_paged(&p, "ROOM", false, "Model", false, offset, limit).expect("page search");
        let ctx = format!("offset={offset} limit={limit}");
        assert_eq!(page.total, 15, "{ctx}");
        assert_eq!(page.hit_count, 15, "{ctx}");
        assert_eq!(page.returned, 0, "{ctx}");
        assert_eq!(page.returned_hits, 0, "{ctx}");
        assert!(page.hits.is_empty(), "{ctx}");
        assert!(page.entities.is_empty(), "{ctx}");
        assert!(!page.truncated, "{ctx}");
        assert_eq!(page.next_offset, None, "{ctx}");
    }
}

#[test]
fn text_hits_follow_y_desc_x_asc_handle_order() {
    assert_no_cadpeek_env();
    let tmp = TempDir::new().expect("tempdir");
    let p = rooms_dxf(tmp.path());
    let full = search_file_rs_paged(&p, "ROOM", false, "Model", false, 0, 0).expect("full search");
    assert_eq!(full.active_layout, "Model");
    // MTEXT 也经 inspect.texts 以 TEXT 来源返回
    let sources: Vec<&str> = full.hits.iter().map(|h| h.source).collect();
    assert!(sources.iter().all(|&s| s == "TEXT"), "{sources:?}");
    let hit_handles = handles(&full);
    assert_eq!(hit_handles, EXPECTED_ORDER);
    // SearchHit.x/y 按 2 位小数取整；构造坐标为整数，直接相等比较
    for pair in full.hits.windows(2) {
        let (a, b) = (&pair[0], &pair[1]);
        assert!(
            a.y >= b.y,
            "y must be non-increasing: {:?}@({}, {}) before {:?}@({}, {})",
            a.handle,
            a.x,
            a.y,
            b.handle,
            b.x,
            b.y
        );
        if a.y == b.y {
            assert!(
                a.x <= b.x,
                "x must be non-decreasing within equal y: {:?}@({}, {}) before {:?}@({}, {})",
                a.handle,
                a.x,
                a.y,
                b.handle,
                b.x,
                b.y
            );
        }
    }

    // 同源对照：inspect.texts 的 (y desc, x asc, handle) 规范顺序
    let ins = inspect_impl(&p, "Model", false).expect("inspect");
    assert_eq!(ins.texts.len(), 17);
    let ins_room: Vec<String> = ins
        .texts
        .iter()
        .filter(|t| t.text.to_lowercase().contains("room"))
        .map(|t| t.handle.clone().unwrap_or_default())
        .collect();
    assert_eq!(ins_room, hit_handles);
    for excluded in ["1AD", "1AE"] {
        assert!(
            ins.texts.iter().any(|t| t.handle.as_deref() == Some(excluded)),
            "{excluded} must be present in inspect.texts"
        );
        assert!(
            !hit_handles.iter().any(|h| h == excluded),
            "{excluded} must not be a search hit: {hit_handles:?}"
        );
    }
}

#[test]
fn regex_length_guard_is_2048_bytes_inclusive() {
    assert_no_cadpeek_env();
    let tmp = TempDir::new().expect("tempdir");
    let p = cjk_dxf(tmp.path());

    let ok_pat = format!("会议室|{}", "x".repeat(2038));
    assert_eq!(ok_pat.len(), 2048);
    let ok = search_file_rs(&p, &ok_pat, true, "Model", false, 0).expect("2048-byte regex must be accepted");
    assert_eq!(ok.total, 1);
    assert_eq!(ok.hits[0].handle.as_deref(), Some("2A1"));
    assert_eq!(ok.hits[0].text, "\u{FF21}\u{FF22}\u{FF23}-会议室-101");

    let bad_pat = format!("会议室|{}", "x".repeat(2039));
    assert_eq!(bad_pat.len(), 2049);
    let err = search_file_rs(&p, &bad_pat, true, "Model", false, 0).expect_err("2049-byte regex must be rejected");
    assert!(err.contains("exceeds maximum length of 2048 bytes"), "{err}");

    // 上限按字节而非字符计：683 个 '会' = 2049 字节
    let cjk_pat = "会".repeat(683);
    assert_eq!(cjk_pat.len(), 2049);
    assert_eq!(cjk_pat.chars().count(), 683);
    let err = search_file_rs(&p, &cjk_pat, true, "Model", false, 0).expect_err("2049-byte CJK regex must be rejected");
    assert!(err.contains("exceeds maximum length"), "{err}");
}

#[test]
fn invalid_regex_is_rejected() {
    assert_no_cadpeek_env();
    let tmp = TempDir::new().expect("tempdir");
    let p = cjk_dxf(tmp.path());
    let err = search_file_rs(&p, "(", true, "Model", false, 0).expect_err("unclosed group must be rejected");
    assert!(err.starts_with("Invalid regex"), "{err}");
    // 对照：同一模式按字面子串检索成功且无命中，说明 Err 来自正则编译而非加载失败
    let literal = search_file_rs(&p, "(", false, "Model", false, 0).expect("literal '(' substring search");
    assert_eq!(literal.total, 0);
}

#[test]
fn substring_case_folding_handles_fullwidth_and_cjk() {
    assert_no_cadpeek_env();
    let tmp = TempDir::new().expect("tempdir");
    let p = cjk_dxf(tmp.path());
    let search = |pattern: &str, is_regex: bool| {
        search_file_rs(&p, pattern, is_regex, "Model", false, 0).expect("search")
    };

    // 全角小写 ａｂｃ 经 to_lowercase 折叠后匹配全角大写 ＡＢＣ；全角与 ASCII 不互相匹配
    let fw = search("\u{FF41}\u{FF42}\u{FF43}", false);
    assert_eq!(fw.total, 1);
    assert_eq!(handles(&fw), ["2A1"]);

    let ascii = search("ABC", false);
    assert_eq!(ascii.total, 1);
    assert_eq!(handles(&ascii), ["2A2"]);

    let room = search("会议室", false);
    assert_eq!(room.total, 1);
    assert_eq!(handles(&room), ["2A1"]);

    // y=500 的 2A1 在 y=300 的 2A3 之前
    let meeting = search("会议", false);
    assert_eq!(meeting.total, 2);
    assert_eq!(handles(&meeting), ["2A1", "2A3"]);

    let re = search("\u{FF41}\u{FF42}\u{FF43}-会议室-\\d+", true);
    assert_eq!(re.total, 1);
    assert_eq!(handles(&re), ["2A1"]);
}

#[test]
fn catalog_snippet_long_cjk_window_and_ellipsis() {
    assert_no_cadpeek_env();
    let a = "一二三四五六七八九十".repeat(20); // 200 字
    let b = "甲乙丙丁戊己庚辛壬癸".repeat(20); // 200 字
    let b190: String = b.chars().take(190).collect();
    let mid = format!("{a}{CATALOG_QUERY}{b}"); // 405 字，命中位于第 200..205 字
    let head = format!("子丑寅卯辰巳午未申酉{CATALOG_QUERY}{b}{b}"); // 415 字，命中位于第 10..15 字
    let tail = format!("{a}{b190}{CATALOG_QUERY}"); // 395 字，命中位于第 390..395 字
    let tmp = TempDir::new().expect("tempdir");
    let dir = write_catalog(
        tmp.path(),
        &[catalog_record("long.dwg", vec![mid.clone(), head.clone(), tail.clone()])],
    );

    let out = search_catalog_rs(&dir, CATALOG_QUERY, false, 0).expect("catalog search");
    assert_eq!(out.total_drawings_searched, 1);
    assert_eq!(out.matched_drawings, 1);
    assert_eq!(out.total_hits, 3);
    assert_eq!(out.results.len(), 1);
    let hit = &out.results[0];
    assert_eq!(hit.hit_count, 3);
    assert_eq!(hit.matches.len(), 3);
    // 三条命中都来自 texts 且同分（不写死内部权重值）；同分稳定排序：顺序 = texts 顺序 mid、head、tail
    let kinds: Vec<(&str, u32)> = hit.matches.iter().map(|m| (m.source.as_str(), m.score)).collect();
    assert!(kinds.iter().all(|&(source, _)| source == "text"), "sources: {kinds:?}");
    assert!(kinds.windows(2).all(|w| w[0].1 == w[1].1), "text hits must share one score: {kinds:?}");

    // 契约性质（不固定窗口起点）：160 字窗口 + 首尾各一个省略号，窗口内含命中词且前后都有上下文；
    // 去掉省略号后为原文连续子串（见本测试末尾的循环）。
    let mid_snip = &hit.matches[0].snippet;
    assert!(mid_snip.starts_with(ELLIPSIS) && mid_snip.ends_with(ELLIPSIS), "{mid_snip}");
    assert_eq!(mid_snip.chars().count(), 162, "{mid_snip}");
    let mid_core = strip_ellipses(mid_snip);
    assert_eq!(mid_core.chars().count(), 160, "{mid_snip}");
    let (before, after) = mid_core.split_once(CATALOG_QUERY).expect("window must contain the query");
    assert!(!before.is_empty() && !after.is_empty(), "query needs context on both sides: {mid_snip}");
    assert_eq!(hit.matched_snippet, *mid_snip);

    let head_snip = &hit.matches[1].snippet;
    assert!(!head_snip.starts_with(ELLIPSIS), "{head_snip}");
    assert!(head_snip.ends_with(ELLIPSIS), "{head_snip}");
    assert_eq!(head_snip.chars().count(), 161);
    assert!(head_snip.contains(CATALOG_QUERY), "{head_snip}");

    let tail_snip = &hit.matches[2].snippet;
    assert!(tail_snip.starts_with(ELLIPSIS), "{tail_snip}");
    assert!(!tail_snip.ends_with(ELLIPSIS), "{tail_snip}");
    assert_eq!(tail_snip.chars().count(), 161);
    assert!(tail_snip.contains(CATALOG_QUERY), "{tail_snip}");

    // 去掉首尾省略号后均为对应原文的连续子串（无字节切片错位）
    for (snip, original) in [(mid_snip, &mid), (head_snip, &head), (tail_snip, &tail)] {
        let core = strip_ellipses(snip);
        assert!(!core.is_empty() && original.contains(core), "{snip}");
    }
}

#[test]
fn catalog_snippet_length_changing_case_fold_does_not_panic() {
    assert_no_cadpeek_env();
    // 'İ'（U+0130）小写化为 "i\u{307}"，每字 2 字节变为 3 字节：小写串与原文字节长度不再相等
    let fold = format!("{}{CATALOG_QUERY}{}", "\u{130}".repeat(100), "x".repeat(300));
    let tmp = TempDir::new().expect("tempdir");
    let dir = write_catalog(tmp.path(), &[catalog_record("fold.dwg", vec![fold.clone()])]);

    // 子串模式：只断言健壮性与窗口性质。已知缺陷：折叠改变字节长度时 find_range 退化为整段范围，
    // snippet 可能不含命中词，修复前不断言。
    let sub = search_catalog_rs(&dir, CATALOG_QUERY, false, 0).expect("substring catalog search");
    assert_eq!(sub.results.len(), 1);
    assert_eq!(sub.results[0].hit_count, 1);
    let sub_snip = &sub.results[0].matched_snippet;
    assert!(sub_snip.chars().count() <= 162, "{sub_snip}");
    let core = strip_ellipses(sub_snip);
    assert!(!core.is_empty() && fold.contains(core), "{sub_snip}");

    // 正则模式给出精确字节范围：窗口两侧截断且含命中词
    let re = search_catalog_rs(&dir, CATALOG_QUERY, true, 0).expect("regex catalog search");
    assert_eq!(re.results.len(), 1);
    let re_snip = &re.results[0].matched_snippet;
    assert!(re_snip.contains(CATALOG_QUERY), "{re_snip}");
    assert!(re_snip.starts_with(ELLIPSIS) && re_snip.ends_with(ELLIPSIS), "{re_snip}");
    assert_eq!(re_snip.chars().count(), 162);
}
