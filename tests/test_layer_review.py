"""Negative controls for the offline layer evidence ledger."""
import layer_review as review
import pytest


def entity(h, **changes):
    return dict({"doc": 0, "path": [], "h": h, "type": "LINE", "layer": "0",
                 "points": [[0, 0], [4, 0]], "check": "points", "sub": None}, **changes)


def compare(ref, scene):
    return review.compare(dict(reference=ref, scene=scene, blocks=[], cells=[]))


def test_duplicate_does_not_replace_missing():
    counts, issues = compare([entity("1"), entity("2")], [entity("1"), entity("1")])
    assert counts == {"duplicate": 1, "missing": 1}
    assert [i["scene"] for i in issues] == [[0, 1], []]


def test_identity_is_scoped_by_document_and_placement():
    rows = [entity("F", doc=n, path=[cell]) for n in [0, 1] for cell in ["9[0,0]", "9[1,0]"]]
    assert compare(rows, list(reversed(rows))) == ({"points": 4}, [])
    assert compare(rows, rows[:-1])[1][0]["path"] == ("9[1,0]",)


def test_changed_curve_interior():
    src = entity("F", check="conic", type="ARC", points=[[0, 0], [2, 1], [4, 0]])
    row = dict(src, samples=[[0, 0], [2, 0], [4, 0]])
    assert compare([src], [row])[0] == {"curve": 1}
    assert compare([src], [dict(row, samples=src["points"])])[0] == {"conic": 1}


def test_projection_multiplicity():
    row = entity("AA", type="3DSOLID", check="identity")
    assert compare([row], [row, row])[0] == {"shared": 1}
    assert compare([row], [row, dict(row, sub="1")])[0] == {"shared": 1}
    assert compare([row], [dict(row, sub="0"), dict(row, sub="1")])[0] == {"expanded": 1}


def test_vertex_order_and_deletion():
    src = entity("A", check="vertices", type="LWPOLYLINE")
    assert compare([src], [dict(src, points=[[0, 0], [2, 0], [4, 0]])])[1] == []
    assert compare([src], [dict(src, points=[[4, 0], [0, 0]])])[0] == {"vertex": 1}


def test_equal_counts_with_replaced_handle():
    counts, issues = compare([entity("A")], [entity("B")])
    assert counts == {"missing": 1, "extra": 1}
    assert [(e["h"], e["reason"]) for e in issues] == [("A", "missing"), ("B", "extra")]


def test_missing_array_cell_is_separate_from_leaf():
    cell = entity("B", path=["B[0,1]"])
    counts, issues = review.compare(dict(reference=[], scene=[], blocks=[], cells=[cell]))
    assert counts == {"placement": 1}
    assert (issues[0]["expected"], issues[0]["actual"]) == (1, 0)


def test_origin_integrity_checks_source_and_edge_coverage():
    points = [[0, 0], [1, 0], [0, 1], [0, 0]]
    data = dict(scene=[entity("A", points=points)], closed=[],
                open=[[a, b, "0", False, False, [0, j]]
                      for j, (a, b) in enumerate(zip(points, points[1:]))],
                loops=dict(loops=[dict(id=1, vertices=points[:3])]),
                origins=[dict(edges=[[j, [0, j]] for j in range(3)], contours=[], duplicates=[])])
    assert review.verify_origins(data)["edges"] == 3
    data["schema"] = 4
    data["open"][0][4] = True
    origin = data["origins"][0]
    origin.update(spans=[[1, 0.5], [0, 1], [0, 1]], arcs=[[0, [1.0, 0.6]]])
    stats = review.verify_origins(data)
    assert stats["reversed"] == stats["split"] == stats["arc_spans"] == 1
    origin["arcs"] = []
    with pytest.raises(ValueError, match="incomplete arc"):
        review.verify_origins(data)
    origin["spans"][0] = [0, 1.1]
    with pytest.raises(ValueError, match="invalid chord"):
        review.verify_origins(data)
    del data["schema"]
    data["origins"][0]["edges"][0][1] = [0, 4]
    with pytest.raises(ValueError, match="unknown chord"):
        review.verify_origins(data)
    data["origins"][0]["edges"].pop(0)
    with pytest.raises(ValueError, match="incomplete edge"):
        review.verify_origins(data)
    data["open"][0][-1] = [-1, 0]
    with pytest.raises(ValueError, match="invalid scene"):
        review.verify_origins(data)


