"""Regression tests for Wave 4A code-review fixes (Issue #8: #8.4 - #8.19)."""

import json
import os
import re
import subprocess
from pathlib import Path

import ezdxf
import pytest

REPO = Path(__file__).resolve().parents[1]


def cad_bin() -> str:
    env_bin = os.environ.get("MAIYULAO_CAD_BIN") or os.environ.get("CAD_BIN")
    if env_bin:
        return env_bin
    root = REPO / "rust/cadpeek_rs/target"
    return str(max(root.glob("*/maiyulao-cad"), key=lambda p: p.stat().st_mtime_ns))


def run_cli(*args, cwd=None, env=None):
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        [cad_bin(), *args],
        cwd=cwd,
        env=merged,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_8_4_filtered_aec_audit_recomputes_derived_fields(tmp_path):
    """#8.4: audit --domain aec --bbox recomputes status, counts, intersections, and span_bbox."""
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    doc.layers.add("AXIS")
    msp = doc.modelspace()
    # 3x3 axis grid (0, 6000, 12000) x (0, 4000, 8000)
    for x, lbl in ((0, "1"), (6000, "2"), (12000, "3")):
        msp.add_line((x, -1000), (x, 9000), dxfattribs={"layer": "AXIS"})
        msp.add_circle((x, -1500), 400, dxfattribs={"layer": "AXIS"})
        msp.add_text(lbl, height=300, dxfattribs={"layer": "AXIS"}).set_placement((x, -1500))
    for y, lbl in ((0, "A"), (4000, "B"), (8000, "C")):
        msp.add_line((-1000, y), (13000, y), dxfattribs={"layer": "AXIS"})
        msp.add_circle((-1500, y), 400, dxfattribs={"layer": "AXIS"})
        msp.add_text(lbl, height=300, dxfattribs={"layer": "AXIS"}).set_placement((-1500, y))
    # Schedule table at x >= 22000
    for x in (22000, 26000, 30000, 34000):
        msp.add_line((x, 0), (x, 4500))
    for y in (0, 1500, 3000, 4500):
        msp.add_line((22000, y), (34000, y))
    msp.add_text("门窗表", height=400).set_placement((27000, 5200))
    msp.add_text("编号", height=300).set_placement((23000, 3600))
    msp.add_text("规格", height=300).set_placement((27000, 3600))
    msp.add_text("数量", height=300).set_placement((31000, 3600))
    msp.add_text("M1021", height=300).set_placement((23000, 2100))
    msp.add_text("1000x2100", height=300).set_placement((27000, 2100))
    msp.add_text("2", height=300).set_placement((31000, 2100))
    msp.add_text("C1518", height=300).set_placement((23000, 600))
    msp.add_text("1500x1800", height=300).set_placement((27000, 600))
    msp.add_text("1", height=300).set_placement((31000, 600))
    # Plan occurrences
    msp.add_text("M1021", height=300).set_placement((2000, 1000))
    msp.add_text("M1021", height=300).set_placement((15000, 1000))
    msp.add_text("C1518", height=300).set_placement((3000, 3000))
    p = tmp_path / "aec_filter.dxf"
    doc.saveas(p)

    proc = run_cli("audit", str(p), "--domain", "aec", "--bbox=-2000,-2000,7000,5000", "--json")
    assert proc.returncode == 0, proc.stderr
    aec = json.loads(proc.stdout)["aec"]
    # 2 x-axes x 2 y-axes => 4 intersections (not 9), span_bbox updated to [0, 0, 6000, 4000]
    assert len(aec["axes"]["x_axes"]) == 2
    assert len(aec["axes"]["y_axes"]) == 2
    assert len(aec["axes"]["intersections"]) == 4
    assert aec["axes"]["span_bbox"] == [0.0, 0.0, 6000.0, 4000.0]
    # Cross-check status & summary counts recomputed
    cc = aec["cross_check"]
    m_item = next(it for it in cc["items"] if it["code"] == "M1021")
    assert m_item["plan_qty"] == 1
    assert m_item["delta"] == -1
    assert m_item["status"] == "plan_missing"
    assert cc["matched"] == 1
    assert cc["plan_missing"] == 1


