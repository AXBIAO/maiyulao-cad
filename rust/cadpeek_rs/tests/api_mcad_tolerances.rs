//! mcad 领域公差表值与一般公差说明解析（进程内 pub API，纯函数，无 fixture）。
//! 期望值取自标准表（不是从 mcad.rs 复制）：ISO 286-1:2010 表 1/2/3、ISO 286-2（= GB/T 1800.1/1800.2）、
//! GB/T 1804-2000 表 1–3（= ISO 2768-1 表 1–3；倒角/半径只取两者一致的 ≤30 mm 段）、ISO 2768-2 表 1。
//! 刻意不覆盖以下已知缺陷，修复前不断言：a/b/c 与 A/B/C 只按 13 个主尺寸段取值（丢失 ISO 286-2 细分段）；
//! K..U 孔在 ≤3 mm 时仍加 Δ；>500 mm 段 IT 值未取标准表列修约值；
//! K8 孔偏差（以孔等级调用 k 轴基本偏差，ES 偏离标准表）；j7 在 >180–400 mm 三个主段的表值；GB/T 1804
//! 倒圆半径 / 倒角高度缺 >30 mm 段。j8 >3 mm 给出的是外推值，是否属缺陷尚未确认，同样不断言。
//! H 孔 EI 当前计算为 -0.0，只做数值比较。
//! 配合文本一律带直径前缀（无直径符号时“单词 + 空格 + 配合”会漏检），不用逗号小数（逗号小数分隔符
//! 解析错误），不调用 extract_pmi（其螺纹正则把小写 m 公差带误报为公制螺纹）。

use _rust_core::domains::mcad::{
    iso286_it_um, lookup_gbt1804_angular_tol_deg, lookup_gbt1804_chamfer_radius_tol_mm,
    lookup_gbt1804_linear_tol_mm, lookup_iso2768_2_flatness_mm, parse_all_iso286_fits,
    parse_general_tolerance_spec, parse_iso286_fit, solve_iso286_zone, GeneralToleranceSpec,
};

/// API 偏差按 r4 量化到 1e-4 mm（0.1 µm）；以 µm 比较时 1e-6 µm 窗口只吸收 f64 舍入。
const UM_EPS: f64 = 1e-6;

fn assert_um(label: &str, got_mm: f64, want_um: f64) {
    let got_um = got_mm * 1000.0;
    assert!(
        (got_um - want_um).abs() < UM_EPS,
        "{label}: got {got_um} µm, want {want_um} µm"
    );
}

