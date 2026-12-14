"""Tests for IR optimizer (`ir_opt.py`), Python 3.8-3.16 features, ELF64/MachO64 codegen, and manifests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import sysconfig

import pytest

from pyfasm import cli, ir
from pyfasm.fasm_runner import FasmRunner
from pyfasm.fasmg_backend import FasmgPythonBackend, detect_python_dll_path
from pyfasm.package_engine import (
    ProjectDependencyAnalyzer,
    inspect_elf_imports,
    inspect_macho_imports,
)
from pyfasm.project_compiler import ProjectCompiler


def test_ir_optimizer_folds_constants_fuses_boxes_and_compacts_slots():
    src = """
def calc(n: int) -> int:
    a = 2 + 3 * 4
    b = 10 % 3
    if True:
        c = a - b
    else:
        c = 999999
    if n < 0:
        r = n & 7
    else:
        r = n & 15
    x = None
    if x is None:
        return c + r
    return 0
"""
    raw_mod = ir.lower_python_to_ir(src, optimize=False)
    opt_mod = ir.lower_python_to_ir(src, optimize=True)
    raw_fn = next(f for f in raw_mod.functions.values() if f.py_name == "calc")
    opt_fn = next(f for f in opt_mod.functions.values() if f.py_name == "calc")

    raw_insts = sum(len(b.instructions) for b in raw_fn.blocks.values())
    opt_insts = sum(len(b.instructions) for b in opt_fn.blocks.values())
    assert opt_insts < raw_insts
    assert len(opt_fn.slots) <= len(raw_fn.slots)
    assert [s.slot_id for s in opt_fn.slots] == list(range(len(opt_fn.slots)))
    # Unreachable else constant 999999 must be pruned away completely
    assert not any(
        isinstance(inst, ir.ConstInt) and inst.value == 999999
        for blk in opt_fn.blocks.values()
        for inst in blk.instructions
    )


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 execution check runs on Windows x64")
def test_pe64_async_generators_send_throw_close_bigint_and_compiled_markers(tmp_path: Path):
    py_features = """
import asyncio
from collections.abc import Coroutine
import json
import pkgutil
import sys
import mypkg

BIG = 10**35 + 12345678901234567890
SUB_BIG = BIG - 10**35

def gen_echo():
    got = []
    try:
        v = yield "init"
        while True:
            try:
                v = yield ("val", v)
            except ValueError as e:
                got.append(str(e))
                v = yield ("caught", str(e))
    finally:
        got.append("closed")
    return tuple(got)

def outer_gen():
    res = yield from gen_echo()
    return ("outer", res)

async def step_async(n: int) -> int:
    await asyncio.sleep(0)
    return n * 3

class AsyncCtx:
    async def __aenter__(self):
        await asyncio.sleep(0)
        return 10

    async def __aexit__(self, exc_type, exc, tb):
        return False

async def async_range(k: int):
    for i in range(k):
        await asyncio.sleep(0)
        yield i + 1

async def async_main():
    c = step_async(7)
    is_coro_abc = isinstance(c, Coroutine)
    v0 = await c
    vals = []
    async with AsyncCtx() as base:
        async for x in async_range(3):
            vals.append(base + x)
    gvals = await asyncio.gather(step_async(2), step_async(5))
    return {"coro_abc": is_coro_abc, "v0": v0, "vals": vals, "gather": list(gvals)}

