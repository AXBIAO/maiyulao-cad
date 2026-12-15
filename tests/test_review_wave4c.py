"""Wave 4C regression tests covering Issue #4 (#4.6-#4.21): deterministic title block & table contracts."""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path
import subprocess

import ezdxf
import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
PUBLIC_DWGS = REPO_ROOT / "tests" / "fixtures" / "public_dwgs"


def _cad_bin() -> str:
    env_bin = os.environ.get("MAIYULAO_CAD_BIN") or os.environ.get("CAD_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for rel in (
        "rust/cadpeek_rs/target/debug/maiyulao-cad",
        "rust/cadpeek_rs/target/release/maiyulao-cad",
    ):
        cand = REPO_ROOT / rel
        if cand.is_file():
            return str(cand)
    pytest.skip("maiyulao-cad binary not built")


def _run(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [_cad_bin(), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def _make_attrib_tb_dxf(path: Path, attribs: dict[str, str], add_box: bool = True) -> None:
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (841, 0), (841, 594), (0, 594)], close=True)
    for i in range(4):
        msp.add_text(f"NOTE {i+1}", dxfattribs={"height": 5.0, "insert": (20, 550 - i * 12)})
    blk = doc.blocks.new("TB")
    if add_box:
        blk.add_lwpolyline([(0, 0), (180, 0), (180, 60), (0, 60)], close=True)
    y = 48.0
    for tag in attribs:
        blk.add_attdef(tag, insert=(10, y), dxfattribs={"height": 4.0, "prompt": tag})
        y -= 10.0
    ins = msp.add_blockref("TB", (650, 10))
    ins.add_auto_attribs(attribs)
    doc.saveas(path)


def test_4_6_attrib_tb_bbox_covers_block_extents(tmp_path: Path):
    dxf = tmp_path / "tb_bbox.dxf"
    _make_attrib_tb_dxf(dxf, {"DWG_NO": "A-01", "DWG_TITLE": "FLOOR PLAN", "SCALE": "1:100"})
    proc = _run("inspect", str(dxf), "--json")
    assert proc.returncode == 0, proc.stderr
    tb = json.loads(proc.stdout)["inspect"]["title_block"]
    bb = tb["bbox"]
    assert bb[0] <= 650.5 and bb[1] <= 10.5 and bb[2] >= 829.5 and bb[3] >= 69.5, bb


def test_4_7_attrib_drawing_no_uses_strict_calendar_date(tmp_path: Path):
    dxf = tmp_path / "tb_dwgno.dxf"
    _make_attrib_tb_dxf(dxf, {"DWG_NO": "10-11-12", "DWG_TITLE": "PLAN", "SCALE": "1:100"})
    proc = _run("inspect", str(dxf), "--json")
    assert proc.returncode == 0, proc.stderr
    tb = json.loads(proc.stdout)["inspect"]["title_block"]
    assert tb["drawing_no"] == "10-11-12", tb


def test_4_8_parse_scale_thousands_separator(tmp_path: Path):
    dxf = tmp_path / "tb_scale.dxf"
    _make_attrib_tb_dxf(dxf, {"DWG_NO": "A-01", "DWG_TITLE": "SITE PLAN", "SCALE": "1:1,000"})
    proc = _run("inspect", str(dxf), "--json")
    assert proc.returncode == 0, proc.stderr
    tb = json.loads(proc.stdout)["inspect"]["title_block"]
    assert tb["scale"] == "1:1,000", tb


def test_4_9_dwgprops_not_written_to_structured_title_or_project(tmp_path: Path):
    dxf = tmp_path / "tb_summary.dxf"
    _make_attrib_tb_dxf(dxf, {"DWG_NO": "A-01", "SCALE": "1:100", "DATE": "2024-01-15"})
    # Inject $TITLE and $SUBJECT into HEADER section
    raw = dxf.read_text(encoding="utf-8")
    raw = raw.replace(
        "0\nENDSEC\n",
        "9\n$TITLE\n1\nTEMPLATE TITLE\n9\n$SUBJECT\n1\nSTRUCTURAL DISCIPLINE\n0\nENDSEC\n",
        1,
    )
    dxf.write_text(raw, encoding="utf-8")
    proc = _run("inspect", str(dxf), "--json")
    assert proc.returncode == 0, proc.stderr
    tb = json.loads(proc.stdout)["inspect"]["title_block"]
    assert tb["drawing_title"] is None, tb
    assert tb["project"] is None, tb


