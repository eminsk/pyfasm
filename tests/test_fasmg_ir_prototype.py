"""Tests for the Dual-ABI SSA IR (`ir.py`) and `fasmg` CPython C-ABI backend prototype."""
from __future__ import annotations

import os
from pathlib import Path
import struct
import subprocess
import sys

import pytest

from pyfasm import ir
from pyfasm.fasm_runner import FasmRunner
from pyfasm.fasmg_backend import FasmgPythonBackend, detect_python_dll_path


def test_ir_verifier_rejects_broken_cfg_and_type_mismatches():
    fn = ir.IRFunction(name="bad", py_name="bad", params=[], return_type=ir.IRType.INT64)
    blk = fn.add_block("entry")
    slot = fn.new_slot("x", ir.IRType.FLOAT64)
    blk.instructions.append(ir.ConstInt(dst=slot, value=1))  # wrong type
    blk.instructions.append(ir.Return(value=slot))
    mod = ir.IRModule(name="__main__", functions={"__init_module__": fn, "bad": fn}, init_func_name="__init_module__")
    with pytest.raises(ir.IRVerificationError):
        ir.verify_ir_module(mod)


def test_ir_verifier_rejects_missing_terminator():
    fn = ir.IRFunction(name="__init_module__", py_name="__init_module__", params=[], return_type=ir.IRType.VOID)
    blk = fn.add_block("entry")
    slot = fn.new_slot("i", ir.IRType.INT64)
    blk.instructions.append(ir.ConstInt(dst=slot, value=42))
    mod = ir.IRModule(name="__main__", functions={"__init_module__": fn}, init_func_name="__init_module__")
    with pytest.raises(ir.IRVerificationError, match="missing terminator"):
        ir.verify_ir_module(mod)


def test_lower_mixed_dual_abi_ir_structure():
    src = """
import json

def sum_squares(n: int) -> int:
    total = 0
    for i in range(n):
        total += i * i
    return total

def scale(x: float, y: float) -> float:
    return (x + y) / 2.0

def main():
    ans = sum_squares(10)
    print(json.dumps({"ans": ans, "half": scale(3.0, 5.0)}, sort_keys=True))

if __name__ == "__main__":
    main()
"""
    mod = ir.lower_python_to_ir(src)
    assert "json" in mod.imported_modules
    assert "fn_sum_squares" in mod.functions
    assert "fn_scale" in mod.functions
    sum_fn = mod.functions["fn_sum_squares"]
    assert sum_fn.return_type == ir.IRType.INT64
    assert [p.ir_type for p in sum_fn.params] == [ir.IRType.INT64]
    # Loop variable `i` and accumulator `total` must stay unboxed INT64.
    by_name = {s.name: s for s in sum_fn.slots}
    assert by_name["total"].ir_type == ir.IRType.INT64
    assert by_name["i"].ir_type == ir.IRType.INT64