def run_suite():
    g = gen_echo()
    seq = [next(g), g.send(10), g.throw(ValueError, ValueError("boom")), g.send(20)]
    g.close()

    g2 = outer_gen()
    out_seq = [next(g2), g2.send(99)]
    g2.close()

    async_res = asyncio.run(async_main())
    neg_mods = [-7 % 3, 7 % -3, -7 // 3]
    out = {
        "sub_big": str(SUB_BIG),
        "seq": seq,
        "out_seq": out_seq,
        "async": async_res,
        "neg_mods": neg_mods,
        "pkg_val": mypkg.VALUE,
    }
    print(json.dumps(out, sort_keys=True))

if __name__ == "__main__":
    run_suite()
"""
    pkg_init = "VALUE = 77\n"
    proj = tmp_path / "proj"
    (proj / "mypkg").mkdir(parents=True)
    (proj / "mypkg" / "__init__.py").write_text(pkg_init, encoding="utf-8")
    (proj / "mypkg" / "data.txt").write_bytes(b"PYFASM_ASSET_DATA")
    (proj / "main.py").write_text(py_features, encoding="utf-8")

    expected = subprocess.run(
        [sys.executable, str(proj / "main.py")],
        cwd=str(proj),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )

    prog = ir.lower_project_to_ir_program([
        ("__main__", py_features, "main.py", False),
        ("mypkg", pkg_init, "mypkg/__init__.py", True),
    ])
    dist = tmp_path / "dist"
    (dist / "_runtime" / "mypkg").mkdir(parents=True)
    shutil.copy2(proj / "mypkg" / "data.txt", dist / "_runtime" / "mypkg" / "data.txt")

    dll = detect_python_dll_path()
    asm = FasmgPythonBackend("win64").generate_program_pe64_exe(prog, python_dll=dll)
    exe = dist / "suite.exe"
    ok, log = FasmRunner().assemble_fasmg(asm, str(exe))
    assert ok, log

    shutil.rmtree(proj)
    got = subprocess.run([str(exe)], cwd=str(dist), capture_output=True, text=True, encoding="utf-8", timeout=25)
    assert got.returncode == 0, got.stderr
    assert got.stdout == expected.stdout


@pytest.mark.skipif(
    sys.platform != "win32" or sys.version_info < (3, 12),
    reason="3.12+ TypeAlias & ExceptionGroup PE64 execution check requires Windows Python 3.12+",
)
def test_pe64_trystar_and_typealias_py312_plus(tmp_path: Path):
    src = """
import json

type Vec = list[int]

def run_eg():
    caught = []
    try:
        raise ExceptionGroup("eg", [ValueError("v1"), KeyError("k1")])
    except* ValueError as e:
        caught.append(("val", len(e.exceptions)))
    except* KeyError as e:
        caught.append(("key", len(e.exceptions)))
    return caught

print(json.dumps({"ta": Vec.__name__, "eg": run_eg()}, sort_keys=True))
"""
    expected = subprocess.run([sys.executable, "-c", src], capture_output=True, text=True, check=True)
    mod = ir.lower_python_to_ir(src)
    asm = FasmgPythonBackend("win64").generate_pe64_exe(mod, python_dll=detect_python_dll_path())
    exe = tmp_path / "py312plus.exe"
    ok, log = FasmRunner().assemble_fasmg(asm, str(exe))
    assert ok, log
    got = subprocess.run([str(exe)], capture_output=True, text=True, timeout=20)
    assert got.returncode == 0, got.stderr
    assert got.stdout == expected.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 compiled markers & get_data check runs on Windows x64")
def test_pe64_compiled_marker_and_pkgutil_get_data(tmp_path: Path):
    proj = tmp_path / "p"
    (proj / "respkg").mkdir(parents=True)
    (proj / "respkg" / "__init__.py").write_text("HAS_COMP = '__compiled__' in globals()\n", encoding="utf-8")
    (proj / "respkg" / "info.bin").write_bytes(b"HELLO_GET_DATA_42")
    (proj / "main.py").write_text(
        "import json, pkgutil, sys, respkg\n"
        "raw = pkgutil.get_data('respkg', 'info.bin').decode('ascii')\n"
        "print(json.dumps({'sys_comp': sys.__compiled__, 'mod_comp': respkg.HAS_COMP, 'data': raw}, sort_keys=True))\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "d"
    res = ProjectCompiler().compile_project(proj, out_dir / "app.exe", include_stdlib=False, target="win64")
    assert res.success, res.log
    shutil.rmtree(proj)
    proc = subprocess.run([str(out_dir / "app.exe")], capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["sys_comp"] == {"compiler": "pyfasm", "target": "win64"}
    assert payload["mod_comp"] is True
    assert payload["data"] == "HELLO_GET_DATA_42"


def test_linux_elf64_and_macos_macho64_executables_objects_and_sysv64_abi(tmp_path: Path):
    src = """
def mix9(a: int, b: float, c: int, d: float, e: int, f: float, g: int, h: float, i: float) -> float:
    return a + b + c + d + e + f + g + h + i

def many10(a: int, b: int, c: int, d: int, e: int, f: int, g: int, h: int, i: int, j: int) -> int:
    return a + b + c + d + e + f + g + h + i + j

async def worker(x: int) -> int:
    return x * 2

def main():
    return mix9(1, 2.0, 3, 4.0, 5, 6.0, 7, 8.0, 9.0) + many10(1, 2, 3, 4, 5, 6, 7, 8, 9, 10)
"""
    prog = ir.lower_project_to_ir_program([
        ("__main__", src, "main.py", False),
        ("pkg.sub", "VAL = 123\n", "pkg/sub.py", False),
    ])
    mod = prog.modules["__main__"]
    runner = FasmRunner()

    # 1. Verify Linux ELF64 executable + SysV64 ABI invariants + DT_NEEDED coverage
    elf_asm = FasmgPythonBackend("linux").generate_program_elf64_exe(prog, python_lib=Path("/usr/lib/libpython3.12.so.1.0"))
    assert not any(re.match(r"^\s*push\s+(rsi|rdi)\b", l) for l in elf_asm.splitlines())
    m_mix = re.search(r"_pyfasm_fn_[\w_]*mix9:[\s\S]*?\n\.", elf_asm)
    assert m_mix is not None
    mix_prolog = m_mix.group(0)
    # 4 ints -> rdi, rsi, rdx, rcx; 5 floats -> xmm0..xmm4 cleanly without stack spill
    for reg in ("rdi", "rsi", "rdx", "rcx", "xmm0", "xmm1", "xmm2", "xmm3", "xmm4"):
        assert reg in mix_prolog

    elf_path = tmp_path / "app.elf"
    try:
        runner.locate_fasmg()
    except FileNotFoundError:
        return
    ok_elf, log_elf = runner.assemble_fasmg(elf_asm, str(elf_path))
    assert ok_elf, log_elf
    elf_data = elf_path.read_bytes()
    assert elf_data[:4] == b"\x7fELF" and elf_data[4] == 2
    e_phoff = struct.unpack_from("<Q", elf_data, 32)[0]
    e_phentsize, e_phnum = struct.unpack_from("<HH", elf_data, 54)
    phs = [struct.unpack_from("<IIQQQQQQ", elf_data, e_phoff + i * e_phentsize) for i in range(e_phnum)]
    loads = [(off, off + fsz) for pt, _, off, _, _, fsz, _, _ in phs if pt == 1]
    assert any(pt == 3 for pt, *_ in phs)  # PT_INTERP
    assert any(pt == 2 for pt, *_ in phs)  # PT_DYNAMIC
    for pt, _, off, _, _, fsz, _, _ in phs:
        if pt in (2, 3):
            assert any(lo <= off and off + fsz <= hi for lo, hi in loads)
    elf_imps = inspect_elf_imports(elf_path)
    assert "libdl.so.2" in elf_imps and "libc.so.6" in elf_imps

    # 2. Verify macOS MachO64 executable + 16KB segments + LC_BUILD_VERSION + dylibs
    mac_asm = FasmgPythonBackend("macos").generate_program_macho64_exe(prog, python_lib=Path("/Library/Frameworks/Python.framework/Python"))
    assert not any(re.match(r"^\s*push\s+(rsi|rdi)\b", l) for l in mac_asm.splitlines())
    mac_path = tmp_path / "app.macho"
    ok_mac, log_mac = runner.assemble_fasmg(mac_asm, str(mac_path))
    assert ok_mac, log_mac
    mac_data = mac_path.read_bytes()
    magic, cputype, _, ftype, ncmds, _, _ = struct.unpack_from("<7I", mac_data, 0)
    assert magic == 0xFEEDFACF and cputype == 0x01000007 and ftype == 2
    off = 32
    seen_cmds = set()
    for _ in range(ncmds):
        cmd, csz = struct.unpack_from("<II", mac_data, off)
        seen_cmds.add(cmd)
        if cmd == 0x19:
            seg = mac_data[off + 8 : off + 24].split(b"\x00", 1)[0].decode()
            vmaddr, _, foff, _ = struct.unpack_from("<QQQQ", mac_data, off + 24)
            if seg != "__PAGEZERO":
                assert vmaddr % 0x4000 == 0 and foff % 0x4000 == 0
        off += csz
    assert {0x32, 0xE, 0xC, 0x5}.issubset(seen_cmds)
    assert "/usr/lib/libSystem.B.dylib" in inspect_macho_imports(mac_path)

    # 3. Verify ELF64 .o, MachO64 .o (with 64-bit relocations), and COFF64 .obj
    for target, obj_name, magic_prefix in (
        ("linux", "mod.o", b"\x7fELF"),
        ("macos", "mod_mac.o", b"\xcf\xfa\xed\xfe"),
        ("win64", "mod.obj", b"\x64\x86"),
    ):
        obj_asm = FasmgPythonBackend(target).generate_obj(mod, target=target)
        obj_p = tmp_path / obj_name
        ok_o, log_o = runner.assemble_fasmg(obj_asm, str(obj_p))
        assert ok_o, f"{target} .o failed:\n{log_o}"
        assert obj_p.read_bytes().startswith(magic_prefix)


def test_external_toml_manifest_and_cross_target_project_compile(tmp_path: Path, monkeypatch):
    proj = tmp_path / "ext_cfg_proj"
    (proj / "extra_src" / "hiddenpkg").mkdir(parents=True)
    (proj / "data").mkdir(parents=True)
    (proj / "extra_src" / "hiddenpkg" / "__init__.py").write_text("X = 5\n", encoding="utf-8")
    (proj / "data" / "cfg.json").write_text('{"k": 1}', encoding="utf-8")
    (proj / "main.py").write_text("print(42)\n", encoding="utf-8")
    (proj / "pyproject.toml").write_text(
        """
[tool.pyfasm]
extra_search_paths = ["extra_src"]
implicit_imports = ["hiddenpkg"]
data_dirs = ["data"]
""",
        encoding="utf-8",
    )

    plan = ProjectDependencyAnalyzer(target="linux").analyze(proj / "main.py", project_root=proj)
    assert any(m.name == "hiddenpkg" for m in plan.compiled_modules)
    assert any(a.rel_dest == "data/cfg.json" for a in plan.assets)

    # Cross-compile Linux ELF64 & macOS MachO64 projects via CLI `--profile compiled-python`
    try:
        FasmRunner().locate_fasmg()
    except FileNotFoundError:
        # On hosts without `fasmg` (e.g. macOS before fasmg.darwin bundling), verify emit-asm cleanly
        for target in ("linux", "macos"):
            out_s = tmp_path / "dist" / target / "cross.asm"
            monkeypatch.setattr(
                sys,
                "argv",
                ["pyfasm64", "emit-asm", str(proj / "main.py"), "--target", target, "--profile", "compiled-python", "-o", str(out_s)],
            )
            assert cli.main() == 0
            assert out_s.is_file() and out_s.stat().st_size > 0
        return

    for target, out_name, magic in (
        ("linux", "cross.elf", b"\x7fELF"),
        ("macos", "cross.macho", b"\xcf\xfa\xed\xfe"),
    ):
        out_p = tmp_path / "dist" / target / out_name
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "pyfasm64",
                "compile",
                str(proj / "main.py"),
                "--target",
                target,
                "--profile",
                "compiled-python",
                "--no-stdlib",
                "-o",
                str(out_p),
            ],
        )
        assert cli.main() == 0
        assert out_p.is_file()
        assert out_p.read_bytes().startswith(magic)
        assert (out_p.parent / "_runtime" / "data" / "cfg.json").is_file()

    # Cross-compile onefile Linux ELF64 bundle cleanly
    out_1f = tmp_path / "dist" / "cross_1f.elf"
    res_1f = ProjectCompiler().compile_project(
        proj / "main.py",
        output_binary=out_1f,
        target="linux",
        onefile=True,
        include_stdlib=False,
    )
    assert res_1f.success, res_1f.log
    assert out_1f.is_file() and out_1f.read_bytes().startswith(b"\x7fELF")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows No-GIL verification")
def test_pe64_nogil_free_threaded_if_installed(tmp_path: Path):
    base_parent = Path(sys.base_prefix).parent
    if sysconfig.get_config_var("Py_GIL_DISABLED") == 1:
        nogil_py: Optional[Path] = Path(sys.executable)
    else:
        nogil_py = next(
            (
                cand / "python.exe"
                for cand in sorted(list(base_parent.glob("cpython-3.*t-*")) + list(base_parent.glob("cpython-3.*freethreaded*")))
                if (cand / "python.exe").is_file()
            ),
            None,
        )
    if nogil_py is None:
        pytest.skip("Free-threaded CPython (3.13t-3.16t) not installed locally")

    src = """
import json, sys, threading
acc = [0]
lock = threading.Lock()
def worker():
    for _ in range(100):
        with lock:
            acc[0] += 1
ts = [threading.Thread(target=worker) for _ in range(4)]
for t in ts:
    t.start()
for t in ts:
    t.join()
print(json.dumps({"gil": sys._is_gil_enabled(), "acc": acc[0]}, sort_keys=True))
"""
    proj = tmp_path / "nogil"
    proj.mkdir()
    (proj / "main.py").write_text(src, encoding="utf-8")
    out_exe = tmp_path / "nogil_dist" / "nogil.exe"
    res = ProjectCompiler().compile_project(
        proj,
        output_binary=out_exe,
        python_executable=str(nogil_py),
        include_stdlib=False,
    )
    assert res.success, res.log
    env = dict(os.environ)
    env["PYTHON_GIL"] = "0"
    proc = subprocess.run([str(out_exe)], env=env, capture_output=True, text=True, timeout=25)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"acc": 400, "gil": False}
