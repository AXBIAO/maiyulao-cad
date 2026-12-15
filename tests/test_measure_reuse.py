"""Exercise native measurement dispatch, persistent cache and snapshot invalidation."""
import json
import os
import subprocess

import pytest

from common import cad_bin

ezdxf = pytest.importorskip("ezdxf")


def draw(path, width, child=None):
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (width, 0), (width, 10), (0, 10)], close=True)
    model.add_line((100, 100), (125, 100), dxfattribs={"layer": "B"})
    block = doc.blocks.new("Desk")
    block.add_circle((0, 0), 2)
    for x in (50, 70):
        model.add_blockref("Desk", (x, 20))
    if child:
        doc.add_xref_def(filename=child.name, name="LINK")
        model.add_blockref("LINK", (200, 100))
    doc.saveas(path)


def measure(path, *args, **env):
    return subprocess.check_output(
        [cad_bin(), "measure", path, "--layout", "Model", "--json", *args],
        env={**os.environ, **env}, timeout=30,
    )


@pytest.mark.parametrize("scope", [(), ("--layer", "B"), ("--bbox", "0,0,65,105", "--scale", "2")])
def test_projections_match_full_without_solving_faces(tmp_path, scope):
    path = tmp_path / "model.dxf"
    draw(path, 14)
    full = json.loads(measure(path, *scope))
    trace = tmp_path / "trace"
    env = {"CADPEEK_TRACE_JSONL": str(trace)}
    bom = json.loads(measure(path, "--only", "blocks", *scope, **env))
    lengths = json.loads(measure(path, "--only", "lengths", *scope, **env))
    assert bom["by_block"] == full["by_block"]
    assert bom["total_inserts"] == full["total_inserts"]
    assert lengths["total_linear_length"] == full["total_linear_length"]
    assert lengths["by_layer"] == [
        {k: v for k, v in row.items() if k not in ("closed_area", "area_certainty")}
        for row in full["by_layer"]
    ]
    assert "total_net_area" not in lengths and "total_net_area" not in bom
    assert "area.loops_summary" not in trace.read_text()


def test_reuse_and_edit_on_one_mcp_connection(tmp_path):
    path = tmp_path / "model.dxf"
    trace = tmp_path / "trace"
    draw(path, 12)
    with subprocess.Popen(
        [cad_bin(), "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        env={**os.environ, "CADPEEK_TRACE_JSONL": str(trace)},
    ) as proc:
        def call(i, **args):
            request = {"jsonrpc": "2.0", "id": i, "method": "tools/call",
                       "params": {"name": "cad_measure", "arguments": {
                           "file": str(path), "layout": "Model", **args}}}
            proc.stdin.write(json.dumps(request).encode() + b"\n")
            proc.stdin.flush()
            response = json.loads(proc.stdout.readline())["result"]
            assert not response.get("isError"), response
            return response.get("structuredContent") or json.loads(response["content"][0]["text"])

        first = call(1)
        assert call(2) == first
        assert call(3, loops=True, limit=1)["total_net_area"] == first["total_net_area"]
        assert call(4, scale=2)["total_net_area"] == pytest.approx(first["total_net_area"] * 4)
        assert call(5, only="blocks")["by_block"] == first["by_block"]
        assert call(6, only="lengths")["total_linear_length"] == first["total_linear_length"]
        assert trace.read_text().count("area.loops_summary") == 1
        draw(path, 15)
        assert call(7)["total_net_area"] == pytest.approx(first["total_net_area"] + 30)
        assert trace.read_text().count("area.loops_summary") == 2
        proc.stdin.close()
        proc.wait(timeout=5)


@pytest.mark.parametrize("args", [(), ("--loops", "--limit", "1")])
def test_disk_replays_bytes_and_invalidates_host_xref_and_corruption(tmp_path, args):
    child = tmp_path / "child.dxf"
    host = tmp_path / "host.dxf"
    draw(child, 6)
    draw(host, 10, child)
    cache = tmp_path / "cache"
    trace = tmp_path / "trace"
    env = {"CADPEEK_MEASURE_CACHE_DIR": str(cache), "CADPEEK_TRACE_JSONL": str(trace)}

    def run(*more):
        trace.write_text("")
        data = measure(host, *args, *more, **env)
        return data, any(row["node"] == "measure.disk" and row["data"]["hit"]
                         for row in map(json.loads, trace.read_text().splitlines()))

    raw, hit = run()
    assert not hit
    assert run() == (raw, True)
    slot, = cache.rglob("*.cache")
    slot.write_bytes(b"bad slot")
    assert run() == (raw, False)
    assert run() == (raw, True)
    scaled, hit = run("--scale", "2")
    net = json.loads(raw)["total_net_area"]
    assert not hit and json.loads(scaled)["total_net_area"] == pytest.approx(net * 4)
    draw(child, 7)
    changed, hit = run()
    assert not hit and json.loads(changed)["total_net_area"] == pytest.approx(net + 10)
    draw(host, 14, child)
    changed, hit = run()
    assert not hit and json.loads(changed)["total_net_area"] == pytest.approx(net + 50)
    child.unlink()
    for _ in range(2):
        degraded, hit = run()
        assert not hit and json.loads(degraded)["degraded"]


def test_cache_does_not_skip_exports(tmp_path):
    host = tmp_path / "host.dxf"
    draw(host, 12)
    env = {"CADPEEK_MEASURE_CACHE_DIR": str(tmp_path / "cache")}
    out = tmp_path / "csv"
    for _ in range(2):
        measure(host, "--csv-dir", str(out), **env)
        assert (out / "blocks.csv").read_bytes()
        (out / "blocks.csv").unlink()