def test_8_5_numeric_door_schedule_excludes_axis_bubbles_and_notes(tmp_path):
    """#8.5: Numeric door marks require exact match and ignore axis bubbles and numbered notes."""
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    doc.layers.add("AXIS")
    msp = doc.modelspace()
    # Door schedule table
    for x in (20000, 24000, 28000, 32000):
        msp.add_line((x, 0), (x, 4500))
    for y in (0, 1500, 3000, 4500):
        msp.add_line((20000, y), (32000, y))
    msp.add_text("DOOR SCHEDULE", height=400).set_placement((24000, 5200))
    msp.add_text("MARK", height=300).set_placement((21000, 3600))
    msp.add_text("SIZE", height=300).set_placement((25000, 3600))
    msp.add_text("QTY", height=300).set_placement((29000, 3600))
    msp.add_text("1", height=300).set_placement((21000, 2100))
    msp.add_text("3070", height=300).set_placement((25000, 2100))
    msp.add_text("2", height=300).set_placement((29000, 2100))
    msp.add_text("2", height=300).set_placement((21000, 600))
    msp.add_text("2868", height=300).set_placement((25000, 600))
    msp.add_text("1", height=300).set_placement((29000, 600))
    # Plan door marks
    msp.add_text("1", height=300).set_placement((2000, 2000))
    msp.add_text("1", height=300).set_placement((6000, 2000))
    msp.add_text("2", height=300).set_placement((4000, 5000))
    # Axis line with bubble "1" + numbered note "1. ALL DIMENSIONS IN MM"
    msp.add_line((0, 0), (0, 8000), dxfattribs={"layer": "AXIS"})
    msp.add_circle((0, -800), 400, dxfattribs={"layer": "AXIS"})
    msp.add_text("1", height=300, dxfattribs={"layer": "AXIS"}).set_placement((0, -800))
    msp.add_text("1. ALL DIMENSIONS IN MM", height=300).set_placement((1000, 9000))
    p = tmp_path / "door_num.dxf"
    doc.saveas(p)

    proc = run_cli("audit", str(p), "--domain", "aec", "--json")
    assert proc.returncode == 0, proc.stderr
    cc = json.loads(proc.stdout)["aec"]["cross_check"]
    it1 = next(it for it in cc["items"] if it["code"] == "1")
    assert it1["plan_qty"] == 2
    assert it1["delta"] == 0
    assert it1["status"] == "match"


def test_8_6_8_9_threads_case_sensitive_qty_prefix_and_bore_iso286_fits(tmp_path):
    """#8.6 & #8.9: Lowercase m6/m2/m3 are not threads; 4XM6 is; BORE 25H7 & KEYWAY 12H9 parse."""
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_text("%%c20 m6", height=3).set_placement((0, 0))
    msp.add_text("%%c20H7/m6", height=3).set_placement((0, 10))
    msp.add_text("AREA 12.5 m2", height=3).set_placement((0, 20))
    msp.add_text("VOLUME 3 m3", height=3).set_placement((0, 30))
    msp.add_text("4XM6", height=3).set_placement((0, 40))
    msp.add_text("BORE 25H7", height=3).set_placement((0, 50))
    msp.add_text("KEYWAY 12H9", height=3).set_placement((0, 60))
    p = tmp_path / "threads_fits.dxf"
    doc.saveas(p)

    pmi = json.loads(run_cli("audit", str(p), "--domain", "mcad", "--no-rotate", "--json").stdout)["mcad"]["pmi"]
    thread_des = [t["designation"] for t in pmi["threads"]]
    assert thread_des == ["M6"], f"unexpected threads: {thread_des}"
    fit_raws = [f["raw_text"] for f in pmi["iso286_fits"]]
    assert any("25H7" in r for r in fit_raws), f"missing BORE 25H7 in {fit_raws}"
    assert any("12H9" in r for r in fit_raws), f"missing KEYWAY 12H9 in {fit_raws}"


