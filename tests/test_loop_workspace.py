"""Admission must depend on the network that can form faces, not just row count."""
import pytest
from test_spline_conservation import cli

ezdxf = pytest.importorskip("ezdxf")


def test_sparse_layout_retains_intersections_and_layer_jobs(tmp_path, monkeypatch):
    doc = ezdxf.new("R2013", units=4)
    block = doc.blocks.new("DASH")
    block.add_line((0, 0), (3, 4))
    space = doc.modelspace()
    for i in range(3):
        space.add_blockref("DASH", (2000*i, 100)).grid((150, 200), (10, 10))
    # Endpoints never meet; the four interior crossings still enclose a square.
    for i in (0, 10):
        space.add_line((-1, i), (11, i), dxfattribs={"layer": "frame"})
        space.add_line((i, -1), (i, 11), dxfattribs={"layer": "frame"})
    space.add_line((5, -2), (5, 12), dxfattribs={"layer": "divider"})
    space.add_line((40, 0), (50, 0), dxfattribs={"layer": "Defpoints"})
    space.add_lwpolyline([(20, 0), (24, 0), (24, 4), (20, 4)], close=True)
    path = tmp_path / "sparse.dxf"
    doc.saveas(path)
    monkeypatch.setenv("CADPEEK_WORKING_SET_MB", "184")
    result = cli("measure", path)
    assert not result["degraded"], result["degraded_reasons"]
    assert not result["loops_incomplete"]
    assert result["total_net_area"] == 116
    assert result["total_linear_length"] == 450078
    assert result["excluded_nonplot_layers"][0]["entities"] == 1
    layers = {r["layer"].lower(): r["closed_area"] for r in result["by_layer"]}
    assert layers["frame"] == 100 and layers["divider"] == 0 and layers["0"] == 16
    loops = cli("measure", path, "--loops")
    assert sorted(r["area"] for r in loops["loops"]) == [16, 50, 50]
    assert cli("audit", path)["open_segments_processed"] == 90005
