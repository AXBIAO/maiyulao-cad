"""Face policy diagnostics must preserve source direction and multiplicity."""
from copy import deepcopy

import pytest

from face_policy_replay import compare, nested_changes, removed_holes


@pytest.mark.parametrize("z", [0, 3])
def test_direct_endpoint_replay_preserves_native_inputs(tmp_path, z):
    ezdxf = pytest.importorskip("ezdxf")
    pytest.importorskip("shapely", minversion="2")
    from face_policy_replay import endpoint_review, midpoint_joins
    import t5_oracle

    doc = ezdxf.new(units=4)
    model = doc.modelspace()
    path = tmp_path / "open.dxf"
    # Both contributing lines run opposite to the exported ring.
    coords = [[[4, 0], [0, 0]], [[4, 4], [4, 0.00002]],
              [[4, 4], [0, 4]], [[0, 4], [0, 0]]]
    scene = []
    for i, (a, b) in enumerate(coords):
        height = z if i == 1 else 0
        line = model.add_line((*a, height), (*b, height))
        scene.append(dict(h=line.dxf.handle, type="LINE", doc=0, path=[], sub=None, points=[a, b]))
    doc.saveas(path)
    ref = t5_oracle.net_reference(ezdxf.readfile(path), drawing=path)
    ring = dict(id=2, vertices=[[0, 0], [4, 0.00001], [4, 4], [0, 4]])
    origin = dict(edges=[[i, [i, 0]] for i in range(4)], duplicates=[],
                  spans=[[1, 0], [1, 0], [0, 1], [0, 1]])
    data = dict(scene=scene, loops=dict(loops=[ring], total_net_area=15.99998), origins=[origin])
    before = deepcopy((ref, data))
    result = endpoint_review(path, data, ref)
    assert (ref, data) == before
    assert [x["end"] for x in result["endpoints"]] == [0, 1]
    if z:
        assert result["status"] == "different_height"
        assert "modified" not in result
        return
    assert result["status"] == "replayed" and result["gap"] == 0.00002
    assert result["original"]["net"] == 0 and result["modified"]["faces"] == 1
    assert result["remaining"] == pytest.approx(0)
    scene[0]["path"] = [42]
    assert not list(midpoint_joins(data))
    scene[0]["path"] = []
    origin["edges"].append(origin["edges"][0])
    origin["spans"].append(origin["spans"][0])
    assert not list(midpoint_joins(data))
    origin["edges"].pop()
    origin["spans"].pop()
    scene[1]["points"][0][1] = 5
    with pytest.raises(ValueError, match="changed endpoint input"):
        endpoint_review(path, data, ref)


def test_precision_review_tracks_open_corners_without_rescoring(tmp_path, monkeypatch):
    ezdxf = pytest.importorskip("ezdxf")
    pytest.importorskip("shapely", minversion="2")
    from face_policy_replay import precision_review
    import t5_oracle

    doc = ezdxf.new(units=4)
    model = doc.modelspace()
    model.add_lwpolyline([(-1, -1), (7, -1), (7, 7), (-1, 7)], close=True)
    model.add_line((0, 0), (5.00000000499, 0))
    model.add_line((5.00000000501, 0), (5.00000000501, 5))
    model.add_line((5.00000000499, 5), (0, 5))
    model.add_line((0, 5), (0, 0))
    path = tmp_path / "grid.dxf"
    doc.saveas(path)
    ref = t5_oracle.net_reference(ezdxf.readfile(path), drawing=path)
    before = deepcopy(ref)
    result = precision_review(path, ref)
    assert result["status"] == "sensitive"
    assert ref == before
    assert len(result["samples"]) == 8
    for sample in result["samples"]:
        if sample["grid"] == 1e-8:
            assert sample["net"] == 64 and sample["dangles"] == 4
            assert sample["levels"] == dict(areas=[64], counts=[1])
        else:
            assert sample["net"] == pytest.approx(39) and sample["dangles"] == 0
            assert sample["levels"]["counts"] == [1, 1]
    ref["samples"][0]["dangles"] += 1
    with pytest.raises(ValueError, match="changed precision"):
        precision_review(path, ref)
    with pytest.raises(ValueError, match="unexpected reference matrix"):
        precision_review(path, dict(samples=before["samples"] + before["samples"][:1]))
    original = t5_oracle._planar_net

    def collapsed(paths, grid, **kwargs):
        if grid == 1e-9:
            raise t5_oracle.IncompleteReference("collapsed_path")
        return original(paths, grid, **kwargs)

    monkeypatch.setattr(t5_oracle, "_planar_net", collapsed)
    result = precision_review(path, before)
    assert result["status"] == "incomplete"
    assert [s.get("reason") for s in result["samples"] if "net" not in s] == ["collapsed_path"] * 2


