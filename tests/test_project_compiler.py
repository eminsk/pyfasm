"""End-to-end tests for `package_engine.py`, `project_compiler.py`, and CLI `--profile compiled-python`."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from pyfasm import cli
from pyfasm.package_engine import (
    PACKAGE_RULES,
    ProjectDependencyAnalyzer,
    collect_transitive_pe_dlls,
    inspect_pe_imports,
)
from pyfasm.project_compiler import ProjectCompiler


def test_pe_import_scanner_inspects_real_python_binaries():
    py_dir = Path(sys.base_prefix)
    dlls = sorted(py_dir.glob("python3[0-9][0-9]*.dll"))
    if not dlls:
        dlls = [d for d in sorted(py_dir.glob("python3*.dll")) if d.stem.lower() not in ("python3", "python3t")]
    assert dlls
    imports = inspect_pe_imports(dlls[0])
    low_imports = {d.lower() for d in imports}
    assert "kernel32.dll" in low_imports

    dlls_dir = py_dir / "DLLs"
    sqlite_pyd = next(dlls_dir.glob("_sqlite3*.pyd"), None)
    if sqlite_pyd is not None:
        sq_imps = {d.lower() for d in inspect_pe_imports(sqlite_pyd)}
        assert "sqlite3.dll" in sq_imps or any("sqlite" in d for d in sq_imps)
        trans = collect_transitive_pe_dlls([sqlite_pyd], [dlls_dir, py_dir])
        assert any("sqlite" in k for k in trans), f"Expected sqlite DLL in {trans}"


def test_package_manifests_and_dependency_plan_collect_assets_and_libs(tmp_path: Path):
    assert "customtkinter" in PACKAGE_RULES
    assert "assets" in PACKAGE_RULES["customtkinter"].data_dirs
    assert "pygame" in PACKAGE_RULES
    assert "numpy.libs" in PACKAGE_RULES["numpy"].delvewheel_libs

    proj = tmp_path / "proj"
    site = proj / ".venv" / "Lib" / "site-packages"
    (site / "fakeui" / "assets").mkdir(parents=True)
    (site / "fakeui.libs").mkdir(parents=True)
    (proj / ".venv" / "Scripts").mkdir(parents=True)
    # Minimal marker so find_project_venv picks up `.venv`
    (proj / ".venv" / "pyvenv.cfg").write_text("home = C:\\Python\n", encoding="utf-8")

    (proj / "main.py").write_text(
        "import json\nimport fakeui\nprint(fakeui.load_theme())\n",
        encoding="utf-8",
    )
    (site / "fakeui" / "__init__.py").write_text(
        "import json\nfrom pathlib import Path\n"
        "def load_theme():\n"
        "    return json.loads((Path(__file__).parent / 'assets' / 'theme.json').read_text())['name']\n",
        encoding="utf-8",
    )
    (site / "fakeui" / "assets" / "theme.json").write_text('{"name": "pyfasm-dark"}', encoding="utf-8")
    (site / "fakeui.libs" / "native_helper.dll").write_bytes(b"MZ_FAKE_DLL")

    analyzer = ProjectDependencyAnalyzer()
    plan = analyzer.analyze(proj / "main.py", project_root=proj)

    compiled_names = {m.name for m in plan.compiled_modules}
    assert "__main__" in compiled_names
    assert "fakeui" in compiled_names
    assert any(a.rel_dest == "fakeui/assets/theme.json" for a in plan.assets)
    assert any(d.rel_dest == "fakeui.libs/native_helper.dll" for d in plan.dlls)


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 project compiler check runs on Windows x64")
def test_project_compiler_onedir_deletes_sources_and_runs_isolated_with_assets_and_real_packages(
    tmp_path: Path,
):
    proj = tmp_path / "src_app"
    fake_site = tmp_path / "extra_site"
    (proj / "app_pkg").mkdir(parents=True)
    (fake_site / "uikit" / "assets").mkdir(parents=True)

    # Custom third-party package in site-like root with assets, @dataclass, generators & match
    (fake_site / "uikit" / "__init__.py").write_text(
        """
from dataclasses import dataclass
import json
from pathlib import Path

@dataclass
class WidgetConfig:
    title: str
    width: int = 800

