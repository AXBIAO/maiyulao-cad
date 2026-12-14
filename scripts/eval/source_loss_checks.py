"""Source-to-scene and reference checks selected by verify_layers."""
import json
import math
import os
import subprocess
import sys

import ezdxf
import pytest

import common
from update_public_snapshot import _run_json
import t5_oracle


def _call(path, verb, *args):
    return _run_json(common.cad_bin(), verb, str(path), "--layout", "Model",
                     "--no-rotate", *args, "--json")


def _rectangular_block(normal):
    doc = ezdxf.new("R2010")
    block = doc.blocks.new("PROFILE")
    corners = [(0, 0, 0), (4, 0, 0), (4, 0, 5), (0, 0, 5)]
    for a, b in zip(corners, corners[1:] + corners[:1]):
        block.add_line(a, b)
    doc.modelspace().add_blockref("PROFILE", (2, 3), dxfattribs={"extrusion": normal})
    return doc


@pytest.mark.parametrize("normal", [(0, 0, 1), (0, 0.8, 0.6), (0, 1, 0)])
def test_world_projection(tmp_path, normal):
    path = tmp_path / "reference.dxf"
    flat = tmp_path / "world.dxf"
    _rectangular_block(normal).saveas(path)
    doc = ezdxf.readfile(path)
    ref, = doc.modelspace().query("INSERT")
    ref.explode()
    assert len(doc.modelspace().query("LINE")) == 4
    doc.saveas(flat)
    # The local X edge remains horizontal. The local Z edge projects onto Y.
    height = 5 * normal[1]
    expected = (2 * (4 + height), 4 * height, 4 * height)
    fields = ("total_linear_length", "total_net_area", "total_gross_area")
    world = _call(flat, "measure")
    assert tuple(world[k] for k in fields) == pytest.approx(expected)
    model = _call(path, "measure")
    loops = _call(path, "measure", "--loops")
    audit = _call(path, "audit")
    print(normal, "world", expected, "insert", tuple(model[k] for k in fields),
          "loops", loops["total_net_area"], "audit", audit["total_net_area_cad"],
          model["area_certainty"], "degraded", model["degraded"])
    assert tuple(model[k] for k in fields) == pytest.approx(expected)
    assert loops["total_net_area"] == pytest.approx(expected[1])
    assert audit["total_net_area_cad"] == pytest.approx(expected[1])


def test_nested_planar_block(tmp_path):
    doc = ezdxf.new("R2010")
    inner = doc.blocks.new("INNER")
    inner.add_lwpolyline([(0, 0), (4, 0), (4, 5), (0, 5)], close=True)
    outer = doc.blocks.new("OUTER")
    child = outer.add_blockref("INNER", (0, 0), dxfattribs={"extrusion": (0, 1, 0)})
    parent = doc.modelspace().add_blockref("OUTER", (0, 0), dxfattribs={"extrusion": (0, 1, 0)})
    # Each transform swaps Y and Z, composing both restores the drawing plane.
    matrix = child.matrix44() @ parent.matrix44()
    for p in inner[0].vertices_in_wcs():
        assert matrix.transform(p).isclose(p)
    path = tmp_path / "nested.dxf"
    doc.saveas(path)
    result = _call(path, "measure")
    assert (result["total_linear_length"], result["total_net_area"]) == pytest.approx((18, 20))


def test_lost_solid_is_reported(tmp_path):
    doc = ezdxf.new("R2010")
    m = doc.modelspace()
    m.add_3dsolid().sat = ["damaged SAT"]
    m.add_line((0, 0), (3, 4))
    m.add_lwpolyline([(10, 0), (14, 0), (14, 3), (10, 3)], close=True)
    path = tmp_path / "damaged.dxf"
    doc.saveas(path)
    info = _call(path, "inspect", "--full")["inspect"]
    assert info["entity_types"]["3DSOLID"] == 1
    results = [_call(path, "query", "--type", "3DSOLID"),
               _call(path, "measure"), _call(path, "audit")]
    print("inspect", info.get("degraded_reasons"), "solids", results[0]["total"],
          "length", results[1]["total_linear_length"], "degraded", [r["degraded"] for r in results])
    assert all(r["degraded"] and any("acis" in reason.lower() or "solid" in reason.lower()
                                     for reason in r["degraded_reasons"]) for r in results)
    assert results[1]["total_net_area"] == results[2]["total_net_area_cad"] == 12
    assert results[1]["total_linear_length"] == 19


@pytest.mark.parametrize("kind,expected", [("MLINE", 20), ("WIPEOUT", 0)])
def test_strict_reference_accounts_for_visibility_and_strokes(tmp_path, kind, expected):
    doc = ezdxf.new("R2010")
    m = doc.modelspace()
    if kind == "MLINE":
        # Two parallel strokes in the default STANDARD style, no end caps.
        m.add_mline([(0, 0), (10, 0)])
    else:
        m.add_line((2, 2), (8, 8))
        m.add_wipeout([(0, 0), (10, 0), (10, 10), (0, 10)])
    path = tmp_path / "reference.dxf"
    doc.saveas(path)
    assert _call(path, "measure")["total_linear_length"] == pytest.approx(expected)
    try:
        paths = list(t5_oracle.visible_paths(ezdxf.readfile(path), strict=True))
    except t5_oracle.IncompleteReference as exc:
        assert str(exc)
        return
    assert math.fsum(p.length for p in paths) == pytest.approx(expected)


@pytest.mark.parametrize("gap", [0, 2e-7])
def test_full_t5_requires_net_evidence(tmp_path, gap):
    doc = ezdxf.new("R2010")
    corners = [(0, 0), (4, 0), (4, 3), (0, 3)]
    for a, b in zip(corners, corners[1:] + [(0, gap)]):
        doc.modelspace().add_line(a, b)
    doc.modelspace().add_line((10, 0), (11, 0))
    path = tmp_path / "four_lines.dxf"
    doc.saveas(path)
    (tmp_path / "control.txt").write_text(str(path) + "\n", encoding="utf-8")
    env = dict(os.environ, CADPEEK_EVAL_DATA=str(tmp_path), CADPEEK_EVAL_OUT=str(tmp_path))
    result = subprocess.run(
        [sys.executable, str(common.REPO / "scripts/eval/t5_quantities_eval.py"),
         "--binary", common.cad_bin(), "--set", "control"],
        env=env, text=True, capture_output=True, timeout=90,
    )
    report = json.loads((tmp_path / "probes/t5_quantities_control.json").read_text())
    corpus = report["corpus"]
    assert corpus["len_compared"] == corpus["area_compared"] == 1
    assert corpus["rows"][0]["tool_net"] == pytest.approx(12)
    print("T5", result.returncode, "net_compared", corpus["net_compared"], result.stdout.splitlines()[-1])
    assert corpus["net_compared"] == int(not gap)
    assert result.returncode == (2 if gap else 0), result.stderr
    if gap:
        assert corpus["rows"][0]["incomplete"] == "unstable_net_reference"
    else:
        assert corpus["rows"][0]["oracle_net"] == pytest.approx(12)
        assert all(s["dangles"] == 1 for s in corpus["rows"][0]["net_samples"])