def snapshot(areas):
    n = len(areas)
    return dict(
        scene=[dict(doc=0, h="F", sub=None, path=["A"], type="LINE")],
        ring_inputs=[[[0, i]] for i in range(n)],
        loops=dict(loops=[dict(id=i + 1) for i in range(n)]),
        origins=[dict(edges=[[0, [0, 0]]], spans=[[0.75, 0.25]], contours=[], duplicates=[])
                 for _ in range(n)],
        areas=[dict(factor=2, components=[dict(groups=[
            dict(depth=1, members=list(enumerate(areas)))])])],
        open=[], closed=[], diagnostics={},
    )


def test_deductions_preserve_scale_direction_and_count():
    a, b = snapshot([3, 3]), snapshot([3])
    b["loops"]["loops"][0]["id"] = 9
    removed, = removed_holes(a, b)
    assert removed["area"] == 6
    assert removed["edges"] == ((0, 0, 0, ("A",), "F", None, 0, 0.75, 0.25),)
    b["origins"][0]["spans"][0].reverse()
    with pytest.raises(ValueError, match="new holes"):
        removed_holes(a, b)


@pytest.mark.parametrize("field", ["scene", "open", "diagnostics", "review.nodes", "review.faces"])
def test_changed_input_cannot_be_attributed_to_hole_policy(field):
    before = snapshot([1]), {}
    after = deepcopy(before)
    after[int(field.startswith("review."))][field] = ["changed"]
    with pytest.raises(ValueError, match="changed"):
        compare(before, after, {})


def test_duplicate_area_link_rejected():
    data = snapshot([1, 2])
    data["ring_inputs"][1] = [[0, 0]]
    with pytest.raises(ValueError, match="ambiguous"):
        removed_holes(data, snapshot([]))


def test_nested_changes_use_union_and_keep_multiplicity():
    a = snapshot([4, 4])
    group = a["areas"][0]["components"][0]["groups"][0]
    group.update(area=6, method="union")
    b = deepcopy(a)
    b["areas"][0]["components"][0]["groups"][0]["depth"] = 2
    x = dict(gross=50, subtract=12, restore=0, clamp=0, net=38, counts={"groups": 2})
    y = dict(x, subtract=0, restore=12, net=62)
    diff = nested_changes(a, b, x, y)
    assert diff["subtract"] == -12 and diff["restore"] == 12
    assert diff["net"] == 24 and diff["roundoff"] == 0
    assert [m["ring"] for m in diff["removed"][0]["members"]] == [1, 2]
    assert diff["added"][0]["depth"] == 2
    assert nested_changes(b, a, y, x)["net"] == -24
    with pytest.raises(ValueError, match="unreconciled restore"):
        nested_changes(a, b, x, dict(y, restore=16))
    with pytest.raises(ValueError, match="unreconciled net change"):
        nested_changes(a, b, x, dict(y, net=63))
    with pytest.raises(ValueError, match="clamp"):
        nested_changes(a, b, x, dict(y, clamp=2))


def test_nested_changes_keep_direction_but_ignore_member_order():
    a = snapshot([4, 3])
    group = a["areas"][0]["components"][0]["groups"][0]
    group.update(area=6, method="union")
    b = deepcopy(a)
    b["areas"][0]["components"][0]["groups"][0]["members"].reverse()
    x = dict(gross=50, subtract=12, restore=0, clamp=0, net=38, counts={"groups": 2})
    assert not nested_changes(a, b, x, x)["removed"]
    b["origins"][1]["spans"][0].reverse()
    diff = nested_changes(a, b, x, x)
    assert len(diff["added"]) == len(diff["removed"]) == 1
    assert diff["net"] == 0


def test_unchanged_native_hole_cancels_only_with_the_same_instance():
    a = snapshot([3, 4])
    a["scene"].append(dict(doc=1, h="F", sub=None, path=["A", "B"], type="CIRCLE"))
    a["origins"][0].update(edges=[], spans=[], contours=[1])
    b = deepcopy(a)
    b["areas"][0]["components"][0]["groups"][0]["members"].pop()
    dropped, = removed_holes(a, b)
    assert dropped["ring"] == 2 and dropped["area"] == 8
    b["scene"][1]["path"] = ["A", "C"]
    with pytest.raises(ValueError, match="new holes"):
        removed_holes(a, b)


def test_mixed_boundary_rejected():
    a = snapshot([3])
    a["origins"][0]["contours"] = [0]
    with pytest.raises(ValueError, match="unsupported hole"):
        removed_holes(a, snapshot([]))


