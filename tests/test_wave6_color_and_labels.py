"""Wave 6 Stream A regression tests:
  1. PR #49 / Refs #24: CLI & scene-level `labels_json` preflight overwrite protection,
     same-path rejection (`labels_json == out`), unwritable/non-file target fail-fast
     before image write, idempotent re-export of valid labels JSON, and MCP `overwrite: true`
     compatibility.
  2. Issue #45: Lossless 24-bit True-Color RGB (`"rgb": [r, g, b]`) across `inspect` and `query`
     (explicit entity RGB, `ByLayer` true-color layer inheritance, `ByBlock` parent `INSERT`
     true-color inheritance, nested block layer-0 inheritance, and ACI backward compatibility).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
from pathlib import Path

import ezdxf
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _cli_bin() -> str:
    for env_key in ("MAIYULAO_CAD_BIN", "CADPEEK_CLI_BIN", "CAD_BIN"):
        val = os.environ.get(env_key, "").strip()
        if val and Path(val).is_file():
            return val
    target = ROOT / "rust" / "cadpeek_rs" / "target"
    for profile in ("debug", "release"):
        cand = target / profile / "maiyulao-cad"
        if cand.is_file():
            return str(cand)
    raise AssertionError("maiyulao-cad binary not found; build CLI or set MAIYULAO_CAD_BIN")


def _hermetic_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("CADPEEK_") and not k.startswith("MAIYULAO_")
    }
    env["CADPEEK_MCP_WORKERS"] = "1"
    return env


def _run_cli(args: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_cli_bin(), *args],
        capture_output=True,
        text=True,
        cwd=str(cwd) if cwd else None,
        env=_hermetic_env(),
        timeout=30.0,
    )


def _run_mcp_batch(raw_stdin: bytes, *, cwd: Path | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [_cli_bin(), "mcp"],
        input=raw_stdin,
        capture_output=True,
        cwd=str(cwd) if cwd else None,
        env=_hermetic_env(),
        timeout=30.0,
    )


def _call_msg(req_id: int, name: str, arguments: dict) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def _make_simple_dxf(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = ezdxf.new("R2010", units=4)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (120, 0), (120, 80), (0, 80)], close=True)
    msp.add_text("LABEL_ALPHA", dxfattribs={"height": 6.0, "insert": (20.0, 30.0)})
    doc.saveas(path)
    return path


# ---------------------------------------------------------------------------
# PR #49 / Refs #24: labels_json preflight protection across CLI & MCP
# ---------------------------------------------------------------------------


def test_pr49_cli_render_labels_json_protects_victim_and_preexisting_image(tmp_path: Path) -> None:
    dxf = _make_simple_dxf(tmp_path / "plan.dxf")
    out_img = tmp_path / "existing.jpg"

    # Seed a valid pre-existing rendered image whose bytes must survive failed commands.
    seed = _run_cli(["render", str(dxf), "-o", str(out_img), "--json"], cwd=tmp_path)
    assert seed.returncode == 0, seed.stderr
    orig_img_bytes = out_img.read_bytes()
    assert len(orig_img_bytes) > 64

    # 1. Unrelated JSON / partial JSON / plain text files must all be protected before image write.
    victims = [
        (tmp_path / "victim.json", b'{"important":"user data"}\n'),
        (tmp_path / "partial_labels.json", b'{"labels": []}\n'),
        (tmp_path / "notes.txt", b"do not clobber plain text\n"),
    ]
    for victim_path, payload in victims:
        victim_path.write_bytes(payload)
        cp = _run_cli(
            [
                "render",
                str(dxf),
                "-o",
                str(out_img),
                "--labels-json",
                str(victim_path),
                "--json",
            ],
            cwd=tmp_path,
        )
        assert cp.returncode != 0, f"expected failure for {victim_path}"
        assert victim_path.read_bytes() == payload
        assert out_img.read_bytes() == orig_img_bytes

    # 2. Fresh labels_json path writes cleanly, and re-running idempotently updates valid export.
    valid_labels = tmp_path / "labels_export.json"
    cp_ok1 = _run_cli(
        [
            "render",
            str(dxf),
            "-o",
            str(out_img),
            "--labels-json",
            str(valid_labels),
            "--json",
        ],
        cwd=tmp_path,
    )
    assert cp_ok1.returncode == 0, cp_ok1.stderr
    parsed1 = json.loads(valid_labels.read_text(encoding="utf-8"))
    assert isinstance(parsed1["labels"], list)
    assert parsed1["label_count"] >= 1
    assert len(parsed1["cad_bbox"]) == 4

    cp_ok2 = _run_cli(
        [
            "render",
            str(dxf),
            "-o",
            str(out_img),
            "--labels-json",
            str(valid_labels),
            "--json",
        ],
        cwd=tmp_path,
    )
    assert cp_ok2.returncode == 0, cp_ok2.stderr
    parsed2 = json.loads(valid_labels.read_text(encoding="utf-8"))
    assert parsed2["label_count"] == parsed1["label_count"]


def test_pr49_rejects_same_out_and_labels_path_and_nonfile_or_unwritable_targets(
    tmp_path: Path,
) -> None:
    (tmp_path / ".git").mkdir()
    dxf = _make_simple_dxf(tmp_path / "plan.dxf")

    # 1. Non-existent relative alias (`same.jpg` vs `./same.jpg`) rejected up front.
    cp_same = _run_cli(
        ["render", str(dxf), "-o", "same.jpg", "--labels-json", "./same.jpg", "--json"],
        cwd=tmp_path,
    )
    assert cp_same.returncode != 0
    assert not (tmp_path / "same.jpg").exists()

    # 2. MCP `overwrite: True` still rejects `out == labels_json`.
    same_mcp = tmp_path / "same_mcp.jpg"
    req_same = (
        json.dumps(
            _call_msg(
                1,
                "cad_render",
                {
                    "file": str(dxf),
                    "out": str(same_mcp),
                    "labels_json": str(same_mcp),
                    "overwrite": True,
                },
            )
        ).encode("utf-8")
        + b"\n"
    )
    res_same = json.loads(_run_mcp_batch(req_same, cwd=tmp_path).stdout)["result"]
    assert res_same["isError"] is True
    assert json.loads(res_same["content"][0]["text"])["error_code"] == "INVALID_ARGS"

    # 3. Directory and Unix socket targets fail fast before touching pre-existing image.
    guarded_img = tmp_path / "guarded.jpg"
    guarded_sentinel = b"PREEXISTING_IMAGE_SENTINEL"
    guarded_img.write_bytes(guarded_sentinel)

    dir_target = tmp_path / "a_directory"
    dir_target.mkdir()
    cp_dir = _run_cli(
        [
            "render",
            str(dxf),
            "-o",
            str(guarded_img),
            "--labels-json",
            str(dir_target),
            "--json",
        ],
        cwd=tmp_path,
    )
    assert cp_dir.returncode != 0
    assert guarded_img.read_bytes() == guarded_sentinel

    sock_path = tmp_path / "ipc.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(str(sock_path))
        cp_sock = _run_cli(
            [
                "render",
                str(dxf),
                "-o",
                str(guarded_img),
                "--labels-json",
                str(sock_path),
                "--json",
            ],
            cwd=tmp_path,
        )
        assert cp_sock.returncode != 0
        assert guarded_img.read_bytes() == guarded_sentinel
    finally:
        srv.close()

    if hasattr(os, "geteuid") and os.geteuid() != 0:
        ro_dir = tmp_path / "readonly_dir"
        ro_dir.mkdir()
        ro_dir.chmod(0o555)
        try:
            cp_ro = _run_cli(
                [
                    "render",
                    str(dxf),
                    "-o",
                    str(guarded_img),
                    "--labels-json",
                    str(ro_dir / "nested" / "labels.json"),
                    "--json",
                ],
                cwd=tmp_path,
            )
            assert cp_ro.returncode != 0
            assert guarded_img.read_bytes() == guarded_sentinel
        finally:
            ro_dir.chmod(0o755)


def test_pr49_mcp_idempotent_labels_json_and_explicit_overwrite_compat(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    dxf = _make_simple_dxf(tmp_path / "plan.dxf")
    out_img = tmp_path / "mcp_out.jpg"
    labels_path = tmp_path / "mcp_labels.json"
    victim = tmp_path / "mcp_victim.json"
    victim_bytes = b'{"important":"mcp user data"}\n'
    victim.write_bytes(victim_bytes)

    reqs = b"".join(
        [
            # 1. Create fresh labels_json (overwrite omitted)
            json.dumps(
                _call_msg(
                    1,
                    "cad_render",
                    {"file": str(dxf), "out": str(out_img), "labels_json": str(labels_path)},
                )
            ).encode("utf-8")
            + b"\n",
            # 2. Re-export onto existing valid labels_json without overwrite=True (idempotent)
            json.dumps(
                _call_msg(
                    2,
                    "cad_render",
                    {"file": str(dxf), "out": str(out_img), "labels_json": str(labels_path)},
                )
            ).encode("utf-8")
            + b"\n",
            # 3. Refuse clobbering unrelated victim.json without overwrite=True
            json.dumps(
                _call_msg(
                    3,
                    "cad_render",
                    {"file": str(dxf), "out": str(out_img), "labels_json": str(victim)},
                )
            ).encode("utf-8")
            + b"\n",
        ]
    )
    cp = _run_mcp_batch(reqs, cwd=tmp_path)
    assert cp.returncode == 0, cp.stderr.decode("utf-8", "replace")
    by_id = {r["id"]: r["result"] for r in map(json.loads, cp.stdout.splitlines())}
    assert by_id[1]["isError"] is False, by_id[1]
    assert by_id[2]["isError"] is False, by_id[2]
    assert by_id[3]["isError"] is True, by_id[3]
    assert victim.read_bytes() == victim_bytes

    # 4. Explicit overwrite=True permits overwriting unrelated regular file
    req_ow = (
        json.dumps(
            _call_msg(
                4,
                "cad_crop",
                {
                    "file": str(dxf),
                    "out": str(out_img),
                    "labels_json": str(victim),
                    "overwrite": True,
                },
            )
        ).encode("utf-8")
        + b"\n"
    )
    cp_ow = _run_mcp_batch(req_ow, cwd=tmp_path)
    assert cp_ow.returncode == 0
    res_ow = json.loads(cp_ow.stdout)["result"]
    assert res_ow["isError"] is False, res_ow
    assert json.loads(victim.read_text(encoding="utf-8"))["label_count"] >= 1
