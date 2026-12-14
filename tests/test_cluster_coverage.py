from copy import deepcopy

import pytest

pytest.importorskip("shapely", minversion="2")
pytest.importorskip("networkx")
from cluster_coverage import coverage, line_joins, selection


def sample(width):
    points = [[0, 0], [width, 0], [width, 2], [0, 2]]
    origins = dict(edges=[[i, dict(chord=[i, 0], interval=[0, 1])] for i in range(4)], contours=[])
    return dict(loops=dict(loops=[dict(id=1)], units=dict(to_meters=0.001)),
                ring_inputs=[[[0, 0], [0, 1]]], areas=[dict(space="Model", factor=1,
                    components=[dict(groups=[dict(members=[[0, width * 2]])])],
                    boundaries=[dict(key="a", sources=4), dict(key="b", sources=1)],
                    selected={"0": dict(key="a", points=points, origins=origins)})])


def change():
    return dict(default=[dict(depth=0, rings=[1])], strict=[dict(depth=0, rings=[1])], delta=-2)


def test_native_gap_and_reversed_line_interval():
    data = sample(3)
    edges = data["areas"][0]["selected"]["0"]["origins"]["edges"]
    edges[1][1]["interval"] = [1., 0.]
    data["sources"] = {}
    for i, (a, b) in enumerate([((0, 0), (3, 0)), ((3, 2), (3, 0.01)),
                                ((3, 2), (0, 2)), ((0, 2), (0, 0))]):
        data["sources"][str(i)] = dict(
            etype="LINE", source_ref=str(i), space="Model", source_document_id=0,
            insert_handle_path=[], native=dict(placement=None, geometry=dict(
                kind="line", ends=[[*a, 0], [*b, 0]])))
    result = line_joins(data, change()["default"], 1)
    gap = result["joins"][1]
    assert not gap["intersects"] and gap["parameters"] == [1., 1.]
    assert gap["raw_distance"] == pytest.approx(.01)
    assert gap["shifts"] == pytest.approx([0., .01])
    assert sum(j["intersects"] for j in result["joins"]) == 3
    data["sources"]["1"]["native"]["geometry"]["ends"][0][2] = 2
    with pytest.raises(ValueError, match="noncoplanar"):
        line_joins(data, change()["default"], 1)


def test_coverage_selects_kept_member_and_counts_only_exclusive_parts():
    a, b = sample(3), sample(2)
    assert selection(a, change()["default"])[1] == {0: 1}
    b["areas"][0]["selected"]["0"]["origins"]["edges"][3][1]["chord"] = [2, 0]
    result = coverage(a, b, change())
    assert result["delta"] == -2 and result["residual"] == 0
    assert result["default_only"]["largest"] == 2
    assert result["default_only"]["hits"][0]["absent"] == [(3, 0)]
    assert result["strict_only"]["parts"] == 0


@pytest.mark.parametrize("mutation", ["invalid", "stale", "member", "edges", "holes", "units", "source"])
def test_reject_ambiguous_evidence(mutation):
    a = sample(3)
    b = deepcopy(a)
    groups = change()
    space = b["areas"][0]
    record = space["selected"]["0"]
    if mutation == "invalid":
        record["points"] = [[0, 0], [3, 2], [0, 2], [3, 0]]
    elif mutation == "stale":
        record["key"] = "expired"
    elif mutation == "member":
        space["components"][0]["groups"][0]["members"].append([1, 3])
    elif mutation == "edges":
        record["origins"]["edges"][0][0] = 1
    elif mutation == "holes":
        groups["strict"][0]["depth"] = 1
    elif mutation == "source":
        record["origins"]["edges"].pop()
    else:
        b["loops"]["units"]["to_meters"] = 1
    with pytest.raises(ValueError):
        coverage(a, b, groups)
