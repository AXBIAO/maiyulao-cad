"""Negative controls for mixed-curve partition review."""
from copy import deepcopy
import math
import json
import os
from pathlib import Path
import subprocess

import pytest

ezdxf = pytest.importorskip("ezdxf")
pytest.importorskip("networkx")
pytest.importorskip("shapely", minversion="2")
from mixed_faces import compare_faces, control, model, verify_shell_walks, verify_source


def test_shell_walks_preserve_direction_aliases_and_inner_rings():
    outside = [(0, 0), (4, 0), (4, 4), (0, 4)]
    inside = [(1, 1), (3, 1), (3, 3), (1, 3)]
    edges = [dict(points=[p, q]) for ring in (outside, inside)
             for p, q in zip(ring, ring[1:] + ring[:1])]
    edges.append(dict(points=[outside[1], outside[0]]))
    # Clockwise and cyclically shifted. Include both owners of the bottom edge.
    exterior = [[0, 2, True], [1, 1, True], [1, 9, False], [2, 4, True], [3, 3, True]]
    interior = [[i, i+5, False] for i in range(4)]
    data = dict(edges=edges, faces=[dict(directed=interior), dict(directed=exterior)])
    assert verify_shell_walks(data) == dict(shells=2, holes=1, contributions=9, cuts=0, dangles=0)
    exterior[2][2] = True
    with pytest.raises(ValueError, match="conflicting directed chord"):
        verify_shell_walks(data)
    exterior.pop(2)
    with pytest.raises(ValueError, match="directed shell mismatch"):
        verify_shell_walks(data)
    exterior[0][1], exterior[1][1] = exterior[1][1], exterior[0][1]
    with pytest.raises(ValueError, match="disconnected boundary"):
        verify_shell_walks(data)


def test_hole_ownership_direction_and_multiplicity():
    rings = [[(0, 0), (5, 0), (5, 5), (0, 5)], [(1, 1), (2, 1), (2, 2), (1, 2)]]
    edges = [dict(row=i, points=[p, q]) for i, ring in enumerate(rings)
             for p, q in zip(ring, ring[1:] + ring[:1])]
    faces = [dict(directed=[[j, 4*i+j+1, False] for j in range(4)]) for i in range(2)]
    hole = dict(shell=0, points=[rings[1][i] for i in (0, 3, 2, 1)],
                edges=[[i, dict(chord=[1, 7-i], interval=[1, 0])] for i in range(4)])
    data = dict(edges=edges, faces=faces, polygonizer=dict(used="geo-polygonize-core", holes=[hole]))
    assert verify_shell_walks(data)["holes"] == 1
    hole["shell"] = 1
    with pytest.raises(ValueError, match="hole ownership"):
        verify_shell_walks(data)
    hole["shell"] = 0
    hole["edges"][0][1]["interval"] = [0, 1]
    with pytest.raises(ValueError, match="wrong hole direction"):
        verify_shell_walks(data)
    hole["edges"].pop(0)
    with pytest.raises(ValueError, match="contributors"):
        verify_shell_walks(data)


@pytest.mark.parametrize("weighted", [False, True])
def test_nonzero_knot_domain(weighted):
    doc = control(rational=weighted)
    spline = list(doc.modelspace())[-1]
    point = model(spline)
    assert tuple(point(2)) == pytest.approx((-3, -1, 0))
    assert tuple(point(7)) == pytest.approx((3, -1, 0))


def test_polygonizer_provenance_mismatch(monkeypatch):
    def simulate(*args, **kwargs):
        result = {"faces": [{"area": 1, "source": [2], "holes": 0}], "invalid": 0}
        return {"rc": 0, "out": json.dumps(result)}
    monkeypatch.setattr("mixed_faces.safe_run", simulate)
    with pytest.raises(ValueError, match="face_sources"):
        compare_faces(dict(edges=[], faces=[dict(area=1, source=[1])]), "test")


@pytest.mark.parametrize("weighted", [False, True])
def test_roundtrip_and_missing_hits(tmp_path, weighted):
    binary = os.environ.get("CAD_MIXED_COMPARE")
    if not binary:
        pytest.skip("set CAD_MIXED_COMPARE to the engine-eval executable")
    doc = control(rational=weighted)
    path = tmp_path / "mixed.dxf"
    doc.saveas(path)
    data = json.loads(subprocess.check_output([Path(binary), path], timeout=20))
    assert verify_source(doc, data) == 10
    assert len(data["faces"]) == 7
    changed = deepcopy(data)
    changed["edges"][-1]["parameters"][0] -= .01
    with pytest.raises(ValueError, match="source_parameter"):
        verify_source(doc, changed)
    changed = deepcopy(data)
    changed["hits"].pop()
    with pytest.raises(ValueError, match="contact_count"):
        verify_source(doc, changed)