def test_reconciled_policy_change_preserves_independent_residual(monkeypatch):
    import face_policy_replay as replay

    before, after = snapshot([3]), snapshot([])
    for data, net in ((before, 4), (after, 10)):
        data["loops"]["total"] = len(data["origins"])
        data["totals"] = dict(status="reconciled", counts={"groups": 2}, gross=10,
                              subtract=10-net, restore=0, clamp=0, net=net)
    before["areas"][0]["components"][0]["groups"][0].update(area=3, method="single")
    after["areas"][0]["components"][0]["groups"] = []
    monkeypatch.setattr(replay, "verify_areas", lambda data: data["totals"])
    monkeypatch.setattr(replay, "verify_origins", lambda data: {})
    ref = dict(samples=[dict(rings=1)], net=11)
    result = compare((before, {"review.holes": [1]}), (after, {}), ref)
    assert result["status"] == "residual" and result["residual"] == 1
    assert result["holes"][0]["area"] == result["difference"] == 6
    assert result["nested"]["net"] == 6
    after["totals"]["gross"] = 11
    assert "holes" not in compare((before, {"review.holes": [1]}), (after, {}), ref)


def test_grid_crossing_requires_both_unique_sources_and_actual_nodes():
    from face_policy_replay import crossing_evidence
    geo = pytest.importorskip("shapely", minversion="2")

    lines = [[(.49, 0), (2.49, 2)], [(.51, -1), (.51, 2)]]
    scene = [dict(type="LINE", h=str(i), doc=0, sub=None, path=[], points=pts)
             for i, pts in enumerate(lines)]
    raw = geo.intersection(*map(geo.LineString, lines))
    vertex = raw.coords[0]
    row = dict(id=7, vertices=[vertex, (2.49, 2), (.51, 2)])
    origin = dict(edges=[(0, (0, 0)), (2, (1, 0))])
    snapped = geo.Point(1, 1)
    distance = raw.distance(snapped)
    assert distance > 1

    def traces(ref=geo.box(1, 1, 2, 2)):
        return list(crossing_evidence(row, origin, scene, ref, 1, distance))

    proof, = traces()
    assert proof["raw"] == vertex and proof["snapped"] == (1, 1)
    assert proof["handles"] == ["1", "0"]
    assert not traces(geo.box(0, 0, 2, 2))
    row["vertices"][0] = (.51, .01)
    assert not traces()
    row["vertices"][0] = vertex
    origin["edges"].append(origin["edges"][0])
    assert not traces()


def test_hole_neighbors_require_directed_intervals_and_spatial_agreement():
    geo = pytest.importorskip("shapely", minversion="2")
    from face_policy_replay import boundary_key, hole_neighbors

    data = snapshot([1, 1])
    data["scene"][0].update(path=[], points=[[1., -1.], [1., 3.]])
    first, second = data["loops"]["loops"]
    first["vertices"] = [[1., 0.], [1., 1.], [0., 1.], [0., 0.]]
    second["vertices"] = [[1., 1.], [1., 0.], [2., 0.], [2., 1.]]
    a, b = data["origins"]
    a["spans"] = [[0.25, 0.5]]
    b["spans"] = [[0.5, 0.25]]
    hole = dict(ring=15, edges=boundary_key(data, a))
    left, right = geo.box(0, 0, 1, 1), geo.box(1, 0, 2, 1)

    def check(other=right):
        return hole_neighbors(data, [hole], [left, other], 1e-7)

    edge, = check()
    assert (edge["face"], edge["neighbor"], edge["span"]) == (1, 2, [0.25, 0.5])
    assert edge["within_grid"]
    second["vertices"][0][1] = 0.99
    with pytest.raises(ValueError, match="endpoints disagree"):
        check()
    second["vertices"][0][1] = 1.
    assert not check(geo.box(1, 0.5, 2, 1))[0]["within_grid"]
    for other in (geo.box(1, 1, 2, 2), geo.box(0.5, 0, 2, 1)):
        with pytest.raises(ValueError, match="reference faces"):
            check(other)
    for spans in ([[0.25, 0.5]], [[0.5, 0.2]], [[0.5, 0.25], [0.5, 0.25]]):
        b["edges"] = [[i, [0, 0]] for i in range(len(spans))]
        b["spans"] = spans
        with pytest.raises(ValueError, match="opposite interval"):
            check()


def test_boundary_identity_needs_unique_matches():
    from face_policy_replay import check_boundaries
    geo = pytest.importorskip("shapely", minversion="2")
    left = geo.box(0, 0, 1, 1)
    right = geo.box(1, 0, 2, 1)
    a = dict(vertices=list(left.exterior.coords)[::-1])
    b = dict(vertices=list(right.exterior.coords))
    matches = []
    exact = check_boundaries([left, right], [b, a], 1e-7, matches=matches)
    assert matches == [right, left]
    assert exact["max_distance"] == 0 and exact["within_grid"]
    assert not check_boundaries([left, left], [a, a], 1e-7)["unique"]
    assert not check_boundaries([left, right], [a, a], 1e-7)["unique"]
    assert not check_boundaries([left], [a, b], 1e-7)["within_grid"]
    off_grid = check_boundaries([left], [b], 1e-7)
    assert off_grid["unique"] and not off_grid["within_grid"]
    assert off_grid["over_grid"] == 1 and off_grid["max_distance"] == 1
