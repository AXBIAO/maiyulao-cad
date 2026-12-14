from copy import deepcopy

import pytest

pytest.importorskip("networkx")
from cluster_replay import compare, compare_rings, endpoint_trials, spline_trials


def ring_capture():
    source = dict(source_document_id=0, space="Model", insert_handle_path=["A"],
                  handle_hex="1", etype="LINE", sub_id=None, source_ref="1.x",
                  points=[[0, 0], [1, 0], [0, 1], [0, 0]])
    ring = dict(id=1, vertices=source["points"][:-1], area=.5, perimeter=3.414)
    edges = [[i, dict(chord=[7, i], interval=[0., 1.])] for i in (0, 1, 2, 2)]
    item = dict(ring=ring, origins=dict(edges=edges, contours=[], duplicates=[]), splines=[])
    return dict(version="v", strict=False, total=2, truncated=False, missing_xrefs=[],
                sources={"7": source}, rings={"1": item})


def test_ring_rank_and_scene_row_are_local():
    new = ring_capture()
    new["sources"]["9"] = new["sources"].pop("7")
    item = new["rings"]["2"] = new["rings"].pop("1")
    item["ring"].update(id=2, area=.51)
    item["ring"]["vertices"][1] = [1.02, 0]
    for _, edge in item["origins"]["edges"]:
        edge["chord"][0] = 9
    pair, = compare_rings(ring_capture(), new)["pairs"]
    assert (pair["old"], pair["new"], pair["contributions"]) == (1, 2, 4)
    assert pair["area_delta"] == pytest.approx(.01)
    assert pair["moves"][0] == pytest.approx((1, .02))


@pytest.mark.parametrize("change", ["repeat", "direction", "path", "split", "ambiguous"])
def test_ring_comparison_rejects_unequal_or_ambiguous_traces(change):
    new = ring_capture()
    edges = new["rings"]["1"]["origins"]["edges"]
    if change == "repeat":
        edges.pop()
    elif change == "direction":
        edges[0][1]["interval"].reverse()
    elif change == "path":
        new["sources"]["7"]["insert_handle_path"] = ["B"]
    elif change == "split":
        edges[0][1]["interval"][1] = .9
    else:
        new["rings"]["2"] = deepcopy(new["rings"]["1"])
        new["rings"]["2"]["ring"]["id"] = 2
    with pytest.raises(ValueError, match="contributions|intervals|ambiguous"):
        compare_rings(ring_capture(), new)


def sample(strict=False):
    groups = [
        dict(depth=0, method="union", members=[[0, 80.], [1, 50.]], area=100.),
        dict(depth=1, method="single", members=[[2, 5.]], area=5.),
    ]
    if strict:
        groups = [
            dict(depth=0, method="single", members=[[0, 80.]], area=80.),
            dict(depth=0, method="single", members=[[1, 50.]], area=50.),
            dict(depth=2, method="single", members=[[2, 5.]], area=5.),
        ]
    net, gross = (135., 130.) if strict else (95., 100.)
    component = dict(inputs=[0, 1, 2], groups=groups, net=net, gross=gross, duplicates=[])
    boundaries = [dict(key=k, sources=1, moved=0, sample=None) for k in "abc"]
    if not strict:
        boundaries[0].update(moved=1, sample=[8, 1])
    return dict(version="v", scene_key="key", strict=strict, truncated=False, missing_xrefs=[],
                areas=[dict(space="Model", inputs=3, components=[component], factor=2.,
                            boundaries=boundaries)], samples={"8": [0, "Model", ["A"], "3", "LINE", None, "0"]},
                loops=dict(ok=True, truncated=False, degraded=False, loops_incomplete=False,
                           total_net_area=2 * net, total_gross_area=2 * gross,
                           total=3, loops=[dict(id=i+1) for i in range(3)]),
                ring_inputs=[[[0, i]] for i in range(3)])


def test_union_split_and_hole_to_island():
    result = compare(sample(), sample(True))
    assert result["delta"]["net"] == 80 and result["residual"] == 0
    union, hole = result["changes"]
    assert union["linked"] and union["delta"] == 60 and len(union["strict"]) == 2
    assert union["default"][0]["sample"]["entity"][2] == ["A"]
    assert hole["delta"] == 20 and hole["strict"][0]["depth"] == 2