def test_fasmg_emits_and_assembles_relocatable_coff64_obj(tmp_path: Path):
    src = """
def add_ints(a: int, b: int) -> int:
    return a + b

print(add_ints(20, 22))
"""
    mod = ir.lower_python_to_ir(src)
    asm = FasmgPythonBackend().generate_coff64_obj(mod)
    assert "format MS64 COFF" in asm
    assert "public _pyfasm_fn_fn_add_ints" in asm
    assert "extrn pyapi_PyLong_FromLongLong" in asm

    runner = FasmRunner()
    try:
        runner.locate_fasmg()
    except FileNotFoundError:
        pytest.skip("fasmg binary not present on host platform")

    obj_path = tmp_path / "module.obj"
    ok, log = runner.assemble_fasmg(asm, str(obj_path))
    assert ok, log
    data = obj_path.read_bytes()
    machine = struct.unpack_from("<H", data, 0)[0]
    assert machine == 0x8664, f"Expected AMD64 COFF magic 0x8664, got {machine:#x}"


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 execution check runs on Windows x64")
def test_fasmg_pe64_end_to_end_differential_stdlib_c_extensions_and_callbacks(tmp_path: Path):
    source = """
import json
import math
import sqlite3

counter = 0

def sum_squares(n: int) -> int:
    total = 0
    for i in range(n):
        total += i * i
    return total

def sort_key(x: int) -> int:
    return -x

def bump_and_mul(a: int, b: int, factor: float) -> float:
    global counter
    counter = counter + 1
    return (a + b) * factor

def div_check(a: int, b: int) -> int:
    return a // b

def mod_check(a: int, b: int) -> int:
    return a % b

def main():
    s = sum_squares(100)
    vals = sorted([3, 1, 4, 1, 5], key=sort_key)
    mapped = list(map(div_check, [10, -7, 9], [3, 2, 4]))
    mods = [mod_check(-7, 3), mod_check(7, -3)]
    res = bump_and_mul(4, 6, 1.5)
    # Multi-kwarg call into stdlib JSON + C-extension _sqlite3
    con = sqlite3.connect(":memory:")
    cur = con.cursor()
    cur.execute("CREATE TABLE t (k TEXT, v INT)")
    cur.execute("INSERT INTO t VALUES ('alpha', 42), ('beta', 99)")
    rows = cur.execute("SELECT k, v FROM t ORDER BY v DESC").fetchall()
    con.close()

    total_iter = 0
    for i in range(250):
        item = f"item-{i}"
        total_iter += len(item)

    payload = {
        "sum_squares": s,
        "sorted_desc": vals,
        "floor_divs": mapped,
        "mods": mods,
        "res": res,
        "counter": counter,
        "sqrt2": round(math.sqrt(2.0), 4),
        "rows": rows,
        "total_iter": total_iter,
    }
    print(json.dumps(payload, sort_keys=True, ensure_ascii=False))

if __name__ == "__main__":
    main()
"""
    script = tmp_path / "prog.py"
    script.write_text(source, encoding="utf-8")
    expected = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )

    mod = ir.lower_python_to_ir(source, source_path=script)
    dll = detect_python_dll_path()
    asm = FasmgPythonBackend().generate_pe64_exe(mod, python_dll=dll)

    exe_path = tmp_path / "prog_fasmg.exe"
    ok, log = FasmRunner().assemble_fasmg(asm, str(exe_path), keep_asm=True)
    assert ok, f"fasmg failed:\n{log}"

    env = {**os.environ, "PYTHONUTF8": "1"}
    actual = subprocess.run(
        [str(exe_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
    )
    assert actual.returncode == 0, f"stderr={actual.stderr!r}\nstdout={actual.stdout!r}"
    assert actual.stdout == expected.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 execution check runs on Windows x64")
def test_fasmg_pe64_propagates_zero_division_and_six_arg_abi(tmp_path: Path):
    source = """
def sum6(a: int, b: int, c: int, d: int, e: float, f: int) -> float:
    return (a + b + c + d + f) * e

print(sum6(1, 2, 3, 4, 2.5, 5))
"""
    mod = ir.lower_python_to_ir(source)
    dll = detect_python_dll_path()
    asm = FasmgPythonBackend().generate_pe64_exe(mod, python_dll=dll)
    exe_path = tmp_path / "sum6.exe"
    ok, log = FasmRunner().assemble_fasmg(asm, str(exe_path))
    assert ok, log
    res = subprocess.run([str(exe_path)], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "37.5"

    err_src = """
def bad(a: int, b: int) -> int:
    return a // b

print(bad(10, 0))
"""
    err_mod = ir.lower_python_to_ir(err_src)
    err_asm = FasmgPythonBackend().generate_pe64_exe(err_mod, python_dll=dll)
    err_exe = tmp_path / "err.exe"
    ok2, log2 = FasmRunner().assemble_fasmg(err_asm, str(err_exe))
    assert ok2, log2
    err_res = subprocess.run([str(err_exe)], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert err_res.returncode != 0
    assert "ZeroDivisionError" in err_res.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 execution check runs on Windows x64")
def test_fasmg_pe64_python312_and_tcl_interop(tmp_path: Path):
    py312 = Path(sys.base_prefix).parent / "cpython-3.12-windows-x86_64-none" / "python.exe"
    if not py312.is_file():
        pytest.skip("CPython 3.12 not installed alongside 3.15")

    source = """
import json
import sys
import tkinter

tcl = tkinter.Tcl()
val = tcl.eval("expr {6 * 7}")
print(json.dumps({"ver": list(sys.version_info[:2]), "tcl": val}, sort_keys=True))
"""
    mod = ir.lower_python_to_ir(source)
    dll312 = detect_python_dll_path(str(py312))
    assert dll312.name.lower() == "python312.dll"
    asm = FasmgPythonBackend().generate_pe64_exe(mod, python_dll=dll312)
    exe_path = tmp_path / "tcl312.exe"
    ok, log = FasmRunner().assemble_fasmg(asm, str(exe_path))
    assert ok, log

    # Set TCL/TK library dir matching CPython 3.12 base prefix for headless _tkinter
    tcl_root = py312.parent / "tcl"
    env = {**os.environ, "PYTHONUTF8": "1"}
    if (tcl_root / "tcl8.6").is_dir():
        env["TCL_LIBRARY"] = str(tcl_root / "tcl8.6")
    res = subprocess.run([str(exe_path)], capture_output=True, text=True, encoding="utf-8", env=env, timeout=20)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == '{"tcl": "42", "ver": [3, 12]}'


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 execution check runs on Windows x64")
def test_fasmg_pe64_exceptions_with_closures_classes_and_full_python_features(tmp_path: Path):
    source = r'''
import json

# 1. Try / except / else / finally + control flow through finally + raise ... from
trace = []

def fin_flow(flag):
    try:
        trace.append("try:" + str(flag))
        if flag == "ret":
            return 77
        if flag == "err":
            raise ValueError("boom")
    except ValueError as e:
        trace.append("caught:" + str(e))
        return 88
    else:
        trace.append("else")
    finally:
        trace.append("finally:" + str(flag))
    return 99

r1 = fin_flow("ok")
r2 = fin_flow("ret")
r3 = fin_flow("err")

loop_trace = []
for i in range(6):
    try:
        if i == 1:
            continue
        if i == 4:
            break
        loop_trace.append(i)
    finally:
        loop_trace.append(-i - 1)

# Raise from cause + tuple exception matching
caught_cause = None
try:
    try:
        raise KeyError("k1")
    except (IndexError, KeyError) as e:
        raise RuntimeError("wrapped") from e
except RuntimeError as outer:
    caught_cause = (str(outer), type(outer.__cause__).__name__)

# 2. Custom context manager (`with`) normal + suppress + propagate
class Ctx:
    def __init__(self, name, suppress=False):
        self.name = name
        self.suppress = suppress
    def __enter__(self):
        trace.append("enter:" + self.name)
        return self.name.upper()
    def __exit__(self, et, ev, tb):
        trace.append(f"exit:{self.name}:{et.__name__ if et else 'OK'}")
        return self.suppress

with Ctx("a") as va, Ctx("b", suppress=True) as vb:
    trace.append(f"in:{va}:{vb}")
    raise ZeroDivisionError("suppressed")

# 3. Closures, nonlocal, defaults, kwonly, posonly, *args, **kwargs, unpack call, lambda
def make_acc(start=10, /, *, step=2):
    val = start
    def add(delta=1, *extra, scale=1, **meta):
        nonlocal val
        val += delta + sum(extra)
        if meta.get("double"):
            val *= 2
        return val * scale, meta.get("tag", step)
    return add

acc = make_acc(5, step=9)
a1 = acc()
a2 = acc(3, 4, 5, scale=2, double=True, tag="ok")
unpack_args = [2, 10]
unpack_kw = {"scale": 3, "tag": "u"}
a3 = acc(*unpack_args, **unpack_kw)

# 4. OOP classes: metaclass, inheritance, super(), @property, @classmethod, @staticmethod, __matmul__
meta_log = []
class RecMeta(type):
    def __new__(mcs, name, bases, ns):
        meta_log.append(f"{name}:{ns.get('__module__')}")
        return super().__new__(mcs, name, bases, ns)

class Base(metaclass=RecMeta):
    kind = "base"
    def __init__(self, x):
        self._x = x
    def calc(self, y):
        return self._x + y
    @classmethod
    def make_double(cls, x):
        return cls(x * 2)
    @staticmethod
    def helper(z):
        return z * 10
    @property
    def xval(self):
        return self._x
    def __matmul__(self, other):
        return self._x * other._x

class Child(Base):
    def __init__(self, x, mul=3):
        super().__init__(x + 1)
        self.mul = mul
    def calc(self, y):
        return super().calc(y) * self.mul

c1 = Child.make_double(4)  # _x = 9, mul = 3
calc_res = c1.calc(5)      # (9 + 5) * 3 = 42
matmul_res = c1 @ Child(2) # 9 * 3 = 27
prop_res = c1.xval
sm_res = Child.helper(7)

# 5. Comprehensions, sets, slices, starred list/dict unpack, del, in/is, walrus, f-string fmt, bytes
sq_list = [x * x for x in range(5) if x % 2 == 0]
sq_set = sorted({x * 10 for x in [1, 2, 2, 3]})
sq_dict = {f"k{k}": k + 1 for k in range(3)}
gen_sum = sum(x * 3 for x in range(1, 5))
merged_dict = {**{"a": 1, "b": 2}, **{"b": 20, "c": 30}}
d_del = {"x": 1, "y": 2}
del d_del["x"]
c_del = Child(1)
c_del.temp_attr = 99
del c_del.temp_attr
has_temp = hasattr(c_del, "temp_attr")
slice_res = [10, 20, 30, 40, 50][1:4:2]
star_tup = (0, *[1, 2], 3)
w_ok = [y for n in [2, 5, 8] if (y := n * 2) > 5]
fmt_res = f"{3.14159:.2f} {'hi'!r}"
b_len = len(b"\x00\x01abc")
in_ok = (2 in [1, 2, 3]) and (9 not in {1, 2}) and (None is None) and (c1 is not c_del)

out = {
    "fin": [r1, r2, r3],
    "trace": trace,
    "loop_trace": loop_trace,
    "cause": caught_cause,
    "acc": [a1, a2, a3],
    "meta_log": meta_log,
    "oop": [calc_res, matmul_res, prop_res, sm_res],
    "comp": [sq_list, sq_set, sq_dict, gen_sum],
    "misc": [merged_dict, d_del, has_temp, slice_res, list(star_tup), w_ok, fmt_res, b_len, in_ok],
}
print(json.dumps(out, sort_keys=True))
'''
    script = tmp_path / "full.py"
    script.write_text(source, encoding="utf-8")
    expected = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )

    mod = ir.lower_python_to_ir(source, source_path=script)
    dll = detect_python_dll_path()
    asm = FasmgPythonBackend().generate_pe64_exe(mod, python_dll=dll)
    exe_path = tmp_path / "full_features.exe"
    ok, log = FasmRunner().assemble_fasmg(asm, str(exe_path))
    assert ok, log

    actual = subprocess.run([str(exe_path)], capture_output=True, text=True, encoding="utf-8", timeout=25)
    assert actual.returncode == 0, f"stderr={actual.stderr!r}\nstdout={actual.stdout!r}"
    assert actual.stdout == expected.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 execution check runs on Windows x64")
def test_fasmg_pe64_multimodule_metapath_circular_and_zero_py_runtime(tmp_path: Path):
    src_dir = tmp_path / "src_proj"
    (src_dir / "mypkg" / "sub").mkdir(parents=True)

    main_src = """
import json
import mypkg
from mypkg.sub import ops
import circ_a

data = {
    "pkg_val": mypkg.TAG,
    "calc": ops.compute(6, 7),
    "star": ops.USE_STAR,
    "circ": [circ_a.PING(), circ_a.from_b()],
    "has_file": mypkg.__file__.endswith("__init__.py"),
    "pkg_name": mypkg.__package__,
    "sub_pkg": ops.__package__,
}
print(json.dumps(data, sort_keys=True))
"""
    pkg_init_src = """
from . import consts
TAG = consts.PREFIX + "-42"
"""
    consts_src = """
PREFIX = "pyfasm"
STAR_EXPORT = 999
__all__ = ["STAR_EXPORT"]
"""
    sub_init_src = ""
    ops_src = """
from ..consts import *
from .. import consts

USE_STAR = STAR_EXPORT

def compute(a: int, b: int) -> int:
    return (a * b) + len(consts.PREFIX)
"""
    circ_a_src = """
import circ_b

def PING():
    return "A:" + circ_b.NAME

def from_b():
    return circ_b.pong()

NAME = "MOD_A"
"""
    circ_b_src = """
import circ_a

NAME = "MOD_B"

def pong():
    return "B<-" + circ_a.NAME
"""

    files = {
        "main.py": main_src,
        "mypkg/__init__.py": pkg_init_src,
        "mypkg/consts.py": consts_src,
        "mypkg/sub/__init__.py": sub_init_src,
        "mypkg/sub/ops.py": ops_src,
        "circ_a.py": circ_a_src,
        "circ_b.py": circ_b_src,
    }
    for rel, content in files.items():
        (src_dir / rel).write_text(content, encoding="utf-8")

    expected = subprocess.run(
        [sys.executable, str(src_dir / "main.py")],
        cwd=str(src_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )

    prog = ir.lower_project_to_ir_program([
        ("__main__", main_src, "main.py", False),
        ("mypkg", pkg_init_src, "mypkg/__init__.py", True),
        ("mypkg.consts", consts_src, "mypkg/consts.py", False),
        ("mypkg.sub", sub_init_src, "mypkg/sub/__init__.py", True),
        ("mypkg.sub.ops", ops_src, "mypkg/sub/ops.py", False),
        ("circ_a", circ_a_src, "circ_a.py", False),
        ("circ_b", circ_b_src, "circ_b.py", False),
    ])

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    dll = detect_python_dll_path()
    asm = FasmgPythonBackend().generate_program_pe64_exe(prog, python_dll=dll)
    exe_path = dist_dir / "app.exe"
    ok, log = FasmRunner().assemble_fasmg(asm, str(exe_path))
    assert ok, log

    # Delete entire Python source tree so it is impossible to import from .py files!
    import shutil
    shutil.rmtree(src_dir)
    assert not list(dist_dir.rglob("*.py"))

    actual = subprocess.run(
        [str(exe_path)],
        cwd=str(dist_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=25,
    )
    assert actual.returncode == 0, f"stderr={actual.stderr!r}\nstdout={actual.stdout!r}"
    assert actual.stdout == expected.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 execution check runs on Windows x64")
def test_fasmg_pe64_sys_exit_codes(tmp_path: Path):
    src42 = """
import sys
print("exiting 42")
sys.exit(42)
"""
    mod = ir.lower_python_to_ir(src42)
    dll = detect_python_dll_path()
    asm = FasmgPythonBackend().generate_pe64_exe(mod, python_dll=dll)
    exe_path = tmp_path / "exit42.exe"
    ok, log = FasmRunner().assemble_fasmg(asm, str(exe_path))
    assert ok, log
    res = subprocess.run([str(exe_path)], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert res.returncode == 42, f"rc={res.returncode} stderr={res.stderr!r}"
    assert res.stdout.strip() == "exiting 42"
