"""Comprehensive verification tests for pyfasm verify engine, optimizer passes, Conda/atomic packaging, and fasmg.darwin."""
from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import subprocess
import sys

import pytest

from pyfasm import cli, ir
from pyfasm.aarch64_backend import AArch64Backend
from pyfasm.fasmg_backend import FasmgPythonBackend
from pyfasm.ir_opt import compute_scalar_stack_groups, optimize_ir_module
from pyfasm.pure_fasmg_backend import PureFasmgBackend
from pyfasm.python_runtime import WindowsPythonRuntime
from pyfasm.verifier import (
    audit_assembly_invariants,
    audit_binary_structure,
    verify_compiler_selfcheck,
    verify_target,
)


def test_audit_assembly_invariants_catches_injected_clobbers():
    bad_arm64 = """
_pyfasm_fn_bad:
    mov x11, x0
    ldr x0, [x29, #40]
    bl _pyfasm_xdecref
    str x11, [x29, #40]
    ret
_pyfasm_fn_end_bad:
"""
    res_arm = audit_assembly_invariants(bad_arm64, arch="arm64")
    assert len(res_arm) == 1 and res_arm[0].status == "fail"
    assert "x11" in res_arm[0].details

    bad_x64 = """
_pyfasm_fn_badx64:
    mov r10, rax
    call _pyfasm_xdecref
    mov qword [rbp - 40], r10
    ret
"""
    res_x64 = audit_assembly_invariants(bad_x64, arch="x64")
    assert len(res_x64) == 1 and res_x64[0].status == "fail"
    assert "r10" in res_x64[0].details


def test_ir_opt_unbox_bool_from_scalar_and_mixed_cmp():
    src = """
def int_truth(x: int) -> int:
    if x:
        return 1
    return 0

def float_truth(y: float) -> int:
    if y:
        return 1
    return 0

def mixed_cmp(flag: bool, n: int) -> bool:
    return flag == n
"""
    mod = ir.lower_python_to_ir(src, optimize=False)
    optimize_ir_module(mod)
    for fname in ("fn_int_truth", "fn_float_truth"):
        fn_t = mod.functions[fname]
        all_insts = [inst for b in fn_t.blocks.values() for inst in b.instructions]
        assert not any(isinstance(i, ir.Box) for i in all_insts), (fname, all_insts)
        assert not any(isinstance(i, ir.Unbox) for i in all_insts), (fname, all_insts)
        assert any(isinstance(i, ir.ScalarCmp) and i.op == "!=" for i in all_insts)

    fn_mix = mod.functions["fn_mixed_cmp"]
    mix_insts = [inst for b in fn_mix.blocks.values() for inst in b.instructions]
    assert not any(isinstance(i, ir.Box) for i in mix_insts)
    assert any(isinstance(i, ir.BoolToInt) for i in mix_insts)
    assert any(isinstance(i, ir.ScalarCmp) and i.op == "==" for i in mix_insts)


def test_compute_scalar_stack_groups_coalesces_disjoint_temps():
    fn = ir.IRFunction(name="t_coal", py_name="t_coal", module_name="__main__", params=[], return_type=ir.IRType.INT64)
    b0 = fn.add_block("entry")
    s1 = fn.new_slot("a", ir.IRType.INT64)
    s2 = fn.new_slot("b", ir.IRType.INT64)
    s3 = fn.new_slot("c", ir.IRType.INT64)
    s4 = fn.new_slot("d", ir.IRType.INT64)
    b0.instructions = [
        ir.ConstInt(dst=s1, value=1),
        ir.ScalarUnaryOp(dst=s2, op="-", operand=s1),
        ir.ConstInt(dst=s3, value=2),
        ir.ScalarUnaryOp(dst=s4, op="-", operand=s3),
        ir.Return(value=s4),
    ]
    groups = compute_scalar_stack_groups(fn, set())
    assert len(set(groups.values())) < 4


def test_backends_emit_const_box_cache_and_cached_global_lookup():
    src = """
class Box:
    val = 7

def use_consts(obj, flag: bool):
    zero = 0
    neg = -0.0
    t = True
    return len([zero, neg, t, obj.val, Box])
"""
    mod = ir.lower_python_to_ir(src, module_name="__main__", auto_call_main=False, optimize=True)
    prog = ir.IRProgram(modules={"__main__": mod}, entry_module="__main__", all_functions=dict(mod.functions))

    asm_x64 = FasmgPythonBackend(target="win64").generate_program_exe(prog, target="win64")
    assert "_pyco_i_" in asm_x64
    assert "_pyco_f_" in asm_x64
    assert "_pyco_tf_1" in asm_x64
    assert "_pyfasm_get_global_cached" in asm_x64
    assert "PyDict_GetItem" in asm_x64
    assert "cmp qword [r12 + 16], 0" in asm_x64
    assert audit_assembly_invariants(asm_x64, arch="x64")[0].status == "pass"

    _elf, arm_s = AArch64Backend("macos-arm64").generate_macos_arm64_macho(prog)
    assert "_pyfasm_scalar_const_table" in arm_s
    assert "_pyco_i_" in arm_s
    assert "_pyfasm_get_global_cached" in arm_s
    assert audit_assembly_invariants(arm_s, arch="arm64")[0].status == "pass"