@pytest.fixture
def evaluate(tmp_path):
    binary = os.environ.get("CAD_MIXED_COMPARE")
    if not binary:
        pytest.skip("set CAD_MIXED_COMPARE to the engine-eval executable")

    def run(doc, expected=0):
        path = tmp_path / "case.dxf"
        doc.saveas(path)
        result = subprocess.run([binary, path], capture_output=True, timeout=20)
        assert result.returncode == expected, (result.stdout, result.stderr)
        data = json.loads(result.stdout)
        if not expected:
            verify_source(doc, data)
        return data
    return run


@pytest.mark.parametrize("scale", [.001, 1., 1e4])
@pytest.mark.parametrize("height,left,count", [(1., -2., 1), (1.+1e-9, -2., 0),
                                               (.5, 1.1, 0), (1.-1e-7, -2., 2)])
def test_finite_line_and_tangent(evaluate, scale, height, left, count):
    doc = ezdxf.new()
    m = doc.modelspace()
    m.add_arc((0, 0), scale, 10, 170)
    m.add_line((2*scale, height*scale), (left*scale, height*scale))
    data = evaluate(doc)
    assert verify_source(doc, data) == count


def test_repeat_arc_and_reverse_overlap(evaluate):
    doc = ezdxf.new()
    m = doc.modelspace()
    for _ in range(2):
        m.add_arc((0, 0), 1, 0, 90)
    m.add_line((0, 1), (0, 0))
    m.add_line((0, 0), (1, 0))
    m.add_line((.75, 0), (.25, 0))
    data = evaluate(doc)
    assert len(data["faces"]) == 1
    assert len(data["overlaps"]) == 2
    face = data["faces"][0]
    assert face["area"] == pytest.approx(math.pi/4, abs=1e-12)
    assert face["chord_area"] < face["area"]
    assert {data["edges"][i-1]["row"] for i in face["source"]} == set(range(5))
    assert any(rev for _, i, rev in face["directed"] if data["edges"][i-1]["row"] == 4)
    data["overlaps"].clear()
    with pytest.raises(ValueError, match="missing_overlap"):
        verify_source(doc, data)


def test_concentric_gap(evaluate):
    doc = ezdxf.new()
    m = doc.modelspace()
    m.add_arc((0, 0), 1, 0, 90)
    arc = m.add_arc((0, 0), 1 + 1e-14, 20, 95)
    assert evaluate(doc, 2)["reason"] == "concentric_gap_below_precision"
    arc.dxf.radius = 1 + 1e-3
    assert not evaluate(doc)["hits"]


def test_edge_on_arc_angle_preimages(tmp_path):
    binary = os.environ.get("CAD_MIXED_COMPARE")
    if not binary:
        pytest.skip("set CAD_MIXED_COMPARE to the engine-eval executable")
    doc = ezdxf.new()
    m = doc.modelspace()
    arc = m.add_arc((0,0), 2, 90, 270, dxfattribs={"extrusion": (1,0,0)})
    m.add_line((-1,-1),(1,-1))
    path = tmp_path/"fold.dxf"
    doc.saveas(path)
    data = json.loads(subprocess.check_output([binary,path], timeout=20))
    assert not data["faces"] and not data["overlaps"]
    assert sorted(h["parameters"][0] for h in data["hits"]) == pytest.approx(
        [2*math.pi/3,4*math.pi/3])
    assert {e["span"] for e in data["edges"] if not e["row"]} == {0,1}
    for edge in data["edges"]:
        if not edge["row"]:
            for t,xy in zip(edge["parameters"],edge["points"],strict=True):
                pt = model(arc)(t)
                assert [pt.x,pt.y] == pytest.approx([a+b for a,b in zip(data["offset"],xy)])


@pytest.mark.parametrize("gap,expected", [(1e-14,1),(1e-10,0)])
def test_tee_roundoff_uses_finite_segment(tmp_path,gap,expected):
    binary = os.environ.get("CAD_MIXED_COMPARE")
    if not binary:
        pytest.skip("set CAD_MIXED_COMPARE to the engine-eval executable")
    doc = ezdxf.new()
    m = doc.modelspace()
    m.add_line((-1,0),(1,0))
    m.add_line((0,gap),(0,1))
    path = tmp_path/"tee.dxf"
    doc.saveas(path)
    data = json.loads(subprocess.check_output([binary,path],timeout=20))
    assert len(data["hits"]) == expected
    assert all(h["tee_roundoff"] for h in data["hits"])
    assert len(data["edges"]) == 2+expected