def test_spline_source_alignment_and_reversed_cut():
    mapping = dict(basis="knots", ends=[0.25, 1., 1.], projected=[True, False, False],
                   spans=[dict(index=3, domain=[2., 4.], first_chord=0),
                          dict(index=4, domain=[4., 8.], first_chord=2)])
    scene = [entity("A", type="SPLINE", spline=mapping, points=[[i, 0] for i in range(4)])]
    index = review.verify_spline_maps(scene)
    record = dict(span=3, local=[1., 0.625], parameters=[4., 3.25],
                  projected=True, interpolated=True)
    origin = dict(edges=[[0, [0, 1]]], spans=[[1., 0.5]], splines=[[0, record]])
    assert review.verify_spline_edges(origin, index) == 1
    record["parameters"].reverse()
    with pytest.raises(ValueError, match="incorrect spline interval"):
        review.verify_spline_edges(origin, index)
    origin["splines"] = []
    with pytest.raises(ValueError, match="incomplete spline"):
        review.verify_spline_edges(origin, index)
    mapping["ends"][1] = 0.1
    with pytest.raises(ValueError, match="nonmonotone"):
        review.verify_spline_maps(scene)


def test_crossing_spline_uses_directed_native_interval():
    pytest.importorskip("ezdxf")
    pytest.importorskip("shapely", minversion="2")
    pytest.importorskip("networkx")
    # A quadratic spans a straight diagonal but its parameter is not linear in XY.
    raw = dict(knots=[2., 2., 2., 6., 6., 6.], degree=2, weights=[],
               controls=[[0., 0., 0.], [0., 0., 0.], [4., 4., 0.]])
    mapping = dict(basis="knots", spans=[dict(index=2, domain=[2., 6.], first_chord=0)],
                   ends=[1.], projected=[False])
    spline = dict(etype="SPLINE", handle_hex="A", source_ref="A.example", spline_map=mapping,
                  points=[[0., 0.], [4., 4.]],
                  native=dict(placement=None, geometry=dict(kind="spline", data=raw)))
    points = [[4., 4.], [1., 1.], [1., 4.], [4., 1.]]
    sources = {"0": spline}
    edges = [[0, dict(chord=[0, 0], interval=[1., .5])]]
    for i in range(1, 4):
        sources[str(i)] = dict(etype="LINE", points=[points[i], points[(i+1) % 4]])
        edges.append([i, dict(chord=[i, 0], interval=[0., 1.])])
    interval = dict(span=2, local=[1., .5], parameters=[6., 4.], projected=False, interpolated=True)
    sample = dict(ring=dict(id=1, vertices=points), origins=dict(edges=edges), splines=[[0, interval]])
    data = dict(truncated=False, missing_xrefs=[], sources=sources, rings={"1": sample})
    report = review.review_ring_splines(data, 1)
    assert report["pairs"] == [(0, 2)]
    detail, = report["details"]
    assert detail["native_error"] == [0., 0.]
    assert detail["chord_error"][1] == pytest.approx(2 ** .5)
    interval["parameters"].reverse()
    with pytest.raises(ValueError, match="incorrect spline interval"):
        review.review_ring_splines(data, 1)
    edges.pop()
    with pytest.raises(ValueError, match="missing ring edge"):
        review.review_ring_splines(data, 1)


def test_native_knot_domain_survives_nonzero_start():
    mapping = dict(basis="knots", ends=[1.], projected=[False],
                   spans=[dict(index=1, domain=[2.5, 4.5], first_chord=0)])
    scene = [entity("B", type="SPLINE", spline=mapping)]
    doc = dict(entities=[dict(type="SPLINE", h="B", data=dict(knots=[2.5, 2.5, 4.5, 4.5]))])
    assert len(review.verify_spline_maps(scene, [doc])) == 1
    mapping["spans"][0]["domain"] = [0., 1.]
    with pytest.raises(ValueError, match="source knots differ"):
        review.verify_spline_maps(scene, [doc])


