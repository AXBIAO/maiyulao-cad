"""Wave 4B regression tests covering Issue #7 (#7.3-#7.25): silent truncation & degradation signals."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import zlib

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


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_cad_bin(), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _write_minimal_png(path: Path, width: int = 32, height: int = 32) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw_rows = b"".join(b"\x00" + (b"\xff\x00\x00" * width) for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw_rows))
        + chunk(b"IEND", b"")
    )
    path.write_bytes(png)


def _write_tiny_dxf(path: Path, text: str = "HELLO") -> None:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_line((0, 0), (100, 0))
    msp.add_text(text, dxfattribs={"height": 5.0, "insert": (10, 10)})
    doc.saveas(path)


def test_7_3_budget_tokens_syncs_frame_table_indices():
    dwg = PUBLIC_DWGS / "blocks_and_tables_-_metric.dwg"
    proc = _run("inspect", str(dwg), "--budget-tokens", "3000", "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)["inspect"]
    total_tables = len(data.get("native_tables", [])) + len(data.get("grid_tables", []))
    frames = data.get("frames", {}).get("frames", [])
    assert frames, "expected at least one frame"
    for fr in frames:
        for idx in fr.get("table_indices", []):
            assert 0 <= idx < total_tables, f"dangling table index {idx} >= {total_tables}"


def test_7_4_pslg_center_clutter_does_not_starve_titleblock(tmp_path: Path):
    # Write raw R12 DXF with 41,000 center lines followed by a 1000x700 border & 3x2 titleblock.
    parts = [
        "0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n4\n0\nENDSEC\n",
        "0\nSECTION\n2\nENTITIES\n",
    ]
    for i in range(41_000):
        x = 250.0 + (i % 500) * 1.0
        y = 200.0 + ((i // 500) % 300) * 1.0
        parts.append(
            f"0\nLINE\n8\n0\n10\n{x}\n20\n{y}\n30\n0\n11\n{x+0.3}\n21\n{y+0.3}\n31\n0\n"
        )
    # Border 1000x700
    for (x0, y0, x1, y1) in [
        (0, 0, 1000, 0),
        (1000, 0, 1000, 700),
        (1000, 700, 0, 700),
        (0, 700, 0, 0),
    ]:
        parts.append(f"0\nLINE\n8\nBORDER\n10\n{x0}\n20\n{y0}\n30\n0\n11\n{x1}\n21\n{y1}\n31\n0\n")
    # 3x2 titleblock in bottom-right: x in [760, 880, 1000], y in [0, 25, 50, 75]
    for y in (0, 25, 50, 75):
        parts.append(f"0\nLINE\n8\nTB\n10\n760\n20\n{y}\n30\n0\n11\n1000\n21\n{y}\n31\n0\n")
    for x in (760, 880, 1000):
        parts.append(f"0\nLINE\n8\nTB\n10\n{x}\n20\n0\n30\n0\n11\n{x}\n21\n75\n31\n0\n")
    for (tx, ty, txt) in [
        (770, 58, "DRAWING NO"),
        (890, 58, "S-01"),
        (770, 33, "SCALE"),
        (890, 33, "1:50"),
        (770, 8, "DATE"),
        (890, 8, "2021-02-02"),
        (30, 650, "NOTE 1: ALL DIMENSIONS IN MM"),
        (30, 635, "NOTE 2: CONCRETE C30"),
        (30, 620, "NOTE 3: DO NOT SCALE"),
    ]:
        parts.append(
            f"0\nTEXT\n8\nTEXT\n10\n{tx}\n20\n{ty}\n30\n0\n40\n8.0\n1\n{txt}\n"
        )
    parts.append("0\nENDSEC\n0\nEOF\n")
    dxf = tmp_path / "pslg_clutter.dxf"
    dxf.write_text("".join(parts), encoding="utf-8")

    proc = _run("inspect", str(dxf), "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)["inspect"]
    tb = data.get("title_block") or {}
    assert tb.get("drawing_no") == "S-01", tb
    assert tb.get("source") == "pslg_2cell", tb


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses chmod 000")
def test_7_5_unreadable_subdir_skipped_not_fatal(tmp_path: Path):
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    _write_tiny_dxf(ok_dir / "a.dxf", "HELLO_DIR_WALK")
    locked = tmp_path / "locked"
    locked.mkdir()
    os.chmod(locked, 0)
    try:
        out_dir = tmp_path / "cat_out"
        p_cat = _run("inspect", str(tmp_path), "-o", str(out_dir), "--json")
        assert p_cat.returncode == 0, p_cat.stderr
        cat = json.loads(p_cat.stdout)
        assert cat["succeeded"] == 1
        assert cat["degraded"] is True
        assert any(s["path"] == "locked" for s in cat.get("skipped_dirs", []))
        assert any("skipped_unreadable_dirs" in r for r in cat.get("degraded_reasons", []))

        p_q = _run("query", str(tmp_path), "--text", "HELLO_DIR_WALK", "--json")
        assert p_q.returncode == 0, p_q.stderr
        q = json.loads(p_q.stdout)
        assert q["matched_drawings"] == 1
        assert q["degraded"] is True
        assert any(s["path"] == "locked" for s in q.get("skipped_dirs", []))
    finally:
        os.chmod(locked, stat.S_IRWXU)


def test_7_6_and_7_15_dir_search_failed_files_and_bad_regex(tmp_path: Path):
    _write_tiny_dxf(tmp_path / "good.dxf", "NOTE_OK")
    (tmp_path / "garbage.dwg").write_bytes(os.urandom(4000))
    (tmp_path / "bad.dxf").write_text("not a dxf file at all\n", encoding="utf-8")

    p_ok = _run("query", str(tmp_path), "--text", "NOTE_OK", "--json")
    assert p_ok.returncode == 0, p_ok.stderr
    d = json.loads(p_ok.stdout)
    assert d["total_drawings_searched"] == 1
    assert d["matched_drawings"] == 1
    assert d["failed_drawings"] == 2
    assert len(d["failed_files"]) == 2
    assert d["degraded"] is True
    assert any("search_failed_files" in r for r in d["degraded_reasons"])

    p_bad_re = _run("query", str(tmp_path), "--text", "(", "--regex", "--json")
    assert p_bad_re.returncode != 0
    err = json.loads(p_bad_re.stdout or p_bad_re.stderr)
    assert err.get("error_code") == "PARSE_ERROR", err

    p_long_re = _run("query", str(tmp_path), "--text", "a" * 2049, "--regex", "--json")
    assert p_long_re.returncode != 0
    err2 = json.loads(p_long_re.stdout or p_long_re.stderr)
    assert err2.get("error_code") == "PARSE_ERROR", err2


def test_7_7_and_7_8_render_pdf_svg_degraded_parity_and_bad_ctb_font(tmp_path: Path):
    dwg = PUBLIC_DWGS / "lineweights.dwg"
    for ext in ("jpg", "pdf", "svg"):
        out_p = tmp_path / f"out.{ext}"
        proc = _run("render", str(dwg), "-o", str(out_p), "--json")
        assert proc.returncode == 0, proc.stderr
        d = json.loads(proc.stdout)
        assert d["degraded"] is True, f"{ext} missing degraded=True: {d}"
        assert any(r.startswith("missing_shx_fonts(") for r in d.get("degraded_reasons", [])), d

        out_bad = tmp_path / f"bad.{ext}"
        p_bad = _run(
            "render",
            str(dwg),
            "-o",
            str(out_bad),
            "--ctb",
            str(tmp_path / "nope.ctb"),
            "--font",
            str(tmp_path / "nope.ttf"),
            "--json",
        )
        assert p_bad.returncode == 0, p_bad.stderr
        db = json.loads(p_bad.stdout)
        reasons = db.get("degraded_reasons", [])
        assert db["degraded"] is True
        assert any(r.startswith("ctb_unreadable(") for r in reasons), reasons
        assert any(r.startswith("font_unavailable(") for r in reasons), reasons


def test_7_9_svg_reports_unsupported_image_underlay(tmp_path: Path):
    dwg = PUBLIC_DWGS / "sample_AC1018.dwg"
    out_svg = tmp_path / "sample.svg"
    proc = _run("render", str(dwg), "-o", str(out_svg), "--json")
    assert proc.returncode == 0, proc.stderr
    d = json.loads(proc.stdout)
    assert d["unsupported_count"] >= 2, d
    assert "IMAGE" in d["unsupported_kinds"] or "UNDERLAY" in d["unsupported_kinds"], d
    assert d["recommend_fallback"] is True, d
    assert d["degraded"] is True, d


def test_7_10_tiles_zoom_cap_and_min_zoom_error(tmp_path: Path):
    doc = ezdxf.new("R12")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_line((0, 0), (10, 10))
    msp.add_line((990, 990), (1000, 1000))
    dxf = tmp_path / "sparse.dxf"
    doc.saveas(dxf)

    out_ok = tmp_path / "tiles_ok"
    p_ok = _run("render", str(dxf), "--tiles", "--out", str(out_ok), "--max-zoom", "12", "--json")
    assert p_ok.returncode == 0, p_ok.stderr
    d = json.loads(p_ok.stdout)
    assert d["max_zoom"] == 8, d
    assert d["requested_max_zoom"] == 12, d
    assert d["truncated"] is True, d
    assert d["degraded"] is True, d
    assert d["index_html_path"] is not None and Path(d["index_html_path"]).is_file()

    out_err = tmp_path / "tiles_err"
    p_err = _run(
        "render",
        str(dxf),
        "--tiles",
        "--out",
        str(out_err),
        "--min-zoom",
        "10",
        "--max-zoom",
        "12",
        "--json",
    )
    assert p_err.returncode != 0


def test_7_11_and_7_23_geojson_truncation_and_null_index_html(tmp_path: Path):
    parts = [
        "0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n4\n0\nENDSEC\n",
        "0\nSECTION\n2\nENTITIES\n",
    ]
    for i in range(100_050):
        x = (i % 400) * 3
        y = (i // 400) * 3
        parts.append(
            f"0\nLINE\n8\n0\n10\n{x}\n20\n{y}\n30\n0\n11\n{x+1}\n21\n{y+1}\n31\n0\n"
        )
    parts.append("0\nENDSEC\n0\nEOF\n")
    dxf = tmp_path / "many_lines.dxf"
    dxf.write_text("".join(parts), encoding="utf-8")

    out_dir = tmp_path / "gj_out"
    proc = _run(
        "render", str(dxf), "--tiles", "--format", "geojson", "--out", str(out_dir), "--json"
    )
    assert proc.returncode == 0, proc.stderr
    d = json.loads(proc.stdout)
    assert d["feature_count"] == 100_000, d
    assert d["truncated"] is True, d
    assert d["dropped_features"] == 50, d
    assert d["degraded"] is True, d
    assert d["index_html_path"] is None, d
    tilemap = json.loads((out_dir / "tilemap.json").read_text(encoding="utf-8"))
    assert tilemap["index_html_path"] is None


def test_7_12_instances_cycle_degraded_single_multi_and_all(tmp_path: Path):
    doc = ezdxf.new("R2010")
    doc.layers.add("L1")
    doc.layers.add("L2")
    b_self = doc.blocks.new("SELF")
    b_self.add_line((0, 0), (10, 0))
    b_self.add_blockref("SELF", (0, 0))
    b_box = doc.blocks.new("BOX")
    b_box.add_line((0, 0), (5, 5))
    msp = doc.modelspace()
    msp.add_blockref("SELF", (0, 0), dxfattribs={"layer": "L1"})
    msp.add_blockref("BOX", (50, 0), dxfattribs={"layer": "L2"})
    msp.add_line((50, 0), (60, 0), dxfattribs={"layer": "L2"})
    dxf = tmp_path / "cycle.dxf"
    doc.saveas(dxf)

    for extra in (["--layer", "L1"], ["--layer", "L1,L2"], ["--layout", "all"]):
        proc = _run("query", str(dxf), "--instances", *extra, "--json")
        assert proc.returncode == 0, proc.stderr
        d = json.loads(proc.stdout)
        assert d.get("degraded") is True, (extra, d)
        assert any("block_cycle_refs" in r for r in d.get("degraded_reasons", [])), (extra, d)


def test_7_13_virtual_rooms_wall_filter_marks_degraded(tmp_path: Path):
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    doc.layers.add("A-PLAN")
    doc.layers.add("WALL")
    msp = doc.modelspace()
    # 4000x3000 double-wall room on A-PLAN (200 thick)
    for (a, b) in [
        ((0, 0), (4000, 0)),
        ((4000, 0), (4000, 3000)),
        ((4000, 3000), (0, 3000)),
        ((0, 3000), (0, 0)),
        ((200, 200), (3800, 200)),
        ((3800, 200), (3800, 2800)),
        ((3800, 2800), (200, 2800)),
        ((200, 2800), (200, 200)),
    ]:
        msp.add_line(a, b, dxfattribs={"layer": "A-PLAN"})
    # 4 lines on WALL far away
    for i in range(4):
        msp.add_line((20000 + i * 500, 0), (20000 + i * 500, 1000), dxfattribs={"layer": "WALL"})
    # 4000 short lines on layer 0 far away
    for i in range(4000):
        x = 50000 + (i % 200) * 150
        y = (i // 200) * 150
        msp.add_line((x, y), (x + 100, y), dxfattribs={"layer": "0"})
    dxf = tmp_path / "vrooms_filter.dxf"
    doc.saveas(dxf)

    proc = _run("audit", str(dxf), "--domain", "aec", "--no-rotate", "--json")
    assert proc.returncode == 0, proc.stderr
    d = json.loads(proc.stdout)
    assert d["degraded"] is True, d
    meta = d["aec"]["virtual_rooms_meta"]
    assert meta["segments_filtered"] >= 4000, meta
    assert meta["degraded"] is True, meta
    assert any("virtual_rooms_wall_layer_filter_applied" in r for r in meta["degraded_reasons"])


def test_7_14_sub_views_order_independent_and_cap_flagged(tmp_path: Path):
    def make_ab(path: Path, a_first: bool) -> None:
        parts = [
            "0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n4\n0\nENDSEC\n",
            "0\nSECTION\n2\nENTITIES\n",
        ]
        # 4000x3000 border
        for (x0, y0, x1, y1) in [
            (0, 0, 4000, 0),
            (4000, 0, 4000, 3000),
            (4000, 3000, 0, 3000),
            (0, 3000, 0, 0),
        ]:
            parts.append(f"0\nLINE\n8\n0\n10\n{x0}\n20\n{y0}\n30\n0\n11\n{x1}\n21\n{y1}\n31\n0\n")
        a_lines = []
        for i in range(8100):
            x = 200 + (i % 90) * 11
            y = 200 + (i // 90) * 11
            a_lines.append(f"0\nLINE\n8\n0\n10\n{x}\n20\n{y}\n30\n0\n11\n{x+8}\n21\n{y}\n31\n0\n")
        b_lines = []
        for i in range(21):
            x = 2500 + i * 50
            b_lines.append(f"0\nLINE\n8\n0\n10\n{x}\n20\n1500\n30\n0\n11\n{x}\n21\n2500\n31\n0\n")
        b_lines.append("0\nLINE\n8\n0\n10\n2500\n20\n1500\n30\n0\n11\n3500\n21\n1500\n31\n0\n")
        b_lines.append("0\nLINE\n8\n0\n10\n2500\n20\n2500\n30\n0\n11\n3500\n21\n2500\n31\n0\n")
        parts.extend(a_lines + b_lines if a_first else b_lines + a_lines)
        parts.append("0\nTEXT\n8\n0\n10\n500\n20\n1300\n30\n0\n40\n25\n1\nVIEW A\n")
        parts.append("0\nTEXT\n8\n0\n10\n2900\n20\n2600\n30\n0\n40\n25\n1\nVIEW B\n")
        parts.append("0\nENDSEC\n0\nEOF\n")
        path.write_text("".join(parts), encoding="utf-8")

    dxf_ab = tmp_path / "ab.dxf"
    dxf_ba = tmp_path / "ba.dxf"
    make_ab(dxf_ab, True)
    make_ab(dxf_ba, False)
    r_ab = json.loads(_run("inspect", str(dxf_ab), "--json").stdout)["inspect"]
    r_ba = json.loads(_run("inspect", str(dxf_ba), "--json").stdout)["inspect"]
    sv_ab = r_ab["frames"]["frames"][0]["sub_views"]
    sv_ba = r_ba["frames"]["frames"][0]["sub_views"]
    assert len(sv_ab) == 2, sv_ab
    assert len(sv_ba) == 2, sv_ba

    # 30 separated sub-views -> capped at 24 with sub_views_truncated=True
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (10000, 0), (10000, 8000), (0, 8000)], close=True)
    for idx in range(30):
        gx = idx % 6
        gy = idx // 6
        ox = 500 + gx * 1500
        oy = 500 + gy * 1400
        msp.add_line((ox, oy), (ox + 600, oy))
        msp.add_line((ox + 600, oy), (ox + 600, oy + 500))
        msp.add_line((ox, oy + 500), (ox + 600, oy + 500))
    msp.add_text("SHEET", dxfattribs={"height": 30, "insert": (100, 7800)})
    dxf_30 = tmp_path / "sv30.dxf"
    doc.saveas(dxf_30)
    r30 = json.loads(_run("inspect", str(dxf_30), "--json").stdout)["inspect"]
    fr30 = r30["frames"]
    assert len(fr30["frames"][0]["sub_views"]) == 24
    assert fr30["sub_views_truncated"] is True
    assert fr30["total_sub_views_detected"] == 30
    assert fr30["degraded"] is True


def test_7_16_high_degree_spline_degraded_in_inspect(tmp_path: Path):
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    pts = [(float(i), float(i % 5), 0.0) for i in range(25)]
    sp = msp.add_spline(dxfattribs={"layer": "0"})
    sp.dxf.degree = 20
    sp.control_points = pts
    sp.knots = [0.0] * 21 + [0.25, 0.5, 0.75, 1.0] + [1.0] * 21
    msp.add_text("REF", dxfattribs={"height": 2.5, "insert": (0, -10)})
    dxf = tmp_path / "deg20.dxf"
    doc.saveas(dxf)

    proc = _run("inspect", str(dxf), "--json")
    assert proc.returncode == 0, proc.stderr
    d = json.loads(proc.stdout)["inspect"]
    assert d["degraded"] is True, d
    assert any("spline_degree_exceeds_limit" in r for r in d["degraded_reasons"]), d["degraded_reasons"]
    assert d["warning_counts"].get("spline_degree_exceeds_limit", 0) >= 1


def test_7_20_catalog_elapsed_ms_and_frame_count(tmp_path: Path):
    _write_tiny_dxf(tmp_path / "one.dxf", "CAT_OK")
    out_dir = tmp_path / "cat"
    proc = _run("inspect", str(tmp_path), "-o", str(out_dir), "--json")
    assert proc.returncode == 0, proc.stderr
    d = json.loads(proc.stdout)
    assert isinstance(d["elapsed_ms"], int)
    cat_json = json.loads((out_dir / "catalog.json").read_text(encoding="utf-8"))
    assert cat_json["entries"][0]["frame_count"] == 1


def test_7_21_pdf_layout_all_with_bbox_rejected(tmp_path: Path):
    dwg = PUBLIC_DWGS / "lineweights.dwg"
    out_pdf = tmp_path / "all.pdf"
    proc = _run(
        "render", str(dwg), "-o", str(out_pdf), "--layout", "all", "--bbox", "0,0,1,1", "--json"
    )
    assert proc.returncode != 0
    err = json.loads(proc.stdout or proc.stderr)
    assert err.get("error_code") == "INVALID_ARGS", err


def test_7_22_decoded_raster_image_no_false_fallback(tmp_path: Path):
    img_path = tmp_path / "stripe.png"
    _write_minimal_png(img_path, 32, 32)
    doc = ezdxf.new("R2010")
    img_def = doc.add_image_def(filename=str(img_path), size_in_pixel=(32, 32))
    msp = doc.modelspace()
    msp.add_image(insert=(0, 0), size_in_units=(100, 100), image_def=img_def)
    msp.add_line((50, 0), (50, 100))
    dxf = tmp_path / "stripe.dxf"
    doc.saveas(dxf)

    out_jpg = tmp_path / "stripe.jpg"
    proc = _run("render", str(dxf), "-o", str(out_jpg), "--json")
    assert proc.returncode == 0, proc.stderr
    d = json.loads(proc.stdout)
    assert d["unsupported_count"] == 0, d
    assert d["recommend_fallback"] is False, d
    assert d["fallback_reason"] is None, d


def test_7_25_rule_pack_invalid_regex_rejected(tmp_path: Path):
    dxf = tmp_path / "tiny.dxf"
    _write_tiny_dxf(dxf)
    proc = _run(
        "inspect",
        str(dxf),
        "--json",
        "--context",
        '{"semantic_layers":{"wall":[{"layer_regex":"(WALL"}]}}',
    )
    assert proc.returncode != 0
    err = json.loads(proc.stdout or proc.stderr)
    assert err.get("error_code") == "INVALID_ARGS", err
    assert "semantic_layers.wall[0].layer_regex" in err.get("message", ""), err
