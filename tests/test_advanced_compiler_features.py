"""Comprehensive verification suite for advanced PyFASM compiler subsystems.

Covers:
- Real ``types.FunctionType`` signatures, ``__code__``, ``__doc__``, defaults, ``__builtins__``
- PEP 695 generic classes/type aliases (3.12+) & PEP 750 template strings (3.14+)
- CPython 3.8-3.16 / PyPy C-ABI symbol tables and compatibility shims
- Live multi-frame tracebacks, ``.pyfasm.map.json`` source maps, ELF/Mach-O DWARF-4
- Complex literals, embedded-NUL / surrogate strings, circular ``from .... import`` + ``ImportError``
- Sharded MS64 COFF assembly + zero-dependency native linker
- AArch64 (``linux-arm64``, ``macos-arm64`` + SHA-256 ``LC_CODE_SIGNATURE``), Universal Mach-O & ``.app``
- Zero-runtime ``pure-fasmg`` profile (``KERNEL32.DLL`` only, overflow & div-by-zero traps)
"""
from __future__ import annotations

import json
from pathlib import Path
import plistlib
import struct
import subprocess
import sys

import pytest

from pyfasm import cli, ir
from pyfasm.aarch64_backend import AArch64Backend, combine_universal_macho, create_macos_app_bundle
from pyfasm.compiler import PyFasmCompiler
from pyfasm.fasm_runner import FasmRunner
from pyfasm.fasmg_backend import FasmgPythonBackend, detect_python_dll_path
from pyfasm.native_linker import link_coff64_objects_to_pe64
from pyfasm.package_engine import inspect_pe_imports
from pyfasm.project_compiler import ProjectCompiler
from pyfasm.pure_fasmg_backend import PureFasmgBackend


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 execution runs on Windows x64")
def test_real_function_type_signatures_docstrings_defaults_and_builtins(tmp_path: Path):
    src = """
import inspect, types

def f_sig(a, /, b, c=10, *args, like=None, **kwargs):
    '''complex doc'''
    return (a, b, c, args, like, kwargs, 'builtins' if '__builtins__' in globals() else 'no')

class Base:
    def greet(self, who="world"):
        '''base doc'''
        return f"hi {who}"

class Sub(Base):
    def greet(self, who="pyfasm"):
        return super().greet(who) + "!"

lmb = lambda x, y=3: x * y

assert isinstance(f_sig, types.FunctionType)
assert f_sig.__doc__ == "complex doc"
assert str(inspect.signature(f_sig)) == "(a, /, b, c=10, *args, like=None, **kwargs)"
res = f_sig(1, 2, 3, 4, like="arr", z=9)
assert res == (1, 2, 3, (4,), "arr", {"z": 9}, "builtins"), res
assert isinstance(f_sig.__code__, types.CodeType)
assert f_sig.__code__.co_posonlyargcount == 1
assert f_sig.__code__.co_argcount == 3
assert f_sig.__code__.co_kwonlyargcount == 1
s = Sub()
assert isinstance(Sub.greet, types.FunctionType)
assert isinstance(s.greet, types.MethodType)
assert s.greet() == "hi pyfasm!"
assert isinstance(lmb, types.FunctionType)
assert str(inspect.signature(lmb)) == "(x, y=3)"
assert lmb(5) == 15
print("FN_TYPE_OK")
"""
    entry = tmp_path / "app" / "main.py"
    entry.parent.mkdir()
    entry.write_text(src, encoding="utf-8")
    exe = tmp_path / "dist" / "fn_chk.exe"
    res = ProjectCompiler().compile_project(entry, exe, include_stdlib=True, compile_third_party=False)
    assert res.success, res.log
    proc = subprocess.run([str(exe)], cwd=str(exe.parent), capture_output=True, text=True, timeout=25)
    assert proc.returncode == 0, proc.stderr
    assert "FN_TYPE_OK" in proc.stdout


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 695 requires Python 3.12+")
@pytest.mark.skipif(sys.platform != "win32", reason="PE64 execution runs on Windows x64")
def test_pep695_generic_classes_and_type_aliases_live(tmp_path: Path):
    src = """
from typing import Protocol, runtime_checkable

@runtime_checkable
class _SupportsBuf[ItemT](Protocol):
    def to_items(self) -> list[ItemT]: ...

class Wrapper[T]:
    pass

type AliasBox[U] = _SupportsBuf[U] | Wrapper[U]

assert _SupportsBuf.__parameters__
assert Wrapper.__parameters__
sub = _SupportsBuf[int]
al = AliasBox[str]
print("PEP695_OK", len(_SupportsBuf.__parameters__), str(sub), str(al))
"""
    entry = tmp_path / "pep695.py"
    entry.write_text(src, encoding="utf-8")
    exe = tmp_path / "dist" / "pep695.exe"
    res = ProjectCompiler().compile_project(entry, exe, include_stdlib=True, compile_third_party=False)
    assert res.success, res.log
    proc = subprocess.run([str(exe)], cwd=str(exe.parent), capture_output=True, text=True, timeout=25)
    assert proc.returncode == 0, proc.stderr
    assert "PEP695_OK 1" in proc.stdout


