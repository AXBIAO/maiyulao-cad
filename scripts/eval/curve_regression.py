"""Linux CLI regression gate for coincident arcs and narrow projected faces."""
import json
import math
import os
from pathlib import Path
import sys
import tempfile

import ezdxf
from numpy.polynomial import Polynomial
from saferun import safe_run


def fixture(name):
    doc = ezdxf.new("R2010")
    m = doc.modelspace()
    if name == "overlap":
        for i in range(32):
            for lo, hi, z in [(0, 85, 0), (95, 170, 0), (5, 170, 8)]:
                m.add_arc((30*i, 0, z), 10, lo+300, hi+300)
        return doc, 0, 0.
    if name == "budget":
        for x in (0, 40):
            for dx in (0, 5):
                m.add_circle((x+dx, 0), 10)
        return doc, None, None
    angle = math.pi/4
    c, s = math.cos(angle), math.sin(angle)
    h = 4*math.tan(angle/4)/3
    m.add_arc((0, 0), 1, 0, 45)
    controls = [(1, 0, 0), (1, h, 1), (c+h*s, s-h*c, 2), (c, s, 3)]
    if name == "separated":
        m.add_open_spline([(x*1.00001, y*1.00001, z) for x, y, z in reversed(controls)], degree=3)
        return doc, 0, 0.
    m.add_open_spline(controls, degree=3)
    if name == "translated":
        for entity in m:
            entity.translate(10000, 10000, 0)
    # Cubic Bezier signed area via Green's theorem, minus the circular sector.
    t = Polynomial([0, 1])
    u = 1-t
    x = u**3 + 3*t*u**2 + 3*t**2*u*(c+h*s) + t**3*c
    y = 3*t*u**2*h + 3*t**2*u*(s-h*c) + t**3*s
    sector = (x*y.deriv() - y*x.deriv()).integ()(1)/2
    return doc, 2, sector-angle/2


def main(binary):
    with tempfile.TemporaryDirectory() as temp:
        for name in ("overlap", "spline", "translated", "separated", "budget"):
            doc, count, expected = fixture(name)
            path = Path(temp) / (name+".dxf")
            doc.saveas(path)
            env = dict(os.environ, RAYON_NUM_THREADS="1")
            if name == "budget":
                env["CADPEEK_OVERLAY_POINT_BUDGET"] = "10000"
            run = safe_run([binary, "measure", str(path), "--loops", "--json"],
                           timeout=15, mem_mb=2048, env=env)
            print(json.dumps(dict(case=name, seconds=run["sec"], peak_mib=run["rss_mb"],
                                  rc=run["rc"])), flush=True)
            if run["rc"] or run["rss_mb"] is None or run["rss_mb"] > 384:
                raise RuntimeError((name, run["err"]))
            data = json.loads(run["out"])
            if name == "budget":
                assert data["degraded"] and data["loops_incomplete"], data["degraded_reasons"]
                assert data["total_net_area"] is None
                assert any("conic_overlay_point_budget" in str(x) for x in data["degraded_reasons"])
            else:
                assert not data["degraded"] and not data["loops_incomplete"]
                assert data["total"] == count, (name, data["total"])
                assert math.isclose(data["total_net_area"], expected, rel_tol=1e-7, abs_tol=1e-13), (
                    name, data["total_net_area"], expected)


if __name__ == "__main__":
    main(sys.argv[1])
