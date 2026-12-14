"""Independent geometry checks, used only by the evaluation suite."""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/eval"))
import t5_quantities_eval as gate


def test_mismatch_and_missing_values_are_not_zero():
    errors = []
    row = {"tool_gross": 100.6, "tool_len": None, "issues": []}
    gate.compare_quantity(row, "gross", 100, 0.005, errors)
    gate.compare_quantity(row, "len", 0, 0.01, errors)
    assert row["issues"] == ["gross_mismatch", "len_unavailable"]
    assert errors == pytest.approx([0.006])
    row["tool_len"] = 0
    gate.compare_quantity(row, "len", 0, 0.01, errors)
    assert row["len_both_zero"] and errors == pytest.approx([0.006, 0])


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("normal", [(0, 0, 1), (0, 0, -1)])
def test_native_bulges_preserve_circle_and_wcs_joins(sign, normal):
    import math
    import ezdxf
    import t5_oracle as oracle

    doc = ezdxf.new()
    radius = math.sqrt(26)
    circle = doc.modelspace().add_lwpolyline(
        [(radius, 0, sign), (-radius, 0, sign)], format="xyb", close=True,
        dxfattribs={"extrusion": normal})
    line, = oracle.visible_paths(doc, strict=True, sagitta=1e-5)
    assert line.is_ring
    assert line.coords[0] == tuple(next(circle.vertices_in_wcs()))[:2]
    assert line.coords[1][1] * sign > 0
    assert oracle.Polygon(line).area == pytest.approx(26 * math.pi, rel=4e-6)
    assert line.length == pytest.approx(math.tau * radius, rel=1e-6)
    ref = oracle.net_reference(doc)
    assert ref["net"] == pytest.approx(26 * math.pi, rel=1e-6)
    assert all(s["bulge_sagitta"] == s["sagitta"] / 4 for s in ref["samples"])


def test_native_bulges_keep_open_polyline_order_and_ignore_last_bulge():
    import ezdxf
    import t5_oracle as oracle

    doc = ezdxf.new()
    doc.modelspace().add_lwpolyline([(0, 0, 0), (1, 0, -1), (3, 0, 1)], format="xyb")
    line, = oracle.visible_paths(doc, strict=True, sagitta=1e-5)
    assert line.coords[:2] == [(0., 0.), (1., 0.)]
    assert line.coords[-1] == (3., 0.)
    assert line.coords[2][1] > 0 and not line.is_closed


def test_independent_closed_net():
    shapely = pytest.importorskip("shapely", minversion="2.0")
    import t5_oracle as oracle

    rings = [shapely.box(*bounds).exterior for bounds in (
        (0, 0, 10, 10), (2, 2, 8, 8), (4, 4, 6, 6), (9, 0, 11, 10)
    )]
    assert oracle.closed_net(rings + rings[:1]) == pytest.approx(110 - 36 + 4)
    assert oracle.closed_net(rings + [shapely.LineString([(0, 0), (1, 0)])]) is None
    edges = [shapely.LineString([a, b]) for ring in rings[:3]
             for a, b in zip(ring.coords, list(ring.coords)[1:])]
    assert oracle.closed_net(edges[::-1]) == pytest.approx(100 - 36 + 4)
    assert oracle.closed_net(edges[:-1]) is None
    assert oracle.closed_net(edges + [edges[0]]) is None


def test_reference_filters_invisible_inserts_and_inherited_layers():
    pytest.importorskip("shapely", minversion="2.0")
    import ezdxf
    import t5_oracle as oracle

    doc = ezdxf.new()
    doc.layers.add("NP").dxf.plot = 0
    block = doc.blocks.new("part")
    block.add_line((0, 0), (3, 4))
    model = doc.modelspace()
    model.add_blockref("part", (0, 0), dxfattribs={"layer": "NP"})
    model.add_blockref("part", (1, 1), dxfattribs={"invisible": 1})
    assert not list(oracle.visible_paths(doc, strict=True))
    assert [p.length for p in oracle.visible_paths(doc, strict=True, include_nonplot=True)] == [5]