def test_semicircle_and_ellipse_corrected_area(evaluate):
    doc = ezdxf.new()
    m = doc.modelspace()
    m.add_ellipse((0,0),(3,0),.5,0,math.pi)
    m.add_line((-3,0),(3,0))
    face = evaluate(doc)["faces"][0]
    assert face["area"] == pytest.approx(2.25*math.pi, abs=1e-12)
    assert face["arc_delta"] > 0


def test_offset_concentric_arcs_never_share_a_chord(evaluate):
    doc = ezdxf.new()
    m = doc.modelspace()
    m.add_arc((30, 30), .75, -45, 90)
    m.add_arc((30, 30), .75 + 6.2e-13, 0, 135)
    m.add_line((0, 0), (60, 40))
    data = evaluate(doc)
    assert data["vertex_tolerance"] < data["min_concentric_gap"] / 2
    assert not any(h["rows"] == [0, 1] for h in data["hits"])
    assert data["refinements"] > 0
    assert not data["overlaps"]


def test_shadow_preserves_public_measure(tmp_path):
    from common import cad_bin
    from mixed_shadow import compare
    path = tmp_path / "shadow.dxf"
    control().saveas(path)
    report = compare(cad_bin(), path)
    assert report["mode"] == "shadow" and report["total"] == 1
    item = report["partitions"][0]
    assert len(item["candidate"]) == 7
    assert {s["type"] for s in item["sources"]} == {"LINE", "ARC", "SPLINE", "ELLIPSE"}
    for flag in ("--instances", "--layout=all"):
        res = subprocess.run([cad_bin(), "measure", path, "--json", "--mixed-faces", flag],
                             capture_output=True, timeout=20)
        assert res.returncode != 0


def test_shadow_pages_all_partitions(tmp_path):
    from common import cad_bin
    from mixed_shadow import compare
    path = tmp_path / "pages.dxf"
    doc = ezdxf.new()
    m = doc.modelspace()
    for x in range(0, 1290, 10):
        m.add_line((x-1, 0), (x+1, 0))
        m.add_arc((x, 0), 1, 0, 180)
    doc.saveas(path)
    result = compare(cad_bin(), path)
    assert result["total"] == 129 and result["next_offset"] is None
    assert result["partitions"][-1]["index"] == 128


def test_removed_spline_chords_respect_span_boundaries():
    from mixed_diagnose import removed_chords

    x = math.nextafter(1.0, 0.0)
    pts = [[0, 0], [x, 0], [1, 0], [x, 0], [1, 0]]
    spline = dict(ends=[1, 1, x, 1], spans=[
        dict(first_chord=0, index=3, domain=[0, 0.5]),
        dict(first_chord=2, index=4, domain=[0.5, 1])])
    row = dict(sources=[dict(row=7, points=pts, spline=spline)],
               removed=[(dict(chord=[7, i], interval=[0, 1]), 1-x, 1e-6) for i in (1, 2, 3)])
    items = list(removed_chords(row))
    assert all(r["adjacent_xy"] for r in items)
    assert [r["local"] for r in items] == [[1, 1], [0, x], [x, 1]]
    assert [r["span"] for r in items] == [3, 4, 4]
    row["removed"][0][0]["interval"] = [0.5, 1]
    assert "local" not in next(removed_chords(row))
    row["removed"][0][0]["chord"][0] = 8
    with pytest.raises(ValueError, match="unknown removed chord"):
        list(removed_chords(row))


def test_ambiguous_split_keeps_source_order_without_assuming_faces():
    from mixed_diagnose import diagnose
    from mixed_replay import replay

    sources = [dict(row=i, type="ARC", handle="A", document=0, path=[i], layer="0")
               for i in (9, 4)]
    row = dict(index=2, space="Model", status="review", reason="ambiguous_split",
               entity_count=2, sources=sources)
    result = diagnose(row)
    assert result["unresolved"] and result["sources"] == sources
    assert replay(row) == dict(index=2, category="ambiguous_split", unresolved=True, rows=[9, 4])
    with pytest.raises(ValueError, match="truncated audit"):
        diagnose(dict(row, entity_count=3))


def test_shadow_marks_partial_source_list(tmp_path):
    from common import cad_bin
    from mixed_shadow import compare

    doc = ezdxf.new()
    modelspace = doc.modelspace()
    modelspace.add_arc((0, 0), 1, 0, 180)
    for i in range(32):
        modelspace.add_line((-2, i / 32), (2, i / 32))
    path = tmp_path / "source-preview.dxf"
    doc.saveas(path)
    report = compare(cad_bin(), path)
    item, = report["partitions"]
    assert report["complete"] is False
    assert item["entity_count"] == 33 and len(item["sources"]) == 32
    assert item["sources_truncated"] is True and item["reason"] == "partition_limit"