def test_4_10_catalog_csv_roles_exact_key_matching(tmp_path: Path):
    in_dir = tmp_path / "in"
    out_dir = tmp_path / "out"
    in_dir.mkdir()
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    msp.add_lwpolyline([(10, 10), (410, 10), (410, 287), (10, 287)], close=True)
    msp.add_circle((150, 180), 40)
    msp.add_line((50, 100), (150, 220))
    # 4x2 grid table at x=200..400, y=30..60
    for y in (30, 45, 60):
        msp.add_line((200, y), (400, y))
    for x in (200, 250, 300, 350, 400):
        msp.add_line((x, 30), (x, 60))
    cells = [
        (205, 50, "专业"),
        (255, 50, "建筑"),
        (305, 50, "设计单位"),
        (355, 50, "某某设计院"),
        (205, 35, "图号"),
        (255, 35, "A-01"),
        (305, 35, "日期"),
        (355, 35, "2024-01-15"),
    ]
    for x, y, txt in cells:
        msp.add_text(txt, dxfattribs={"height": 3.5, "insert": (x, y)})
    doc.saveas(in_dir / "t.dxf")

    proc = _run("inspect", str(in_dir), "-o", str(out_dir), "--json")
    assert proc.returncode == 0, proc.stderr
    with (out_dir / "catalog_summary.csv").open("r", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1
    assert rows[0]["project"] == "", rows[0]
    assert rows[0]["designer"] == "", rows[0]


def test_4_11_and_4_18_org_name_title_preserved_and_projection_not_project(tmp_path: Path):
    dxf = tmp_path / "org_proj.dxf"
    _make_attrib_tb_dxf(
        dxf,
        {
            "PROJECTION": "THIRD ANGLE",
            "DRAWING_TITLE": "某某设计研究院科研楼一层平面图",
            "DWG_NO": "M-100",
            "SCALE": "1:2",
        },
    )
    proc = _run("inspect", str(dxf), "--json")
    assert proc.returncode == 0, proc.stderr
    tb = json.loads(proc.stdout)["inspect"]["title_block"]
    assert tb["drawing_title"] == "某某设计研究院科研楼一层平面图", tb
    assert tb["project"] is None, tb


def test_4_12_zh_date_token_rejects_year_phrase(tmp_path: Path):
    dxf = tmp_path / "zh_date.dxf"
    _make_attrib_tb_dxf(dxf, {"F1": "2024年度改造工程", "F2": "1:25"})
    proc = _run(
        "inspect",
        str(dxf),
        "--json",
        env_extra={"MAIYULAO_DISABLE_DOMAIN_LEXICONS": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    tb = json.loads(proc.stdout)["inspect"]["title_block"]
    assert tb["date"] is None, tb


def test_4_13_stitch_tables_respects_title_and_distance(tmp_path: Path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    for x0, title, rows in [
        (0, "SCHEDULE A", [["Item", "Member", "Qty"], ["1", "Column", "12"], ["2", "Beam", "24"]]),
        (5000, "SCHEDULE B", [["Item", "Member", "Qty"], ["1", "Slab", "3"], ["2", "Wall", "8"]]),
    ]:
        for r in range(4):
            y = r * 20
            msp.add_line((x0, y), (x0 + 90, y))
        for c in range(4):
            x = x0 + c * 30
            msp.add_line((x, 0), (x, 60))
        msp.add_text(title, dxfattribs={"height": 5.0, "insert": (x0 + 10, 66)})
        for ri, row in enumerate(rows):
            for ci, val in enumerate(row):
                msp.add_text(val, dxfattribs={"height": 3.5, "insert": (x0 + ci * 30 + 4, 46 - ri * 20)})
    dxf = tmp_path / "two_tables.dxf"
    doc.saveas(dxf)

    proc = _run("inspect", str(dxf), "--json", "--fields", "stitched_tables,grid_tables")
    assert proc.returncode == 0, proc.stderr
    ins = json.loads(proc.stdout)["inspect"]
    assert len(ins.get("grid_tables", [])) == 2
    assert len(ins.get("stitched_tables", [])) == 0, ins.get("stitched_tables")


def test_4_14_project_graph_excludes_corrupt_files_and_marks_degraded(tmp_path: Path):
    for name in ("a.dxf", "b.dxf"):
        doc = ezdxf.new("R2010")
        msp = doc.modelspace()
        msp.add_line((0, 0), (100, 0))
        msp.add_text("HELLO", dxfattribs={"height": 5.0, "insert": (10, 10)})
        doc.saveas(tmp_path / name)
    (tmp_path / "corrupt.dwg").write_bytes(b"GARBAGE-NOT-A-DWG")
    (tmp_path / "bad.dxf").write_text("NOT A DXF FILE\n", encoding="utf-8")

    proc = _run("audit", str(tmp_path), "--json")
    assert proc.returncode == 0, proc.stderr
    d = json.loads(proc.stdout)
    assert d["sheets_count"] == 2, d
    assert d["failed_files_count"] == 2, d
    assert d["degraded"] is True, d
    for sh in d["project_graph"]["sheets"]:
        assert sh["role"] == "unknown", sh


def test_4_15_inner_neatline_border_does_not_kill_pslg(tmp_path: Path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # Outer 420x297, inner 10..410 x 10..287
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    msp.add_lwpolyline([(10, 10), (410, 10), (410, 287), (10, 287)], close=True)
    # 3x2 titleblock x=230..410, y=10..50
    for y in (10, 30, 50):
        msp.add_line((230, y), (410, y))
    for x in (230, 290, 350, 410):
        msp.add_line((x, 10), (x, 50))
    entries = [
        (233, 45, 2.0, "DRAWN BY"),
        (233, 36, 3.5, "J. SMITH"),
        (293, 45, 2.0, "CHECKED BY"),
        (293, 36, 3.5, "K. LEE"),
        (353, 45, 2.0, "DATE"),
        (378, 36, 3.5, "2024.01.15"),
        (233, 25, 2.0, "TITLE"),
        (233, 16, 3.5, "GROUND FLOOR PLAN"),
        (293, 25, 2.0, "SCALE"),
        (293, 16, 3.5, "1:100"),
        (353, 25, 2.0, "DWG NO"),
        (378, 16, 3.5, "A1.01"),
    ]
    for x, y, h, txt in entries:
        msp.add_text(txt, dxfattribs={"height": h, "insert": (x, y)})
    dxf = tmp_path / "inner_border.dxf"
    doc.saveas(dxf)

    proc = _run("inspect", str(dxf), "--json")
    assert proc.returncode == 0, proc.stderr
    tb = json.loads(proc.stdout)["inspect"]["title_block"]
    assert tb["source"] == "pslg_2cell", tb
    assert tb["drawing_no"] == "A1.01", tb
    assert tb["date"] == "2024.01.15", tb
    assert tb["author"] == "J. SMITH", tb


def test_4_16_and_4_19_scale_with_colon_not_mis_split(tmp_path: Path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    msp.add_lwpolyline([(10, 10), (410, 10), (410, 287), (10, 287)], close=True)
    for y in (30, 45, 60):
        msp.add_line((200, y), (395, y))
    for x in (200, 265, 330, 395):
        msp.add_line((x, 30), (x, 60))
    cells = [
        (203, 50, "DRAWN BY J. SMITH"),
        (268, 50, "CHECKED BY K. LEE"),
        (333, 50, "DATE 2024.01.15"),
        (203, 35, "TITLE GROUND FLOOR PLAN"),
        (268, 35, "SCALE 1:100"),
        (333, 35, "DWG NO A1.01"),
    ]
    for x, y, txt in cells:
        msp.add_text(txt, dxfattribs={"height": 3.0, "insert": (x, y)})
    dxf = tmp_path / "inline_scale.dxf"
    doc.saveas(dxf)

    proc = _run("inspect", str(dxf), "--json")
    assert proc.returncode == 0, proc.stderr
    tb = json.loads(proc.stdout)["inspect"]["title_block"]
    assert tb["scale"] == "1:100", tb
    assert "SCALE 1" not in tb["fields"], tb["fields"]
    assert ["SCALE 1", "100"] not in tb["title_block_raw_cells"], tb["title_block_raw_cells"]
    assert tb["author"] == "J. SMITH", tb


def test_4_17_title_block_has_author_field():
    dwg = PUBLIC_DWGS / "title_block-iso.dwg"
    proc = _run("inspect", str(dwg), "--json", "--fields", "title_block")
    assert proc.returncode == 0, proc.stderr
    tb = json.loads(proc.stdout)["inspect"]["title_block"]
    assert "author" in tb, tb


def test_4_20_boilerplate_reason_distinguishes_phase_and_org(tmp_path: Path):
    for bad_title, expected_reason in [
        ("施工图", "phase_stamp"),
        ("某某设计研究院", "org_name"),
    ]:
        doc = ezdxf.new("R2010")
        msp = doc.modelspace()
        msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
        for x in (300, 340, 400):
            msp.add_line((x, 20), (x, 60))
        for y in (20, 30, 40, 50, 60):
            msp.add_line((300, y), (400, y))
        for y, lbl, val in [
            (53, "图名", bad_title),
            (43, "审核人签字", "李四"),
            (33, "图号", "A-01"),
            (23, "比例", "1:100"),
        ]:
            msp.add_text(lbl, dxfattribs={"height": 3.5, "insert": (303, y)})
            msp.add_text(val, dxfattribs={"height": 3.5, "insert": (350, y)})
        msp.add_text("MAIN VIEW", dxfattribs={"height": 5.0, "insert": (100, 200)})
        msp.add_text("NOTE", dxfattribs={"height": 5.0, "insert": (20, 250)})
        dxf = tmp_path / f"bp_{expected_reason}.dxf"
        doc.saveas(dxf)

        proc = _run("inspect", str(dxf), "--json")
        assert proc.returncode == 0, proc.stderr
        tb = json.loads(proc.stdout)["inspect"]["title_block"]
        assert tb["drawing_title"] is None, tb
        rej = [r for r in tb.get("fields_rejected", []) if r["field"] == "drawing_title"]
        assert rej and rej[0]["reason"] == expected_reason, tb


def test_4_21_superscript_after_long_text_in_table_cell(tmp_path: Path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    for y in (100, 115, 130, 145):
        msp.add_line((100, y), (220, y))
    for x in (100, 140, 180, 220):
        msp.add_line((x, 100), (x, 145))
    for r, y in enumerate([136, 121, 106]):
        for c, x in enumerate([104, 144, 184]):
            if (r, c) == (0, 1):
                msp.add_text("面积 m", dxfattribs={"height": 3.0, "insert": (142, 136)})
                msp.add_text("2", dxfattribs={"height": 2.1, "insert": (151.5, 137)})
            else:
                msp.add_text(f"C{r}{c}", dxfattribs={"height": 3.0, "insert": (x, y)})
    dxf = tmp_path / "sup_cell.dxf"
    doc.saveas(dxf)

    proc = _run("inspect", str(dxf), "--json")
    assert proc.returncode == 0, proc.stderr
    gts = json.loads(proc.stdout)["inspect"]["grid_tables"]
    assert gts and gts[0]["grid"][0][1] == "面积 m²", gts[0]["grid"]