def test_fasmg_darwin_and_pure_fasmg_macos_headers():
    repo_root = Path(__file__).resolve().parents[1]
    fasmg_darwin = repo_root / "src" / "pyfasm" / "bin" / "fasmg.darwin"
    assert fasmg_darwin.is_file()
    data = fasmg_darwin.read_bytes()
    magic, cputype = struct.unpack_from("<2I", data, 0)
    assert magic == 0xFEEDFACF
    assert cputype == 0x01000007

    art = PureFasmgBackend(target="macos").generate_pure_exe("def main() -> int:\n    return 0\n")
    assert "MachO.Settings.HeaderPad = 1024" in art.asm_code
    assert "MachO.command 32h" in art.asm_code


def test_conda_runtime_collector_and_bom_source_handling(tmp_path: Path):
    base = tmp_path / "conda_py"
    site = base / "Lib" / "site-packages"
    for p, blob in {
        base / "python.exe": b"py",
        base / "python312.dll": b"dll",
        base / "conda-meta" / "history": b"conda",
        base / "Library" / "bin" / "libcrypto-3-x64.dll": b"crypto",
        base / "Library" / "ssl" / "cacert.pem": b"cert",
        base / "Library" / "lib" / "tcl8.6" / "init.tcl": b"tcl",
        base / "Lib" / "encodings" / "__init__.py": b"",
        site / "demo.py": b"x = 1",
    }.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(blob)

    rt = object.__new__(WindowsPythonRuntime)
    rt.base = base
    rt.is_conda = True
    rt.project = tmp_path / "proj"
    rt.entry = rt.project / "main.py"
    rt.info = {"stdlib": str(base / "Lib"), "sites": [str(site)], "search_paths": []}
    files = {arc: src.read_bytes() for src, arc in rt.files()}
    assert files["_runtime/Library/bin/libcrypto-3-x64.dll"] == b"crypto"
    assert files["_runtime/Library/ssl/cacert.pem"] == b"cert"
    assert files["_runtime/tcl/tcl8.6/init.tcl"] == b"tcl"
    assert "Library\\bin" in WindowsPythonRuntime.runner("main.py", False)

    # Ensure UTF-8 BOM in source file lowers and analyzes without SyntaxError
    bom_py = tmp_path / "bom_app.py"
    bom_py.write_bytes(b"\xef\xbb\xbfdef main() -> int:\n    return 7\n")
    mod = ir.lower_python_to_ir(bom_py.read_text(encoding="utf-8"), source_path=str(bom_py))
    assert "fn_main" in mod.functions


def test_verifier_selfcheck_package_and_cli_json(tmp_path: Path, monkeypatch, capsys):
    sc = verify_compiler_selfcheck()
    assert sc.passed, sc.format_text()

    ok_rep = verify_target("json", is_package=True, include_stdlib=False, probe_expr="mod.dumps([1, 2])")
    assert ok_rep.passed, ok_rep.format_text()

    miss_rep = verify_target("pyfasm_nonexistent_pkg_999", is_package=True, include_stdlib=False)
    assert not miss_rep.passed

    bom_proj = tmp_path / "bom_proj"
    bom_proj.mkdir()
    (bom_proj / "main.py").write_bytes(b"\xef\xbb\xbfprint('bom-ok')\n")
    proj_rep = verify_target(str(bom_proj), include_stdlib=False)
    assert proj_rep.passed, proj_rep.format_text()

    monkeypatch.setattr(sys, "argv", ["pyfasm", "verify", "--self-check", "--json"])
    rc = cli.main()
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["counts"]["fail"] == 0
    assert "pyfasm64" in payload["compiler_version"]
    assert payload["library_version"]
    assert payload["python_version"]


