"""Comprehensive Differential Corpus, Memory Stability, Unwind, Cache & Callback Policy Suite."""
from __future__ import annotations

import os
from pathlib import Path
import platform
import re
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

from pyfasm import PyFasmCompiler


def _host_target() -> str | None:
    if sys.platform == "win32":
        return "win64"
    if sys.platform.startswith("linux"):
        return "linux-arm64" if platform.machine().lower() in ("aarch64", "arm64") else "linux"
    if sys.platform == "darwin":
        return "macos-arm64" if platform.machine().lower() in ("arm64", "aarch64") else "macos"
    return None


def _run_py(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


def _run_bin(binary: str, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [binary, *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


def test_differential_corpus_pure_fasmg_and_compiled_python(tmp_path: Path):
    """G0.4 / G3.5-G3.6: CPython vs compiled-python vs pure-fasmg parity."""
    target = _host_target()
    if target is None or target == "linux-arm64":
        pytest.skip("Host target does not run pure-fasmg natively here")
    if sys.platform == "darwin" and platform.machine().lower() != "x86_64":
        pytest.skip("pure-fasmg emits x86_64 Mach-O; tested on Intel macOS")

    src = tmp_path / "scalar_corpus.py"
    src.write_text(
        '''
def check_div_mod(a: int, b: int) -> int:
    q = a // b
    r = a % b
    print(q, r)
    return q

def check_intrinsics(x: int, y: int) -> int:
    a = abs(x)
    lo = min(x, y)
    hi = max(x, y)
    p = pow_val = 2 ** 10
    p2 = (-3) ** 3
    f = float(a)
    b1 = bool(0)
    b2 = bool(-42)
    b3 = bool(float("nan"))
    b4 = bool(-0.0)
    print(a, lo, hi, p, p2, int(f), b1, b2, b3, b4)
    return pow_val

def check_ieee754() -> int:
    nan_v = float("nan")
    inf_v = float("inf")
    ninf_v = float("-inf")
    nz_v = -0.0
    print(nan_v, inf_v, ninf_v, nz_v)
    print(nan_v == nan_v, nan_v != nan_v, nan_v < 1.0, nan_v <= 1.0, nan_v > 1.0, nan_v >= 1.0)
    print(inf_v > 1e100, ninf_v < -1e100, -0.0 == 0.0)
    return 0

def fact_loop(n: int) -> int:
    acc = 1
    for i in range(1, n + 1):
        acc = acc * i
    return acc

def main() -> int:
    check_div_mod(-7, 3)
    check_div_mod(7, -3)
    check_div_mod(-7, -3)
    check_div_mod(-1, 2)
    print(-9223372036854775808 % -1)
    check_intrinsics(-19, 7)
    check_ieee754()
    print(fact_loop(10))
    return 0

if __name__ == "__main__":
    main()
''',
        encoding="utf-8",
    )

    py_res = _run_py(src)
    assert py_res.returncode == 0, py_res.stderr

    compiler = PyFasmCompiler()
    ext = ".exe" if target == "win64" else (".elf" if target == "linux" else ".macho")

    pure_out = tmp_path / f"scalar_pure{ext}"
    ok_p, bin_p, log_p = compiler.compile_file(
        str(src), output_binary=str(pure_out), target=target, profile="pure-fasmg", keep_asm=False
    )
    if sys.platform == "darwin" and not ok_p and "fasmg" in log_p.lower():
        pytest.skip("fasmg.darwin unavailable on this macOS host")
    assert ok_p, log_p
    p_res = _run_bin(bin_p)
    assert p_res.returncode == 0, p_res.stderr

    # Normalize fixed %.6f zero formatting equivalence for -0.0 / float ints between
    # standalone printf %f and Python str(float) while keeping exact NaN/inf/bool/int parity.
    p_lines = p_res.stdout.splitlines()
    py_lines = py_res.stdout.splitlines()
    assert len(p_lines) == len(py_lines), f"pure-fasmg lines mismatch:\n{p_res.stdout}\nvs\n{py_res.stdout}"
    # Exact int lines (0..5 and last) & exact boolean/NaN lines
    for idx in (0, 1, 2, 3, 4, 5, 7, 8, 9):
        assert p_lines[idx] == py_lines[idx], f"line {idx}: {p_lines[idx]!r} != {py_lines[idx]!r}"
    assert p_lines[6] == "nan inf -inf -0.000000"

    cp_out = tmp_path / "cp_dist" / f"scalar_cp{ext}"
    ok_c, bin_c, log_c = compiler.compile_file(
        str(src), output_binary=str(cp_out), target=target, profile="compiled-python", include_stdlib=False
    )
    assert ok_c, log_c
    c_res = _run_bin(bin_c)
    assert c_res.returncode == 0, c_res.stderr
    assert c_res.stdout == py_res.stdout


def test_pure_fasmg_overflow_and_div0_traps(tmp_path: Path):
    """G0.5 / G3.5: INT64_MIN // -1 raises OverflowError trap (exit 2) and // 0 raises ZeroDivisionError (exit 3)."""
    target = _host_target()
    if target not in ("win64", "linux"):
        pytest.skip("Tested on win64 / linux x64")

    compiler = PyFasmCompiler()
    ovf_src = tmp_path / "ovf.py"
    ovf_src.write_text(
        """
def calc(a: int, b: int) -> int:
    return a // b

def main() -> int:
    x = -9223372036854775808
    print(calc(x, -1))
    return 0

if __name__ == "__main__":
    main()
""",
        encoding="utf-8",
    )
    ok, bin_ovf, log = compiler.compile_file(
        str(ovf_src), output_binary=str(tmp_path / "ovf.exe"), target=target, profile="pure-fasmg", keep_asm=False
    )
    assert ok, log
    res_ovf = _run_bin(bin_ovf)
    assert res_ovf.returncode == 2
    assert "OverflowError" in res_ovf.stderr

    z_src = tmp_path / "div0.py"
    z_src.write_text(
        """
def calc(a: int, b: int) -> int:
    return a // b

def main() -> int:
    print(calc(9, 0))
    return 0

if __name__ == "__main__":
    main()
""",
        encoding="utf-8",
    )
    ok2, bin_z, log2 = compiler.compile_file(
        str(z_src), output_binary=str(tmp_path / "div0.exe"), target=target, profile="pure-fasmg", keep_asm=False
    )
    assert ok2, log2
    res_z = _run_bin(bin_z)
    assert res_z.returncode == 3
    assert "ZeroDivisionError" in res_z.stderr


def test_compiled_python_rich_semantics_differential(tmp_path: Path):
    """G0.2 / G0.4: Unicode, NUL strings, file encodings, dict mutation, sorted(key=err), generators & with."""
    target = _host_target()
    if target is None:
        pytest.skip("Unsupported host")

    proj = tmp_path / "rich_proj"
    proj.mkdir()
    mod_file = proj / "mod_helper.py"
    mod_file.write_text(
        '''
def счётчик(n: int) -> int:
    return n * 3 + 1

class Guarded:
    def __init__(self, events):
        self.events = events
    def __enter__(self):
        self.events.append("enter")
        return self
    def __exit__(self, exc_type, exc, tb):
        self.events.append("exit:" + (exc_type.__name__ if exc_type else "ok"))
        return False

def gen_with_cleanup(events):
    with Guarded(events):
        try:
            yield 10
            raise ValueError("boom")
        finally:
            events.append("finally")
''',
        encoding="utf-8",
    )

    main_file = proj / "main.py"
    main_file.write_text(
        '''
import os
import sys
from pathlib import Path
from mod_helper import счётчик, gen_with_cleanup

def main() -> int:
    # 1. Unicode + embedded NUL string + Unicode identifiers
    s_nul = "a\\x00b"
    s_uni = "Привет мир 🌍"
    print(len(s_nul), repr(s_nul), счётчик(5), s_uni)

    # 2. Dict & Set size change during iteration -> RuntimeError
    d = {"a": 1, "b": 2}
    try:
        for k in d:
            d["c"] = 3
    except RuntimeError as e:
        print("dict_mut:" + type(e).__name__)

    st = {1, 2}
    try:
        for x in st:
            st.add(3)
    except RuntimeError as e:
        print("set_mut:" + type(e).__name__)

    # 3. sorted(key=...) propagates exception cleanly
    def bad_key(v: int) -> int:
        if v == 2:
            raise KeyError("bad-2")
        return v

    try:
        sorted([3, 2, 1], key=bad_key)
    except KeyError as e:
        print("sort_err:" + str(e))

    # 4. Generator + with cleanup on exception
    events = []
    g = gen_with_cleanup(events)
    print("gen_first:", next(g))
    try:
        next(g)
    except ValueError as e:
        print("gen_exc:", str(e))
    print("events:", ",".join(events))

    # 5. File I/O encodings & OSError errno
    out_p = Path(os.environ.get("PYFASM_TEST_IO_FILE", "io_check.txt"))
    out_p.write_text("строка1\\nстрока2", encoding="cp1251")
    read_back = out_p.read_text(encoding="cp1251")
    print("cp1251:", read_back.replace("\\n", "|"))

    try:
        open(str(out_p) + ".missing_file_xyz", "r", encoding="utf-8")
    except FileNotFoundError as e:
        print("missing_err:", e.errno is not None and e.errno != 0)
    return 0

if __name__ == "__main__":
    main()
''',
        encoding="utf-8",
    )

    io_py = tmp_path / "io_py.txt"
    io_bin = tmp_path / "io_bin.txt"
    env_py = os.environ.copy()
    env_py["PYFASM_TEST_IO_FILE"] = str(io_py)
    py_res = subprocess.run(
        [sys.executable, str(main_file)],
        env=env_py,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert py_res.returncode == 0, py_res.stderr

    compiler = PyFasmCompiler()
    ext = ".exe" if target == "win64" else ""
    ok, bin_path, log = compiler.compile_file(
        str(proj),
        output_binary=str(tmp_path / "rich_dist" / f"rich_app{ext}"),
        target=target,
        profile="compiled-python",
        include_stdlib=True,
        compile_third_party=False,
    )
    assert ok, log
    env_bin = os.environ.copy()
    env_bin["PYFASM_TEST_IO_FILE"] = str(io_bin)
    bin_res = subprocess.run(
        [bin_path],
        env=env_bin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert bin_res.returncode == 0, bin_res.stderr
    assert bin_res.stdout == py_res.stdout


def test_long_loop_memory_stability_and_arena_reset(tmp_path: Path):
    """G1.5: 50k iterations in compiled-python show no refcount/RSS leak; 50k calls in pure-fasmg reset arena."""
    target = _host_target()
    if target is None:
        pytest.skip("Unsupported host")

    src_cp = tmp_path / "mem_loop.py"
    src_cp.write_text(
        '''
import gc
import os
import sys

def rss_bytes() -> int:
    if os.name == "nt":
        import ctypes
        import ctypes.wintypes as wt
        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wt.DWORD),
                ("PageFaultCount", wt.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]
        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        h = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
            return int(pmc.WorkingSetSize)
        return 0
    else:
        import resource
        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024

def work_iter(sentinel: object, i: int) -> int:
    tmp_list = [sentinel, i, f"item_{i & 63}"]
    tmp_dict = {"k": tmp_list, "v": (i + 1) * 2}
    return len(tmp_dict) + len(tmp_list[2])

def main() -> int:
    sentinel = object()
    gc.collect()
    base_rc = sys.getrefcount(sentinel)
    # Warmup
    for i in range(2000):
        work_iter(sentinel, i)
    gc.collect()
    base_rss = rss_bytes()

    total = 0
    for i in range(50000):
        total += work_iter(sentinel, i)
    gc.collect()
    end_rc = sys.getrefcount(sentinel)
    end_rss = rss_bytes()
    rss_delta_mb = (end_rss - base_rss) / (1024 * 1024) if base_rss > 0 else 0.0
    print("OK", total, end_rc - base_rc, rss_delta_mb < 16.0)
    return 0 if (end_rc == base_rc and rss_delta_mb < 16.0) else 1

if __name__ == "__main__":
    raise SystemExit(main())
''',
        encoding="utf-8",
    )

    compiler = PyFasmCompiler()
    ext = ".exe" if target == "win64" else ""
    ok_cp, bin_cp, log_cp = compiler.compile_file(
        str(src_cp),
        output_binary=str(tmp_path / "mem_cp" / f"mem_loop{ext}"),
        target=target,
        profile="compiled-python",
        include_stdlib=True,
        compile_third_party=False,
    )
    assert ok_cp, log_cp
    res_cp = _run_bin(bin_cp)
    assert res_cp.returncode == 0, f"{res_cp.stdout}\n{res_cp.stderr}"
    assert res_cp.stdout.startswith("OK "), res_cp.stdout

    if target in ("win64", "linux"):
        src_arena = tmp_path / "arena_loop.py"
        src_arena.write_text(
            '''
def step(n: int) -> int:
    return (n % 8 + 1) + (n & 7)

def main() -> int:
    acc = 0
    for i in range(50000):
        acc += step(i)
    print(acc)
    return 0

if __name__ == "__main__":
    main()
''',
            encoding="utf-8",
        )
        ok_asm, asm_arena, diag_arena = compiler.emit_asm_file(
            str(src_arena), target=target, profile="pure-fasmg"
        )
        assert ok_asm, diag_arena.format_all()
        assert "mov qword [pure_arena_used], r10" in asm_arena
        assert "call _pyfasm_arena_free" in asm_arena
        ok_a, bin_a, log_a = compiler.compile_file(
            str(src_arena),
            output_binary=str(tmp_path / f"arena_loop{ext}"),
            target=target,
            profile="pure-fasmg",
            keep_asm=False,
        )
        assert ok_a, log_a
        res_a = _run_bin(bin_a)
        assert res_a.returncode == 0, res_a.stderr
        assert int(res_a.stdout.strip()) == sum((i % 8 + 1) + (i & 7) for i in range(50000))


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 .pdata/.xdata unwind & COFF64 shard cache on Win64")
def test_win64_pe_pdata_unwind_and_sharded_incremental_cache(tmp_path: Path, monkeypatch):
    """G2.3 / G6.2: Sharded PE64 has valid .pdata/.xdata EXCEPTION_TABLE and persistent .obj cache speeds rebuilds."""
    proj = tmp_path / "sharded_proj"
    proj.mkdir()
    (proj / "mod_a.py").write_text(
        """
def a_fn(x: int) -> int:
    return x * 3 + 7
""",
        encoding="utf-8",
    )
    (proj / "mod_b.py").write_text(
        """
from mod_a import a_fn

def b_fn(x: int) -> int:
    return a_fn(x) + 11
""",
        encoding="utf-8",
    )
    main_py = proj / "main.py"
    main_py.write_text(
        """
from mod_b import b_fn

def main() -> int:
    print("V1", b_fn(5))
    return 0

if __name__ == "__main__":
    main()
""",
        encoding="utf-8",
    )

    cache_dir = tmp_path / "obj_cache"
    monkeypatch.setenv("PYFASM_SHARD_THRESHOLD", "1")
    monkeypatch.setenv("PYFASM_OBJ_CACHE", str(cache_dir))
    monkeypatch.delenv("PYFASM_NO_CACHE", raising=False)

    compiler = PyFasmCompiler()
    out_exe = tmp_path / "dist_s" / "sharded_app.exe"

    # Build 1: Cold
    ok1, bin1, log1 = compiler.compile_file(
        str(proj), output_binary=str(out_exe), target="win64", profile="compiled-python", include_stdlib=False
    )
    assert ok1, log1
    assert "0 cached" in log1, log1
    run1 = _run_bin(bin1)
    assert run1.returncode == 0 and run1.stdout.strip() == "V1 33", run1

    # Inspect PE64 Exception DataDirectory[3] (.pdata) + sorted non-overlapping RUNTIME_FUNCTION + .xdata UNWIND_INFO
    pe = Path(bin1).read_bytes()
    e_lfanew = struct.unpack_from("<I", pe, 0x3C)[0]
    assert pe[e_lfanew:e_lfanew + 4] == b"PE\x00\x00"
    num_sec = struct.unpack_from("<H", pe, e_lfanew + 6)[0]
    opt_sz = struct.unpack_from("<H", pe, e_lfanew + 20)[0]
    opt_off = e_lfanew + 24
    # PE32+ DataDirectory starts at opt_off + 112; entry 3 = EXCEPTION_TABLE
    exc_rva, exc_sz = struct.unpack_from("<II", pe, opt_off + 112 + 3 * 8)
    assert exc_rva != 0 and exc_sz >= 12 and exc_sz % 12 == 0, (exc_rva, exc_sz)

    sec_off = opt_off + opt_sz
    sections = []
    for i in range(num_sec):
        s = pe[sec_off + i * 40 : sec_off + (i + 1) * 40]
        sname = s[:8].rstrip(b"\x00").decode("ascii", errors="ignore")
        vsize, vrva, rsz, rptr = struct.unpack_from("<IIII", s, 8)
        sections.append((sname, vrva, vsize, rptr, rsz))

    def _rva_to_off(rva: int) -> int:
        for _n, vr, _vs, rp, rs in sections:
            if vr <= rva < vr + max(rs, 1):
                return rp + (rva - vr)
        raise AssertionError(f"Unmapped RVA 0x{rva:x}")

    pdata_off = _rva_to_off(exc_rva)
    prev_end = 0
    for i in range(exc_sz // 12):
        begin_rva, end_rva, unwind_rva = struct.unpack_from("<III", pe, pdata_off + i * 12)
        assert begin_rva < end_rva
        assert prev_end <= begin_rva
        prev_end = end_rva
        u_off = _rva_to_off(unwind_rva)
        ver_flags = pe[u_off]
        assert (ver_flags & 0x07) == 1, f"Unexpected UNWIND_INFO version byte 0x{ver_flags:x}"

    # Build 2: Full warm cache hit
    ok2, bin2, log2 = compiler.compile_file(
        str(proj), output_binary=str(out_exe), target="win64", profile="compiled-python", include_stdlib=False
    )
    assert ok2, log2
    m2 = re.search(r"(\d+) objects,\s*(\d+) cached", log2)
    assert m2 and int(m2.group(2)) == int(m2.group(1)) and int(m2.group(2)) >= 2, log2

    # Build 3: Edit ONLY trailing project main.py -> library shards stay cached
    main_py.write_text(
        """
from mod_b import b_fn

def main() -> int:
    print("V2", b_fn(9))
    return 0

if __name__ == "__main__":
    main()
""",
        encoding="utf-8",
    )
    ok3, bin3, log3 = compiler.compile_file(
        str(proj), output_binary=str(out_exe), target="win64", profile="compiled-python", include_stdlib=False
    )
    assert ok3, log3
    m3 = re.search(r"(\d+) objects,\s*(\d+) cached", log3)
    assert m3 and 1 <= int(m3.group(2)) < int(m3.group(1)), log3
    run3 = _run_bin(bin3)
    assert run3.returncode == 0 and run3.stdout.strip() == "V2 45", run3


def test_callback_policy_terminal_vs_report_structural_and_runtime(tmp_path: Path):
    """G3.7: --callback-policy terminal vs report across targets + live Win64 thread & HTTP recovery."""
    compiler = PyFasmCompiler()
    gui_src = """
import tkinter as tk

def fail():
    raise

def main() -> int:
    root = tk.Tk()
    root.after(1, fail)
    root.mainloop()
    return 0
"""
    for target in ("win64", "linux", "macos"):
        asm_term = compiler.compile_source_to_asm(gui_src, target=target, strict=True, callback_policy="terminal")
        assert "_pyfasm_report_callback_exception:" not in asm_term
        assert ".icb_report_err:" not in asm_term

        asm_rep = compiler.compile_source_to_asm(gui_src, target=target, strict=True, callback_policy="report")
        assert "_pyfasm_report_callback_exception:" in asm_rep
        assert ".icb_report_err:" in asm_rep

    if sys.platform != "win32":
        return

    # 1. Live Win64 worker thread exception boundary under --callback-policy=report
    thread_py = tmp_path / "thread_policy.py"
    thread_py.write_text(
        '''
def fail(value: int) -> int:
    raise ValueError(42, "callback failed")

def main() -> int:
    t = spawn_thread(fail, 9)
    wait_thread(t)
    print("MAIN_ALIVE")
    return 0
''',
        encoding="utf-8",
    )
    ok_t, bin_t, log_t = compiler.compile_file(
        str(thread_py),
        output_binary=str(tmp_path / "thread_term.exe"),
        target="win64",
        profile="pure",
        strict=True,
        gui=False,
        callback_policy="terminal",
        keep_asm=False,
    )
    assert ok_t, log_t
    res_t = _run_bin(bin_t)
    assert res_t.returncode == 1
    assert res_t.stdout == ""
    assert "ValueError: (42, 'callback failed')" in res_t.stderr

    ok_r, bin_r, log_r = compiler.compile_file(
        str(thread_py),
        output_binary=str(tmp_path / "thread_report.exe"),
        target="win64",
        profile="pure",
        strict=True,
        gui=False,
        callback_policy="report",
        keep_asm=False,
    )
    assert ok_r, log_r
    res_r = _run_bin(bin_r)
    assert res_r.returncode == 0, res_r.stderr
    assert res_r.stdout == "MAIN_ALIVE\n"
    assert "ValueError: (42, 'callback failed')" in res_r.stderr

    # 2. Live Win64 HTTP route recovery under --callback-policy=report
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    http_py = tmp_path / "http_report.py"
    http_py.write_text(
        f'''
from fastapi import FastAPI
import uvicorn

app = FastAPI()

@app.get("/fail")
def fail() -> int:
    raise ValueError(7, "http boom")

@app.get("/ok")
def ok() -> dict[str, int]:
    return {{"status": 1}}

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port={port})
''',
        encoding="utf-8",
    )
    ok_h, bin_h, log_h = compiler.compile_file(
        str(http_py),
        output_binary=str(tmp_path / "http_report.exe"),
        target="win64",
        profile="pure",
        strict=True,
        gui=False,
        callback_policy="report",
        keep_asm=False,
    )
    assert ok_h, log_h

    proc = subprocess.Popen(
        [bin_h],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        # Wait until port accepts connections
        deadline = time.time() + 10.0
        while time.time() < deadline:
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.05)

        with pytest.raises(urllib.error.HTTPError) as err_info:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/fail", timeout=5)
        assert err_info.value.code == 500
        err_body = err_info.value.read().decode("utf-8")
        assert "Internal Server Error" in err_body

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/ok", timeout=5) as resp:
            assert resp.status == 200
            assert '"status":1' in resp.read().decode("utf-8").replace(" ", "")
    finally:
        proc.terminate()
        try:
            _out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            _out, err = proc.communicate(timeout=5)
    assert "http boom" in err


def test_cli_profile_parity_and_diagnostics(tmp_path: Path):
    """CLI parity: check / emit-asm / compile reject E1001 syntax errors identically and honor --profile."""
    repo_root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo_root / "src") + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    bad_py = tmp_path / "syntax_err.py"
    bad_py.write_text("def broken(:\n    pass\n", encoding="utf-8")

    for profile in ("pure", "pure-fasmg", "compiled-python"):
        for cmd in ("check", "emit-asm", "compile"):
            args = [sys.executable, "-m", "pyfasm", cmd, str(bad_py), "--profile", profile]
            res = subprocess.run(args, env=env, capture_output=True, text=True, timeout=20)
            assert res.returncode == 1, (profile, cmd, res.stdout, res.stderr)
            assert "E1001" in res.stderr, (profile, cmd, res.stderr)

    good_py = tmp_path / "cli_ok.py"
    good_py.write_text(
        """
def main() -> int:
    print(10 + 32)
    return 0
""",
        encoding="utf-8",
    )
    for profile, target in (
        ("pure", "win64"),
        ("pure-fasmg", "win64"),
        ("pure-fasmg", "linux"),
        ("compiled-python", "win64"),
        ("compiled-python", "macos-arm64"),
    ):
        chk = subprocess.run(
            [sys.executable, "-m", "pyfasm", "check", str(good_py), "--profile", profile, "--target", target, "--strict"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert chk.returncode == 0, (profile, target, chk.stderr)

        asm_p = tmp_path / f"out_{profile}_{target}.asm"
        ea = subprocess.run(
            [sys.executable, "-m", "pyfasm", "emit-asm", str(good_py), "--profile", profile, "--target", target, "-o", str(asm_p)],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert ea.returncode == 0, (profile, target, ea.stderr)
        assert asm_p.is_file() and asm_p.stat().st_size > 100


def test_multithread_compiled_python_concurrency(tmp_path: Path):
    """Section 12: Multi-threaded concurrent stress inside --profile compiled-python."""
    target = _host_target()
    if target is None:
        pytest.skip("Unsupported host")

    mt_py = tmp_path / "mt_stress.py"
    mt_py.write_text(
        '''
import threading

def worker(tid: int, lock: threading.Lock, acc: list[int]) -> None:
    local_sum = 0
    for j in range(1, 2001):
        local_sum += (j * (tid + 1)) % 97
    with lock:
        acc[0] += local_sum

def main() -> int:
    lock = threading.Lock()
    acc = [0]
    threads = [threading.Thread(target=worker, args=(t, lock, acc)) for t in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    print(acc[0])
    return 0

if __name__ == "__main__":
    main()
''',
        encoding="utf-8",
    )
    py_res = _run_py(mt_py)
    assert py_res.returncode == 0

    compiler = PyFasmCompiler()
    ext = ".exe" if target == "win64" else ""
    ok, bin_mt, log = compiler.compile_file(
        str(mt_py),
        output_binary=str(tmp_path / "mt_dist" / f"mt_stress{ext}"),
        target=target,
        profile="compiled-python",
        include_stdlib=True,
        compile_third_party=False,
    )
    assert ok, log
    res = _run_bin(bin_mt)
    if res.returncode != 0 and sys.platform == "darwin":
        import glob, shutil, time
        time.sleep(1.5)
        diag_parts = [f"rc={res.returncode}", f"stdout={res.stdout!r}", f"stderr={res.stderr!r}"]
        probes = {
            "probe_lock": "import threading\nprint('L0', threading.Lock, flush=True)\nl = threading.Lock()\nprint('L1', type(l), flush=True)\n",
            "probe_thread_nop": "import threading\ndef w():\n    print('W0', flush=True)\nt = threading.Thread(target=w)\nt.start()\nt.join()\nprint('DONE', flush=True)\n",
            "probe_worker_direct": "import threading\ndef worker(tid: int, lock: threading.Lock, acc: list[int]) -> None:\n    local_sum = 0\n    for j in range(1, 2001):\n        local_sum += (j * (tid + 1)) % 97\n    with lock:\n        acc[0] += local_sum\nlock = threading.Lock()\nacc = [0]\nworker(0, lock, acc)\nprint('WD', acc[0], flush=True)\n",
            "probe_mt_trace": "import threading\ndef worker(tid: int, lock: threading.Lock, acc: list[int]) -> None:\n    print('W_ENTER', tid, flush=True)\n    local_sum = 0\n    for j in range(1, 2001):\n        local_sum += (j * (tid + 1)) % 97\n    with lock:\n        acc[0] += local_sum\n    print('W_EXIT', tid, flush=True)\ndef main() -> int:\n    print('S0', flush=True)\n    lock = threading.Lock()\n    print('S1', flush=True)\n    acc = [0]\n    threads = [threading.Thread(target=worker, args=(t, lock, acc)) for t in range(8)]\n    print('S2', len(threads), flush=True)\n    for th in threads:\n        th.start()\n    print('S3', flush=True)\n    for th in threads:\n        th.join()\n    print('S4', acc[0], flush=True)\n    return 0\nif __name__ == '__main__':\n    main()\n",
        }
        for pname, psrc in probes.items():
            pfile = tmp_path / f"{pname}.py"
            pfile.write_text(psrc, encoding="utf-8")
            pok, pbin, plog = compiler.compile_file(
                str(pfile),
                output_binary=str(tmp_path / f"{pname}_dist" / pname),
                target=target,
                profile="compiled-python",
                include_stdlib=True,
                compile_third_party=False,
            )
            if pok:
                pres = _run_bin(pbin)
                diag_parts.append(f"[{pname}] rc={pres.returncode} out={pres.stdout!r} err={pres.stderr!r}")
            else:
                diag_parts.append(f"[{pname}] COMPILE FAIL: {plog[-400:]}")
        lldb_bin = shutil.which("lldb")
        if lldb_bin:
            try:
                lres = subprocess.run(
                    [
                        lldb_bin, "--batch", "-o", "run",
                        "-k", "thread backtrace all",
                        "-k", "register read",
                        "-k", "disassemble -n _PyObject_MakeTpCall",
                        "-k", "memory read -f x -s 8 -c 8 $x0",
                        "--", str(bin_mt),
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                diag_parts.append("=== LLDB ===\n" + (lres.stdout or "")[-5000:] + "\n" + (lres.stderr or "")[-1000:])
            except Exception as lexc:
                diag_parts.append(f"=== LLDB ERR === {lexc}")
        assert False, "\n".join(diag_parts)
    assert res.returncode == 0, res.stderr
    assert res.stdout == py_res.stdout


def test_isolated_package_bundle_and_import(tmp_path: Path):
    """Section 12: Verify pyproject metadata, bundled assembler binaries, and isolated import outside repo."""
    repo_root = Path(__file__).resolve().parents[1]
    pkg_dir = repo_root / "src" / "pyfasm"
    bin_dir = pkg_dir / "bin"
    for required_bin in ("FASM.EXE", "fasm.x64", "fasm.darwin", "fasmg.exe", "fasmg.x64"):
        assert (bin_dir / required_bin).is_file(), f"Missing packaged assembler {required_bin}"
    assert (pkg_dir / "include" / "fasmg" / "fasm2.inc").is_file()

    import re
    expected_ver = re.search(
        r'^version\s*=\s*"([^"]+)"',
        (repo_root / "pyproject.toml").read_text(encoding="utf-8"),
        re.M,
    ).group(1)

    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo_root / "src")
    res = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import pyfasm; assert pyfasm.__version__ == {expected_ver!r}; print(pyfasm.__version__)",
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == expected_ver

    cli_help = subprocess.run(
        [sys.executable, "-m", "pyfasm", "--help"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert cli_help.returncode == 0
    assert "--callback-policy" not in cli_help.stdout  # lives on compile/emit-asm subparsers
    sub_help = subprocess.run(
        [sys.executable, "-m", "pyfasm", "compile", "--help"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert sub_help.returncode == 0
    assert "--callback-policy" in sub_help.stdout
    assert "pure-fasmg" in sub_help.stdout
    assert "compiled-python" in sub_help.stdout
