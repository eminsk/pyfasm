"""
Unit tests for PyFASM ProjectBundler.
"""
import os
import sys
import tempfile
import zipfile
import subprocess
from pathlib import Path
import pytest
from pyfasm.bundler import ProjectBundler


def test_payload_write_failure_removes_partial_executable(tmp_path, monkeypatch):
    project = tmp_path / 'project'
    project.mkdir()
    (project / 'main.py').write_text('print(42)\n')
    output = tmp_path / 'application.exe'

    import shutil
    original_copy = shutil.copyfileobj

    def no_space(source, destination, *args, **kwargs):
        if getattr(destination, 'name', None) == str(output):
            raise OSError(28, 'No space left on device')
        return original_copy(source, destination, *args, **kwargs)

    monkeypatch.setattr('pyfasm.bundler.shutil.copyfileobj', no_space)
    ok, _, log = ProjectBundler().bundle(str(project), output_exe=str(output))
    assert not ok
    assert 'free disk space' in log
    assert not output.exists()
    assert not list(tmp_path.glob('.pyfasm-payload-*.zip'))


def test_generate_launcher_asm_win64():
    bundler = ProjectBundler()
    asm = bundler.generate_launcher_asm(
        entry_script="C:/fake/app/main.py",
        is_gui=False,
        app_title="TestApp",
        target="win64",
        onefile=True,
    )
    assert "format PE64 console 5.0" in asm
    assert "TestApp" in asm
    assert "run.bat" in asm


def test_generate_launcher_asm_win64_gui():
    bundler = ProjectBundler()
    asm = bundler.generate_launcher_asm(
        entry_script="C:/fake/app/main.py",
        is_gui=True,
        app_title="TestGuiApp",
        target="win64",
        onefile=True,
    )
    assert "format PE64 GUI 5.0" in asm
    assert "STARTF_USESHOWWINDOW" in asm
    assert "SW_SHOWNORMAL" in asm
    assert "0x08000000" in asm
    assert "TestGuiApp" in asm


def test_generate_launcher_asm_linux():
    bundler = ProjectBundler()
    asm = bundler.generate_launcher_asm(
        entry_script="/home/user/app/main.py",
        is_gui=False,
        app_title="TestLinuxApp",
        target="linux",
        onefile=True,
    )
    assert "format ELF64 executable 3" in asm
    assert "TestLinuxApp" in asm
    assert "run.sh" in asm


def test_generate_launcher_asm_macos():
    bundler = ProjectBundler()
    asm = bundler.generate_launcher_asm(
        entry_script="/Users/user/app/main.py",
        is_gui=False,
        app_title="TestMacApp",
        target="macos",
        onefile=True,
    )
    assert "MH_MAGIC_64" in asm
    assert "TestMacApp" in asm


def test_bundle_minimal_project(tmp_path):
    proj_dir = tmp_path / "my_test_app"
    proj_dir.mkdir()
    main_file = proj_dir / "main.py"
    main_file.write_text("print('Bundler Test Success!')\n", encoding="utf-8")

    if sys.platform.startswith("linux"):
        target, ext = "linux", ".elf"
    elif sys.platform == "darwin":
        target, ext = "macos", ".macho"
    else:
        target, ext = "win64", ".exe"

    bundler = ProjectBundler()
    out_bin = tmp_path / f"my_test_app{ext}"
    success, out_path, log = bundler.bundle(
        project_dir=str(proj_dir),
        entry_script=str(main_file),
        output_exe=str(out_bin),
        is_gui=False,
        target=target,
        onefile=True,
    )
    assert success is True, f"Bundler failed for {target}:\n{log}"
    assert Path(out_path).exists()
    assert Path(out_path).stat().st_size > 0


def test_bundle_cross_platform_win64(tmp_path):
    proj_dir = tmp_path / "my_cross_win_app"
    proj_dir.mkdir()
    main_file = proj_dir / "main.py"
    main_file.write_text("print('Bundler Cross Win64 Success!')\n", encoding="utf-8")

    bundler = ProjectBundler()
    out_exe = tmp_path / "my_cross_win_app.exe"
    success, out_path, log = bundler.bundle(
        project_dir=str(proj_dir),
        entry_script=str(main_file),
        output_exe=str(out_exe),
        is_gui=False,
        target="win64",
        onefile=True,
    )
    assert success is True, f"Cross-compilation for win64 failed:\n{log}"
    assert Path(out_path).exists()
    assert Path(out_path).stat().st_size > 0