/// (公称 mm, 公差带, IT µm, 上偏差 µm, 下偏差 µm)
type ZoneRow = (f64, &'static str, f64, f64, f64);

fn check_zone(row: ZoneRow, want_hole: bool) {
    let (nominal, zone, it_um, upper_um, lower_um) = row;
    let z = solve_iso286_zone(nominal, zone)
        .unwrap_or_else(|| panic!("{zone} @ {nominal} mm: solve_iso286_zone returned None"));
    assert_eq!(z.designation, zone, "{zone} @ {nominal}: designation");
    assert_eq!(z.is_hole, want_hole, "{zone} @ {nominal}: is_hole");
    assert_eq!(z.it_um, it_um, "{zone} @ {nominal}: it_um");
    assert_um(&format!("{zone} @ {nominal} upper"), z.upper_dev_mm, upper_um);
    assert_um(&format!("{zone} @ {nominal} lower"), z.lower_dev_mm, lower_um);
    let tol = 1e-9 * nominal; // 相对公称尺寸，远小于 0.1 µm 量化步长
    assert!(
        (z.max_limit_mm - (nominal + upper_um / 1000.0)).abs() <= tol,
        "{zone} @ {nominal}: max_limit_mm {}",
        z.max_limit_mm
    );
    assert!(
        (z.min_limit_mm - (nominal + lower_um / 1000.0)).abs() <= tol,
        "{zone} @ {nominal}: min_limit_mm {}",
        z.min_limit_mm
    );
}

/// 13 个主尺寸段的内部探针点：≤3, >3–6, >6–10, >10–18, >18–30, >30–50, >50–80, >80–120,
/// >120–180, >180–250, >250–315, >315–400, >400–500
const PROBE_MM: [f64; 13] = [
    2.0, 5.0, 8.0, 14.0, 25.0, 40.0, 65.0, 100.0, 150.0, 200.0, 300.0, 350.0, 450.0,
];

/// ISO 286-1:2010 表 1（= GB/T 1800.1）标准公差 IT1..IT18，µm；列顺序同 PROBE_MM
const ISO286_1_TABLE1_IT_UM: [[f64; 13]; 18] = [
    [0.8, 1.0, 1.0, 1.2, 1.5, 1.5, 2.0, 2.5, 3.5, 4.5, 6.0, 7.0, 8.0],
    [1.2, 1.5, 1.5, 2.0, 2.5, 2.5, 3.0, 4.0, 5.0, 7.0, 8.0, 9.0, 10.0],
    [2.0, 2.5, 2.5, 3.0, 4.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 13.0, 15.0],
    [3.0, 4.0, 4.0, 5.0, 6.0, 7.0, 8.0, 10.0, 12.0, 14.0, 16.0, 18.0, 20.0],
    [4.0, 5.0, 6.0, 8.0, 9.0, 11.0, 13.0, 15.0, 18.0, 20.0, 23.0, 25.0, 27.0],
    [6.0, 8.0, 9.0, 11.0, 13.0, 16.0, 19.0, 22.0, 25.0, 29.0, 32.0, 36.0, 40.0],
    [10.0, 12.0, 15.0, 18.0, 21.0, 25.0, 30.0, 35.0, 40.0, 46.0, 52.0, 57.0, 63.0],
    [14.0, 18.0, 22.0, 27.0, 33.0, 39.0, 46.0, 54.0, 63.0, 72.0, 81.0, 89.0, 97.0],
    [25.0, 30.0, 36.0, 43.0, 52.0, 62.0, 74.0, 87.0, 100.0, 115.0, 130.0, 140.0, 155.0],
    [40.0, 48.0, 58.0, 70.0, 84.0, 100.0, 120.0, 140.0, 160.0, 185.0, 210.0, 230.0, 250.0],
    [60.0, 75.0, 90.0, 110.0, 130.0, 160.0, 190.0, 220.0, 250.0, 290.0, 320.0, 360.0, 400.0],
    [100.0, 120.0, 150.0, 180.0, 210.0, 250.0, 300.0, 350.0, 400.0, 460.0, 520.0, 570.0, 630.0],
    [140.0, 180.0, 220.0, 270.0, 330.0, 390.0, 460.0, 540.0, 630.0, 720.0, 810.0, 890.0, 970.0],
    [
        250.0, 300.0, 360.0, 430.0, 520.0, 620.0, 740.0, 870.0, 1000.0, 1150.0, 1300.0, 1400.0,
        1550.0,
    ],
    [
        400.0, 480.0, 580.0, 700.0, 840.0, 1000.0, 1200.0, 1400.0, 1600.0, 1850.0, 2100.0, 2300.0,
        2500.0,
    ],
    [
        600.0, 750.0, 900.0, 1100.0, 1300.0, 1600.0, 1900.0, 2200.0, 2500.0, 2900.0, 3200.0, 3600.0,
        4000.0,
    ],
    [
        1000.0, 1200.0, 1500.0, 1800.0, 2100.0, 2500.0, 3000.0, 3500.0, 4000.0, 4600.0, 5200.0,
        5700.0, 6300.0,
    ],
    [
        1400.0, 1800.0, 2200.0, 2700.0, 3300.0, 3900.0, 4600.0, 5400.0, 6300.0, 7200.0, 8100.0,
        8900.0, 9700.0,
    ],
];

#[test]
fn it_grades_match_iso286_1_table1() {
    // 探针取 2.0 mm 而非 ≤1 mm：ISO 286-1 表 1 注明 IT14–IT18 不用于 ≤1 mm（实现未做此限制，不断言）
    for (i, row) in ISO286_1_TABLE1_IT_UM.iter().enumerate() {
        let grade = (i + 1) as u8;
        for (&d, &want) in PROBE_MM.iter().zip(row.iter()) {
            assert_eq!(iso286_it_um(d, grade), Some(want), "IT{grade} @ {d} mm");
        }
    }
    for (d, grade) in [
        (0.0, 7u8),
        (-5.0, 7),
        (f64::NAN, 7),
        (f64::INFINITY, 7),
        (3150.5, 7),
        (30.0, 0),
        (30.0, 19),
    ] {
        assert_eq!(iso286_it_um(d, grade), None, "iso286_it_um({d}, {grade})");
    }
}

#[test]
fn iso286_size_ranges_are_upper_inclusive() {
    // (B, “≤B”段 IT7, “>B”段 IT7)：ISO 286-1 尺寸段为“大于 A 至 B（含）”
    const IT7_BOUNDARIES: [(f64, f64, f64); 12] = [
        (3.0, 10.0, 12.0),
        (6.0, 12.0, 15.0),
        (10.0, 15.0, 18.0),
        (18.0, 18.0, 21.0),
        (30.0, 21.0, 25.0),
        (50.0, 25.0, 30.0),
        (80.0, 30.0, 35.0),
        (120.0, 35.0, 40.0),
        (180.0, 40.0, 46.0),
        (250.0, 46.0, 52.0),
        (315.0, 52.0, 57.0),
        (400.0, 57.0, 63.0),
    ];
    for (b, at_b, above_b) in IT7_BOUNDARIES {
        assert_eq!(iso286_it_um(b, 7), Some(at_b), "IT7 @ {b} mm (upper bound of its range)");
        let above = b + 0.01;
        assert_eq!(iso286_it_um(above, 7), Some(above_b), "IT7 @ {above} mm (next range)");
    }
    assert_eq!(iso286_it_um(500.0, 7), Some(63.0), "IT7 @ 500 mm");
    // ISO 286-1 表 2 细分段：r >50–65 ei=+41、>65–80 +43；s >120–140 +92、>140–160 +100
    check_zone((65.0, "r6", 19.0, 60.0, 41.0), false);
    check_zone((65.01, "r6", 19.0, 62.0, 43.0), false);
    check_zone((140.0, "s6", 25.0, 117.0, 92.0), false);
    check_zone((140.01, "s6", 25.0, 125.0, 100.0), false);
    // ISO 286-1 表 3：S7 的 ES=−ei+Δ7；s >355–400 +208（Δ7=21）、>400–450 +232、>450–500 +252（Δ7=23）
    check_zone((400.0, "S7", 57.0, -187.0, -244.0), true);
    check_zone((400.01, "S7", 63.0, -209.0, -272.0), true);
    check_zone((450.0, "S7", 63.0, -209.0, -272.0), true);
    check_zone((450.01, "S7", 63.0, -229.0, -292.0), true);
    // t 轴仅在 >24 mm 定义（>24–30 ei=+41）
    assert!(solve_iso286_zone(20.0, "t6").is_none(), "t6 @ 20 mm: t 轴仅在 >24 mm 定义");
    assert!(solve_iso286_zone(24.0, "t6").is_none(), "t6 @ 24 mm: 24 mm 属于 t 未定义段");
    check_zone((24.01, "t6", 13.0, 54.0, 41.0), false);
}

/// ISO 286-2 / GB/T 1800.2 轴极限偏差：(公称, 公差带, IT, es, ei)，µm
/// （a..h：es=表 2 基本偏差、ei=es−IT；j/k..u：ei=表 2 基本偏差、es=ei+IT）
const SHAFT_ROWS: [ZoneRow; 24] = [
    (50.0, "g6", 16.0, -9.0, -25.0),
    (80.0, "k6", 19.0, 21.0, 2.0),
    (30.0, "k6", 13.0, 15.0, 2.0),
    (25.0, "k4", 6.0, 8.0, 2.0),
    (25.0, "k8", 33.0, 33.0, 0.0),
    (40.0, "d9", 62.0, -80.0, -142.0),
    (450.0, "d9", 155.0, -230.0, -385.0),
    (25.0, "e8", 33.0, -40.0, -73.0),
    (5.0, "f7", 12.0, -10.0, -22.0),
    (60.0, "f7", 30.0, -30.0, -60.0),
    (120.0, "h6", 22.0, 0.0, -22.0),
    (25.0, "js6", 13.0, 6.5, -6.5),
    (60.0, "j5", 13.0, 6.0, -7.0),
    (60.0, "j6", 19.0, 12.0, -7.0),
    (200.0, "j6", 29.0, 16.0, -13.0),
    (100.0, "j7", 35.0, 20.0, -15.0),
    (30.0, "m6", 13.0, 21.0, 8.0),
    (40.0, "n6", 16.0, 33.0, 17.0),
    (70.0, "r6", 19.0, 62.0, 43.0),
    (100.0, "s6", 22.0, 93.0, 71.0),
    (40.0, "t6", 16.0, 64.0, 48.0),
    (40.0, "u6", 16.0, 76.0, 60.0),
    (45.0, "u6", 16.0, 86.0, 70.0),
    (420.0, "u6", 40.0, 530.0, 490.0),
];

#[test]
fn shaft_zones_match_iso286_2() {
    // k 的 IT 依赖（表 2）：IT4–IT7 取 +2@>18–30，≤IT3 与 >IT7 取 0；j7 只取 ≤180 mm
    for row in SHAFT_ROWS {
        check_zone(row, false);
    }
}

/// ISO 286-2 / GB/T 1800.2 孔极限偏差：(公称, 公差带, IT, ES, EI)，µm
/// （表 3：A..H 为 EI=−es；J 查 J 表；K/M/N ≤IT8 与 P..U ≤IT7 为 ES=−ei+Δ，Δ=IT_n−IT_(n−1)；
/// N >IT8 且 >3 mm 时 ES=0；P..U >IT7 时 ES=−ei）
const HOLE_ROWS: [ZoneRow; 25] = [
    (30.0, "H7", 21.0, 21.0, 0.0),
    (50.0, "H8", 39.0, 39.0, 0.0),
    (100.0, "H11", 220.0, 220.0, 0.0),
    (18.0, "G7", 18.0, 24.0, 6.0),
    (25.0, "F8", 33.0, 53.0, 20.0),
    (60.0, "E9", 74.0, 134.0, 60.0),
    (100.0, "D10", 140.0, 260.0, 120.0),
    (60.0, "JS7", 30.0, 15.0, -15.0),
    (25.0, "J6", 13.0, 8.0, -5.0),
    (40.0, "J7", 25.0, 14.0, -11.0),
    (100.0, "J8", 54.0, 34.0, -20.0),
    (25.0, "K6", 13.0, 2.0, -11.0),
    (100.0, "K7", 35.0, 10.0, -25.0),
    (25.0, "M7", 21.0, 0.0, -21.0),
    (40.0, "M8", 39.0, 5.0, -34.0),
    (4.0, "N7", 12.0, -4.0, -16.0),
    (25.0, "N7", 21.0, -7.0, -28.0),
    (60.0, "N9", 74.0, 0.0, -74.0),
    (8.0, "P7", 15.0, -9.0, -24.0),
    (25.0, "P7", 21.0, -14.0, -35.0),
    (25.0, "P9", 52.0, -22.0, -74.0),
    (70.0, "R7", 30.0, -32.0, -62.0),
    (100.0, "S7", 35.0, -58.0, -93.0),
    (40.0, "T7", 25.0, -39.0, -64.0),
    (30.0, "U7", 21.0, -40.0, -61.0),
];

#[test]
fn hole_zones_match_iso286_2() {
    // JS7 只用偶数 IT（奇数 IT 的取偶规则在 ISO 286-1 中为“可”）；K..U 孔最小取 4 mm；K 只用 K6/K7
    for row in HOLE_ROWS {
        check_zone(row, true);
    }
    let js = solve_iso286_zone(60.0, "JS7").expect("JS7 @ 60 mm must solve");
    assert_eq!((js.letter.as_str(), js.grade), ("JS", 7), "JS7 @ 60: (letter, grade)");
    // 等级超出 IT1–IT18、大小写混用、ISO 286 未使用字母 L
    for bad in ["H19", "Js7", "L7"] {
        assert!(solve_iso286_zone(30.0, bad).is_none(), "{bad} 不是合法 ISO 286 公差带");
    }
}

#[test]
fn fit_pairs_and_diameter_prefixes() {
    let single = parse_iso286_fit("%%c30H7").expect("%%c30H7 must parse");
    assert_eq!(single.raw_text, "%%c30H7", "%%c30H7: raw_text");
    assert_eq!(single.nominal_mm, 30.0, "%%c30H7: nominal_mm");
    let h7 = single.hole.as_ref().expect("H7 is a hole zone");
    assert_eq!(h7.designation, "H7", "%%c30H7: hole designation");
    assert_um("%%c30H7 upper", h7.upper_dev_mm, 21.0);
    assert_um("%%c30H7 lower", h7.lower_dev_mm, 0.0);
    assert!(
        single.shaft.is_none() && single.fit_type.is_none() && single.min_clearance_mm.is_none(),
        "%%c30H7: single hole zone has no shaft / fit_type / clearance"
    );
    // 间隙 = 孔偏差 − 轴偏差（µm）：min ≥ 0 为间隙配合，max ≤ 0 为过盈配合，其余为过渡配合
    for (text, fit, min_um, max_um) in [
        ("Ø25G7/h6", "clearance", 7.0, 41.0),
        ("Ø80H8/f7", "clearance", 30.0, 106.0),
        ("Ø30H7/k6", "transition", -15.0, 19.0),
        ("Ø100H7/s6", "interference", -93.0, -36.0),
    ] {
        let f = parse_iso286_fit(text).unwrap_or_else(|| panic!("{text} must parse"));
        assert!(f.hole.is_some() && f.shaft.is_some(), "{text}: hole and shaft");
        assert_eq!(f.fit_type, Some(fit), "{text}: fit_type");
        let min_cl = f.min_clearance_mm.unwrap_or_else(|| panic!("{text}: min_clearance_mm"));
        let max_cl = f.max_clearance_mm.unwrap_or_else(|| panic!("{text}: max_clearance_mm"));
        assert_um(&format!("{text} min_clearance"), min_cl, min_um);
        assert_um(&format!("{text} max_clearance"), max_cl, max_um);
    }
    let all = parse_all_iso286_fits("%%c30H7, Ø50g6, ⌀80k6");
    let summary: Vec<(f64, Option<&str>, Option<&str>)> = all
        .iter()
        .map(|f| {
            (
                f.nominal_mm,
                f.hole.as_ref().map(|z| z.designation.as_str()),
                f.shaft.as_ref().map(|z| z.designation.as_str()),
            )
        })
        .collect();
    assert_eq!(
        summary,
        vec![(30.0, Some("H7"), None), (50.0, None, Some("g6")), (80.0, None, Some("k6"))],
        "parse_all_iso286_fits: (nominal, hole, shaft) in text order"
    );
    let g6 = all[1].shaft.as_ref().expect("Ø50g6 is a shaft zone");
    assert_um("Ø50g6 upper", g6.upper_dev_mm, -9.0);
    assert_um("Ø50g6 lower", g6.lower_dev_mm, -25.0);
    let k6 = all[2].shaft.as_ref().expect("⌀80k6 is a shaft zone");
    assert_um("⌀80k6 upper", k6.upper_dev_mm, 21.0);
    assert_um("⌀80k6 lower", k6.lower_dev_mm, 2.0);
}

#[test]
fn gbt1804_iso2768_general_tolerance_tables() {
    // GB/T 1804-2000 表 1 = ISO 2768-1 表 1（±mm）：0.5–3, >3–6, >6–30, >30–120, >120–400,
    // >400–1000, >1000–2000, >2000–4000
    const LINEAR_PROBE_MM: [f64; 8] = [1.0, 4.0, 10.0, 50.0, 200.0, 500.0, 1500.0, 3000.0];
    let linear: [(char, [Option<f64>; 8]); 4] = [
        ('f', [Some(0.05), Some(0.05), Some(0.1), Some(0.15), Some(0.2), Some(0.3), Some(0.5), None]),
        ('m', [Some(0.1), Some(0.1), Some(0.2), Some(0.3), Some(0.5), Some(0.8), Some(1.2), Some(2.0)]),
        ('c', [Some(0.2), Some(0.3), Some(0.5), Some(0.8), Some(1.2), Some(2.0), Some(3.0), Some(4.0)]),
        ('v', [None, Some(0.5), Some(1.0), Some(1.5), Some(2.5), Some(4.0), Some(6.0), Some(8.0)]),
    ];
    for (cls, row) in linear {
        for (&d, want) in LINEAR_PROBE_MM.iter().zip(row) {
            assert_eq!(lookup_gbt1804_linear_tol_mm(d, cls), want, "linear {cls} @ {d} mm");
        }
    }
    // 尺寸段上界含
    for (d, cls, want) in [
        (0.5, 'f', Some(0.05)),
        (3.0, 'm', Some(0.1)),
        (6.0, 'c', Some(0.3)),
        (30.0, 'f', Some(0.1)),
        (30.01, 'f', Some(0.15)),
        (120.0, 'm', Some(0.3)),
        (400.0, 'c', Some(1.2)),
        (1000.0, 'v', Some(4.0)),
        (2000.0, 'm', Some(1.2)),
        (4000.0, 'c', Some(4.0)),
        (0.49, 'm', None),
        (4000.5, 'm', None),
        (50.0, 'x', None),
    ] {
        assert_eq!(lookup_gbt1804_linear_tol_mm(d, cls), want, "linear boundary {cls} @ {d} mm");
    }
    // 表 2 倒圆半径/倒角高度：只取 GB/T 1804-2000 与 ISO 2768-1 一致的 ≤30 mm 段
    for (d, cls, want) in [
        (1.0, 'f', Some(0.2)),
        (3.0, 'm', Some(0.2)),
        (4.0, 'c', Some(1.0)),
        (6.0, 'v', Some(1.0)),
        (10.0, 'm', Some(1.0)),
        (30.0, 'c', Some(2.0)),
        (0.4, 'm', None),
        (10.0, 'x', None),
    ] {
        assert_eq!(lookup_gbt1804_chamfer_radius_tol_mm(d, cls), want, "chamfer/radius {cls} @ {d} mm");
    }
    // 表 3 角度（按短边，±度；分→度）：≤10, >10–50, >50–120, >120–400, >400
    const ANGLE_PROBE_MM: [f64; 5] = [5.0, 30.0, 80.0, 200.0, 500.0];
    let angular: [(char, [f64; 5]); 4] = [
        ('f', [1.0, 30.0 / 60.0, 20.0 / 60.0, 10.0 / 60.0, 5.0 / 60.0]),
        ('m', [1.0, 30.0 / 60.0, 20.0 / 60.0, 10.0 / 60.0, 5.0 / 60.0]),
        ('c', [1.5, 1.0, 30.0 / 60.0, 15.0 / 60.0, 10.0 / 60.0]),
        ('v', [3.0, 2.0, 1.0, 30.0 / 60.0, 20.0 / 60.0]),
    ];
    for (cls, row) in angular {
        for (&side, want) in ANGLE_PROBE_MM.iter().zip(row) {
            let got = lookup_gbt1804_angular_tol_deg(side, cls)
                .unwrap_or_else(|| panic!("angular {cls} @ {side} mm returned None"));
            assert!(
                (got - want).abs() <= 1e-12 * want,
                "angular {cls} @ {side} mm: got {got}°, want {want}°"
            );
        }
    }
    for (side, want) in [(10.0, 1.0), (50.0, 30.0 / 60.0), (120.0, 20.0 / 60.0), (400.0, 10.0 / 60.0)] {
        let got = lookup_gbt1804_angular_tol_deg(side, 'm')
            .unwrap_or_else(|| panic!("angular boundary m @ {side} mm returned None"));
        assert!(
            (got - want).abs() <= 1e-12 * want,
            "angular boundary m @ {side} mm: got {got}°, want {want}°"
        );
    }
    assert_eq!(lookup_gbt1804_angular_tol_deg(0.0, 'm'), None, "angular m @ 0 mm");
    // ISO 2768-2 表 1 直线度/平面度（mm）：≤10, >10–30, >30–100, >100–300, >300–1000, >1000–3000
    const FLAT_PROBE_MM: [f64; 6] = [5.0, 20.0, 50.0, 200.0, 500.0, 2000.0];
    let flatness: [(char, [f64; 6]); 3] = [
        ('H', [0.02, 0.05, 0.1, 0.2, 0.3, 0.4]),
        ('K', [0.05, 0.1, 0.2, 0.4, 0.6, 0.8]),
        ('L', [0.1, 0.2, 0.4, 0.8, 1.2, 1.6]),
    ];
    for (cls, row) in flatness {
        for (&d, want) in FLAT_PROBE_MM.iter().zip(row) {
            assert_eq!(lookup_iso2768_2_flatness_mm(d, cls), Some(want), "flatness {cls} @ {d} mm");
        }
    }
    for (d, cls, want) in [
        (10.0, 'H', Some(0.02)),
        (30.0, 'K', Some(0.1)),
        (100.0, 'L', Some(0.4)),
        (300.0, 'H', Some(0.2)),
        (1000.0, 'K', Some(0.6)),
        (3000.0, 'L', Some(1.6)),
        (3000.5, 'H', None),
        (0.0, 'K', None),
        (50.0, 'M', None),
    ] {
        assert_eq!(lookup_iso2768_2_flatness_mm(d, cls), want, "flatness boundary {cls} @ {d} mm");
    }
}

#[test]
fn general_tolerance_spec_negatives_and_variants() {
    // 等级必须是独立的等级字母 f/m/c/v；分部号、年份、相邻数字与单词首字母不得被误读
    for text in ["ISO 2768 - fine", "ISO 2768-2 K", "GB/T 18041-m", "ISO 27681-m", "GB/T 1804-2000"] {
        assert_eq!(parse_general_tolerance_spec(text), None, "{text:?}");
    }
    let spec = |standard: &str, linear: &str, geometric: Option<&str>, designation: &str, raw: &str| {
        GeneralToleranceSpec {
            standard: standard.to_string(),
            linear_class: linear.to_string(),
            geometric_class: geometric.map(str::to_string),
            designation: designation.to_string(),
            raw_note: raw.to_string(),
        }
    };
    // 不重复 mcad.rs mod tests 已覆盖的 "GB/T 1804-m" 与 "ISO 2768-mK"
    for (text, want) in [
        ("GB/T 1804-2000 C级", spec("GB/T 1804-2000", "c", None, "GB/T 1804-c", "GB/T 1804-2000 C级")),
        ("GB/T1804-2000-f", spec("GB/T 1804-2000", "f", None, "GB/T 1804-f", "GB/T1804-2000-f")),
        ("ISO 2768-1 c", spec("ISO 2768-1", "c", None, "ISO 2768-c", "ISO 2768-1 c")),
        ("ISO 2768—fH", spec("ISO 2768-1", "f", Some("H"), "ISO 2768-fH", "ISO 2768—fH")),
    ] {
        assert_eq!(parse_general_tolerance_spec(text), Some(want), "{text:?}");
    }
}