def test_8_7_8_13_8_15_8_16_8_18_iso286_tables_and_no_negative_zero(tmp_path):
    """#8.7, #8.13, #8.15, #8.16, #8.18: ISO 286-1/2 exact tables (<=3mm delta=0, K8/K3, j7, >500mm IT & J, +0.0)."""
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    tokens = [
        "%%c3P7", "%%c2K7", "%%c3N7",
        "%%c25K8", "%%c40K8", "%%c100K8", "%%c25K3",
        "%%c200j7", "%%c300j7", "%%c350j7",
        "%%c25H7", "%%c20H7/h6",
        "%%c600JS6", "%%c600JS8", "%%c600JS9", "%%c600JS11",
        "%%c600J7",
    ]
    for i, tok in enumerate(tokens):
        msp.add_text(tok, height=3).set_placement((0, i * 10))
    p = tmp_path / "iso286_exact.dxf"
    doc.saveas(p)

    proc = run_cli("audit", str(p), "--domain", "mcad", "--no-rotate", "--json")
    assert proc.returncode == 0, proc.stderr
    # #8.16: Zero negative-zero floats anywhere in serialized JSON
    assert re.search(r":\s*-0\.0(?![0-9])", proc.stdout) is None, "Found -0.0 in MCAD JSON output"
    fits = json.loads(proc.stdout)["mcad"]["pmi"]["iso286_fits"]
    by_raw = {f["raw_text"]: f for f in fits}

    # #8.7: <=3mm delta=0
    assert (by_raw["Ø3P7"]["hole"]["upper_dev_mm"], by_raw["Ø3P7"]["hole"]["lower_dev_mm"]) == (-0.006, -0.016)
    assert (by_raw["Ø2K7"]["hole"]["upper_dev_mm"], by_raw["Ø2K7"]["hole"]["lower_dev_mm"]) == (0.0, -0.01)
    assert (by_raw["Ø3N7"]["hole"]["upper_dev_mm"], by_raw["Ø3N7"]["hole"]["lower_dev_mm"]) == (-0.004, -0.014)

    # #8.13: K8 & K3 hole deviations
    assert (by_raw["Ø25K8"]["hole"]["upper_dev_mm"], by_raw["Ø25K8"]["hole"]["lower_dev_mm"]) == (0.01, -0.023)
    assert (by_raw["Ø40K8"]["hole"]["upper_dev_mm"], by_raw["Ø40K8"]["hole"]["lower_dev_mm"]) == (0.012, -0.027)
    assert (by_raw["Ø100K8"]["hole"]["upper_dev_mm"], by_raw["Ø100K8"]["hole"]["lower_dev_mm"]) == (0.016, -0.038)
    assert (by_raw["Ø25K3"]["hole"]["upper_dev_mm"], by_raw["Ø25K3"]["hole"]["lower_dev_mm"]) == (-0.0005, -0.0045)

    # #8.15: j7 >180..400mm
    assert (by_raw["Ø200j7"]["shaft"]["upper_dev_mm"], by_raw["Ø200j7"]["shaft"]["lower_dev_mm"]) == (0.025, -0.021)
    assert (by_raw["Ø300j7"]["shaft"]["upper_dev_mm"], by_raw["Ø300j7"]["shaft"]["lower_dev_mm"]) == (0.026, -0.026)
    assert (by_raw["Ø350j7"]["shaft"]["upper_dev_mm"], by_raw["Ø350j7"]["shaft"]["lower_dev_mm"]) == (0.029, -0.028)

    # #8.18: >500mm tabulated IT values & J hole undefined above 500mm
    assert by_raw["Ø600JS6"]["hole"]["it_um"] == 44.0
    assert by_raw["Ø600JS8"]["hole"]["it_um"] == 110.0
    assert by_raw["Ø600JS9"]["hole"]["it_um"] == 175.0
    assert by_raw["Ø600JS11"]["hole"]["it_um"] == 440.0
    assert "Ø600J7" not in by_raw


