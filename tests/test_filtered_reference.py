"""Evaluation-only controls for transformed DXF sources and threshold evidence."""
import math

import pytest

geo = pytest.importorskip("shapely", minversion="2.0")
ezdxf = pytest.importorskip("ezdxf")
import filtered_reference as ref
import common
from t5_quantities_eval import _run_json


def test_curve_evidence_respects_area_scale_and_equality():
    assert ref.curve_evidence({}, 1., 1.) == {}
    check = dict(status="two_crossings", area=4., hits=[{}, {}])
    origin = dict(curve_check=check)
    assert ref.curve_evidence(origin, 0.25, 1.)["curve_status"] == "below_threshold"
    assert ref.curve_evidence(origin, 0.25, 0.99)["curve_status"] == "above_threshold"
    check.clear()
    check["status"] = "ambiguous_contact"
    assert ref.curve_evidence(origin, 1., 1.) == dict(curve_status="ambiguous_contact")


def test_mirrored_nested_placement_and_owner_check():
    doc = ezdxf.new()
    part = doc.blocks.new("part", base_point=(1, 0))
    edge = part.add_line((2, 0), (3, 0))
    parent = doc.blocks.new("parent")
    inner = parent.add_blockref("part", (5, 1), dxfattribs={"xscale": -2})
    outer = doc.modelspace().add_blockref("parent", (20, 30), dxfattribs={"rotation": 90})
    row = dict(doc=0, h=edge.dxf.handle, type="LINE", path=[outer.dxf.handle, inner.dxf.handle])
    points = ref.source_lines(doc, row, 1e-5)
    assert points.equals_exact(geo.LineString([(19, 33), (19, 31)]), 1e-10)
    with pytest.raises(ValueError, match="missing_source"):
        ref.source_lines(doc, dict(row, path=[]), 1e-5)


def test_no_artificial_closure_or_threshold_crossing():
    target = geo.box(0, 0, 1, 1)
    missing = geo.LineString([(0, 0), (1, 0), (1, 1), (0, 1)])
    sample = ref.local_faces([missing], target, 1e-8)
    assert ref.classify([sample] * 4, 1.1) == "no_local_face"
    sample = ref.local_faces([target.exterior, geo.reverse(target.exterior)], target, 1e-8)
    assert sample["faces"] == 1
    assert ref.classify([sample]*4, 1.0) == "below_threshold"
    assert ref.classify([sample]*4, 0.99) == "above_threshold"
    assert ref.classify([sample]*3 + [dict(sample, area=1.001)], 1.0) == "unstable"
    assert ref.classify([sample]*3 + [dict(sample, iou=0.3)], 1.0) == "ambiguous"
    assert ref.classify([sample]*3, 1.0) == "incomplete"


@pytest.mark.parametrize("shift", [0, 1_000_000])
def test_quantities_with_repeated_edges_nested_holes_and_overlaps(tmp_path, shift):
    path = tmp_path / "boundary.dxf"
    doc = ezdxf.new("R2010")
    m = doc.modelspace()
    a = (shift, shift)
    b = (shift+10, shift)
    c = (shift+10, shift+10)
    d = (shift, shift+10)
    for start, end in [(a,b),(b,c),(c,d),(d,a),(b,a)]:
        m.add_line(start,end)
    for x,y,w,h in [(8,0,4,10),(2,2,4,4),(3,3,1,1),(30,0,2,2)]:
        pts = [(shift+x+u,shift+y+v) for u,v in [(0,0),(w,0),(w,h),(0,h)]]
        m.add_lwpolyline(pts, close=True)
    doc.saveas(path)
    for flags in ([], ["--loops"]):
        value = _run_json(common.cad_bin(), ["measure", str(path), "--layout","Model",
                                              "--no-rotate", "--json", *flags])
        assert value["total_gross_area"] == pytest.approx(124, rel=1e-8)
        assert value["total_net_area"] == pytest.approx(109, rel=1e-8)
    audit = _run_json(common.cad_bin(), ["audit", str(path), "--layout", "Model", "--json"])
    assert audit["total_net_area_cad"] == pytest.approx(109, rel=1e-8)


@pytest.mark.parametrize("end_a,end_b,radius_b", [
    (360.0, 360.0, 25.4),
    (360.0, 360.0, 25.400000000001),
    (360.0, 360.0000000000001, 25.4),
    (359.9999999999994, 360.0000000000001, 25.4),
])
def test_overlapping_open_arcs_do_not_enclose_area(tmp_path, end_a, end_b, radius_b):
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    model.add_arc((0, 0), 25.4, 270, end_a)
    model.add_arc((0, 0), radius_b, 270, end_b)
    path = tmp_path / "arcs.dxf"
    doc.saveas(path)
    result = _run_json(common.cad_bin(), ["measure", str(path), "--layout", "Model",
                                          "--loops", "--json"])
    assert not result.get("loops_incomplete")
    count, area = result["total"], result["total_net_area"]
    assert count == 0
    assert area == 0.0


@pytest.mark.parametrize("rotation,z,close", [
    (0, 0, False), (300, 8, False), (0, 0, True), (300, 0, True)
])
def test_partial_coincident_arcs_share_samples(tmp_path, rotation, z, close):
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    for start, end, height in [(0, 85, 0), (95, 170, 0), (5, 170, z)]:
        model.add_arc((0, 0, height), 10, start + rotation, end + rotation)
    if close:
        def endpoint(degrees):
            a = math.radians(degrees + rotation)
            return 10 * math.cos(a), 10 * math.sin(a)
        model.add_line(endpoint(170), endpoint(0))
    path = tmp_path / "partial.dxf"
    doc.saveas(path)
    theta = math.radians(170)
    expected = 50 * (theta - math.sin(theta)) if close else 0.0
    for flags in ([], ["--loops"]):
        value = _run_json(common.cad_bin(), ["measure", str(path), "--layout", "Model",
                                               "--json", *flags])
        assert not value["loops_incomplete"]
        assert value["total_net_area"] == pytest.approx(expected, rel=1e-8)
        if flags:
            assert value["total"] == int(close)
        else:
            length = 10 * math.radians(325) + (20 * math.sin(theta / 2) if close else 0)
            assert value["total_linear_length"] == pytest.approx(length, rel=1e-8)


def test_distinct_quarter_arcs_preserve_narrow_sector(tmp_path):
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    inner, outer = 25.4, 25.41
    for radius in (inner, outer):
        model.add_arc((0, 0), radius, 270, 360)
    model.add_line((0, -inner), (0, -outer))
    model.add_line((inner, 0), (outer, 0))
    path = tmp_path / "sector.dxf"
    doc.saveas(path)
    result = _run_json(common.cad_bin(), ["measure", str(path), "--layout", "Model",
                                          "--loops", "--json"])
    assert result["total"] == 1
    assert result["total_net_area"] == pytest.approx((outer**2 - inner**2) * math.pi / 4, rel=1e-7)