def test_bug_reports_include_compiler_library_and_python_versions(tmp_path: Path, monkeypatch, capsys):
    from pyfasm import __version__
    from pyfasm.compiler import PyFasmCompiler

    # 1. Library verification failure (missing/buggy package + installed package with version)
    miss_rep = verify_target("pyfasm_nonexistent_pkg_999", is_package=True, include_stdlib=False)
    assert not miss_rep.passed
    miss_txt = miss_rep.format_text()
    assert f"Compiler=pyfasm64 {__version__}" in miss_txt
    assert "Library=pyfasm_nonexistent_pkg_999" in miss_txt
    assert "Python=" in miss_txt
    assert "[Bug Info]" in miss_txt
    miss_dict = miss_rep.to_dict()
    assert miss_dict["compiler_version"] == f"pyfasm64 {__version__}"
    assert "pyfasm_nonexistent_pkg_999" in miss_dict["library_version"]
    assert miss_dict["python_version"]

    # 2. Installed library failure includes exact package version + compiler + Python
    fake_pkg = tmp_path / "demo_buggy_lib"
    fake_pkg.mkdir()
    (fake_pkg / "__init__.py").write_text('__version__ = "9.8.7"\ndef fail():\n    raise ValueError("lib-bug")\n', encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    lib_rep = verify_target("demo_buggy_lib", is_package=True, include_stdlib=False, probe_expr="mod.fail()")
    assert not lib_rep.passed
    lib_txt = lib_rep.format_text()
    assert f"Compiler=pyfasm64 {__version__}" in lib_txt
    assert "Library=demo_buggy_lib 9.8.7" in lib_txt
    assert "Python=" in lib_txt
    assert "[Bug Info]" in lib_txt

    # 3. Compiler error log (DiagnosticReport.format_all) carries Compiler + Library + Python
    bad_src = tmp_path / "bad_with_pytest.py"
    bad_src.write_text("import pytest\ndef broken(:\n    pass\n", encoding="utf-8")
    ok, _, log = PyFasmCompiler().compile_file(str(bad_src), keep_asm=False)
    assert not ok
    assert f"Compiler=pyfasm64 {__version__}" in log
    assert f"Library=pytest {pytest.__version__}" in log
    assert "Python=" in log

    # 4. Unhandled internal compiler crash in CLI prints [PyFASM COMPILER BUG] banner with all 3 versions
    def _boom(*args, **kwargs):
        raise RuntimeError("simulated internal compiler bug")

    monkeypatch.setattr("pyfasm.cli.PyFasmCompiler.compile_file", _boom)
    monkeypatch.setattr(sys, "argv", ["pyfasm", "compile", str(bad_src), "--profile", "pure-fasmg"])
    assert cli.main() == 1
    captured_err = capsys.readouterr().err
    assert "[PyFASM COMPILER BUG]" in captured_err
    assert f"Compiler=pyfasm64 {__version__}" in captured_err
    assert f"Library=pytest {pytest.__version__}" in captured_err
    assert "Python=" in captured_err


def test_verifier_ignores_compiled_marker_and_cli_defaults_to_compiled_python(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    from pyfasm.verifier import _build_package_probe_script

    probe = _build_package_probe_script("demo_pkg", extra_expr="mod.greet()")
    assert "'__compiled__'" in probe

    pkg_dir = tmp_path / "demo_ok_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text(
        '__version__ = "1.2.3"\ndef greet():\n    return 42\n',
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    ok_pkg_rep = verify_target("demo_ok_pkg", is_package=True, include_stdlib=False, probe_expr="mod.greet()")
    assert ok_pkg_rep.passed, ok_pkg_rep.format_text()

    # Interactive/long-running script timeouts yield a clean skip instead of crashing
    slow_py = tmp_path / "gui_loop.py"
    slow_py.write_text("import time\ntime.sleep(0.5)\n", encoding="utf-8")

    orig_run = subprocess.run

    def _timeout_on_script(cmd, *args, **kwargs):
        if len(cmd) >= 2 and str(slow_py) in str(cmd[1]):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=60)
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr("pyfasm.verifier.subprocess.run", _timeout_on_script)
    gui_rep = verify_target(str(slow_py), include_stdlib=False)
    assert gui_rep.passed, gui_rep.format_text()
    assert any(it.name == "differential_exec" and it.status == "skip" for it in gui_rep.items)

    # CLI defaults to compiled-python while preserving auto-pure for legacy-only flags
    assert cli._resolve_cli_profile(SimpleNamespace(profile=None, target="win64", export_fasm=None, callback_policy="terminal", optimize=False)) == "compiled-python"
    assert cli._resolve_cli_profile(SimpleNamespace(profile=None, target="dll", export_fasm=None, callback_policy="terminal", optimize=False)) == "pure"
    assert cli._resolve_cli_profile(SimpleNamespace(profile=None, target="win64", export_fasm="FASM", callback_policy="terminal", optimize=False)) == "pure"
    assert cli._resolve_cli_profile(SimpleNamespace(profile=None, target="win64", export_fasm=None, callback_policy="report", optimize=False)) == "pure"
    assert cli._resolve_cli_profile(SimpleNamespace(profile="pure-fasmg", target="win64", export_fasm=None, callback_policy="terminal", optimize=False)) == "pure-fasmg"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows concurrent onefile atomic cache test")
def test_onefile_concurrent_cold_launch_atomic_cache(tmp_path: Path):
    from pyfasm.bundler import ProjectBundler

    proj = tmp_path / "conc_app"
    proj.mkdir()
    (proj / "main.py").write_text("import sys\nprint('ok', sys.argv[1:])\n", encoding="utf-8")
    exe_out = tmp_path / "conc.exe"
    ok, binary, log = ProjectBundler().bundle(str(proj), output_exe=str(exe_out), is_gui=False, onefile=True)
    assert ok, log

    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(tmp_path / "shared_localappdata")
    p1 = subprocess.Popen([binary, "first"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    p2 = subprocess.Popen([binary, "second"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    out1, err1 = p1.communicate(timeout=45)
    out2, err2 = p2.communicate(timeout=45)
    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2
    assert out1.strip() == "ok ['first']"
    assert out2.strip() == "ok ['second']"