def read_theme() -> str:
    cfg = Path(__file__).parent / "assets" / "theme.json"
    return json.loads(cfg.read_text(encoding="utf-8"))["theme"]

def emit_steps(n: int):
    for i in range(n):
        yield i * i
""",
        encoding="utf-8",
    )
    (fake_site / "uikit" / "assets" / "theme.json").write_text(
        '{"theme": "midnight-asm"}',
        encoding="utf-8",
    )

    # Local project module using real venv packages (`colorama`, `packaging`) too
    (proj / "app_pkg" / "__init__.py").write_text(
        "from . import logic\nVERSION_STR = logic.format_ver('2.6.0')\n",
        encoding="utf-8",
    )
    (proj / "app_pkg" / "logic.py").write_text(
        """
from packaging.version import Version
import colorama

def format_ver(s: str) -> str:
    v = Version(s)
    match v.release:
        case (maj, min_, *rest):
            return f"{maj}.{min_}+{len(rest)}:{len(colorama.Fore.GREEN) > 0}"
        case _:
            return "unknown"
""",
        encoding="utf-8",
    )
    (proj / "main.py").write_text(
        """
import json
import sys
import app_pkg
import uikit

cfg = uikit.WidgetConfig("PyFASM Studio")
res = {
    "ver": app_pkg.VERSION_STR,
    "theme": uikit.read_theme(),
    "steps": list(uikit.emit_steps(5)),
    "title": cfg.title,
    "width": cfg.width,
    "argv0_is_exe": sys.argv[0].lower().endswith(".exe"),
}
print(json.dumps(res, sort_keys=True))
""",
        encoding="utf-8",
    )

    out_dir = tmp_path / "dist_app"
    out_exe = out_dir / "studio.exe"
    compiler = ProjectCompiler()
    result = compiler.compile_project(
        source_path=proj,
        output_binary=out_exe,
        gui=False,
        include_stdlib=False,  # fast hermetic check reusing host stdlib path or `_runtime` assets
        extra_search_paths=[fake_site],
    )
    assert result.success, result.log
    assert out_exe.is_file()
    assert (out_dir / "_runtime" / "uikit" / "assets" / "theme.json").is_file()
    assert result.compiled_module_count >= 20  # __main__, app_pkg, app_pkg.logic, uikit, packaging/*, colorama/*

    # Delete original Python sources and extra site completely before launching binary!
    shutil.rmtree(proj)
    shutil.rmtree(fake_site)
    # Zero `.py` files anywhere inside distribution directory (when include_stdlib=False)!
    assert not list(out_dir.rglob("*.py"))

    proc = subprocess.run(
        [str(out_exe)],
        cwd=str(out_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert payload == {
        "argv0_is_exe": True,
        "steps": [0, 1, 4, 9, 16],
        "theme": "midnight-asm",
        "title": "PyFASM Studio",
        "ver": "2.6+1:True",
        "width": 800,
    }


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 CLI compiled-python check runs on Windows x64")
def test_cli_compile_profile_compiled_python_onedir_and_onefile(tmp_path: Path, monkeypatch):
    proj = tmp_path / "cli_proj"
    proj.mkdir()
    script = proj / "hello.py"
    script.write_text(
        "import json, math\nprint(json.dumps({'val': round(math.pi, 3)}))\n",
        encoding="utf-8",
    )

    out_onedir = tmp_path / "cli_out" / "hello.exe"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pyfasm64",
            "compile",
            str(script),
            "--profile",
            "compiled-python",
            "--no-stdlib",
            "-o",
            str(out_onedir),
        ],
    )
    rc = cli.main()
    assert rc == 0
    assert out_onedir.is_file()
    res1 = subprocess.run([str(out_onedir)], capture_output=True, text=True, timeout=20)
    assert res1.returncode == 0, res1.stderr
    assert json.loads(res1.stdout) == {"val": 3.142}

    # Test single-file mode (`--onefile`)
    out_onefile = tmp_path / "cli_single.exe"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pyfasm64",
            "compile",
            str(script),
            "--profile",
            "compiled-python",
            "--onefile",
            "--no-stdlib",
            "-o",
            str(out_onefile),
        ],
    )
    rc2 = cli.main()
    assert rc2 == 0
    assert out_onefile.is_file()
    res2 = subprocess.run([str(out_onefile)], capture_output=True, text=True, timeout=30)
    assert res2.returncode == 0, res2.stderr
    assert json.loads(res2.stdout) == {"val": 3.142}


@pytest.mark.skipif(sys.platform != "win32", reason="PE64 C-extension and CLI argv check runs on Windows x64")
def test_project_compiler_binary_pyd_submodule_transitive_dll_and_cli_argv(tmp_path: Path):
    dlls_dir = Path(sys.base_prefix) / "DLLs"
    sqlite_pyd = next(dlls_dir.glob("_sqlite3*.pyd"), None)
    if sqlite_pyd is None:
        pytest.skip("_sqlite3.pyd not present in host Python DLLs")

    proj = tmp_path / "ext_proj"
    site = tmp_path / "ext_site"
    (site / "cextpkg").mkdir(parents=True)
    proj.mkdir(parents=True)

    # Pure-Python package compiled to FASM wrapping a real compiled `.pyd` binary submodule
    shutil.copy2(sqlite_pyd, site / "cextpkg" / sqlite_pyd.name)
    (site / "cextpkg" / "__init__.py").write_text(
        """