def test_curve_check_rejects_missing_or_ambiguous_hits():
    a = dict(local=0., parameter=1., angle=0., point=[1., 0.], residual=0.)
    b = dict(local=0.25, parameter=1.5, angle=0.5, point=[0.878, 0.479], residual=1e-14)
    check = dict(status="two_crossings", area=0.1, hits=[a, b])
    origin = dict(splines=[[0, {}]], arcs=[[1, [0., 0.5]]], curve_check=check)
    assert review.verify_crossing(origin) == "two_crossings"
    check["hits"] = [a, a]
    with pytest.raises(ValueError, match="invalid curve crossing pair"):
        review.verify_crossing(origin)
    check["status"] = "ambiguous_contact"
    with pytest.raises(ValueError, match="unexpected area"):
        review.verify_crossing(origin)


def test_shared_sections_reject_missing_or_misaligned_contributors():
    index = {(i, 0): ({"domain": [2., 4.]}, 0, 1, False) for i in range(2)}
    sample = dict(local=0.5, parameter=3., offset=0.01)
    sources = [dict(source=i, samples=[sample, {"error":"outside_interval"}, sample]) for i in range(2)]
    origin = dict(edges=[[0, [0, 0]], [0, [1, 0]]],
                  splines=[[0, {"local":[0., 1.]}], [1, {"local":[1., 0.]}]],
                  shared_sections=[dict(edge=0, contributors=sources)])
    assert review.verify_shared_sections(origin, index) == 1
    sample["parameter"] = 3.1
    with pytest.raises(ValueError, match="invalid section measurement"):
        review.verify_shared_sections(origin, index)
    sources.reverse()
    with pytest.raises(ValueError, match="incorrect shared contributors"):
        review.verify_shared_sections(origin, index)
    del origin["shared_sections"]
    with pytest.raises(ValueError, match="missing or duplicate shared edge"):
        review.verify_shared_sections(origin, index)


def test_multi_chord_contacts_preserve_empty_and_failed_spans():
    hit = dict(local=0.2, parameter=2., angle=1., point=[1., 2.], residual=0.)
    contacts = [dict(span=3, hits=[]), dict(span=5, hits=[hit]), dict(span=7, error="ambiguous_contact")]
    origin = dict(edges=[[0, [0, 1]], [1, [0, 2]], [2, [0, 3]], [3, [1, 0]]],
                  splines=[[0, {"span":3}], [1, {"span":5}], [2, {"span":7}]],
                  arcs=[[3, [1., 2.]]],
                  curve_check=dict(status="multiple_spline_chords", span_contacts=contacts))
    assert review.verify_crossing(origin) == "multiple_spline_chords"
    contacts[-1]["hits"] = []
    with pytest.raises(ValueError, match="ambiguous span result"):
        review.verify_crossing(origin)
    contacts.pop()
    with pytest.raises(ValueError, match="invalid contacted spans"):
        review.verify_crossing(origin)


def test_area_ledger_uses_union_once_and_preserves_duplicate_links():
    groups = [dict(depth=0, members=[[0, 100], [1, 40]], area=120, method="union"),
              dict(depth=1, members=[[2, 16]], area=16, method="single"),
              dict(depth=2, members=[[3, 1]], area=1, method="single")]
    component = dict(inputs=list(range(5)), groups=groups, duplicates=[[4, 0]], net=105, gross=120)
    data = dict(areas=[dict(inputs=5, factor=0.25, components=[component])],
                ring_inputs=[[[0, 0], [0, 4]], [[0, 1]], [[0, 2]], [[0, 3]]],
                loops=dict(loops=[dict(id=i) for i in range(4)], loops_incomplete=False,
                           total_net_area=26.25, total_gross_area=30))
    result = review.verify_areas(data)
    assert result["net"] == 26.25 and result["counts"]["duplicates"] == 1
    data["areas"][0]["inputs"] = 6
    component["inputs"].append(5)
    component["excluded"] = [dict(input=5, reason="area_threshold", area=0.1, threshold=0.2)]
    assert review.verify_areas(data)["counts"]["area_threshold"] == 1
    component["excluded"][0]["area"] = 0.3
    with pytest.raises(ValueError, match="invalid area threshold"):
        review.verify_areas(data)
    component["excluded"][0]["area"] = 0.1
    groups[1]["depth"] = 2
    with pytest.raises(ValueError, match="component area"):
        review.verify_areas(data)
    groups[1]["depth"] = 1
    component["duplicates"] = [[0, 4]]
    with pytest.raises(ValueError, match="invalid duplicate"):
        review.verify_areas(data)
    data["loops"]["loops_incomplete"] = True
    assert review.verify_areas(data) == {"status": "incomplete"}