def test_8_8_and_8_14_apartment_block_rooms_and_core_avoiding_centroid(tmp_path):
    """#8.8 & #8.14: Block named APARTMENT_A is not treated as door; room centroid avoids central core."""
    # #8.8
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    blk = doc.blocks.new("APARTMENT_A")
    blk.add_lwpolyline([(0, 0), (4000, 0), (4000, 3000), (0, 3000)], close=True, dxfattribs={"layer": "0"})
    blk.add_lwpolyline([(-200, -200), (4200, -200), (4200, 3200), (-200, 3200)], close=True, dxfattribs={"layer": "0"})
    doc.modelspace().add_blockref("APARTMENT_A", (0, 0), dxfattribs={"layer": "WALL"})
    doc.modelspace().add_text("ROOM", height=300).set_placement((2000, 1500))
    p_apt = tmp_path / "apt.dxf"
    doc.saveas(p_apt)
    aec = json.loads(run_cli("audit", str(p_apt), "--domain", "aec", "--no-rotate", "--json").stdout)["aec"]
    assert aec["virtual_rooms_count"] == 1
    assert abs(aec["virtual_rooms"][0]["area_m2"] - 12.0) < 0.05

    # #8.14
    doc2 = ezdxf.new("R2010")
    doc2.header["$INSUNITS"] = 4
    msp2 = doc2.modelspace()
    msp2.add_lwpolyline([(0, 0), (10000, 0), (10000, 10000), (0, 10000)], close=True, dxfattribs={"layer": "WALL"})
    msp2.add_lwpolyline([(-200, -200), (10200, -200), (10200, 10200), (-200, 10200)], close=True, dxfattribs={"layer": "WALL"})
    msp2.add_lwpolyline([(3300, 3300), (6700, 3300), (6700, 6700), (3300, 6700)], close=True, dxfattribs={"layer": "WALL"})
    msp2.add_lwpolyline([(3500, 3500), (6500, 3500), (6500, 6500), (3500, 6500)], close=True, dxfattribs={"layer": "WALL"})
    msp2.add_text("OFFICE", height=300).set_placement((1500, 8000))
    msp2.add_text("STORAGE", height=300).set_placement((4500, 4800))
    p_core = tmp_path / "core_room.dxf"
    doc2.saveas(p_core)
    aec2 = json.loads(run_cli("audit", str(p_core), "--domain", "aec", "--no-rotate", "--json").stdout)["aec"]
    office = next(r for r in aec2["virtual_rooms"] if r.get("name") == "OFFICE")
    cx, cy = office["centroid"]
    assert not (3300 <= cx <= 6700 and 3300 <= cy <= 6700), f"OFFICE centroid fell inside core: {office['centroid']}"


def test_8_10_8_11_8_12_mcad_dynamic_constraint_paperspace_source_and_stable_balloon_no(tmp_path):
    """#8.10, #8.11, #8.12: Skip dynamic constraints; tag PaperSpace source_layout; keep global balloon_no."""
    # #8.10: Public mechanical_example-imperial.dwg has dynamic constraint dimensions on *LayerNameForDynamicConstraint
    pub = REPO / "tests/fixtures/public_dwgs/mechanical_example-imperial.dwg"
    if pub.exists():
        pmi_pub = json.loads(run_cli("audit", str(pub), "--domain", "mcad", "--json").stdout)["mcad"]["pmi"]
        assert not any(
            b["layer"].lower() == "*layernamefordynamicconstraint" for b in pmi_pub["balloons"]
        )

    # #8.11: Model has geometry only; PaperSpace has Ø40H7 -> source_layout & degraded recorded
    doc11 = ezdxf.new("R12")
    doc11.header["$INSUNITS"] = 4
    doc11.modelspace().add_circle((0, 0), 10)
    doc11.paperspace().add_line((0, 0), (420, 0))
    doc11.paperspace().add_text("%%c40H7", height=3).set_placement((200, 5))
    p11 = tmp_path / "ps_pmi.dxf"
    doc11.saveas(p11)
    pmi11 = json.loads(
        run_cli("audit", str(p11), "--domain", "mcad", "--layout", "Model", "--no-rotate", "--json").stdout
    )["mcad"]["pmi"]
    assert pmi11["iso286_count"] == 1
    assert pmi11["iso286_fits"][0].get("source_layout") is not None
    assert pmi11["degraded"] is True
    assert any("pmi_harvested_from_other_layout" in r for r in pmi11["degraded_reasons"])

    # #8.12: Filtered audit preserves global balloon_no
    doc12 = ezdxf.new("R2010")
    doc12.header["$INSUNITS"] = 4
    msp12 = doc12.modelspace()
    msp12.add_text("%%c40H7", height=3).set_placement((0, 0))
    msp12.add_text("%%c30H7", height=3).set_placement((0, -40))
    msp12.add_text("%%c20H7", height=3).set_placement((0, -80))
    p12 = tmp_path / "balloons_stable.dxf"
    doc12.saveas(p12)
    full = json.loads(run_cli("audit", str(p12), "--domain", "mcad", "--no-rotate", "--json").stdout)["mcad"]["pmi"]
    b20_full = next(b for b in full["balloons"] if "20H7" in b["raw_callout"])
    assert b20_full["balloon_no"] == 3
    filt = json.loads(
        run_cli("audit", str(p12), "--domain", "mcad", "--no-rotate", "--bbox=-10,-100,50,-60", "--json").stdout
    )["mcad"]["pmi"]
    assert len(filt["balloons"]) == 1
    assert filt["balloons"][0]["balloon_no"] == 3