from . import _sqlite3

def run_query(q: str):
    con = _sqlite3.connect(":memory:")
    cur = con.cursor()
    rows = cur.execute(q).fetchall()
    con.close()
    return [list(r) for r in rows]
""",
        encoding="utf-8",
    )
    (proj / "app.py").write_text(
        """
import json
import sys
import cextpkg

res = {
    "args": sys.argv[1:],
    "rows": cextpkg.run_query("SELECT 6 * 7, 'fasm'"),
    "pyd": cextpkg._sqlite3.__file__.replace("\\\\", "/").endswith(".pyd"),
}
print(json.dumps(res, sort_keys=True))
""",
        encoding="utf-8",
    )

    out_dir = tmp_path / "ext_dist"
    out_exe = out_dir / "cext_app.exe"
    res = ProjectCompiler().compile_project(
        source_path=proj / "app.py",
        output_binary=out_exe,
        include_stdlib=False,
        extra_search_paths=[site],
    )
    assert res.success, res.log
    assert res.extension_count >= 1
    assert (out_dir / "_runtime" / "cextpkg" / sqlite_pyd.name).is_file()
    # Transitive DLL (e.g. sqlite3.dll) must be discovered by PE scanner and staged cleanly
    assert res.dll_count >= 1 or any("sqlite" in p.name.lower() for p in (out_dir / "_runtime").glob("*.dll"))

    shutil.rmtree(proj)
    shutil.rmtree(site)

    proc = subprocess.run(
        [str(out_exe), "--flag", "hello world", "42"],
        cwd=str(out_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=25,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "args": ["--flag", "hello world", "42"],
        "pyd": True,
        "rows": [[42, "fasm"]],
    }


@pytest.mark.skipif(sys.platform != "win32", reason="Portable stdlib build check runs on Windows x64")
def test_project_compiler_portable_include_stdlib_py312(tmp_path: Path):
    py312 = Path(sys.base_prefix).parent / "cpython-3.12-windows-x86_64-none" / "python.exe"
    if not py312.is_file():
        pytest.skip("CPython 3.12 not installed alongside 3.15")

    proj = tmp_path / "p312"
    proj.mkdir()
    (proj / "main.py").write_text(
        "import json, sys, tkinter\n"
        "t = tkinter.Tcl()\n"
        "print(json.dumps({'ver': list(sys.version_info[:2]), 'tcl': t.eval('expr {21 * 2}')}, sort_keys=True))\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "dist312"
    out_exe = out_dir / "portable312.exe"
    res = ProjectCompiler().compile_project(
        source_path=proj,
        output_binary=out_exe,
        python_executable=str(py312),
        include_stdlib=True,
    )
    assert res.success, res.log
    assert (out_dir / "_runtime" / "python312._pth").is_file()
    assert (out_dir / "_runtime" / "tcl").is_dir()

    shutil.rmtree(proj)
    # Run standalone with PYTHONHOME/PYTHONPATH stripped!
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONHOME", "PYTHONPATH", "TCL_LIBRARY", "TK_LIBRARY")}
    proc = subprocess.run([str(out_exe)], cwd=str(out_dir), env=env, capture_output=True, text=True, timeout=25)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"tcl": "42", "ver": [3, 12]}