def test_planar_net_preserves_explicit_boundary_across_open_faces():
    pytest.importorskip("shapely", minversion="2.0")
    import ezdxf
    import t5_oracle as oracle

    doc = ezdxf.new()
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (10, 0), (10, 10), (0, 10)], close=True)
    model.add_line((-1, 5), (11, 5))
    model.add_line((1, 2), (1, 8))
    model.add_line((1, 2), (9, 2))
    model.add_line((9, 2), (9, 8))
    model.add_line((1, 8), (9, 8))
    result = oracle.net_reference(doc)
    assert result["net"] == pytest.approx(100 - 48)
    assert len(result["samples"]) == 4
    assert all(s["faces"] == 2 and s["dangles"] == 2 for s in result["samples"])


def test_planar_net_records_empty_and_degenerate_geometry():
    pytest.importorskip("shapely", minversion="2.0")
    import ezdxf
    import t5_oracle as oracle

    doc = ezdxf.new()
    assert oracle.net_reference(doc)["net"] == 0
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (4, 4), (0, 4), (4, 0)], close=True)
    assert oracle.net_reference(doc)["net"] == pytest.approx(8)
    model.add_line((0, 0), (0, 0))
    result = oracle.net_reference(doc)
    assert result["net"] == pytest.approx(8)
    assert all(s["zero_length"] == 1 for s in result["samples"])


def test_grid_diagnostics_do_not_certify_a_gapped_face():
    pytest.importorskip("shapely", minversion="2.0")
    import ezdxf
    import t5_oracle as oracle

    doc = ezdxf.new()
    doc.modelspace().add_lwpolyline([(0, 0), (1, 0), (1, 1), (0, 1), (0, 0.0000002)])
    result = oracle.net_reference(doc)
    assert result["net"] is None and result["reason"] == "unstable_net_reference"
    assert [s["net"] for s in result["fixed_grid_estimates"]] == [1, 0]


def test_retraced_projection_and_narrow_area_are_distinct():
    shapely = pytest.importorskip("shapely", minversion="2.0")
    import t5_oracle as oracle

    paths = [shapely.LineString([(1, 2), (2, 2), (1, 2)]),
             shapely.box(0, 0, 1, 1e-8).exterior]
    result = oracle._planar_net(paths, 1e-6)
    assert result["linear_rings"] == 1
    assert result["net"] == pytest.approx(1e-8)
    with pytest.raises(oracle.IncompleteReference, match="collapsed_path"):
        oracle._planar_net([shapely.LineString([(0, 0), (1e-8, 0)])], 1e-6)


def test_area_and_projected_length_are_independent():
    pytest.importorskip("shapely", minversion="2.0")
    import ezdxf
    import t5_oracle as oracle

    doc = ezdxf.new()
    model = doc.modelspace()
    model.add_mline([(0, 0), (10, 0)])
    model.add_lwpolyline([(0, 0), (4, 0), (4, 3), (0, 3)], close=True)
    result = oracle.drawing_reference(doc, None)
    assert result["length"] is None and result["projected_entities"] == {"MLINE": 1}
    assert result["net"] == result["gross"] == 12


def test_wipeout_only_affects_earlier_geometry():
    pytest.importorskip("shapely", minversion="2.0")
    import ezdxf
    import t5_oracle as oracle

    doc = ezdxf.new()
    model = doc.modelspace()
    model.add_line((2, 2), (8, 8))
    model.add_wipeout([(0, 0), (10, 0), (10, 10), (0, 10)])
    model.add_line((1, 3), (4, 7))
    assert oracle.drawing_reference(doc, None)["length"] == 5


def test_xref_source_identity_and_insert_transform(tmp_path):
    pytest.importorskip("shapely", minversion="2.0")
    import ezdxf
    import t5_oracle as oracle

    child = ezdxf.new()
    child.header["$INSBASE"] = (20, 15, 0)
    child.modelspace().add_lwpolyline([(20, 15), (24, 15), (24, 18), (20, 18)], close=True)
    child.saveas(tmp_path / "part.dxf")
    host = ezdxf.new()
    host.add_xref_def("part.dxf", "section")
    host.modelspace().add_blockref("section", (0, 0), dxfattribs={"xscale": 2, "yscale": 2})
    host.modelspace().add_lwpolyline([(1, 1), (2, 1), (2, 2), (1, 2)], close=True)
    assert oracle.net_reference(host)["reason"] == "external_reference"
    result = oracle.drawing_reference(host, tmp_path / "main.dxf")
    assert (result["net"], result["length"]) == pytest.approx((47, 32))
