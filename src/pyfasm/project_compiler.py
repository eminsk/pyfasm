"""End-to-end Python-to-FASM Project Compiler (`--profile compiled-python`).

Orchestrates:
1. Recursive dependency analysis (`package_engine.ProjectDependencyAnalyzer`) across
   the project tree and active `.venv` / target Python `site-packages`.
2. Lowering all discovered pure-Python project and third-party modules into a unified
   verified `ir.IRProgram` (excluding non-compiled `.pyd` binary extensions and stdlib).
3. Assembling native x86-64 PE64 machine code via `FasmgPythonBackend` + `FasmRunner.assemble_fasmg`
   with an embedded `sys.meta_path` Finder/Loader — zero `.py` project sources shipped.
4. Staging CPython runtime DLL, stdlib (optional/minimal), `.pyd` extensions, transitive
   DLLs, `<pkg>.libs` (delvewheel), `tcl`/`tk`, and data assets into `<out>/_runtime/`,
   plus optional single-file (`onefile`) self-extracting wrapping.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Dict, List, Optional, Sequence, Tuple
import uuid
import zipfile

from pyfasm import ir
from pyfasm.diagnostics import (
    describe_python_version,
    detect_third_party_packages_from_plan,
    extract_imported_package_names,
    format_bug_environment,
    get_compiler_version,
    resolve_library_versions,
)
from pyfasm.aarch64_backend import (
    AArch64Backend,
    CPU_SUBTYPE_ARM64_ALL,
    CPU_SUBTYPE_X86_64_ALL,
    CPU_TYPE_ARM64,
    CPU_TYPE_X86_64,
    combine_universal_macho,
    create_macos_app_bundle,
)
from pyfasm.fasm_runner import FasmRunner
from pyfasm.fasmg_backend import FasmgPythonBackend, detect_python_lib_path, normalize_backend_target, target_os_family
from pyfasm.package_engine import DependencyPlan, DiscoveredModule, ProjectDependencyAnalyzer


@dataclass
class CompileProjectResult:
    success: bool
    output_path: str
    log: str
    compiled_module_count: int = 0
    extension_count: int = 0
    asset_count: int = 0
    dll_count: int = 0
    asm_path: Optional[str] = None
    source_map_path: Optional[str] = None
    runtime_dir: Optional[str] = None
    compiler_version: str = ""
    library_version: str = ""
    python_version: str = ""


def _is_path_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _get_obj_cache_dir() -> Optional[Path]:
    """Return persistent incremental COFF64 shard object cache directory, or None if disabled."""
    if os.environ.get("PYFASM_NO_CACHE", "").strip().lower() in ("1", "true", "yes"):
        return None
    env_dir = os.environ.get("PYFASM_OBJ_CACHE")
    if env_dir:
        return Path(env_dir)
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / "pyfasm" / "obj_cache"


def _copy_tree_filtered(src_dir: Path, dst_dir: Path, skip_names: Sequence[str] = ("__pycache__", ".git", "site-packages")) -> None:
    if not src_dir.is_dir():
        return
    dst_dir.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(src_dir):
        dirs[:] = [d for d in sorted(dirs) if d not in skip_names]
        rel_root = Path(root).relative_to(src_dir)
        out_root = dst_dir / rel_root
        out_root.mkdir(parents=True, exist_ok=True)
        for fname in sorted(files):
            if fname.lower().endswith(".pyc"):
                continue
            src_f = Path(root) / fname
            dst_f = out_root / fname
            if not dst_f.exists():
                shutil.copy2(src_f, dst_f)


class ProjectCompiler:
    """Compiles full Python projects & third-party libraries into standalone FASM binaries."""

    def __init__(self, fasm_runner: Optional[FasmRunner] = None) -> None:
        self.fasm_runner = fasm_runner or FasmRunner()

    def _stage_runtime(
        self,
        plan: DependencyPlan,
        python_lib: Path,
        runtime_dir: Path,
        include_stdlib: bool = True,
        target: str = "win64",
    ) -> None:
        runtime_dir.mkdir(parents=True, exist_ok=True)
        norm_target = normalize_backend_target(target)

        # 1. Core python3XX / libpypy shared lib + MSVC / companion libraries (when local file exists)
        if python_lib.is_file():
            shutil.copy2(python_lib, runtime_dir / python_lib.name)
        if norm_target == "win64":
            for extra_name in ("python3.dll", "python3t.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
                cand = plan.python_base / extra_name
                if cand.is_file() and not (runtime_dir / extra_name).exists():
                    shutil.copy2(cand, runtime_dir / extra_name)
            for ffi_dll in sorted(plan.python_base.glob("libffi*.dll")):
                if ffi_dll.is_file() and not (runtime_dir / ffi_dll.name).exists():
                    shutil.copy2(ffi_dll, runtime_dir / ffi_dll.name)

        # 2. CPython/PyPy standard library & extensions when standalone portability is enabled
        if include_stdlib:
            ver_tag = f"python{plan.target_py_ver[0]}.{plan.target_py_ver[1]}"
            lib_candidates = [
                plan.stdlib_dir,
                plan.python_base / "Lib",
                plan.python_base / "lib" / ver_tag,
            ]
            lib_src = next((p for p in lib_candidates if p is not None and p.is_dir()), None)
            if norm_target == "win64" or plan.is_pypy:
                lib_dst = runtime_dir / "Lib"
                dyn_dst = runtime_dir / ("DLLs" if norm_target == "win64" else "lib-dynload")
            else:
                lib_dst = runtime_dir / "lib" / ver_tag
                dyn_dst = lib_dst / "lib-dynload"
            if lib_src is not None:
                _copy_tree_filtered(
                    lib_src,
                    lib_dst,
                    skip_names=("__pycache__", ".git", "site-packages", "test", "idlelib", "ensurepip"),
                )
            for pypy_extra in ("lib_pypy", "lib-python"):
                extra_dir = plan.python_base / pypy_extra
                if extra_dir.is_dir():
                    _copy_tree_filtered(extra_dir, runtime_dir / pypy_extra, skip_names=("__pycache__", ".git", "test"))
            dyn_candidates = [
                plan.dlls_dir,
                plan.python_base / "DLLs",
                plan.python_base / "lib" / ver_tag / "lib-dynload",
            ]
            for d_src in dyn_candidates:
                if d_src is not None and d_src.is_dir():
                    _copy_tree_filtered(d_src, dyn_dst, skip_names=("__pycache__",))
                    break

        # 3. Tcl/Tk runtime trees for tkinter / customtkinter / matplotlib TkAgg
        if plan.requires_tcl_tk:
            for tcl_sub in ("tcl", "lib"):
                tcl_src = plan.python_base / tcl_sub
                if tcl_src.is_dir() and tcl_sub == "tcl":
                    _copy_tree_filtered(tcl_src, runtime_dir / "tcl", skip_names=("__pycache__",))
                    break

        # 4. Discovered package `.pyd`/`.so` extensions, delvewheel DLLs, transitive native deps, assets
        for asset in [*plan.assets, *plan.dlls]:
            dst = runtime_dir / asset.rel_dest
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(asset.src, dst)

        # 5. Write `._pth` on Windows CPython (and clean POSIX `lib-dynload` on sys.path)
        if norm_target == "win64" and not plan.is_pypy:
            pth_name = f"{python_lib.stem}._pth"
            if include_stdlib:
                pth_lines = [".", "Lib", "DLLs"]
            else:
                pth_lines = [".", str((plan.stdlib_dir or (plan.python_base / "Lib")).resolve()), str((plan.dlls_dir or (plan.python_base / "DLLs")).resolve())]
            (runtime_dir / pth_name).write_text("\n".join(pth_lines) + "\n", encoding="utf-8")

    @staticmethod
    def _postprocess_executable(exe_path: Path, norm_target: str) -> str:
        """Apply POSIX executable permissions and optional macOS ad-hoc codesign."""
        os_family = target_os_family(norm_target)
        notes: List[str] = []
        if os_family in ("linux", "macos") and exe_path.is_file():
            try:
                mode = exe_path.stat().st_mode
                os.chmod(exe_path, mode | 0o755)
            except OSError:
                pass
        if sys.platform == "darwin" and os_family == "macos":
            codesign = shutil.which("codesign")
            if codesign and exe_path.is_dir() and exe_path.suffix.lower() == ".app":
                rt_res = exe_path / "Contents" / "Resources" / "_runtime"
                if rt_res.is_dir():
                    for bin_item in sorted(rt_res.rglob("*")):
                        if bin_item.is_file() and (
                            ".dylib" in bin_item.name or bin_item.suffix in (".so", ".dylib")
                        ):
                            subprocess.run(
                                [codesign, "--force", "--sign", "-", str(bin_item)],
                                capture_output=True,
                                text=True,
                            )
                proc = subprocess.run(
                    [codesign, "--force", "--sign", "-", str(exe_path)],
                    capture_output=True,
                    text=True,
                )
                if proc.returncode == 0:
                    notes.append("codesign: bundle ad-hoc signed")
                else:
                    notes.append(f"codesign warning: {(proc.stderr or proc.stdout).strip()}")
            elif codesign and os_family == "macos" and exe_path.is_file():
                proc = subprocess.run(
                    [codesign, "--force", "--sign", "-", str(exe_path)],
                    capture_output=True,
                    text=True,
                )
                if proc.returncode == 0:
                    notes.append("codesign: ad-hoc signed")
                else:
                    notes.append(f"codesign warning: {(proc.stderr or proc.stdout).strip()}")
        return "\n".join(notes)

    def _build_onefile_wrapper(
        self,
        staged_dir: Path,
        app_exe_name: str,
        output_exe: Path,
        gui: bool = False,
        icon_path: Optional[str] = None,
        target: str = "win64",
    ) -> Tuple[bool, str]:
        """Wrap staged `(app + _runtime/)` into a single self-extracting native executable."""
        from pyfasm.bundler import ProjectBundler

        norm_target = normalize_backend_target(target)
        stamp = uuid.uuid4().hex[:12]
        app_tag = "".join(c if c.isascii() and c.isalnum() else "_" for c in output_exe.stem) + "_" + stamp
        bundler = ProjectBundler(self.fasm_runner)

        if norm_target == "win64":
            (staged_dir / "run.bat").write_text(
                f'@echo off\r\n"%~dp0{app_exe_name}" %*\r\nexit /b %errorlevel%\r\n',
                encoding="utf-8",
            )
            entry_arg = str(staged_dir / app_exe_name)
        else:
            lib_env = "LD_LIBRARY_PATH" if norm_target == "linux" else "DYLD_LIBRARY_PATH"
            run_sh = staged_dir / "run.sh"
            run_sh.write_text(
                "#!/usr/bin/env sh\n"
                'HERE="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"\n'
                f'export {lib_env}="$HERE/_runtime:${{{lib_env}:-}}"\n'
                'export PYTHONHOME="${PYTHONHOME:-$HERE/_runtime}"\n'
                f'exec "$HERE/{app_exe_name}" "$@"\n',
                encoding="utf-8",
            )
            try:
                os.chmod(run_sh, 0o755)
            except OSError:
                pass
            entry_arg = str(run_sh)

        asm_code = bundler.generate_launcher_asm(
            entry_script=entry_arg,
            is_gui=gui if norm_target == "win64" else False,
            app_title=output_exe.stem,
            target=norm_target,
            onefile=True,
            build_stamp=stamp,
            icon_path=icon_path if norm_target == "win64" else None,
            project_dir=str(staged_dir),
        )
        with tempfile.TemporaryDirectory(prefix="pyfasm_1f_") as tmpd:
            tmp_p = Path(tmpd)
            asm_file = tmp_p / "stub.asm"
            ok, log = self.fasm_runner.assemble(
                asm_content=asm_code,
                output_binary=str(output_exe),
                asm_file_path=str(asm_file),
                keep_asm=False,
            )
            if not ok:
                return False, log
            zip_path = tmp_p / "payload.zip"
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                for item in sorted(staged_dir.rglob("*")):
                    if item.is_file():
                        zf.write(item, arcname=item.relative_to(staged_dir).as_posix())
            with open(output_exe, "ab") as f_out, open(zip_path, "rb") as f_zip:
                shutil.copyfileobj(f_zip, f_out)
        post = self._postprocess_executable(output_exe, norm_target)
        msg = f"onefile built ({norm_target}, {app_tag})" + (f"\n{post}" if post else "")
        return True, msg

    def compile_project(
        self,
        source_path: str | Path,
        output_binary: Optional[str | Path] = None,
        project_root: Optional[str | Path] = None,
        python_executable: Optional[str] = None,
        gui: bool = False,
        keep_asm: bool = False,
        onefile: bool = False,
        include_stdlib: bool = True,
        compile_third_party: bool = True,
        extra_search_paths: Sequence[str | Path] = (),
        icon_path: Optional[str] = None,
        target: str = "win64",
        app_bundle: bool = False,
        optimize_ir: bool = True,
    ) -> CompileProjectResult:
        """Compile a Python script or multi-module project + packages to native Win64/Linux/macOS via `fasmg`."""
        lib_ver_summary = "stdlib/none"
        comp_ver_summary = f"pyfasm64 {get_compiler_version()}"
        py_ver_summary = describe_python_version(python_executable)

        def _fail_result(msg: str) -> CompileProjectResult:
            full_log = msg
            if "[PyFASM Env]" not in full_log:
                full_log = f"{full_log}\n{format_bug_environment(compiler_version=comp_ver_summary, library_version=lib_ver_summary, python_version=py_ver_summary)}"
            return CompileProjectResult(
                success=False,
                output_path="",
                log=full_log,
                compiler_version=comp_ver_summary,
                library_version=lib_ver_summary,
                python_version=py_ver_summary,
            )

        try:
            norm_target = normalize_backend_target(target)
        except ValueError as exc:
            return _fail_result(str(exc))

        src = Path(source_path).resolve()
        if src.is_dir():
            proj_root = src
            entry_script: Optional[Path] = None
            for cand_name in ("main.py", "app.py", "run.py", "__main__.py"):
                cand = src / cand_name
                if cand.is_file():
                    entry_script = cand
                    break
            if entry_script is None:
                py_cands = sorted(src.glob("*.py"))
                entry_script = py_cands[0] if py_cands else None
            if entry_script is None:
                return _fail_result(f"Could not find entry Python script in directory: {src}")
        else:
            if not src.is_file():
                return _fail_result(f"Source file not found: {src}")
            entry_script = src
            proj_root = Path(project_root).resolve() if project_root else src.parent

        pre_pkgs = extract_imported_package_names(source_path=src if src.is_dir() else entry_script)
        if pre_pkgs:
            lib_ver_summary = resolve_library_versions(pre_pkgs[:16], python_executable=python_executable)

        os_family = target_os_family(norm_target)
        default_ext = ".exe" if os_family == "win64" else (".elf" if os_family == "linux" else (".app" if app_bundle else ".macho"))
        default_name = (proj_root.name if src.is_dir() else src.stem) + default_ext
        if output_binary:
            out_exe = Path(output_binary).resolve()
        else:
            out_exe = (proj_root / "dist" / default_name).resolve()
        is_app_bundle = os_family == "macos" and (app_bundle or out_exe.suffix.lower() == ".app")
        if is_app_bundle and out_exe.suffix.lower() != ".app":
            out_exe = Path(f"{out_exe}.app")

        analyzer = ProjectDependencyAnalyzer(
            python_executable=python_executable,
            compile_third_party=compile_third_party,
            target=norm_target,
        )
        plan = analyzer.analyze(
            entry_script=entry_script,
            project_root=proj_root,
            extra_search_paths=extra_search_paths,
        )
        plan_libs = detect_third_party_packages_from_plan(plan, python_executable=python_executable)
        if plan_libs != "stdlib/none":
            lib_ver_summary = plan_libs

        # Lower all discovered pure-Python modules to verified IRProgram
        module_sources: List[Tuple[str, str, str, bool]] = []
        for dm in plan.compiled_modules:
            if dm.source_code is None:
                continue
            module_sources.append((dm.name, dm.source_code, dm.rel_dest or f"{dm.name}.py", dm.is_package))

        try:
            prog = ir.lower_project_to_ir_program(module_sources, entry_module="__main__", optimize=optimize_ir)
        except Exception as exc:
            return _fail_result(f"IR lowering failed: {type(exc).__name__}: {exc}")

        python_lib = detect_python_lib_path(python_executable, target=norm_target)
        ver_tag = f"python{plan.target_py_ver[0]}.{plan.target_py_ver[1]}"
        extra_paths: Tuple[str, ...] = () if os_family == "win64" else (f"lib/{ver_tag}", f"lib/{ver_tag}/lib-dynload")

        # Dispatch AArch64 (`linux-arm64`, `macos-arm64`, `macos-universal`) vs x86-64 `fasmg`
        if norm_target in ("linux-arm64", "macos-arm64", "macos-universal"):
            out_exe.parent.mkdir(parents=True, exist_ok=True)
            arm_target = "linux-arm64" if norm_target == "linux-arm64" else "macos-arm64"
            arm_backend = AArch64Backend(target=arm_target)
            rt_rel_dir = "../Resources/_runtime" if is_app_bundle else "_runtime"
            if arm_target == "linux-arm64":
                bin_bytes, asm_text = arm_backend.generate_linux_arm64_elf(prog, python_lib=python_lib, runtime_rel_dir=rt_rel_dir)
                log_parts = [f"Compiled AArch64 ELF64 binary ({len(bin_bytes)} bytes)"]
            else:
                arm_bytes, asm_text = arm_backend.generate_macos_arm64_macho(prog, python_lib=python_lib, runtime_rel_dir=rt_rel_dir)
                if norm_target == "macos-universal":
                    x64_backend = FasmgPythonBackend(target="macos")
                    x64_asm = x64_backend.generate_program_exe(
                        prog, python_lib=python_lib, target="macos", extra_sys_paths=extra_paths, gui=gui, runtime_rel_dir=rt_rel_dir
                    )
                    with tempfile.TemporaryDirectory(prefix="pyfasm_univ_") as utmp:
                        x64_bin = Path(utmp) / "x64.macho"
                        ok_x64, log_x64 = self.fasm_runner.assemble_fasmg(x64_asm, str(x64_bin))
                        if not ok_x64:
                            return _fail_result(f"macOS x64 slice failed:\n{log_x64}")
                        x64_bytes = x64_bin.read_bytes()
                    bin_bytes = combine_universal_macho([
                        (CPU_TYPE_X86_64, CPU_SUBTYPE_X86_64_ALL, x64_bytes),
                        (CPU_TYPE_ARM64, CPU_SUBTYPE_ARM64_ALL, arm_bytes),
                    ])
                    log_parts = [f"Compiled Universal Mach-O (x86_64 + arm64, {len(bin_bytes)} bytes)"]
                else:
                    bin_bytes = arm_bytes
                    log_parts = [f"Compiled Apple Silicon Mach-O ARM64 ({len(bin_bytes)} bytes, SHA-256 CodeSig)"]

            asm_path_out: Optional[str] = None
            src_map_out: Optional[str] = None
            if keep_asm:
                asm_f = Path(f"{out_exe}.s")
                asm_f.write_text(asm_text, encoding="utf-8")
                asm_path_out = str(asm_f)
                map_f = Path(f"{out_exe}.pyfasm.map.json")
                map_f.write_text(json.dumps(arm_backend.get_last_source_map(), indent=2, ensure_ascii=False), encoding="utf-8")
                src_map_out = str(map_f)

            if is_app_bundle:
                with tempfile.TemporaryDirectory(prefix="pyfasm_app_rt_") as art:
                    rt_stage = Path(art) / "_runtime"
                    self._stage_runtime(plan, python_lib=python_lib, runtime_dir=rt_stage, include_stdlib=include_stdlib, target=os_family)
                    app_name = out_exe.stem or "PyFasmApp"
                    create_macos_app_bundle(
                        app_bundle_dir=out_exe,
                        executable_name=app_name,
                        executable_bytes=bin_bytes,
                        runtime_src_dir=rt_stage if rt_stage.is_dir() else None,
                        icon_path=Path(icon_path) if icon_path else None,
                    )
                post = self._postprocess_executable(out_exe, norm_target)
                if post:
                    log_parts.append(post)
                return CompileProjectResult(
                    success=True,
                    output_path=str(out_exe),
                    log="\n".join(log_parts),
                    compiled_module_count=len(prog.modules),
                    extension_count=len(plan.extension_modules),
                    asset_count=len(plan.assets),
                    dll_count=len(plan.dlls),
                    asm_path=asm_path_out,
                    source_map_path=src_map_out,
                    runtime_dir=str(out_exe / "Contents" / "Resources" / "_runtime"),
                    compiler_version=comp_ver_summary,
                    library_version=lib_ver_summary,
                    python_version=py_ver_summary,
                )

            out_exe.write_bytes(bin_bytes)
            rt_dir = out_exe.parent / "_runtime"
            self._stage_runtime(plan, python_lib=python_lib, runtime_dir=rt_dir, include_stdlib=include_stdlib, target=os_family)
            post = self._postprocess_executable(out_exe, norm_target)
            if post:
                log_parts.append(post)
            return CompileProjectResult(
                success=True,
                output_path=str(out_exe),
                log="\n".join(log_parts),
                compiled_module_count=len(prog.modules),
                extension_count=len(plan.extension_modules),
                asset_count=len(plan.assets),
                dll_count=len(plan.dlls),
                asm_path=asm_path_out,
                source_map_path=src_map_out,
                runtime_dir=str(rt_dir),
                compiler_version=comp_ver_summary,
                library_version=lib_ver_summary,
                python_version=py_ver_summary,
            )

        project_mod_names: Tuple[str, ...] = tuple(
            sorted(
                {
                    dm.name
                    for dm in plan.compiled_modules
                    if dm.source_code is not None and (dm.path is None or _is_path_within(dm.path, proj_root))
                }
                | {"__main__"}
            )
        )
        backend = FasmgPythonBackend(target=os_family)

        if onefile:
            out_exe.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="pyfasm_stage_") as stage_tmp:
                stage_dir = Path(stage_tmp)
                inner_exe = stage_dir / out_exe.name
                asm_file = stage_dir / f"{out_exe.stem}.asm"
                ok, log = self._assemble_target_binary(
                    prog=prog,
                    backend=backend,
                    python_lib=python_lib,
                    extra_paths=extra_paths,
                    gui=gui,
                    norm_target=norm_target,
                    os_family=os_family,
                    out_bin=inner_exe,
                    asm_path_out=str(asm_file) if keep_asm else None,
                    keep_asm=keep_asm,
                    project_modules=project_mod_names,
                )
                if not ok:
                    return _fail_result(log)
                self._postprocess_executable(inner_exe, norm_target)
                self._stage_runtime(
                    plan,
                    python_lib=python_lib,
                    runtime_dir=stage_dir / "_runtime",
                    include_stdlib=include_stdlib,
                    target=norm_target,
                )
                ok_1f, log_1f = self._build_onefile_wrapper(
                    staged_dir=stage_dir,
                    app_exe_name=out_exe.name,
                    output_exe=out_exe,
                    gui=gui,
                    icon_path=icon_path,
                    target=norm_target,
                )
                if not ok_1f:
                    return _fail_result(f"Onefile packaging failed:\n{log_1f}")
                return self._finish_project_build(
                    out_exe=out_exe,
                    log=log + "\n" + log_1f,
                    prog=prog,
                    plan=plan,
                    backend=backend,
                    asm_path_out=None,
                    keep_asm=keep_asm,
                    runtime_dir=None,
                    compiler_version=comp_ver_summary,
                    library_version=lib_ver_summary,
                    python_version=py_ver_summary,
                )

        # Onedir native distribution: <out_exe> + <out_exe.parent>/_runtime/
        if is_app_bundle:
            out_exe.parent.mkdir(parents=True, exist_ok=True)
            asm_path_out: Optional[str] = str(Path(f"{out_exe}.asm")) if keep_asm else None
            with tempfile.TemporaryDirectory(prefix="pyfasm_x64_app_") as atmp:
                tmp_bin = Path(atmp) / (out_exe.stem or "app")
                ok, log = self._assemble_target_binary(
                    prog=prog,
                    backend=backend,
                    python_lib=python_lib,
                    extra_paths=extra_paths,
                    gui=gui,
                    norm_target=norm_target,
                    os_family=os_family,
                    out_bin=tmp_bin,
                    asm_path_out=asm_path_out,
                    keep_asm=keep_asm,
                    project_modules=project_mod_names,
                )
                if not ok:
                    return _fail_result(log)
                rt_stage = Path(atmp) / "_runtime"
                self._stage_runtime(plan, python_lib=python_lib, runtime_dir=rt_stage, include_stdlib=include_stdlib, target=os_family)
                create_macos_app_bundle(
                    app_bundle_dir=out_exe,
                    executable_name=out_exe.stem or "PyFasmApp",
                    executable_path=tmp_bin,
                    runtime_src_dir=rt_stage if rt_stage.is_dir() else None,
                    icon_path=Path(icon_path) if icon_path else None,
                )
            return self._finish_project_build(
                out_exe=out_exe,
                log=log,
                prog=prog,
                plan=plan,
                backend=backend,
                asm_path_out=asm_path_out,
                keep_asm=keep_asm,
                runtime_dir=str(out_exe / "Contents" / "MacOS" / "_runtime"),
                compiler_version=comp_ver_summary,
                library_version=lib_ver_summary,
                python_version=py_ver_summary,
            )

        out_exe.parent.mkdir(parents=True, exist_ok=True)
        asm_path_out = str(out_exe.with_suffix(".asm")) if keep_asm else None

        ok, log = self._assemble_target_binary(
            prog=prog,
            backend=backend,
            python_lib=python_lib,
            extra_paths=extra_paths,
            gui=gui,
            norm_target=norm_target,
            os_family=os_family,
            out_bin=out_exe,
            asm_path_out=asm_path_out,
            keep_asm=keep_asm,
            project_modules=project_mod_names,
        )
        if not ok:
            return _fail_result(log)
        post = self._postprocess_executable(out_exe, norm_target)
        if post:
            log = log + "\n" + post

        rt_dir = out_exe.parent / "_runtime"
        self._stage_runtime(
            plan,
            python_lib=python_lib,
            runtime_dir=rt_dir,
            include_stdlib=include_stdlib,
            target=norm_target,
        )

        return self._finish_project_build(
            out_exe=out_exe,
            log=log,
            prog=prog,
            plan=plan,
            backend=backend,
            asm_path_out=asm_path_out,
            keep_asm=keep_asm,
            runtime_dir=str(rt_dir),
            compiler_version=comp_ver_summary,
            library_version=lib_ver_summary,
            python_version=py_ver_summary,
        )

    def _assemble_target_binary(
        self,
        *,
        prog: ir.IRProgram,
        backend: FasmgPythonBackend,
        python_lib: Optional[Path],
        extra_paths: Sequence[str],
        gui: bool,
        norm_target: str,
        os_family: str,
        out_bin: Path,
        asm_path_out: Optional[str],
        keep_asm: bool,
        project_modules: Optional[Sequence[str]] = None,
    ) -> Tuple[bool, str]:
        """Assemble monolithic PE64/ELF64/MachO64 or sharded multi-COFF Win64 binary."""
        shard_threshold = int(os.environ.get("PYFASM_SHARD_THRESHOLD", "1200") or "1200")
        if norm_target == "win64" and len(prog.all_functions) > shard_threshold and python_lib is not None:
            from concurrent.futures import ThreadPoolExecutor
            from .native_linker import link_coff64_objects_to_pe64

            boot_asm, shard_asms = backend.generate_program_pe64_sharded(
                prog,
                python_dll=python_lib,
                extra_sys_paths=extra_paths,
                gui=gui,
                runtime_rel_dir="_runtime",
                shard_funcs_limit=550,
                project_modules=project_modules,
            )
            if asm_path_out:
                Path(asm_path_out).parent.mkdir(parents=True, exist_ok=True)
                Path(asm_path_out).write_text(
                    f"; PyFASM Sharded Win64 PE64 Build ({len(shard_asms)} COFF64 shards, {len(prog.all_functions)} functions)\n"
                    + boot_asm,
                    encoding="utf-8",
                )

            cache_dir = _get_obj_cache_dir()
            fasmg_sig = ""
            if cache_dir is not None:
                try:
                    fasmg_p = Path(self.fasm_runner.locate_fasmg())
                    st = fasmg_p.stat()
                    fasmg_sig = f"{fasmg_p.name}:{st.st_size}:{st.st_mtime_ns}"
                except Exception:
                    fasmg_sig = "default"

            def _cache_key(asm_bytes: bytes) -> Optional[Path]:
                if cache_dir is None:
                    return None
                h = hashlib.sha256(
                    b"pyfasm-coff64-v2\x00" + norm_target.encode("utf-8") + b"\x00" + fasmg_sig.encode("utf-8") + b"\x00" + asm_bytes
                ).hexdigest()[:32]
                return cache_dir / h[:2] / f"{h}.obj"

            with tempfile.TemporaryDirectory(prefix="pyfasm_shards_") as shard_tmp:
                shard_dir = Path(shard_tmp)
                items: List[Tuple[str, Optional[Path], Path, Optional[Path]]] = []
                obj_paths: List[Path] = []
                cached_hits = 0

                all_sources: List[Tuple[str, str]] = [("boot", boot_asm)]
                for idx, s_asm in enumerate(shard_asms):
                    all_sources.append((f"shard_{idx}", s_asm))
                boot_asm = ""
                shard_asms.clear()

                for label, s_text in all_sources:
                    asm_bytes = s_text.replace("\r\n", "\n").encode("utf-8")
                    c_path = _cache_key(asm_bytes)
                    if c_path is not None and c_path.is_file() and c_path.stat().st_size >= 20:
                        obj_paths.append(c_path)
                        cached_hits += 1
                    else:
                        a_p = shard_dir / f"{label}.asm"
                        o_p = shard_dir / f"{label}.obj"
                        a_p.write_bytes(asm_bytes)
                        items.append((label, a_p, o_p, c_path))
                        obj_paths.append(o_p)
                all_sources.clear()

                n_shards = max(0, len(obj_paths) - 1)
                if items:
                    def _run_shard(item: Tuple[str, Optional[Path], Path, Optional[Path]]) -> Tuple[str, bool, str]:
                        label, a_p, o_p, c_path = item
                        assert a_p is not None
                        try:
                            ok_s, log_s = self.fasm_runner.assemble_fasmg_file(
                                str(a_p), str(o_p), keep_asm=False
                            )
                            if ok_s and c_path is not None and o_p.is_file():
                                try:
                                    c_path.parent.mkdir(parents=True, exist_ok=True)
                                    tmp_c = c_path.parent / f".tmp_{label}_{uuid.uuid4().hex[:8]}.obj"
                                    shutil.copy2(o_p, tmp_c)
                                    os.replace(tmp_c, c_path)
                                except OSError:
                                    pass
                            return label, ok_s, log_s
                        finally:
                            a_p.unlink(missing_ok=True)

                    cap = 4 if len(items) > 10 else 8
                    max_workers = max(1, min(len(items), os.cpu_count() or 4, cap))
                    with ThreadPoolExecutor(max_workers=max_workers) as pool:
                        results = list(pool.map(_run_shard, items))

                    for label, ok_s, log_s in results:
                        if not ok_s:
                            return False, f"fasmg shard assembly failed ({label}):\n{log_s}"

                link_coff64_objects_to_pe64(obj_paths, out_bin, gui=gui)
                return (
                    True,
                    f"Sharded Win64 COFF64 link succeeded ({n_shards} shards, {len(obj_paths)} objects, {cached_hits} cached)",
                )

        asm_code = backend.generate_program_exe(
            prog,
            python_lib=python_lib,
            target=os_family,
            extra_sys_paths=extra_paths,
            gui=gui,
            runtime_rel_dir="_runtime",
        )
        ok, log = self.fasm_runner.assemble_fasmg(
            asm_code,
            str(out_bin),
            asm_file_path=asm_path_out,
            keep_asm=keep_asm,
        )
        if not ok:
            return False, f"fasmg assembly failed:\n{log}"
        return True, log

    def _finish_project_build(
        self,
        *,
        out_exe: Path,
        log: str,
        prog: ir.IRProgram,
        plan: PackagePlan,
        backend: FasmgPythonBackend,
        asm_path_out: Optional[str],
        keep_asm: bool,
        runtime_dir: Optional[str],
        compiler_version: str = "",
        library_version: str = "",
        python_version: str = "",
    ) -> CompileProjectResult:
        src_map_out: Optional[str] = None
        if keep_asm:
            map_file = Path(f"{out_exe}.pyfasm.map.json")
            map_file.write_text(json.dumps(backend.get_last_source_map(), indent=2, ensure_ascii=False), encoding="utf-8")
            src_map_out = str(map_file)
        return CompileProjectResult(
            success=True,
            output_path=str(out_exe),
            log=log,
            compiled_module_count=len(prog.modules),
            extension_count=len(plan.extension_modules),
            asset_count=len(plan.assets),
            dll_count=len(plan.dlls),
            asm_path=asm_path_out,
            source_map_path=src_map_out,
            runtime_dir=runtime_dir,
            compiler_version=compiler_version,
            library_version=library_version,
            python_version=python_version,
        )