def test_8_17_and_8_19_angular_deg_fields_and_gbt1804_over_30mm_radius(tmp_path):
    """#8.17 & #8.19: Angular general tolerance uses *_deg + protractor gauge; GB/T 1804 >30mm radius is ±2.0."""
    # #8.17
    doc17 = ezdxf.new("R2010")
    doc17.header["$INSUNITS"] = 4
    msp17 = doc17.modelspace()
    msp17.add_line((0, 0), (40, 0))
    msp17.add_line((0, 0), (28.284, 28.284))
    dim = msp17.add_angular_dim_2l(
        base=(25, 10),
        line1=((0, 0), (40, 0)),
        line2=((0, 0), (28.284, 28.284)),
    )
    dim.render()
    msp17.add_text("ISO 2768-m", height=3).set_placement((0, 50))
    p17 = tmp_path / "ang_tol.dxf"
    doc17.saveas(p17)
    pmi17 = json.loads(run_cli("audit", str(p17), "--domain", "mcad", "--no-rotate", "--json").stdout)["mcad"]["pmi"]
    ang_gtd = next(g for g in pmi17["general_toleranced_dims"] if g["dim_kind"] == "angular")
    assert ang_gtd["unit"] == "deg"
    assert "sym_tol_mm" not in ang_gtd
    assert abs(ang_gtd["sym_tol_deg"] - 0.5) < 1e-4
    assert abs(ang_gtd["nominal_deg"] - 45.0) < 0.2
    ang_b = next(b for b in pmi17["balloons"] if b["category"] == "general_tolerance")
    assert ang_b["unit"] == "deg"
    assert "Protractor" in ang_b["suggested_gauge"]

    # #8.19: GB/T 1804-m R40 => ±2.0mm, R20 => ±1.0mm
    doc19 = ezdxf.new("R2010")
    doc19.header["$INSUNITS"] = 4
    msp19 = doc19.modelspace()
    msp19.add_circle((0, 0), 40)
    msp19.add_circle((120, 0), 20)
    msp19.add_radius_dim(center=(0, 0), radius=40, angle=45).render()
    msp19.add_radius_dim(center=(120, 0), radius=20, angle=45).render()
    msp19.add_text("未注公差按 GB/T 1804-m", height=3).set_placement((0, 60))
    p19 = tmp_path / "rad_gbt1804.dxf"
    doc19.saveas(p19)
    pmi19 = json.loads(run_cli("audit", str(p19), "--domain", "mcad", "--no-rotate", "--json").stdout)["mcad"]["pmi"]
    r40 = next(g for g in pmi19["general_toleranced_dims"] if abs(g["nominal_mm"] - 40.0) < 0.5)
    r20 = next(g for g in pmi19["general_toleranced_dims"] if abs(g["nominal_mm"] - 20.0) < 0.5)
    assert abs(r40["sym_tol_mm"] - 2.0) < 1e-4
    assert abs(r20["sym_tol_mm"] - 1.0) < 1e-4
