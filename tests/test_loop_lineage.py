from copy import deepcopy

import pytest

pytest.importorskip("ezdxf")
pytest.importorskip("shapely", minversion="2")
pytest.importorskip("networkx")

from loop_lineage import replay


def fixture():
    pts = [[0., 0.], [4., 0.], [0., 3.]]
    ring = dict(vertices=pts, layer="0", bbox=[0., 0., 4., 3.], centroid=[4./3, 1.],
                id=1, source="stitched_segments", area=6., perimeter=12.)
    native, records, edges, intervals = {}, [], [], []
    for i, (a, b) in enumerate(zip(pts, pts[1:] + pts[:1])):
        z = float(i == 2)
        src = dict(row=i, path=["7"], document=0, handle=str(10+i), type="LINE", space="Model")
        records.append(src)
        native[i] = dict(src, z_bounds=[z, z], spatial=dict(placement=None,
            geometry=dict(kind="line", ends=[[*a, z], [*b, z]])))
        chord = dict(chord=[i, 0], interval=[0., 1.])
        edges.append((i, chord))
        intervals.append(dict(chord, points=[a, b], lift=dict(basis="line", parameters=[0., 1.])))
    records.append(dict(ring=ring, total=1, intervals=intervals,
                        origins=dict(edges=edges, contours=[], duplicates=[])))
    return [deepcopy(ring)], records, native


def test_repeated_contributors_and_unknown_height():
    expected, records, native = fixture()
    loop = records[-1]
    loop["origins"]["edges"].append(loop["origins"]["edges"][0])
    loop["intervals"].append(loop["intervals"][0])
    result = replay(expected, records, native)
    assert (result["edges"], result["contributors"], result["max_xy"]) == (3, 4, 0.)
    assert result["loops"][0]["separated"] == [[0, 1.], [2, 1.]]
    native[2]["z_bounds"] = None
    assert replay(expected, records, native)["separated_vertices"] == 0
    for i in (0, 1):
        native[i]["z_bounds"] = [0., 1. - 2.**-52]
    native[2]["z_bounds"] = [1., 1.]
    result = replay(expected, records, native)
    assert result["separated_vertices"] == 0 and result["roundoff_vertices"] == 2


@pytest.mark.parametrize("bad", ["identity", "missing", "expired", "zero", "duplicate", "lift"])
def test_reject_invalid_loop_replays(bad):
    expected, records, native = fixture()
    loop = records[-1]
    if bad == "identity":
        records[0]["path"] = ["8"]
    elif bad == "missing":
        loop["origins"]["edges"].pop()
        loop["intervals"].pop()
    elif bad == "expired":
        expected[0]["vertices"][1][0] += 1
    elif bad == "zero":
        loop["intervals"][0]["lift"]["parameters"] = [1., 1.]
    elif bad == "duplicate":
        records.insert(0, records[0])
    else:
        loop["intervals"][0]["lift"] = None
    with pytest.raises(ValueError):
        replay(expected, records, native)
