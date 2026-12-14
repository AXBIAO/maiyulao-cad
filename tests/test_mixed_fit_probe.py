"""Independent spline replay controls, with optional offline SciPy."""

import math

import pytest

pytest.importorskip("shapely", minversion="2.1")
pytest.importorskip("scipy")
from mixed_fit_probe import fit_reference, omissions, trials


def test_replay_requires_duplicate_parameter_and_adjacent_float():
    a = [0., 0.]
    b = [1., 1.]
    c = [math.nextafter(1., 0.), 1.]
    src = dict(points=[a, c, b], spline=dict(ends=[1., 1.], projected=[True, False]))
    dst = dict(points=[a, b], spline=dict(ends=[1.], projected=[False]))
    assert omissions(src, dst) == {1}
    src["spline"]["ends"][0] = math.nextafter(1., 0.)
    with pytest.raises(ValueError, match="sampling"):
        omissions(src, dst)
    src["spline"]["ends"][0] = 1.
    c[0] = math.nextafter(c[0], 0.)
    with pytest.raises(ValueError, match="sampling"):
        omissions(src, dst)


def test_restore_only_the_point_that_closed_a_sample_ring():
    start, end = [0., 0.], [1., 1.]
    past = [math.nextafter(1., 2.), 1.]
    partner = dict(points=[start, [0., 1.], end],
                   spline=dict(ends=[.5, 1.], projected=[True, False]))
    src = dict(points=[start, [1., 0.], end, past],
               spline=dict(ends=[.5, 1., 1.], projected=[True, True, False]))
    dst = dict(points=[start, [1., 0.], past],
               spline=dict(ends=[.5, 1.], projected=[True, False]))
    result, = trials({5: partner, 7: src}, {5: partner, 7: dst}, [5, 7])
    assert (result["row"], result["index"]) == (7, 2)
    assert result["delete"]["faces"] == 0
    assert result["restore"]["faces"] == 1
    assert result["delete"]["end_gap"] == result["restore"]["end_gap"] > 0


def test_fit_reference_checks_placed_controls_and_depth():
    net = [[8., 2., z, 1.] for z in (1., 2., 3., 4., 4., 5., 6., 7.)]
    data = dict(degree=3, parameterization=0, closed=False, periodic=False, rational=False,
                controls=[], knots=[], weights=[], fit=[[0, 0, z] for z in (0, 3, 6)],
                tangents=[[0, 0, 0], [0, 0, 2]], placed_parts=[net])
    matrix = [0, -1, 0, 8, -1, 0, 0, 2, 0, 0, 1, 1, 0, 0, 0, 1]
    src = dict(spatial=dict(geometry=dict(data=data), placement=matrix),
               spline=dict(basis="fit_chord", spans=[dict(domain=[0, 3]), dict(domain=[3, 6])]))
    ref = fit_reference(src)
    assert ref["control"] < 1e-14 and max(ref["samples"].values()) < 1e-14
    net[2][2] += .25
    assert fit_reference(src)["control"] == pytest.approx(.25)
    data["periodic"] = True
    with pytest.raises(ValueError, match="open chord"):
        fit_reference(src)