def test_bundle_runner_portability(tmp_path):
    """Verify run.bat and run.sh have zero hardcoded developer machine paths."""
    proj_dir = tmp_path / "my_portable_app"
    proj_dir.mkdir()
    # Mock a fake developer .venv to ensure bundler doesn't leak its path
    venv_dir = proj_dir / ".venv" / "Scripts"
    venv_dir.mkdir(parents=True)
    (venv_dir / "python.exe").write_text("", encoding="utf-8")

    main_file = proj_dir / "main.py"
    main_file.write_text("print('Portable!')\n", encoding="utf-8")

    bundler = ProjectBundler()
    out_exe = tmp_path / "my_portable_app.exe"
    success, out_path, log = bundler.bundle(
        project_dir=str(proj_dir),
        entry_script=str(main_file),
        output_exe=str(out_exe),
        is_gui=False,
        target="win64",
        onefile=True,
    )
    assert success is True

    # Check payload archive directly in the bundled binary
    with zipfile.ZipFile(str(out_path), "r") as zf:
        run_bat = zf.read("run.bat").decode("utf-8")
        run_sh = zf.read("run.sh").decode("utf-8")

        # Must not contain absolute project directory or developer machine path
        assert str(proj_dir) not in run_bat
        assert str(proj_dir) not in run_sh
        assert "C:\\proekts" not in run_bat
        assert "/proekts" not in run_sh

        # Must use relative or standard portable paths
        assert "%~dp0" in run_bat
        assert "$DIR" in run_sh


def test_clean_cache_functionality(tmp_path: Path):
    from pyfasm import PyFasmCompiler

    # Create fake project cache structure
    asm_dir = tmp_path / "asm"
    asm_dir.mkdir()
    (asm_dir / "main.asm").write_text("; asm", encoding="utf-8")

    pycache_dir = tmp_path / "__pycache__"
    pycache_dir.mkdir()
    (pycache_dir / "module.pyc").write_bytes(b"\x00" * 100)

    stamp_file = tmp_path / ".stamp_12345"
    stamp_file.write_text("1", encoding="utf-8")

    # Test dry run first
    f_count, b_freed, items = PyFasmCompiler.clean_cache(project_dir=str(tmp_path), dry_run=True)
    assert f_count >= 2
    assert b_freed > 0
    assert asm_dir.exists()
    assert pycache_dir.exists()
    assert stamp_file.exists()

    # Test actual clean
    f_count, b_freed, items = PyFasmCompiler.clean_cache(project_dir=str(tmp_path), dry_run=False)
    assert f_count >= 2
    assert not asm_dir.exists()
    assert not pycache_dir.exists()
    assert not stamp_file.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Runs the Windows launcher and host Python")
@pytest.mark.parametrize("onefile", [True, False])
def test_launcher_preserves_standard_streams_and_exit_status(tmp_path, onefile):
    project = tmp_path / "project with spaces"
    project.mkdir()
    (project / "main.py").write_text(
        "import sys\nprint('stdout marker')\nprint('stderr marker', file=sys.stderr)\nraise SystemExit(7)\n",
        encoding="utf-8",
    )
    ok, output, log = ProjectBundler().bundle(str(project), is_gui=False, onefile=onefile)
    assert ok, log
    result = subprocess.run([output], capture_output=True, text=True, timeout=30)
    assert result.returncode == 7, result.stderr
    assert result.stdout.strip() == "stdout marker"
    assert result.stderr.strip() == "stderr marker"


def test_bundle_preserves_resources_and_selected_environment(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "main.py").write_text("print(42)\n")
    environment = project / "venv"
    (environment / "Scripts").mkdir(parents=True)
    (environment / "Scripts" / "python.exe").write_bytes(b"MZ fake interpreter")
    site = environment / "Lib" / "site-packages"
    site.mkdir(parents=True)
    (site / "extension.cp315-win_amd64.pyd").write_bytes(b"MZ fake extension")
    (site / "metadata.json").write_text('{"name":"vendor"}')
    (environment / "pyvenv.cfg").write_text("home = C:/Python315\n")
    resources = {
        "intro.mp4": b"media",
        "data.zip": b"archive resource",
        "tool.exe": b"MZ tool",
        "clip.info.json": b"{}",
    }
    for name, data in resources.items():
        (project / name).write_bytes(data)
    output = tmp_path / "new output" / "application.exe"
    output.parent.mkdir()
    original_zip = output.with_suffix(".zip")
    original_zip.write_bytes(b"existing user archive")
    ok, binary, log = ProjectBundler().bundle(
        str(project), entry_script="main.py", output_exe=str(output), include_venv=True,
    )
    assert ok, log
    with zipfile.ZipFile(binary) as payload:
        for name, data in resources.items():
            assert payload.read(name) == data
        assert payload.read(".venv/Scripts/python.exe") == b"MZ fake interpreter"
        assert payload.read(".venv/Lib/site-packages/extension.cp315-win_amd64.pyd") == b"MZ fake extension"
        assert payload.read(".venv/Lib/site-packages/metadata.json") == b'{"name":"vendor"}'
        assert "venv/pyvenv.cfg" not in payload.namelist()
    assert original_zip.read_bytes() == b"existing user archive"


def test_bundle_rejects_entry_outside_project_and_invalid_target(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "main.py").write_text("print(42)\n")
    outside = tmp_path / "outside.py"
    outside.write_text("print(99)\n")
    bundler = ProjectBundler()
    ok, _, log = bundler.bundle(str(project), entry_script=str(outside))
    assert not ok and "inside" in log
    ok, _, log = bundler.bundle(str(project), target="riscv")
    assert not ok and "target" in log
    ok, _, log = bundler.bundle(str(project), include_venv=True)
    assert not ok and "environment" in log
