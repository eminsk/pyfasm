"""
Compiler API orchestrating parsing, multi-module dependency resolution, code generation, and FASM assembly.
"""
from __future__ import annotations
import ast
import os
import sys
import shutil
import tempfile
from pathlib import Path
from typing import Tuple, Optional, List, Dict, Any
from pyfasm.ast_parser import AstAnalyzer, ParsedModule
from pyfasm.codegen_x64 import X64CodeGen
from pyfasm.diagnostics import (
    DiagnosticReport,
    PyFasmCompileError,
    VALID_TARGETS,
    describe_python_version,
    extract_imported_package_names,
    extract_source_line,
    format_bug_environment,
    format_fasm_error,
    resolve_library_versions,
)
from pyfasm.fasm_runner import FasmRunner
from pyfasm.runtime_callback_checks import VALID_CALLBACK_POLICIES

VALID_PROFILES: Tuple[str, ...] = ("pure", "pure-fasmg", "compiled-python")


class PyFasmCompiler:
    """End-to-end compiler from Python to pure FASM x64 native binary."""

    def __init__(
        self,
        fasm_path: Optional[str] = None,
        include_path: Optional[str] = None,
        py_version: Optional[str | Tuple[int, int]] = None,
    ):
        self.fasm_runner = FasmRunner(fasm_path=fasm_path, include_path=include_path)
        self.last_diagnostics: DiagnosticReport = DiagnosticReport()
        if py_version is None:
            self.py_version: Tuple[int, int] = (sys.version_info.major, sys.version_info.minor)
            self.py_micro: int = sys.version_info.micro
        elif isinstance(py_version, str):
            parts = [int(p) for p in py_version.split(".")[:2]]
            self.py_version = (parts[0], parts[1])
            self.py_micro = 0
        else:
            self.py_version = py_version
            self.py_micro = 0

    @staticmethod
    def _populate_report_env(
        report: DiagnosticReport,
        source_path: Optional[Path] = None,
        python_executable: Optional[str] = None,
    ) -> None:
        pkgs = extract_imported_package_names(source_path=source_path) if source_path is not None else []
        lib_str = (
            resolve_library_versions(pkgs[:16], python_executable=python_executable)
            if pkgs
            else "stdlib/none"
        )
        report.set_environment(library_version=lib_str, python_executable=python_executable)

    @staticmethod
    def _prepare_compile_inputs(
        source_path: str,
        target: str,
        profile: str = "pure",
        callback_policy: str = "terminal",
    ) -> Tuple[DiagnosticReport, Optional[Path], Optional[Path], str]:
        report = DiagnosticReport()
        prof = (profile or "pure").strip().lower()
        if prof not in VALID_PROFILES:
            report.add_error(
                "E1003",
                f"Unsupported compilation profile '{profile}'.",
                hint=f"Choose one of the supported profiles: {', '.join(VALID_PROFILES)}.",
            )
            return report, None, None, ""
        pol = (callback_policy or "terminal").strip().lower()
        if pol not in VALID_CALLBACK_POLICIES:
            report.add_error(
                "E1003",
                f"Unsupported callback policy '{callback_policy}'.",
                hint=f"Choose one of the supported policies: {', '.join(VALID_CALLBACK_POLICIES)}.",
            )
            return report, None, None, ""

        t_low = (target or "").lower()
        if prof == "pure":
            if t_low not in VALID_TARGETS:
                report.add_error(
                    "E1003",
                    f"Unsupported compilation target '{target}'.",
                    hint=f"Choose one of the supported targets: {', '.join(VALID_TARGETS)}.",
                )
                return report, None, None, ""
        else:
            from pyfasm.fasmg_backend import normalize_backend_target

            try:
                normalize_backend_target(target)
            except ValueError:
                report.add_error(
                    "E1003",
                    f"Unsupported compilation target '{target}' for profile '{prof}'.",
                    hint="Choose win64, linux, linux-arm64, macos, macos-arm64, macos-universal, or apple.",
                )
                return report, None, None, ""

        src = Path(source_path).resolve()
        if not src.exists():
            report.add_error(
                "E1002",
                f"Source path not found: {source_path}",
                file_path=str(source_path),
                hint="Verify the input Python file or project directory path.",
            )
            return report, None, None, ""

        if src.is_dir():
            candidates = ["main.py", "app.py", "bot.py", "run.py", "index.py"]
            entry_file = None
            for cand in candidates:
                cand_p = src / cand
                if cand_p.exists():
                    entry_file = cand_p
                    break
            if not entry_file:
                py_files = sorted(list(src.glob("*.py")))
                if py_files:
                    entry_file = py_files[0]
                else:
                    report.add_error(
                        "E1002",
                        f"No Python source files (.py) found in directory: {source_path}",
                        file_path=str(src),
                        hint="Pass a `.py` entry file or add `main.py` / `app.py` to the project directory.",
                    )
                    return report, None, None, ""
            return report, entry_file, src, src.name

        return report, src, src.parent, src.stem

    @staticmethod
    def _syntax_error_diagnostic(exc: SyntaxError, source_code: str, fallback_path: str) -> None:
        return None

    @staticmethod
    def _add_syntax_error(report: DiagnosticReport, exc: SyntaxError, source_code: str, fallback_path: str) -> None:
        fpath = exc.filename or fallback_path
        src_line = extract_source_line(fpath, exc.lineno, {fpath: source_code})
        report.add_error(
            "E1001",
            f"Python syntax error: {exc.msg}",
            file_path=str(fpath),
            lineno=exc.lineno,
            col_offset=exc.offset,
            source_line=src_line,
            hint="Fix the Python syntax error before compiling.",
        )

    @staticmethod
    def _emit_ir_asm_for_sources(
        module_sources: List[Tuple[str, str, str, bool]],
        entry_module: str,
        target: str,
        gui: Optional[bool] = None,
    ) -> str:
        from pyfasm.ir import lower_project_to_ir_program
        from pyfasm.fasmg_backend import (
            FasmgPythonBackend,
            is_arm64_target,
            normalize_backend_target,
        )

        norm_target = normalize_backend_target(target)
        prog = lower_project_to_ir_program(module_sources, entry_module=entry_module, optimize=True)
        if is_arm64_target(norm_target):
            from pyfasm.aarch64_backend import AArch64Backend

            a64_t = "linux-arm64" if norm_target == "linux-arm64" else "macos-arm64"
            backend = AArch64Backend(target=a64_t)
            if a64_t == "linux-arm64":
                _, listing = backend.generate_linux_arm64_elf(prog)
            else:
                _, listing = backend.generate_macos_arm64_macho(prog)
            return listing
        backend = FasmgPythonBackend(target=norm_target)
        return backend.generate_program_exe(prog, target=norm_target, gui=bool(gui))

    def compile_source_to_asm(
        self,
        source_code: str,
        target: str = "win64",
        project_dir: Optional[str] = None,
        icon_path: Optional[str] = None,
        strict: bool = False,
        gui: Optional[bool] = None,
        py_version: Optional[str | Tuple[int, int]] = None,
        profile: str = "pure",
        callback_policy: str = "terminal",
    ) -> str:
        """Parses Python source code and returns complete FASM assembly (or AArch64 listing)."""
        report = DiagnosticReport()
        self.last_diagnostics = report
        prof = (profile or "pure").strip().lower()
        pol = (callback_policy or "terminal").strip().lower()
        if prof not in VALID_PROFILES:
            report.add_error(
                "E1003",
                f"Unsupported compilation profile '{profile}'.",
                hint=f"Choose one of the supported profiles: {', '.join(VALID_PROFILES)}.",
            )
            raise PyFasmCompileError(report)
        if pol not in VALID_CALLBACK_POLICIES:
            report.add_error(
                "E1003",
                f"Unsupported callback policy '{callback_policy}'.",
                hint=f"Choose one of the supported policies: {', '.join(VALID_CALLBACK_POLICIES)}.",
            )
            raise PyFasmCompileError(report)

        if prof == "pure":
            if (target or "").lower() not in VALID_TARGETS:
                report.add_error(
                    "E1003",
                    f"Unsupported compilation target '{target}'.",
                    hint=f"Choose one of the supported targets: {', '.join(VALID_TARGETS)}.",
                )
                raise PyFasmCompileError(report)
        else:
            from pyfasm.fasmg_backend import normalize_backend_target, target_os_family

            try:
                norm_target = normalize_backend_target(target)
            except ValueError as exc:
                report.add_error("E1003", str(exc))
                raise PyFasmCompileError(report)

            if prof == "pure-fasmg":
                from pyfasm.pure_fasmg_backend import PureFasmgBackend

                try:
                    art = PureFasmgBackend(target=target_os_family(norm_target)).generate_pure_exe(
                        source_code, source_path="<source>.py"
                    )
                    return art.asm_code
                except SyntaxError as exc:
                    self._add_syntax_error(report, exc, source_code, "<source>.py")
                    raise PyFasmCompileError(report) from exc
                except Exception as exc:
                    report.add_error("E2001", str(exc), file_path="<source>.py")
                    raise PyFasmCompileError(report) from exc

            # prof == "compiled-python"
            try:
                return self._emit_ir_asm_for_sources(
                    [("__main__", source_code, "<source>.py", False)],
                    entry_module="__main__",
                    target=norm_target,
                    gui=gui,
                )
            except SyntaxError as exc:
                self._add_syntax_error(report, exc, source_code, "<source>.py")
                raise PyFasmCompileError(report) from exc
            except Exception as exc:
                report.add_error("E2001", str(exc), file_path="<source>.py")
                raise PyFasmCompileError(report) from exc

        target_ver = self.py_version
        target_micro = self.py_micro
        if py_version is not None:
            if isinstance(py_version, str):
                parts = [int(p) for p in py_version.split(".")[:2]]
                target_ver = (parts[0], parts[1])
                target_micro = 0
            else:
                target_ver = py_version
                target_micro = 0

        analyzer = AstAnalyzer(project_root=project_dir, py_version=target_ver, py_micro=target_micro)
        parsed_mod = analyzer.parse_source(source_code)
        if gui is True:
            parsed_mod.is_gui_app = True
            parsed_mod.is_modern_gui = True
        elif gui is False:
            parsed_mod.is_gui_app = False
        report.extend(parsed_mod.diagnostics)
        if report.has_errors:
            raise PyFasmCompileError(report)

        if not icon_path and project_dir:
            cand = Path(project_dir) / "icon.ico"
            if cand.exists():
                icon_path = str(cand.resolve())
        codegen = X64CodeGen(
            parsed_mod,
            target=target,
            icon_path=icon_path,
            py_version=target_ver,
            py_micro=target_micro,
            callback_policy=pol,
        )
        asm_out = codegen.generate()
        report.extend(codegen.diagnostics)

        if strict:
            report.promote_warnings_to_errors()
        if report.has_errors:
            raise PyFasmCompileError(report)
        return asm_out

    def _run_frontend_and_codegen(
        self,
        src_file: Path,
        project_dir: Path,
        target: str,
        icon_path: Optional[str],
        report: DiagnosticReport,
        emit_full_asm: bool = False,
        gui: Optional[bool] = None,
        py_version: Optional[str | Tuple[int, int]] = None,
        callback_policy: str = "terminal",
    ) -> Tuple[Optional[ParsedModule], Optional[Dict[str, Any]], str]:
        target_ver = self.py_version
        target_micro = self.py_micro
        if py_version is not None:
            if isinstance(py_version, str):
                parts = [int(p) for p in py_version.split(".")[:2]]
                target_ver = (parts[0], parts[1])
                target_micro = 0
            else:
                target_ver = py_version
                target_micro = 0

        analyzer = AstAnalyzer(project_root=project_dir, py_version=target_ver, py_micro=target_micro)
        parsed_mod = analyzer.parse_file(src_file, project_root=project_dir)
        if gui is True:
            parsed_mod.is_gui_app = True
            parsed_mod.is_modern_gui = True
        elif gui is False:
            parsed_mod.is_gui_app = False
        report.extend(parsed_mod.diagnostics)
        if report.has_errors:
            return parsed_mod, None, ""

        asm_code = ""
        codegen = X64CodeGen(
            parsed_mod,
            target=target,
            icon_path=icon_path,
            py_version=target_ver,
            py_micro=target_micro,
            callback_policy=callback_policy,
        )
        modular_files = codegen.generate_modular()
        if emit_full_asm:
            asm_code = codegen.generate(relative_icon=True)
        report.extend(codegen.diagnostics)

        return parsed_mod, modular_files, asm_code

    def _collect_project_ir_sources(self, src_file: Path, project_dir: Path, source_is_dir: bool) -> List[Tuple[str, str, str, bool]]:
        entry_code = src_file.read_text(encoding="utf-8-sig")
        modules: List[Tuple[str, str, str, bool]] = [("__main__", entry_code, str(src_file), False)]
        if not source_is_dir:
            return modules
        skip_dirs = {"__pycache__", ".git", ".venv", "venv", "asm", "_runtime", "build", "dist", ".pytest_cache"}
        for py_path in sorted(project_dir.rglob("*.py")):
            if py_path.resolve() == src_file.resolve():
                continue
            rel = py_path.relative_to(project_dir)
            if any(part in skip_dirs for part in rel.parts[:-1]):
                continue
            is_pkg = rel.name == "__init__.py"
            parts = list(rel.with_suffix("").parts)
            if is_pkg:
                parts = parts[:-1]
            if not parts:
                continue
            mod_name = ".".join(parts)
            modules.append((mod_name, py_path.read_text(encoding="utf-8-sig"), str(py_path), is_pkg))
        return modules

    def check_file(
        self,
        source_path: str,
        target: str = "win64",
        strict: bool = False,
        gui: Optional[bool] = None,
        py_version: Optional[str | Tuple[int, int]] = None,
        profile: str = "pure",
        callback_policy: str = "terminal",
    ) -> Tuple[bool, DiagnosticReport]:
        """Validate Python syntax, semantics, and backend lowering without assembling."""
        report, src_file, project_dir, _ = self._prepare_compile_inputs(
            source_path, target, profile=profile, callback_policy=callback_policy
        )
        self.last_diagnostics = report
        self._populate_report_env(report, src_file or Path(source_path))
        if report.has_errors or src_file is None or project_dir is None:
            return False, report

        prof = (profile or "pure").strip().lower()
        if prof == "pure":
            self._run_frontend_and_codegen(
                src_file,
                project_dir,
                target,
                None,
                report,
                emit_full_asm=False,
                gui=gui,
                py_version=py_version,
                callback_policy=callback_policy,
            )
        elif prof == "pure-fasmg":
            from pyfasm.fasmg_backend import target_os_family
            from pyfasm.pure_fasmg_backend import PureFasmgBackend

            code = src_file.read_text(encoding="utf-8-sig")
            try:
                ast.parse(code, filename=str(src_file))
                PureFasmgBackend(target=target_os_family(target)).generate_pure_exe(
                    code, source_path=str(src_file)
                )
            except SyntaxError as exc:
                self._add_syntax_error(report, exc, code, str(src_file))
            except Exception as exc:
                report.add_error("E2001", str(exc), file_path=str(src_file))
        else:
            from pyfasm.ir import lower_project_to_ir_program

            source_is_dir = Path(source_path).resolve().is_dir()
            mod_sources = self._collect_project_ir_sources(src_file, project_dir, source_is_dir)
            for _mname, code, fpath, _is_pkg in mod_sources:
                try:
                    ast.parse(code, filename=fpath)
                except SyntaxError as exc:
                    self._add_syntax_error(report, exc, code, fpath)
            if not report.has_errors:
                try:
                    lower_project_to_ir_program(mod_sources, entry_module="__main__", optimize=True)
                except Exception as exc:
                    report.add_error("E2001", str(exc), file_path=str(src_file))

        if strict:
            report.promote_warnings_to_errors()
        return (not report.has_errors), report

    def emit_asm_file(
        self,
        source_path: str,
        target: str = "win64",
        icon_path: Optional[str] = None,
        strict: bool = False,
        gui: Optional[bool] = None,
        py_version: Optional[str | Tuple[int, int]] = None,
        profile: str = "pure",
        callback_policy: str = "terminal",
    ) -> Tuple[bool, str, DiagnosticReport]:
        """Generate assembly output for ``pure``, ``pure-fasmg``, or ``compiled-python``."""
        report, src_file, project_dir, _ = self._prepare_compile_inputs(
            source_path, target, profile=profile, callback_policy=callback_policy
        )
        self.last_diagnostics = report
        self._populate_report_env(report, src_file or Path(source_path))
        if report.has_errors or src_file is None or project_dir is None:
            return False, "", report

        prof = (profile or "pure").strip().lower()
        pol = (callback_policy or "terminal").strip().lower()
        asm_code = ""
        if prof == "pure":
            _pm, _mf, asm_code = self._run_frontend_and_codegen(
                src_file,
                project_dir,
                target,
                icon_path,
                report,
                emit_full_asm=True,
                gui=gui,
                py_version=py_version,
                callback_policy=pol,
            )
        elif prof == "pure-fasmg":
            from pyfasm.fasmg_backend import target_os_family
            from pyfasm.pure_fasmg_backend import PureFasmgBackend

            code = src_file.read_text(encoding="utf-8-sig")
            try:
                ast.parse(code, filename=str(src_file))
                asm_code = PureFasmgBackend(target=target_os_family(target)).generate_pure_exe(
                    code, source_path=str(src_file)
                ).asm_code
            except SyntaxError as exc:
                self._add_syntax_error(report, exc, code, str(src_file))
            except Exception as exc:
                report.add_error("E2001", str(exc), file_path=str(src_file))
        else:
            source_is_dir = Path(source_path).resolve().is_dir()
            mod_sources = self._collect_project_ir_sources(src_file, project_dir, source_is_dir)
            for _mname, code, fpath, _is_pkg in mod_sources:
                try:
                    ast.parse(code, filename=fpath)
                except SyntaxError as exc:
                    self._add_syntax_error(report, exc, code, fpath)
            if not report.has_errors:
                try:
                    asm_code = self._emit_ir_asm_for_sources(
                        mod_sources, entry_module="__main__", target=target, gui=gui
                    )
                except Exception as exc:
                    report.add_error("E2001", str(exc), file_path=str(src_file))

        if strict:
            report.promote_warnings_to_errors()
        return (not report.has_errors), (asm_code if not report.has_errors else ""), report

    def compile_project_fasmg(
        self,
        source_path: str,
        output_binary: Optional[str] = None,
        gui: Optional[bool] = None,
        keep_asm: bool = False,
        onefile: bool = False,
        python_executable: Optional[str] = None,
        include_stdlib: bool = True,
        compile_third_party: bool = True,
        icon_path: Optional[str] = None,
        target: str = "win64",
        app_bundle: bool = False,
    ) -> Tuple[bool, str, str]:
        """Compile a full Python project + packages via Dual-ABI IR + `fasmg` CPython C-ABI."""
        from pyfasm.project_compiler import ProjectCompiler

        pc = ProjectCompiler(self.fasm_runner)
        res = pc.compile_project(
            source_path=source_path,
            output_binary=output_binary,
            python_executable=python_executable,
            gui=bool(gui) if gui is not None else False,
            keep_asm=keep_asm,
            onefile=onefile,
            include_stdlib=include_stdlib,
            compile_third_party=compile_third_party,
            icon_path=icon_path,
            target=target,
            app_bundle=app_bundle,
        )
        summary = (
            f"{res.log}\nCompiled modules: {res.compiled_module_count}, "
            f"binary extensions: {res.extension_count}, assets: {res.asset_count}, dlls: {res.dll_count}"
            if res.success
            else res.log
        )
        return res.success, res.output_path, summary

    def compile_file(
        self,
        source_path: str,
        output_binary: Optional[str] = None,
        target: str = "win64",
        keep_asm: bool = True,
        export_fasm_dir: Optional[str] = None,
        icon_path: Optional[str] = None,
        strict: bool = False,
        gui: Optional[bool] = None,
        py_version: Optional[str | Tuple[int, int]] = None,
        profile: str = "pure",
        onefile: bool = False,
        python_executable: Optional[str] = None,
        include_stdlib: bool = True,
        compile_third_party: bool = True,
        app_bundle: bool = False,
        callback_policy: str = "terminal",
    ) -> Tuple[bool, str, str]:
        """
        Compiles a Python file or entire project directory into a native binary.
        Supports ``profile='pure'`` (legacy x64 subset), ``profile='pure-fasmg'``
        (zero-runtime IR + fasmg), and ``profile='compiled-python'`` (Dual-ABI IR + CPython C-ABI).
        Returns (success: bool, output_binary_path: str, log_message: str).
        """
        report, src_file, project_dir, default_stem = self._prepare_compile_inputs(
            source_path, target, profile=profile, callback_policy=callback_policy
        )
        self.last_diagnostics = report
        self._populate_report_env(report, src_file or Path(source_path), python_executable=python_executable)
        if report.has_errors or src_file is None or project_dir is None:
            return False, "", report.format_all()

        prof = (profile or "pure").strip().lower()
        pol = (callback_policy or "terminal").strip().lower()
        src = Path(source_path).resolve()

        if prof == "pure-fasmg":
            from pyfasm.fasmg_backend import target_os_family
            from pyfasm.pure_fasmg_backend import PureFasmgBackend

            os_fam = target_os_family(target)
            ext = ".exe" if os_fam == "win64" else (".elf" if os_fam == "linux" else ".macho")
            out_bin = (
                Path(output_binary).resolve()
                if output_binary
                else ((src.parent if not src.is_dir() else src) / f"{default_stem}{ext}").resolve()
            )
            code = src_file.read_text(encoding="utf-8-sig")
            backend = PureFasmgBackend(target=os_fam)
            try:
                ast.parse(code, filename=str(src_file))
                art = backend.generate_pure_exe(code, source_path=str(src_file))
            except SyntaxError as exc:
                self._add_syntax_error(report, exc, code, str(src_file))
                return False, "", report.format_all()
            except Exception as exc:
                report.add_error("E2001", str(exc), file_path=str(src_file))
                return False, "", report.format_all()
            out_bin.parent.mkdir(parents=True, exist_ok=True)
            asm_out = str(out_bin.with_suffix(".asm")) if keep_asm else None
            ok, log = self.fasm_runner.assemble_fasmg(art.asm_code, str(out_bin), asm_file_path=asm_out, keep_asm=keep_asm)
            if not ok and "[PyFASM Env]" not in log:
                log = f"{log}\n{format_bug_environment(library_version=report.library_version, python_version=report.python_version)}"
            if ok and os_fam != "win64":
                try:
                    os.chmod(out_bin, 0o755)
                except OSError:
                    pass
                if os_fam == "macos" and sys.platform == "darwin":
                    import shutil
                    import subprocess
                    cs = shutil.which("codesign")
                    if cs:
                        subprocess.run([cs, "--force", "--sign", "-", str(out_bin)], capture_output=True, check=False)
            return ok, (str(out_bin) if ok else ""), log

        if prof == "compiled-python":
            from pyfasm.fasmg_backend import normalize_backend_target

            mod_sources = self._collect_project_ir_sources(src_file, project_dir, src.is_dir())
            for _mname, code, fpath, _is_pkg in mod_sources:
                try:
                    ast.parse(code, filename=fpath)
                except SyntaxError as exc:
                    self._add_syntax_error(report, exc, code, fpath)
            if report.has_errors:
                return False, "", report.format_all()

            norm_target = normalize_backend_target(target)
            return self.compile_project_fasmg(
                source_path=source_path,
                output_binary=output_binary,
                gui=gui,
                keep_asm=keep_asm,
                onefile=onefile,
                python_executable=python_executable,
                include_stdlib=include_stdlib,
                compile_third_party=compile_third_party,
                icon_path=icon_path,
                target=norm_target,
                app_bundle=app_bundle,
            )

        if not icon_path and project_dir:
            cand = project_dir / "icon.ico"
            if cand.exists():
                icon_path = str(cand.resolve())

        _parsed_mod, modular_files, asm_code = self._run_frontend_and_codegen(
            src_file,
            project_dir,
            target,
            icon_path,
            report,
            emit_full_asm=bool(export_fasm_dir),
            gui=gui,
            py_version=py_version,
            callback_policy=pol,
        )
        if strict:
            report.promote_warnings_to_errors()
        if report.has_errors or modular_files is None:
            return False, "", report.format_all()

        if not output_binary:
            if target == "win64":
                ext = ".exe"
            elif target == "dll":
                ext = ".dll"
            elif target == "linux":
                ext = ".elf"
            elif target in ("macos", "apple"):
                ext = ".macho"
            else:
                ext = ".bin"
            out_bin = (src.parent if not src.is_dir() else src) / f"{default_stem}{ext}"
        else:
            out_bin = Path(output_binary).resolve()

        def _write_modular_dir(target_asm_dir: Path) -> Path:
            target_asm_dir.mkdir(parents=True, exist_ok=True)
            if icon_path and Path(icon_path).exists():
                try:
                    shutil.copyfile(icon_path, target_asm_dir / "icon.ico")
                except Exception:
                    pass
            for fname, m_content in modular_files.items():
                fpath = target_asm_dir / fname
                if isinstance(m_content, bytes):
                    fpath.write_bytes(m_content.replace(b"\r\r\n", b"\r\n") if not fname.lower().endswith((".ico", ".png", ".bmp", ".bin")) else m_content)
                else:
                    clean_text = m_content.replace("\r\n", "\n")
                    # Path.write_text(newline=...) requires Python 3.10+; open() works on 3.8+.
                    try:
                        with open(fpath, "w", encoding="utf-8", newline="\n") as fh:
                            fh.write(clean_text)
                    except UnicodeEncodeError:
                        with open(fpath, "w", encoding="latin-1", newline="\n") as fh:
                            fh.write(clean_text)
            return target_asm_dir / "main.asm"

        if keep_asm:
            # Modular Assembly Generation: Create clean 'asm/' directory in project folder
            asm_dir = project_dir / "asm"
            main_asm_file = _write_modular_dir(asm_dir)
            success, log = self.fasm_runner.assemble(
                asm_content=modular_files["main.asm"],
                output_binary=str(out_bin),
                asm_file_path=str(main_asm_file),
                keep_asm=True
            )
        else:
            with tempfile.TemporaryDirectory(prefix="pyfasm_asm_") as tmp_asm:
                main_asm_file = _write_modular_dir(Path(tmp_asm))
                success, log = self.fasm_runner.assemble(
                    asm_content=modular_files["main.asm"],
                    output_binary=str(out_bin),
                    asm_file_path=str(main_asm_file),
                    keep_asm=True
                )

        if not success:
            report.add(format_fasm_error(log, asm_path=str(main_asm_file)))
            return False, str(out_bin), report.format_all()

        if success and os.path.exists(out_bin):
            try:
                os.chmod(out_bin, 0o755)
            except Exception:
                pass
            if (target or "").lower() in ("macos", "apple") and sys.platform == "darwin":
                try:
                    import subprocess
                    sign = subprocess.run(
                        ["codesign", "-s", "-", "-f", str(out_bin)],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if sign.returncode != 0:
                        sign_log = (sign.stdout + sign.stderr).strip()
                        return (
                            False,
                            str(out_bin),
                            f"{log}\nAd-hoc code signing failed: {sign_log}\n{format_bug_environment(library_version=report.library_version, python_version=report.python_version)}",
                        )
                except OSError as exc:
                    return (
                        False,
                        str(out_bin),
                        f"{log}\nAd-hoc code signing failed: {exc}\n{format_bug_environment(library_version=report.library_version, python_version=report.python_version)}",
                    )

        if export_fasm_dir:
            from pyfasm.fasm_exporter import FasmExporter
            exp_dir = Path(export_fasm_dir)
            if not exp_dir.is_absolute():
                exp_dir = project_dir / exp_dir
            FasmExporter.export(
                asm_content=asm_code,
                export_dir=str(exp_dir),
                app_name=default_stem,
                target=target,
                include_compiler=True,
                icon_path=icon_path,
            )

        return success, str(out_bin), log

    @staticmethod
    def clean_cache(
        project_dir: Optional[str] = None,
        clean_apps: bool = False,
        clean_all: bool = False,
        dry_run: bool = False,
    ) -> Tuple[int, int, List[str]]:
        """
        Cleans compiler caches, intermediate asm directories, __pycache__, stamps, and global extracted bundles.
        Returns (files_removed_count, bytes_freed, list_of_removed_items).
        """
        import shutil
        removed_items: List[str] = []
        bytes_freed = 0
        files_count = 0

        dirs_to_clean: List[Path] = []
        files_to_clean: List[Path] = []

        proj_path = Path(project_dir or ".").resolve()

        if not clean_apps or clean_all:
            if proj_path.exists():
                # 1. Project intermediate asm/ directory
                asm_dir = proj_path / "asm"
                if asm_dir.is_dir():
                    dirs_to_clean.append(asm_dir)

                # 2. Project __pycache__ directories
                for p in proj_path.rglob("__pycache__"):
                    if ".venv" not in p.parts:
                        dirs_to_clean.append(p)

                # 3. Project .pytest_cache
                pytest_cache = proj_path / ".pytest_cache"
                if pytest_cache.is_dir():
                    dirs_to_clean.append(pytest_cache)

                # 4. Local stamp and temp files
                for stamp in proj_path.glob(".stamp_*"):
                    files_to_clean.append(stamp)
                for fasm_tmp in proj_path.glob("*.fasm_tmp*"):
                    files_to_clean.append(fasm_tmp)

        if clean_apps or clean_all:
            # Global unpacked standalone application bundle cache
            candidates = []
            if os.name == "nt":
                local_app_data = os.environ.get("LOCALAPPDATA")
                if local_app_data:
                    candidates.append(Path(local_app_data) / "pyfasm")
            else:
                home = Path.home()
                candidates.append(home / ".cache" / "pyfasm")
                candidates.append(home / ".local" / "share" / "pyfasm")

            for c in candidates:
                if c.is_dir():
                    dirs_to_clean.append(c)

        for f in files_to_clean:
            try:
                size = f.stat().st_size
            except Exception:
                size = 0
            bytes_freed += size
            files_count += 1
            removed_items.append(str(f))
            if not dry_run:
                try:
                    f.unlink()
                except Exception:
                    pass

        for d in dirs_to_clean:
            d_size = 0
            d_count = 0
            try:
                for sub in d.rglob("*"):
                    if sub.is_file():
                        d_size += sub.stat().st_size
                        d_count += 1
            except Exception:
                pass
            bytes_freed += d_size
            files_count += d_count
            removed_items.append(str(d))
            if not dry_run:
                try:
                    shutil.rmtree(d, ignore_errors=True)
                except Exception:
                    pass

        return files_count, bytes_freed, removed_items

