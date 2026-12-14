"""Independent calibration for the optional offline symbolic check."""

import pytest

pytest.importorskip("sympy")
from spline_crossings import _instances, _placed, _stage, crossing


def curve(points, weights=()):
    degree = len(points) - 1
    raw = dict(degree=degree, periodic=False, rational=bool(weights), weights=weights,
               controls=[[x, y, 0] for x, y in points], knots=[2]*len(points) + [4]*len(points))
    return dict(placement=None, geometry=dict(kind="spline", data=raw))


def interval(k, a=4, b=2):
    return dict(projected=False, span=k, parameters=[a, b])


def test_control_stages_keep_original_and_separate_placements():
    a = curve([(0, 0), (1, 0)])
    b = curve([(0, 0), (0, 1)])
    rows = [dict(source_document_id=0, space="Model", insert_handle_path=[path], native=n)
            for path in ("A", "B") for n in (a, b)]
    groups = _instances({7: a, 8: b}, rows)
    assert len(groups) == 2
    assert groups[0, "Model", ("A",)][8] is rows[1]
    row = dict(rows[0], linear=[[0, 0, 0], [0, 1, 0]], world=[[4, 5, 0], [4, 6, 0]],
               curvo_local=[[[0, 0, 0, 1], [0, 1, 0, 1]]])
    span = dict(interval(1), local=[1, 0])
    for name in ("linear", "world", "curvo_local"):
        net, param = _stage(row, span, name)
        assert net["geometry"]["data"]["controls"] == row["world" if name == "world" else "linear"]
        assert param["parameters"] == ([1, 0] if name == "curvo_local" else [4, 2])
    assert a == curve([(0, 0), (1, 0)])
    with pytest.raises(ValueError, match="incomplete transformed"):
        _stage(dict(row, linear=[]), span, "linear")
    with pytest.raises(ValueError, match="incomplete"):
        _instances({7: a, 8: b}, rows[:-1])
    with pytest.raises(ValueError, match="duplicate"):
        _instances({7: a, 8: b}, rows + rows[:1])
    with pytest.raises(ValueError, match="ambiguous"):
        _instances({7: a, 8: a}, rows)
    rows[0]["native"] = dict(a, placement=[1.] * 16)
    with pytest.raises(ValueError, match="mixed"):
        _instances({7: a, 8: b}, rows)


def test_nonuniform_weights_and_reversed_interval():
    a = curve([(0, 0), (3, 0)], [2, 1])
    b = curve([(1, -1), (1, 1)])
    result = crossing(a, interval(1), b, interval(1, 2, 4))
    assert result == dict(candidates=1, hits=[dict(parameters=[3, 3], xy=[1, 0], abs_sine=1.)])
    assert crossing(a, interval(1, 2, 2.5), b, interval(1)) == dict(candidates=1, hits=[])
    assert crossing(a, interval(1), b, interval(1, 3.5, 4)) == dict(candidates=0, hits=[])


def test_two_interior_roots_and_separated_curve():
    line = curve([(0, 0), (1, 0)])
    parabola = curve([(0, 1), (.5, -2), (1, 1)])
    hits = crossing(line, interval(1), parabola, interval(2))["hits"]
    assert len(hits) == 2
    assert [hit["xy"][0] for hit in hits] == pytest.approx(
        [.5 - 3**.5 / 6, .5 + 3**.5 / 6])
    assert not crossing(line, interval(1), curve([(0, 1), (1, 1)]), interval(1))["hits"]


def test_placed_controls_skip_empty_knot_intervals():
    a = curve([(0, 0), (1, 0)])
    raw = a["geometry"]["data"]
    raw.update(knots=[2, 2, 3, 3, 4, 4], placed_parts=[
        [[4, 5, 0, 1], [5, 5, 0, 1], [5, 5, 0, 2], [8, 5, 0, 1]]])
    rec = dict(span=3, projected=False, local=[1, 0])
    b = curve([(6, 4), (6, 6)])
    hit, = crossing(*_placed(a, rec), b, interval(1))["hits"]
    assert hit["parameters"] == [.5, 3]
    assert hit["xy"] == [6, 5]
    raw["placed_parts"][0].pop()
    with pytest.raises(ValueError, match="incomplete placed"):
        _placed(a, rec)


@pytest.mark.parametrize("case", ["overlap", "tangent", "endpoint", "projected", "placement",
                                  "weight", "domain"])
def test_ambiguous_and_unsupported_inputs(case):
    a, b = curve([(0, 0), (1, 0)]), curve([(.5, 1), (.5, -1)])
    ia, ib = interval(1), interval(1)
    if case == "overlap":
        b = a
    elif case == "tangent":
        b, ib = curve([(0, 1), (.5, -1), (1, 1)]), interval(2)
    elif case == "endpoint":
        ia = interval(1, 3, 4)
    elif case == "projected":
        ia["projected"] = True
    elif case == "placement":
        b["placement"] = [0] * 16
    elif case == "weight":
        b = curve([(.5, 1), (.5, -1)], [0, 1])
    else:
        ia = interval(1, 0, 1)
    with pytest.raises(ValueError):
        crossing(a, ia, b, ib)
