"""Independent, unnested LINE arrangements. Never use the product to set expectations."""
import pytest

ezdxf = pytest.importorskip("ezdxf")
pytest.importorskip("networkx")
geo = pytest.importorskip("shapely", minversion="2")
from line_partitions import partitions, reference


def test_ordered_sources_for_split_and_reversed_edges():
    doc = ezdxf.new()
    space = doc.modelspace()
    for x in [0, 20]:
        points = [(x, 0), (x + 8, 0), (x + 8, 4), (x, 4), (x, 0)]
        for a, b in zip(points, points[1:]):
            space.add_line(a, b)
        space.add_line(points[1], points[0])
        space.add_line((x + 2, -1), (x + 2, 5))
    groups = list(partitions(doc))
    assert len(groups) == 2
    for group in groups:
        assert len(set(h for h, _ in group)) == 6
        expected = reference([line for _, line in group])
        assert expected == [([1, 2, 3, 5, 6], 24.), ([1, 3, 4, 5, 6], 8.)]


def test_open_chain_and_nested_hole_are_not_certified():
    edges = [geo.LineString([(0, 0), (1, 0)]), geo.LineString([(1, 0), (1, 1)])]
    assert reference(edges) is None
    assert reference([geo.box(0, 0, 8, 8).exterior, geo.box(1, 1, 3, 3).exterior]) is None


def test_incidence_is_source_specific_and_keeps_nearby_gaps():
    from line_divergence import breakpoints

    lines = [geo.LineString(pair) for pair in [
        [(0, 0), (8, 0)], [(2, -1), (2, 1)],
        [(4, 1e-8), (4, 2)], [(8, 0), (6, 0)],
    ]]
    assert breakpoints(lines) == [[0., .25, .75, 1.], [0., .5, 1.], [0., 1.], [0., 1.]]


def test_first_divergence_precedes_hole_policy():
    from line_divergence import first_stage

    record = dict(split=[], moved=[], tiny=[], raw_faces=2, raw_sum=30.,
                  parity=[1], filtered=0, duplicates=0)
    assert first_stage(record, 30., 2) == "hole_policy"
    assert first_stage(dict(record, raw_faces=1), 30., 2) == "face_walk"
    assert first_stage(dict(record, moved=[1]), 30., 2) == "cluster"
    assert first_stage(dict(record, moved=[1], split=[1]), 30., 2) == "split"
