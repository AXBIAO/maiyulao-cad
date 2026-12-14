"""Safe subprocess runner for eval harnesses.

- own process group (start_new_session) -> timeout kills the whole tree (no orphans)
- RLIMIT_AS memory cap -> a decompression bomb dies with ENOMEM instead of eating swap
- Linux: GNU time reports per-child maximum RSS, including short-lived commands
"""
import os
import resource
import signal
import subprocess
import time
import sys
import tempfile
from pathlib import Path

DEFAULT_MEM_MB = int(os.environ.get("EVAL_MEM_MB", "4096"))


def _limits(mem_mb):
    def fn():
        b = mem_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (b, b))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    return fn


def safe_run(argv, timeout=60, mem_mb=DEFAULT_MEM_MB, env=None, input_text=None):
    """Returns dict(rc, sec, rss_mb, out, err, killed)."""
    t0 = time.monotonic()
    killed = None
    rss = None
    with tempfile.TemporaryDirectory(prefix="cad-eval-") as tmp:
        report = Path(tmp) / "peak"
        options = {}
        if sys.platform == "linux":
            argv = ["prlimit", f"--as={mem_mb * 1024 * 1024}", "--core=0", "--", *argv]
            if Path("/usr/bin/time").is_file():
                argv = ["/usr/bin/time", "-q", "-o", str(report), "-f", "%M", "--", *argv]
        else:
            options["preexec_fn"] = _limits(mem_mb)
        p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                             text=True, start_new_session=True, env=env, **options)
        try:
            out, err = p.communicate(input=input_text, timeout=timeout)
        except subprocess.TimeoutExpired:
            killed = "TIMEOUT"
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            out, err = p.communicate()
        timed = report.is_file()
        if timed:
            kb = report.read_text().strip()
            if kb.isdecimal() and int(kb) > 0:
                rss = (int(kb) + 1023) // 1024
    rc = "TIMEOUT" if killed else p.returncode
    if timed and isinstance(rc, int) and rc > 128 and (rc - 128) in signal.valid_signals():
        rc = 128 - rc
    if rc == -signal.SIGKILL and not killed:
        rc = "SIGKILL"
    elif isinstance(rc, int) and rc < 0:
        rc = f"SIG{-rc}"
    return {"rc": rc, "sec": round(time.monotonic() - t0, 2), "out": out or "", "err": (err or "")[-400:],
            "rss_mb": rss}