@pytest.mark.parametrize("change,error", [
    ({"counts": {"matched": 1}}, "partition_accounting"),
    ({"reasons": ["skipped_scene_inputs"]}, "page_mismatch"),
    ({"scope": "changed"}, "page_mismatch"),
    ({"offset": 0}, "page_offset"),
    ({"next_offset": 1}, "page_offset"),
    ({"partitions": []}, "page_offset"),
])
def test_shadow_rejects_inconsistent_later_page(monkeypatch, change, error):
    from mixed_shadow import compare

    def page(i):
        row = dict(index=i, status="open", entity_count=2, sources=[{}, {}])
        value = dict(total=2, counts={"open": 1}, mode="shadow", scope="model", reasons=[],
                     offset=i, next_offset=1 if not i else None, partitions=[row])
        if i:
            value.update(change)
        return json.dumps(dict(ok=True, mixed_faces=value))

    replies = iter([json.dumps(dict(ok=True)), page(0), page(1)])
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: next(replies))
    with pytest.raises(ValueError, match=error):
        compare("cli", "sample.dxf")


def test_recovery_rejects_unresolved_audit(monkeypatch):
    from ezdxf import recover
    from mixed_faces import read_groups
    from types import SimpleNamespace

    def damaged(path):
        raise ezdxf.DXFStructureError("broken")
    monkeypatch.setattr(ezdxf, "readfile", damaged)
    audit = SimpleNamespace(errors=[1], fixes=[2])
    monkeypatch.setattr(recover, "readfile", lambda path: (control(), audit))
    with pytest.raises(ValueError, match="unresolved_dxf_errors"):
        read_groups(None)
    audit.errors.clear()
    groups, meta = read_groups(None)
    assert len(groups) == 1 and meta["fixes"] == 1 and meta["handle_scope"] == "recovered"


def test_quantities_require_review_even_when_schedules_agree():
    from quantity_review import reconcile
    item = dict(name="test", unit="m2", quantity=10)
    left = dict(a=[item], b=[item], c=[item, item])
    right = dict(a=[item], b=[dict(item, unit="m")], c=[item])
    rows = list(reconcile(left, right))
    assert [r["status"] for r in rows] == ["schedule_match", "unit_difference", "duplicate_code"]
    assert all(r["decision"] == "pending" and not r["approval_record"] for r in rows)


def test_preserve_gap_and_nearly_parallel_lines(evaluate):
    doc = ezdxf.new()
    m = doc.modelspace()
    m.add_line((0, 0), (2, 0))
    m.add_line((0, 1e-9), (2, 2e-9))
    m.add_line((1, 1e-10), (1, .2))
    data = evaluate(doc)
    assert len(data["hits"]) == 1
    assert data["hits"][0]["rows"] == [1, 2]
    assert not data["faces"]


def test_unrounded_interior_knot(evaluate):
    doc = ezdxf.new()
    m = doc.modelspace()
    t = 2.12345678942
    spline = m.add_open_spline([(0, 0), (1, 2), (2, 4), (3, 2), (4, 0)],
                               knots=[0]*4+[t]+[6]*4)
    p = model(spline)(t)
    m.add_line(p, (p.x, p.y+1))
    data = evaluate(doc)
    assert verify_source(doc, data) == 1
    assert all(h["parameters"][0] == pytest.approx(t, abs=1e-13) for h in data["hits"])


def test_chord_must_not_cut_radial_line(evaluate):
    import math
    doc = ezdxf.new()
    m = doc.modelspace()
    m.add_arc((0, 0), 1, 0, 90)
    theta = .023
    end = (.99999 * math.cos(theta), .99999 * math.sin(theta))
    m.add_line((0, 0), end)
    data = evaluate(doc)
    assert data["refinements"] > 0
    assert not data["hits"] and not data["faces"]


def test_locked_source_order(tmp_path):
    from mixed_faces import locked_groups, read_manifest
    doc = control()
    entities = list(doc.modelspace())[::-1]
    row = dict(sha256="a"*64, handles=[e.dxf.handle for e in entities],
               types=[e.dxftype() for e in entities], status="matched")
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps(row))
    rows = read_manifest(manifest)[row["sha256"]]
    assert next(locked_groups(doc, rows))[1] == entities
    rows[0][1]["types"].reverse()
    with pytest.raises(ValueError, match="source mismatch"):
        list(locked_groups(doc, rows))
