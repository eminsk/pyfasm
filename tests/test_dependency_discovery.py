"""Regression tests for real project imports and environment isolation."""
from pathlib import Path
import subprocess

from pyfasm.ast_parser import AstAnalyzer
from pyfasm.compiler import PyFasmCompiler
from pyfasm.module_discovery import discover_site_packages


def _site(root: Path, name: str = ".venv") -> Path:
    path = root / name / "Lib" / "site-packages"
    path.mkdir(parents=True)
    return path


def test_nearest_environment_wins_and_editable_paths_do_not_execute(tmp_path):
    outer = _site(tmp_path)
    project = tmp_path / "project"
    inner = _site(project, "venv")
    source = project / "editable" / "src"
    source.mkdir(parents=True)
    marker = project / "executed"
    (inner / "editable.pth").write_text(
        "../../../editable/src\n"
        f"import pathlib; pathlib.Path({str(marker)!r}).touch()\n",
        encoding="utf-8",
    )
    paths = discover_site_packages(project)
    assert paths == [inner.resolve(), source.resolve()]
    assert outer.resolve() not in paths
    assert not marker.exists()


def test_native_extensions_nested_and_abi_tagged_have_diagnostics(tmp_path):
    site = _site(tmp_path)
    package = site / "vendor" / "internal"
    package.mkdir(parents=True)
    (package.parent / "__init__.py").write_text("raise RuntimeError('must not import')\n")
    (package / "core.cp315-win_amd64.pyd").write_bytes(b"MZ")
    (site / "single.cp315-win_amd64.pyd").write_bytes(b"MZ")
    entry = tmp_path / "main.py"
    entry.write_text("import vendor\nimport single\nprint(42)\n")
    ok, report = PyFasmCompiler().check_file(str(entry), strict=True)
    assert not ok
    imports = [d for d in report.errors if d.code == "E2005"]
    assert len(imports) == 2
    assert {d.lineno for d in imports} == {1, 2}


def test_missing_unused_import_is_rejected_in_strict_mode(tmp_path):
    entry = tmp_path / "main.py"
    entry.write_text("import not_installed_pyfasm_test_dependency\nprint(42)\n")
    ok, report = PyFasmCompiler().check_file(str(entry), strict=True)
    assert not ok
    assert any(d.code == "E2006" and d.lineno == 1 for d in report.errors)


def test_editable_pure_python_package_is_compiled(tmp_path):
    site = _site(tmp_path)
    source = tmp_path / "vendor" / "src"
    source.mkdir(parents=True)
    (source / "editable_math.py").write_text("def answer():\n    return 42\n")
    (site / "editable.pth").write_text(str(source), encoding="utf-8")
    # An unrelated binary module must not prevent compiling a top-level .py file.
    (site / "unrelated.cp315-win_amd64.pyd").write_bytes(b"MZ")
    entry = tmp_path / "main.py"
    entry.write_text("from editable_math import answer\nprint(answer())\n")
    ok, report = PyFasmCompiler().check_file(str(entry), strict=True)
    assert ok, report.format_all()
    parsed = AstAnalyzer(tmp_path).parse_file(entry)
    assert str(source / "editable_math.py") in parsed.source_files
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), keep_asm=False, strict=True)
    assert ok, log
    result = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0
    assert result.stdout.strip() == "42"


def test_site_package_semantics_are_validated(tmp_path):
    site = _site(tmp_path)
    (site / "async_vendor.py").write_text("async def fetch():\n    return 42\n")
    entry = tmp_path / "main.py"
    entry.write_text("import async_vendor\nprint(42)\n")
    ok, report = PyFasmCompiler().check_file(str(entry))
    assert not ok
    assert any(d.code == "E2001" and d.file_path.endswith("async_vendor.py") for d in report.errors)


def test_relative_parent_import_and_from_package_submodule(tmp_path):
    package = tmp_path / "package"
    nested = package / "nested"
    nested.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (nested / "__init__.py").write_text("")
    helper = package / "helper.py"
    helper.write_text("def parent_value():\n    return 42\n")
    # The same filename in the nested directory must not capture `..helper`.
    (nested / "helper.py").write_text("def wrong_value():\n    return 99\n")
    worker = nested / "worker.py"
    worker.write_text("from ..helper import parent_value\ndef value():\n    return parent_value()\n")
    entry = tmp_path / "main.py"
    entry.write_text("from package.nested import worker\nprint(worker.value())\n")
    parsed = AstAnalyzer(tmp_path).parse_file(entry)
    assert str(helper) in parsed.source_files
    assert str(worker) in parsed.source_files
    assert str(nested / "helper.py") not in parsed.source_files
    ok, report = PyFasmCompiler().check_file(str(entry), strict=True)
    assert ok, report.format_all()
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), keep_asm=False, strict=True)
    assert ok, log
    result = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0
    assert result.stdout.strip() == "42"


def test_src_layout_local_module_is_found(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "local_math.py").write_text("def answer():\n    return 42\n")
    entry = tmp_path / "main.py"
    entry.write_text("from local_math import answer\nprint(answer())\n")
    ok, report = PyFasmCompiler().check_file(str(entry), strict=True)
    assert ok, report.format_all()


def test_python_source_encoding_declaration(tmp_path):
    entry = tmp_path / "main.py"
    entry.write_bytes('# coding: cp1251\nprint("Привет")\n'.encode("cp1251"))
    ok, report = PyFasmCompiler().check_file(str(entry), strict=True)
    assert ok, report.format_all()


def test_invalid_source_encoding_reports_error_instead_of_crashing(tmp_path):
    entry = tmp_path / "main.py"
    entry.write_bytes(b"print('\xff')\n")
    ok, report = PyFasmCompiler().check_file(str(entry))
    assert not ok
    assert any(d.code == "E1002" for d in report.errors)
