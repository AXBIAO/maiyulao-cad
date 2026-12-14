from pathlib import Path

import pytest

ezdxf = pytest.importorskip("ezdxf")
pytest.importorskip("shapely")
from area_divergence import closure_candidate, isolate_splines


def fixture(tmp_path):
    doc = ezdxf.new("R2010")
    splines = [doc.modelspace().add_open_spline([(x, y) for y in (0, 1, 2, 3)])
               for x in (1, 2, 3)]
    line = doc.modelspace().add_line((0, 0), (0, 2))
    path = tmp_path / "input.dxf"
    doc.saveas(path)
    return path, [s.dxf.handle for s in splines], line.dxf.handle


def test_spline_isolation_reloads_each_copy_and_preserves_input(tmp_path):
    path, (a, b, c), _ = fixture(tmp_path)
    original = path.read_bytes()

    def sample(p):
        kept = {e.dxf.handle for e in ezdxf.readfile(p).modelspace().query("SPLINE")}
        assert c in kept
        gap = 2 * (a in kept) + 3 * (b in kept) + 5 * ({a, b} <= kept)
        return dict(status="reference", net=1., oracle=1. + gap)

    result = isolate_splines(path, [a], [b], sample)
    assert result["effects"] == dict(first=7., second=8., both=10.)
    assert result["interaction"] == -5.
    assert path.read_bytes() == original


def test_spline_isolation_rejects_uncontrolled_changes(tmp_path):
    path, (a, b, _), line = fixture(tmp_path)

    def sample(p):
        return dict(status="reference", net=1., oracle=1. if Path(p) == path else 2.)

    with pytest.raises(ValueError, match="overlapping"):
        isolate_splines(path, [a], [a], sample)
    with pytest.raises(ValueError, match="direct Model"):
        isolate_splines(path, [a], [line], sample)
    with pytest.raises(ValueError, match="empty rewrite"):
        isolate_splines(path, [a], [b], sample)
    with pytest.raises(ValueError, match="incomplete"):
        isolate_splines(path, [a], [b], lambda p: dict(status="incomplete"))


def test_closure_experiment_changes_only_selected_flags(tmp_path):
    doc = ezdxf.new("R2010")
    splines = [doc.modelspace().add_open_spline([(x, 0), (x+1, 0), (x, 2), (x, 0)])
               for x in (0, 3, 6)]
    for s in splines:
        s.dxf.flags = 8
    path = tmp_path / "flags.dxf"
    doc.saveas(path)
    original = path.read_bytes()
    a, b, c = (s.dxf.handle for s in splines)
    observed = []

    def sample(p):
        flags = {s.dxf.handle: s.dxf.flags
                 for s in ezdxf.readfile(p).modelspace().query("SPLINE")}
        assert flags[c] == 8
        observed.append((flags[a], flags[b]))
        return dict(status="reference", net=sum(flags.values()), oracle=26.)

    result = isolate_splines(path, [a], [b], sample, mark_closed=True)
    assert result["operation"] == "mark_closed"
    assert result["effects"] == dict(first=1., second=1., both=2.)
    assert observed == [(8, 8), (8, 8), (9, 8), (8, 9), (9, 9)]
    assert path.read_bytes() == original
    with pytest.raises(ValueError, match="independent area"):
        isolate_splines(path, [a], [b], lambda p: dict(
            sample(p), oracle=27. if Path(p).stem == "both" else 26.), mark_closed=True)


def test_closure_experiment_requires_clamped_equal_3d_endpoints(tmp_path):
    doc = ezdxf.new("R2010")
    def add(end):
        return doc.modelspace().add_open_spline([(0, 0), (1, 0), (0, 1), end])

    valid = add((0, 0, 0))
    assert closure_candidate(valid)
    assert not closure_candidate(add((0, 0, 1)))
    assert not closure_candidate(add((1e-15, 0, 0)))
    flagged = add((0, 0))
    for flag in (1, 2, 3):
        flagged.dxf.flags = flag
        assert not closure_candidate(flagged)
    unclamped = add((0, 0))
    unclamped.knots = [0, 0, 0, 0, 1, 2, 2, 2]
    assert not closure_candidate(unclamped)
    path = tmp_path / "unclamped.dxf"
    doc.saveas(path)
    with pytest.raises(ValueError, match="identical endpoints"):
        isolate_splines(path, [valid.dxf.handle], [unclamped.dxf.handle],
                        lambda _: pytest.fail("unexpected call"), mark_closed=True)