def test_endpoint_controls_keep_interaction_and_reject_mislabeled_inputs():
    a, b = [1, 0, 0], [2, 0, 1]
    rows = []
    for ends in ([], [a], [b], [a, b]):
        data = sample(bool(ends))
        data.update(strict=False, strict_ends=ends, sources={"1": {"etype": "LINE"}, "2": {"etype": "LINE"}})
        data["loops"].update(clustered_loop_count=0, units={})
        rows.append(data)
    assert endpoint_trials(*rows)["interaction"] == -80
    with pytest.raises(ValueError, match="unexpected policy"):
        compare(rows[0], rows[1])
    rows[3]["strict_ends"] = [a]
    with pytest.raises(ValueError, match="unexpected endpoint"):
        endpoint_trials(*rows)


def spline_controls():
    a = [[[1, 0], [2, 4]], [.125, .25], [10., 2.]]
    b = [[[3, 0], [2, 4]], [.875, .75], [11., 2.]]
    captures, traces = [], []
    for cuts in ([], [a], [b], [a, b]):
        data = sample(cuts == [b])
        data.update(strict=False, spline_cuts=cuts,
                    sources={str(i): dict(etype="SPLINE") for i in (1, 2, 3)})
        data["loops"]["units"] = dict(name="Millimeters")
        events = [dict(node="topo.spline_trial", tid=1,
                       data=dict(chords=c, local=t, point=p, residual=0., tol=1e-10))
                  for c, t, p in cuts]
        events.append(dict(node="topo.spline_rebuild", tid=1,
                           data=dict(truncated=False, reason=None)))
        captures.append(data)
        traces.append(events)
    return captures, traces


def test_single_crossing_can_change_depth_when_both_preserve_net():
    captures, traces = spline_controls()
    result = spline_trials(captures, traces)
    assert [t["group_delta"] for t in result["trials"]] == [0., 80., 0.]
    assert result["interaction"] == -80.
    assert result["trials"][1]["changes"][0]["trial"]


@pytest.mark.parametrize("bad", ["missing", "repeated", "wrong_worker", "truncated", "residual",
                                 "scene", "mixed", "source", "reordered"])
def test_spline_trial_requires_successful_rebuild_and_same_scene(bad):
    captures, traces = spline_controls()
    events = traces[-1]
    if bad == "missing":
        events.pop(0)
    elif bad == "repeated":
        events.insert(0, events[0])
    elif bad == "wrong_worker":
        events[-1]["tid"] = 2
    elif bad == "truncated":
        events[-1]["data"]["truncated"] = True
    elif bad == "residual":
        events[0]["data"]["residual"] = 1.
    elif bad == "scene":
        captures[1]["scene_key"] = "other"
    elif bad == "mixed":
        captures[2]["strict_ends"] = [[1, 0, 1]]
    elif bad == "source":
        captures[1]["sources"]["2"]["etype"] = "LINE"
    else:
        captures[-1]["spline_cuts"].reverse()
    with pytest.raises(ValueError):
        spline_trials(captures, traces)


def test_distinct_sources_and_repeated_members():
    a = sample()
    b = deepcopy(a)
    b["strict"] = True
    assert compare(a, b)["unchanged"] == 2
    b["areas"][0]["boundaries"][1]["key"] = "a"
    b["areas"][0]["boundaries"][2]["key"] = "other"
    result = compare(a, b)
    assert result["unchanged"] == 0
    assert sorted(c["delta"] for c in result["changes"] if not c["linked"]) == [-10, 10]


@pytest.mark.parametrize("field", ["version", "scene_key", "strict", "missing_xrefs", "truncated",
                                   "missing_origin", "bad_net"])
def test_reject_incomparable_exports(field):
    other = sample(True)
    if field == "missing_origin":
        other["areas"][0]["boundaries"][0]["sources"] = 0
    elif field == "bad_net":
        other["loops"]["total_net_area"] += 1.
    else:
        other[field] = False if field == "strict" else "changed"
    with pytest.raises(ValueError):
        compare(sample(), other)