def test_pep750_and_c_abi_compat_tables():
    src = """
def add(a: int, b: int) -> int:
    return a + b
print(add(1, 2))
"""
    mod = ir.lower_python_to_ir(src)
    for target in ("win64", "linux", "macos"):
        asm = FasmgPythonBackend(target=target).generate_program_exe(
            mod if isinstance(mod, ir.IRProgram) else ir.IRProgram({mod.name: mod}, mod.name, dict(mod.functions))
        )
        assert "PyCMethod_New" in asm
        assert "PyImport_ImportModuleLevelObject" in asm
        assert "_pyfasm_post_resolve_compat:" in asm
        assert "_PyTraceback_Add" in asm
        assert "PyErr_SetExcInfo" in asm

    if sys.version_info >= (3, 14):
        tstr_src = 'x = 7\nt = t"val={x}"\nprint(t.strings, t.values)\n'
        t_mod = ir.lower_python_to_ir(tstr_src)
        assert any(
            isinstance(inst, ir.ImportModule) and inst.module_name == "string.templatelib"
            for fn in t_mod.functions.values()
            for blk in fn.blocks.values()
            for inst in blk.instructions
        )


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 execution runs on Windows x64")
def test_tracebacks_source_map_and_dwarf_sections(tmp_path: Path):
    entry = tmp_path / "src" / "dbg_app.py"
    entry.parent.mkdir()
    entry.write_text(
        """
import traceback

def level2(x):
    return 10 // x

def level1(x):
    return level2(x)

def run_test():
    try:
        level1(0)
    except ZeroDivisionError:
        tb = traceback.format_exc()
        assert "level2" in tb and "level1" in tb and "run_test" in tb, tb
        print("TB_CAUGHT_OK")

run_test()
""",
        encoding="utf-8",
    )
    exe = tmp_path / "dist" / "dbg_app.exe"
    res = ProjectCompiler().compile_project(entry, exe, keep_asm=True, include_stdlib=True, compile_third_party=False)
    assert res.success, res.log
    assert res.source_map_path and Path(res.source_map_path).is_file()
    smap = json.loads(Path(res.source_map_path).read_text(encoding="utf-8"))
    assert "functions" in smap and any("level2" in str(f) for f in smap["functions"])

    proc = subprocess.run([str(exe)], cwd=str(exe.parent), capture_output=True, text=True, timeout=25)
    assert proc.returncode == 0, proc.stderr
    assert "TB_CAUGHT_OK" in proc.stdout

    # Check ELF64 & Mach-O64 DWARF-4 emissions structurally
    ir_mod = ir.lower_python_to_ir("def f(x: int) -> int:\n    return x + 1\n")
    runner = FasmRunner()
    try:
        runner.locate_fasmg()
    except FileNotFoundError:
        return

    elf_asm = FasmgPythonBackend(target="linux").generate_elf64_obj(ir_mod)
    elf_obj = tmp_path / "mod.o"
    ok_e, log_e = runner.assemble_fasmg(elf_asm, str(elf_obj))
    assert ok_e, log_e
    elf_bytes = elf_obj.read_bytes()
    assert b".debug_info" in elf_bytes and b".debug_line" in elf_bytes and b".debug_abbrev" in elf_bytes

    macho_asm = FasmgPythonBackend(target="macos").generate_macho64_obj(ir_mod)
    macho_obj = tmp_path / "mod_mac.o"
    ok_m, log_m = runner.assemble_fasmg(macho_asm, str(macho_obj))
    assert ok_m, log_m
    macho_bytes = macho_obj.read_bytes()
    assert b"__DWARF" in macho_bytes and b"__debug_info" in macho_bytes and b"__debug_line" in macho_bytes


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 execution runs on Windows x64")
def test_complex_nul_surrogate_strings_and_circular_import_errors(tmp_path: Path):
    pkg = tmp_path / "proj" / "mypkg"
    sub = pkg / "nested"
    sub.mkdir(parents=True)
    (pkg / "__init__.py").write_text(
        "from . import helper\n",
        encoding="utf-8",
    )
    (pkg / "helper.py").write_text(
        "VALUE = 99\nfrom . import nested\n",
        encoding="utf-8",
    )
    (sub / "__init__.py").write_text(
        "from .. import helper\nGOT = helper.VALUE + 1\n",
        encoding="utf-8",
    )
    entry = tmp_path / "proj" / "main.py"
    entry.write_text(
        """
import json
import mypkg.nested as mn

try:
    from mypkg import nonexistent_submodule
    raise AssertionError("Expected ImportError")
except ImportError:
    imp_err_ok = True

z = (3 + 4j) * (1 - 2j)
s_nul = "a\\x00b"
s_surr = "ok\\ud800z"
print(json.dumps({
    "got": mn.GOT,
    "imp_err_ok": imp_err_ok,
    "z_real": z.real,
    "z_imag": z.imag,
    "nul_len": len(s_nul),
    "surr_len": len(s_surr),
}, sort_keys=True))
""",
        encoding="utf-8",
    )
    exe = tmp_path / "dist" / "circ.exe"
    res = ProjectCompiler().compile_project(entry, exe, include_stdlib=True, compile_third_party=False)
    assert res.success, res.log
    proc = subprocess.run([str(exe)], cwd=str(exe.parent), capture_output=True, text=True, timeout=25)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data == {
        "got": 100,
        "imp_err_ok": True,
        "nul_len": 3,
        "surr_len": 4,
        "z_imag": -2.0,
        "z_real": 11.0,
    }


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 execution runs on Windows x64")
def test_sharded_coff64_and_native_linker_execution(tmp_path: Path):
    mods = []
    main_imports = []
    main_calls = []
    for i in range(4):
        mname = f"m_{i}"
        mods.append((mname, f"def val_{i}() -> int:\n    return {10 + i}\n", f"{mname}.py", False))
        main_imports.append(f"import {mname}")
        main_calls.append(f"{mname}.val_{i}()")
    main_src = "\n".join(main_imports) + f"\nprint('SHARD_SUM', {' + '.join(main_calls)})\n"
    mods.insert(0, ("__main__", main_src, "main.py", False))

    prog = ir.lower_project_to_ir_program(mods)
    dll = detect_python_dll_path()
    boot_asm, shards = FasmgPythonBackend("win64").generate_program_pe64_sharded(
        prog, python_dll=dll, shard_funcs_limit=2
    )
    assert len(shards) >= 2
    runner = FasmRunner()
    objs = []
    for name, txt in [("boot", boot_asm), *[(f"s_{i}", s) for i, s in enumerate(shards)]]:
        obj = tmp_path / f"{name}.obj"
        ok, log = runner.assemble_fasmg(txt, str(obj))
        assert ok, f"{name}: {log}"
        objs.append(obj)

    out_exe = tmp_path / "sharded_app.exe"
    link_coff64_objects_to_pe64(objs, out_exe, gui=False)
    proc = subprocess.run([str(out_exe)], capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "SHARD_SUM 46"


def test_aarch64_elf_macho_universal_and_app_bundle(tmp_path: Path):
    src = "def neg(n: int, y: float) -> float:\n    return float(-n) + (-y)\ndef f(x: int) -> int:\n    return x * 2\nprint(f(21), neg(3, 1.5))\n"
    mod = ir.lower_python_to_ir(src)
    prog = ir.IRProgram(modules={"__main__": mod}, entry_module="__main__", all_functions=dict(mod.functions))

    elf_bytes, elf_s = AArch64Backend().generate_linux_arm64_elf(prog, runtime_rel_dir="_runtime")
    assert elf_bytes[:4] == b"\x7fELF" and "AArch64" in elf_s
    e_machine = struct.unpack_from("<H", elf_bytes, 18)[0]
    assert e_machine == 183  # EM_AARCH64

    arm_macho, arm_s = AArch64Backend().generate_macos_arm64_macho(prog, runtime_rel_dir="_runtime")
    assert struct.unpack_from("<II", arm_macho, 0) == (0xFEEDFACF, 0x0100000C)  # MH_MAGIC_64, CPU_TYPE_ARM64
    assert ("ARM64" in arm_s or "arm64" in arm_s.lower()) and b"__PAGEZERO" in arm_macho
    # Verify LC_CODE_SIGNATURE magic (CSMAGIC_EMBEDDED_SIGNATURE = 0xFADE0CC0) present
    assert struct.pack(">I", 0xFADE0CC0) in arm_macho

    # Combine x64 + arm64 slices into Universal Mach-O + .app bundle
    x64_macho_asm = FasmgPythonBackend("macos").generate_program_macho64_exe(prog)
    runner = FasmRunner()
    try:
        runner.locate_fasmg()
    except FileNotFoundError:
        return
    x64_bin = tmp_path / "slice_x64"
    ok, log = runner.assemble_fasmg(x64_macho_asm, str(x64_bin))
    assert ok, log
    univ_data = combine_universal_macho([(0x01000007, 3, x64_bin.read_bytes()), (0x0100000C, 0, arm_macho)])
    assert struct.unpack_from(">II", univ_data, 0) == (0xCAFEBABE, 2)

    app_dir = tmp_path / "TestApp.app"
    create_macos_app_bundle(app_bundle_dir=app_dir, executable_name="TestApp", executable_bytes=univ_data)
    assert (app_dir / "Contents" / "MacOS" / "TestApp").is_file()
    plist = plistlib.loads((app_dir / "Contents" / "Info.plist").read_bytes())
    assert plist["CFBundleExecutable"] == "TestApp"

    # Also verify ProjectCompiler appends .app automatically when app_bundle=True and output has no .app suffix
    proj_arm = tmp_path / "arm_proj"
    proj_arm.mkdir()
    (proj_arm / "main.py").write_text("print(42)\n", encoding="utf-8")
    res_app = ProjectCompiler().compile_project(
        proj_arm, output_binary=tmp_path / "OutApp", target="macos-arm64", include_stdlib=False, app_bundle=True
    )
    assert res_app.success, res_app.log
    assert Path(res_app.output_path).name == "OutApp.app"
    assert (Path(res_app.output_path) / "Contents" / "Info.plist").is_file()
    assert (Path(res_app.output_path) / "Contents" / "MacOS" / "OutApp").is_file()
    assert not (Path(res_app.output_path) / "Contents" / "MacOS" / "_runtime").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 pure-fasmg execution runs on Windows x64")
def test_pure_fasmg_zero_runtime_and_traps(tmp_path: Path):
    src = """
def fib(n: int) -> int:
    a = 0
    b = 1
    i = 0
    while i < n:
        t = a + b
        a = b
        b = t
        i = i + 1
    return a

def mean(x: float, y: float) -> float:
    return (x + y) / 2.0

print("fib:", fib(20), "mean:", mean(3.0, 7.0), "ok:", fib(5) == 5)
"""
    src_f = tmp_path / "pure_ok.py"
    src_f.write_text(src, encoding="utf-8")
    exe_ok = tmp_path / "pure_ok.exe"
    ok, _out_p, log = PyFasmCompiler().compile_file(str(src_f), str(exe_ok), target="win64", profile="pure-fasmg")
    assert ok, log
    imports = inspect_pe_imports(exe_ok)
    assert [d.lower() for d in imports] == ["kernel32.dll"]
    proc = subprocess.run([str(exe_ok)], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0
    assert proc.stdout.strip() == "fib: 6765 mean: 5.000000 ok: True"

    # Overflow trap -> rc=2 with untruncated message
    ovf_f = tmp_path / "ovf.py"
    ovf_f.write_text("def boom(x: int) -> int:\n    return x + 1\nprint(boom(9223372036854775807))\n", encoding="utf-8")
    exe_ovf = tmp_path / "ovf.exe"
    ok_ovf, _p_ovf_path, log_ovf = PyFasmCompiler().compile_file(str(ovf_f), str(exe_ovf), target="win64", profile="pure-fasmg")
    assert ok_ovf, log_ovf
    p_ovf = subprocess.run([str(exe_ovf)], capture_output=True, text=True, timeout=15)
    assert p_ovf.returncode == 2
    assert "OverflowError" in p_ovf.stderr

    # Div-by-zero trap -> rc=3
    div_f = tmp_path / "div0.py"
    div_f.write_text("def dv(a: int, b: int) -> int:\n    return a // b\nprint(dv(10, 0))\n", encoding="utf-8")
    exe_div = tmp_path / "div0.exe"
    ok_div, _p_div_path, log_div = PyFasmCompiler().compile_file(str(div_f), str(exe_div), target="win64", profile="pure-fasmg")
    assert ok_div, log_div
    p_div = subprocess.run([str(exe_div)], capture_output=True, text=True, timeout=15)
    assert p_div.returncode == 3

    # Verify cross-OS ELF64 and Mach-O64 pure-fasmg assembly works too
    runner = FasmRunner()
    for tgt, magic in [("linux", b"\x7fELF"), ("macos", b"\xCF\xFA\xED\xFE")]:
        art = PureFasmgBackend(target=tgt).generate_pure_exe("print(123)\n")
        asm_txt = art.asm_code
        out_bin = tmp_path / f"pure_{tgt}.bin"
        ok_b, log_b = runner.assemble_fasmg(asm_txt, str(out_bin))
        assert ok_b, f"{tgt}: {log_b}"
        assert out_bin.read_bytes()[:4] == magic


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 execution runs on Windows x64")
def test_win64_stack_probe_over_guard_page_limit(tmp_path: Path):
    """Functions with >=4096B stack frames must probe every 4KB guard page sequentially on Win64."""
    cp_lines = ["def big_fn():"]
    cp_lines.extend(f"    v_{i} = {i}" for i in range(700))
    cp_lines.append("    return " + " + ".join(f"v_{i}" for i in range(700)))
    cp_lines.append("print(big_fn())")
    cp_src = tmp_path / "big_cp.py"
    cp_src.write_text("\n".join(cp_lines) + "\n", encoding="utf-8")
    cp_exe = tmp_path / "dist_cp" / "big_cp.exe"

    res = ProjectCompiler().compile_project(
        source_path=cp_src,
        output_binary=cp_exe,
        include_stdlib=False,
        compile_third_party=False,
        keep_asm=True,
    )
    assert res.success, res.log
    asm_text = (tmp_path / "dist_cp" / "big_cp.asm").read_text(encoding="utf-8")
    assert "cmp dword [r10], 0" in asm_text
    assert "cmp dword [rsp], 0" in asm_text
    assert "pyapi_opt_PyRun_StringFlags" in asm_text

    cp_proc = subprocess.run([str(cp_exe)], cwd=str(cp_exe.parent), capture_output=True, text=True, timeout=15)
    assert cp_proc.returncode == 0, cp_proc.stderr
    assert cp_proc.stdout.strip() == str(sum(range(700)))

    pure_src_text = (
        "def main() -> int:\n"
        + "".join(f"    x{i}: int = {i % 7}\n" for i in range(700))
        + "    return " + " + ".join(f"x{i}" for i in range(700)) + "\n"
        + "print(main())\n"
    )
    pure_art = PureFasmgBackend("win64").generate_pure_exe(pure_src_text)
    assert "cmp dword [r10], 0" in pure_art.asm_code
    assert "cmp dword [rsp], 0" in pure_art.asm_code
    pure_exe = tmp_path / "pure_big.exe"
    ok_p, log_p = FasmRunner().assemble_fasmg(pure_art.asm_code, str(pure_exe))
    assert ok_p, log_p
    p_proc = subprocess.run([str(pure_exe)], capture_output=True, text=True, timeout=15)
    assert p_proc.returncode == 0, p_proc.stderr
    assert p_proc.stdout.strip() == str(sum(i % 7 for i in range(700)))


def test_aarch64_classes_closures_generators_const_init_and_codesign(tmp_path: Path, monkeypatch):
    """AArch64 backend preserves body_func across class name load and emits full closure/generator/const-init helpers."""
    src = """
class Meta(type):
    def __new__(mcs, name, bases, ns, flag=1):
        return super().__new__(mcs, name, bases, ns)

class Guarded(metaclass=Meta, flag=7):
    def greet(self, who="world"):
        return f"hi {who}"

class Child(Guarded):
    def greet(self, who="arm"):
        return super().greet(who)

def make_closure(scale=2, *, offset=1):
    def inner(x, y=3, *args, k=4, **kwargs):
        return (scale, offset, x, y, args, k, kwargs)
    return inner

def gen(items):
    with Guarded():
        yield from items

async def coro(val):
    return val + 1
"""
    mod = ir.lower_python_to_ir(src, module_name="arm_sem")
    prog = ir.IRProgram(modules={"arm_sem": mod}, entry_module="arm_sem", all_functions=dict(mod.functions))

    for tgt in ("macos-arm64", "linux-arm64"):
        be = AArch64Backend(tgt)
        blob, asm_s = (
            be.generate_macos_arm64_macho(prog, runtime_rel_dir="_runtime")
            if tgt == "macos-arm64"
            else be.generate_linux_arm64_elf(prog, runtime_rel_dir="_runtime")
        )
        assert len(blob) > 0
        for sym in (
            "_pyfasm_init_consts:",
            "_pyfasm_init_gen_types:",
            "_pyfasm_make_gen_obj:",
            "_pyfasm_gen_iter:",
            "_pyfasm_gen_next:",
            "_pyfasm_gen_send:",
            "_pyfasm_gen_throw:",
            "_pyfasm_gen_close:",
            "_pyfasm_build_class:",
            "_pyfasm_bind_call:",
            "_pyfasm_cstr_init_table:",
            "_pyfasm_exe_path_u8:",
        ):
            assert sym.rstrip(":") in asm_s, f"Missing {sym} in {tgt} asm"

        # Ensure class builder receives body_func in x0 directly before `bl _pyfasm_build_class` (not clobbered by name)
        lines = asm_s.splitlines()
        call_idxs = [idx for idx, ln in enumerate(lines) if ln.strip() == "bl _pyfasm_build_class"]
        assert len(call_idxs) >= 3
        for idx in call_idxs:
            window = "\n".join(lines[max(0, idx - 8) : idx])
            assert "ldr x1, [x29" in window and ("ldr x0, [x29" in window or "mov x0, x" in window)

    # Verify ProjectCompiler calls codesign for macos-arm64 standalone executables when on Darwin
    fake_bin = tmp_path / "arm64_app"
    fake_bin.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 64)
    seen_cmds: list[list[str]] = []
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/codesign" if name == "codesign" else None)

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr("subprocess.run", lambda cmd, **kw: seen_cmds.append(list(cmd)) or _Proc())
    note = ProjectCompiler._postprocess_executable(fake_bin, "macos-arm64")
    assert "codesign: ad-hoc signed" in note
    assert any(cmd[-1] == str(fake_bin) and "--sign" in cmd for cmd in seen_cmds)




def test_aarch64_import_module_fromlist_increfs_item_not_tuple():
    """ImportModule with from_list must incref the item string in x0 before moving to x2 for PyTuple_SetItem."""
    from pyfasm import ir
    from pyfasm.aarch64_backend import AArch64Backend

    prog = ir.lower_project_to_ir_program(
        [("__main__", "from pathlib import Path\nprint(Path('.').name)\n", "im_test.py", False)],
        entry_module="__main__",
    )
    backend = AArch64Backend("macos-arm64")
    _macho, asm_text = backend.generate_macos_arm64_macho(prog)

    fn_start = asm_text.index("_pyfasm_fn___init_module__:")
    fn_end = asm_text.index("_pyfasm_fn_end___init_module__:", fn_start)
    init_asm = asm_text[fn_start:fn_end].splitlines()

    found_checked = False
    for idx, line in enumerate(init_asm):
        if "ldr x16, [x16, #544]" in line:  # PyTuple_SetItem
            window = "\n".join(init_asm[max(0, idx - 12) : idx])
            assert "bl _pyfasm_xincref" in window, window
            assert "mov x2, x0" in window, window
            assert "mov w2," not in window and "ldr x2, [x2" not in window, window
            xinc_idx = max(j for j in range(max(0, idx - 12), idx) if "bl _pyfasm_xincref" in init_asm[j])
            pre_xinc = "\n".join(init_asm[max(0, xinc_idx - 12) : xinc_idx])
            assert "adrp x2, _pyco_s_" not in pre_xinc, pre_xinc
            assert "_pyco_s_" in pre_xinc, pre_xinc
            found_checked = True
    assert found_checked, "Expected PyTuple_SetItem sequence for from_list in __init_module__"


def test_aarch64_assign_pyobj_stores_before_xdecref():
    """_assign_pyobj must store new PYOBJ before calling _pyfasm_xdecref so C deallocators cannot clobber volatile regs."""
    from pyfasm import ir
    from pyfasm.aarch64_backend import AArch64Backend

    src = """
def f(items):
    for it in items:
        x = it.upper()
    return 0
"""
    prog = ir.lower_project_to_ir_program([("__main__", src, "ap_test.py", False)], entry_module="__main__")
    backend = AArch64Backend("macos-arm64")
    _macho, asm_text = backend.generate_macos_arm64_macho(prog)

    fn_start = asm_text.index("_pyfasm_fn_fn_f:")
    fn_end = asm_text.index("_pyfasm_fn_end_fn_f:", fn_start)
    fn_lines = asm_text[fn_start:fn_end].splitlines()

    saw_assign = False
    for idx, line in enumerate(fn_lines):
        if line.strip().startswith("mov x11, x0"):
            nxt = [ln.strip() for ln in fn_lines[idx + 1 : idx + 5]]
            assert nxt[0].startswith("ldr x0, [x29, #"), nxt
            assert nxt[1].startswith("str x11, [x29, #"), nxt
            assert nxt[2] == "bl _pyfasm_xdecref", nxt
            saw_assign = True
    assert saw_assign
