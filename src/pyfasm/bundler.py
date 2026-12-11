"""
Project Bundler for PyFASM.
Packages complex Python applications, media tools (ffmpeg, mpv), and libraries
into a single monolithic standalone executable across Windows (PE64), Linux (ELF64),
and Apple macOS (Mach-O 64).
"""
from __future__ import annotations
import os
import shutil
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path
from typing import Optional, Tuple, List
from pyfasm.fasm_runner import FasmRunner
from pyfasm.module_discovery import find_project_venv


class ProjectBundler:
    """Builds high-performance native monolithic launchers using FASM across Windows, Linux, and macOS."""

    def __init__(self, fasm_runner: Optional[FasmRunner] = None):
        self.fasm_runner = fasm_runner or FasmRunner()

    def generate_launcher_asm(
        self,
        entry_script: str,
        is_gui: bool = False,
        app_title: str = "PyFASM Application",
        target: str = "win64",
        onefile: bool = True,
        build_stamp: Optional[str] = None,
        icon_path: Optional[str] = None,
    ) -> str:
        """
        Generates FASM x64 assembly for a monolithic single-file or directory launcher.
        Supported targets: 'win64', 'linux', 'macos' / 'apple'.
        """
        target_norm = target.lower()
        proj_dir_path = Path(entry_script).parent
        script_posix = str(entry_script).replace("\\", "/")
        proj_dir_posix = str(proj_dir_path).replace("\\", "/")
        entry_rel = Path(entry_script).name
        app_name_safe = "".join(c if c.isascii() and c.isalnum() else "_" for c in app_title)
        if build_stamp:
            app_name_safe += "_" + "".join(c if c.isalnum() else "_" for c in build_stamp)

        def _fasm_db_str(s: str) -> str:
            return "'" + s.replace("'", "', 39, '") + "'"

        # Check if project uses free-threaded (No-GIL) Python build
        is_freethreaded = False
        pyver_file = proj_dir_path / ".python-version"
        if pyver_file.exists():
            try:
                content = pyver_file.read_text(encoding="utf-8").lower()
                if "freethreaded" in content or "t-windows" in content or "t-linux" in content:
                    is_freethreaded = True
            except Exception:
                pass

        gil_arg = "-X gil=0 " if is_freethreaded else ""

        # Project venv Python resolution
        environment = find_project_venv(proj_dir_path)
        proj_venv_win = (environment or (proj_dir_path / ".venv")) / "Scripts" / "python.exe"
        proj_venv_win_str = str(proj_venv_win.resolve()).replace("/", "\\") if proj_venv_win.exists() else ""

        proj_venv_posix = (environment or (proj_dir_path / ".venv")) / "bin" / "python"
        proj_venv_posix_str = str(proj_venv_posix.resolve()).replace("\\", "/") if proj_venv_posix.exists() else ""

        # ---------------------------------------------------------------------
        # Linux ELF64 Launcher
        # ---------------------------------------------------------------------
        if target_norm == "linux":
            if onefile:
                sh_cmd = (
                    f'APP_DIR="$HOME/.cache/pyfasm/{app_name_safe}"; '
                    f'if [ ! -f "$APP_DIR/.stamp" ]; then '
                    f'mkdir -p "$APP_DIR" && '
                    f'(unzip -oq /proc/self/exe -d "$APP_DIR" 2>/dev/null || '
                    f'python3 -m zipfile -e /proc/self/exe "$APP_DIR" 2>/dev/null || '
                    f'tar -xf /proc/self/exe -C "$APP_DIR" 2>/dev/null) && '
                    f'chmod +x "$APP_DIR/run.sh" 2>/dev/null && touch "$APP_DIR/.stamp"; fi; '
                    f'exec "$APP_DIR/run.sh"'
                )
            else:
                sh_cmd = (
                    f'cd "{proj_dir_posix}"; '
                    f'if [ -f "{proj_venv_posix_str}" ]; then exec "{proj_venv_posix_str}" {gil_arg}"{script_posix}"; '
                    f'elif command -v uv >/dev/null 2>&1; then exec uv run python {gil_arg}"{script_posix}"; '
                    f'else exec python3 {gil_arg}"{script_posix}"; fi'
                )

            return f"""; ============================================================
; PyFASM Native Monolithic Project Launcher (Linux ELF64)
; ============================================================
format ELF64 executable 3
entry start

segment readable writeable
    sh_path         db '/bin/sh', 0
    sh_arg0         db 'sh', 0
    sh_arg1         db '-c', 0
    sh_cmd          db {_fasm_db_str(sh_cmd)}, 0
    align 8
    argv            dq sh_arg0, sh_arg1, sh_cmd, 0
    env_unbuf       db 'PYTHONUNBUFFERED=1', 0
    align 8
    envp            dq env_unbuf, 0

segment readable executable
start:
    ; sys_execve (rax=59, rdi=sh_path, rsi=argv, rdx=envp)
    mov     rax, 59
    lea     rdi, [sh_path]
    lea     rsi, [argv]
    lea     rdx, [envp]
    syscall

    ; Fallback: exit(1)
    mov     rax, 60
    mov     rdi, 1
    syscall
"""

        # ---------------------------------------------------------------------
        # Apple macOS Mach-O 64 Launcher
        # ---------------------------------------------------------------------
        if target_norm in ("macos", "apple"):
            if onefile:
                sh_cmd = (
                    f'APP_DIR="$HOME/Library/Caches/pyfasm/{app_name_safe}"; '
                    f'if [ ! -f "$APP_DIR/.stamp" ]; then '
                    f'mkdir -p "$APP_DIR" && '
                    f'(unzip -oq "$0" -d "$APP_DIR" 2>/dev/null || '
                    f'tar -xf "$0" -C "$APP_DIR" 2>/dev/null) && '
                    f'chmod +x "$APP_DIR/run.sh" 2>/dev/null && touch "$APP_DIR/.stamp"; fi; '
                    f'exec "$APP_DIR/run.sh"'
                )
            else:
                sh_cmd = (
                    f'cd "{proj_dir_posix}"; '
                    f'if [ -f "{proj_venv_posix_str}" ]; then exec "{proj_venv_posix_str}" {gil_arg}"{script_posix}"; '
                    f'elif command -v uv >/dev/null 2>&1; then exec uv run python {gil_arg}"{script_posix}"; '
                    f'else exec python3 {gil_arg}"{script_posix}"; fi'
                )

            return f"""; ============================================================
; PyFASM Native Monolithic Project Launcher (Apple macOS Mach-O 64)
; ============================================================
format binary as 'macho'
use64

mach_header:
    dd 0xFEEDFACF           ; magic: MH_MAGIC_64
    dd 0x01000007           ; cputype: CPU_TYPE_X86_64
    dd 0x80000003           ; cpusubtype
    dd 0x00000002           ; filetype: MH_EXECUTE
    dd 2                    ; ncmds
    dd sizeof_cmds          ; sizeofcmds
    dd 0x00200001           ; flags: MH_NOUNDEFS | MH_PIE
    dd 0                    ; reserved

commands_start:
lc_segment_text:
    dd 0x19                 ; cmd: LC_SEGMENT_64
    dd 72 + 80              ; cmdsize
    db '__TEXT', 0,0,0,0,0,0,0,0,0,0
    dq 0x100000000
    dq ((file_size + 4095) / 4096) * 4096
    dq 0
    dq file_size
    dd 7
    dd 7
    dd 1
    dd 0

sect_text:
    db '__text', 0,0,0,0,0,0,0,0,0,0
    db '__TEXT', 0,0,0,0,0,0,0,0,0,0
    dq 0x100000000 + code_start
    dq code_size
    dd code_start
    dd 4
    dd 0
    dd 0
    dd 0x80000400
    dd 0
    dd 0
    dd 0

lc_unixthread:
    dd 0x5                  ; cmd: LC_UNIXTHREAD
    dd 16 + 168             ; cmdsize
    dd 4                    ; flavor: x86_THREAD_STATE64
    dd 42                   ; count
    dq 0,0,0,0,0,0,0,0
    dq 0,0,0,0,0,0,0,0
    dq 0x100000000 + start
    dq 0
    dq 0,0,0

sizeof_cmds = $ - commands_start

align 16
code_start = $ - mach_header

sh_path         db '/bin/sh', 0
sh_arg0         db 'sh', 0
sh_arg1         db '-c', 0
sh_cmd          db {_fasm_db_str(sh_cmd)}, 0
align 8
argv            dq sh_arg0, sh_arg1, sh_cmd, 0
env_unbuf       db 'PYTHONUNBUFFERED=1', 0
align 8
envp            dq env_unbuf, 0

start:
    ; Darwin sys_execve (rax=0x200003B)
    mov     rax, 0x200003B
    lea     rdi, [sh_path]
    lea     rsi, [argv]
    lea     rdx, [envp]
    syscall

    ; Fallback sys_exit(1)
    mov     rax, 0x2000001
    mov     rdi, 1
    syscall

code_size = $ - code_start
file_size = $ - mach_header
"""

        # ---------------------------------------------------------------------
        # Windows PE64 Monolithic Launcher (Default)
        # ---------------------------------------------------------------------
        subsystem = "GUI 5.0" if is_gui else "console 5.0"
        creation_flags = "0x08000000" if is_gui else "0"
        gui_si_patch = """
    ; For GUI apps: show child GUI windows normally while cmd console is suppressed by CREATE_NO_WINDOW
    mov     dword [startup_info.dwFlags], 1     ; STARTF_USESHOWWINDOW
    mov     word [startup_info.wShowWindow], 1  ; SW_SHOWNORMAL
""" if is_gui else ""

        stamp_file = build_stamp or f".stamp_{abs(hash(app_name_safe)) % 1000000}"

        if onefile:
            win_asm = f"""; ============================================================
; PyFASM Native Monolithic Single-File Launcher (Windows PE64)
; ============================================================
format PE64 {subsystem}
entry start

include 'win64a.inc'

section '.data' data readable writeable
    env_unbuf_name  db 'PYTHONUNBUFFERED', 0
    env_unbuf_val   db '1', 0

    cmd_prefix      du 'cmd.exe /d /c if exist "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}\\{stamp_file}" (call "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}\\run.bat") else (if not exist "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}" mkdir "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}" & tar -xf "', 0
    cmd_mid         du '" -C "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}" && echo 1 > "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}\\{stamp_file}" && call "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}\\run.bat")', 0
    command_env     du '_PYFASM_COMMAND_LINE', 0

    sz_self_exe     rw 32768
    sz_full_cmd     rw 32768

    startup_info    STARTUPINFO
    process_info    PROCESS_INFORMATION
    exit_code       dd 1

section '.text' code readable executable

start:
    push    rbp
    mov     rbp, rsp
    sub     rsp, 96
    and     rsp, -16

    ; Set PYTHONUNBUFFERED = 1
    lea     rcx, [env_unbuf_name]
    lea     rdx, [env_unbuf_val]
    call    [SetEnvironmentVariableA]

    call    [GetCommandLineW]
    mov     rdx, rax
    lea     rcx, [command_env]
    call    [SetEnvironmentVariableW]

    ; Get path to own executable
    xor     ecx, ecx
    lea     rdx, [sz_self_exe]
    mov     r8d, 32768
    call    [GetModuleFileNameW]
    test    eax, eax
    jz      .exit_err
    cmp     eax, 28000
    jae     .exit_err

    ; Build full command line: cmd_prefix + sz_self_exe + cmd_mid
    cld
    lea     rdi, [sz_full_cmd]
    lea     rsi, [cmd_prefix]
.copy_prefix:
    lodsw
    test    ax, ax
    jz      .done_prefix
    stosw
    jmp     .copy_prefix
.done_prefix:

    lea     rsi, [sz_self_exe]
.copy_exe:
    lodsw
    test    ax, ax
    jz      .done_exe
    stosw
    jmp     .copy_exe
.done_exe:

    lea     rsi, [cmd_mid]
.copy_mid:
    lodsw
    stosw
    test    ax, ax
    jnz     .copy_mid

    ; Initialize startup_info
    lea     rcx, [startup_info]
    call    [GetStartupInfoW]
{gui_si_patch}
    ; Launch command
    xor     ecx, ecx
    lea     rdx, [sz_full_cmd]
    xor     r8d, r8d
    xor     r9d, r9d
    mov     qword [rsp + 32], 1                 ; inherit redirected standard streams
    mov     qword [rsp + 40], {creation_flags}  ; dwCreationFlags
    mov     qword [rsp + 48], 0                 ; lpEnvironment
    mov     qword [rsp + 56], 0                 ; lpCurrentDirectory
    lea     rax, [startup_info]
    mov     [rsp + 64], rax                     ; lpStartupInfo
    lea     rax, [process_info]
    mov     [rsp + 72], rax                     ; lpProcessInformation

    call    [CreateProcessW]
    test    rax, rax
    jz      .exit_err

    ; Wait for process to finish
    mov     rcx, [process_info.hProcess]
    mov     rdx, -1             ; INFINITE
    call    [WaitForSingleObject]

    mov     rcx, [process_info.hProcess]
    lea     rdx, [exit_code]
    call    [GetExitCodeProcess]

    mov     rcx, [process_info.hProcess]
    call    [CloseHandle]
    mov     rcx, [process_info.hThread]
    call    [CloseHandle]

    mov     ecx, [exit_code]
    call    [ExitProcess]

.exit_err:
    mov     ecx, 1
    call    [ExitProcess]

section '.idata' import data readable writeable
    library kernel32, 'KERNEL32.DLL'

    import kernel32, \\
           SetEnvironmentVariableA, 'SetEnvironmentVariableA', \\
           GetModuleFileNameW, 'GetModuleFileNameW', \\
           GetStartupInfoW, 'GetStartupInfoW', \\
           CreateProcessW, 'CreateProcessW', \\
           GetCommandLineW, 'GetCommandLineW', \\
           SetEnvironmentVariableW, 'SetEnvironmentVariableW', \\
           WaitForSingleObject, 'WaitForSingleObject', \\
           GetExitCodeProcess, 'GetExitCodeProcess', \\
           CloseHandle, 'CloseHandle', \\
           ExitProcess, 'ExitProcess'
"""
            if icon_path and Path(icon_path).exists():
                from pyfasm.icon_resource import build_icon_rsrc_section
                rsrc = build_icon_rsrc_section(icon_path)
                if rsrc:
                    win_asm += "\n" + rsrc
            return win_asm
        else:
            # Directory wrapper mode
            script_win = str(Path(entry_script).resolve())
            proj_dir = str(proj_dir_path.resolve())
            cmd_run = f'if exist "{proj_venv_win_str}" ("{proj_venv_win_str}" {gil_arg}"{script_win}") else if exist "%USERPROFILE%\\.local\\bin\\uv.exe" ("%USERPROFILE%\\.local\\bin\\uv.exe" run python {gil_arg}"{script_win}") else (python {gil_arg}"{script_win}")' if proj_venv_win_str else f'python {gil_arg}"{script_win}"'
            if not proj_venv_win_str and os.name == "nt":
                cmd_run = f'"{sys.executable}" {gil_arg}"{script_win}"'
            cmd_full_win = f'cmd.exe /d /s /c "{cmd_run}"'

            win_asm = f"""; ============================================================
; PyFASM Native Project Bootstrapper & Launcher (Windows PE64)
; ============================================================
format PE64 {subsystem}
entry start

include 'win64a.inc'

section '.data' data readable writeable
    env_unbuf_name  db 'PYTHONUNBUFFERED', 0
    env_unbuf_val   db '1', 0

    work_dir        db {_fasm_db_str(proj_dir)}, 0
    python_cmd      db {_fasm_db_str(cmd_full_win)}, 0

    startup_info    STARTUPINFO
    process_info    PROCESS_INFORMATION
    exit_code       dd 1

section '.text' code readable executable

start:
    push    rbp
    mov     rbp, rsp
    sub     rsp, 96
    and     rsp, -16

    lea     rcx, [env_unbuf_name]
    lea     rdx, [env_unbuf_val]
    call    [SetEnvironmentVariableA]

    lea     rcx, [startup_info]
    call    [GetStartupInfoA]
{gui_si_patch}
    xor     ecx, ecx
    lea     rdx, [python_cmd]
    xor     r8d, r8d
    xor     r9d, r9d
    mov     qword [rsp + 32], 1
    mov     qword [rsp + 40], {creation_flags}
    mov     qword [rsp + 48], 0
    lea     rax, [work_dir]
    mov     [rsp + 56], rax
    lea     rax, [startup_info]
    mov     [rsp + 64], rax
    lea     rax, [process_info]
    mov     [rsp + 72], rax

    call    [CreateProcessA]
    test    rax, rax
    jz      .exit_err

    mov     rcx, [process_info.hProcess]
    mov     rdx, -1
    call    [WaitForSingleObject]

    mov     rcx, [process_info.hProcess]
    lea     rdx, [exit_code]
    call    [GetExitCodeProcess]

    mov     rcx, [process_info.hProcess]
    call    [CloseHandle]
    mov     rcx, [process_info.hThread]
    call    [CloseHandle]

    mov     ecx, [exit_code]
    call    [ExitProcess]

.exit_err:
    mov     ecx, 1
    call    [ExitProcess]

section '.idata' import data readable writeable
    library kernel32, 'KERNEL32.DLL'

    import kernel32, \\
           SetEnvironmentVariableA, 'SetEnvironmentVariableA', \\
           GetStartupInfoA, 'GetStartupInfoA', \\
           CreateProcessA, 'CreateProcessA', \\
           WaitForSingleObject, 'WaitForSingleObject', \\
           CloseHandle, 'CloseHandle', \\
           GetExitCodeProcess, 'GetExitCodeProcess', \\
           ExitProcess, 'ExitProcess'
"""
            if icon_path and Path(icon_path).exists():
                from pyfasm.icon_resource import build_icon_rsrc_section
                rsrc = build_icon_rsrc_section(icon_path)
                if rsrc:
                    win_asm += "\n" + rsrc
            return win_asm

    def bundle(
        self,
        project_dir: str,
        entry_script: Optional[str] = None,
        output_exe: Optional[str] = None,
        is_gui: bool = False,
        target: str = "win64",
        onefile: bool = True,
        include_bins: Optional[List[str]] = None,
        include_venv: bool = False,
        export_fasm_dir: Optional[str] = None,
        icon_path: Optional[str] = None,
        include_runtime: bool = False,
        python_executable: Optional[str] = None,
    ) -> Tuple[bool, str, str]:
        """
        Bundles a project, its dependencies, and tools (ffmpeg, mpv) into a single monolithic standalone executable.
        Supported targets: 'win64', 'linux', 'macos' / 'apple'.
        Returns (success: bool, output_binary_path: str, log_message: str).
        """
        proj_path = Path(project_dir).resolve()
        if not proj_path.is_dir():
            return False, "", f"Project directory not found: {project_dir}"

        if (target or "").lower() not in ("win64", "linux", "macos", "apple"):
            return False, "", f"Unsupported bundle target: {target}"

        if include_venv and find_project_venv(proj_path) is None:
            return False, "", "--include-venv requires an existing project .venv or venv environment."

        if include_runtime and (include_venv or not onefile):
            return False, "", "--include-runtime requires onefile mode and replaces --include-venv."
        if python_executable and not include_runtime:
            return False, "", "--python requires --include-runtime."

        if entry_script and not Path(entry_script).is_absolute():
            entry_script = str(proj_path / entry_script)

        # Detect entry script if not provided
        if not entry_script:
            candidates = [
                "main.py",
                "application_startup.py",
                "app_core.py",
                "app.py",
                "bot.py",
                "run.py",
            ]
            for cand in candidates:
                cand_file = proj_path / cand
                if cand_file.exists():
                    entry_script = str(cand_file)
                    break

        if not entry_script or not Path(entry_script).is_file():
            return False, "", f"Could not determine entry script in {project_dir}"

        entry_path = Path(entry_script).resolve()
        if proj_path not in entry_path.parents:
            return False, "", "The entry script must be inside the project directory."
        if not icon_path and (proj_path / "icon.ico").exists():
            icon_path = str((proj_path / "icon.ico").resolve())

        # Determine target and output extension
        target_norm = target.lower()
        if not output_exe:
            if target_norm == "linux":
                ext = ".elf"
            elif target_norm in ("macos", "apple"):
                ext = ".macho"
            else:
                ext = ".exe"
            out_bin = proj_path / f"{proj_path.name}{ext}"
        else:
            out_bin = Path(output_exe).resolve()
            if out_bin.suffix.lower() == ".elf":
                target_norm = "linux"
            elif out_bin.suffix.lower() == ".macho":
                target_norm = "macos"

        out_bin.parent.mkdir(parents=True, exist_ok=True)

        runtime = None
        runtime_files = []
        if include_runtime:
            if target_norm != "win64":
                return False, "", "Python runtime packaging currently supports only win64."
            from pyfasm.python_runtime import WindowsPythonRuntime
            try:
                runtime = WindowsPythonRuntime(proj_path, entry_path, python_executable)
                runtime_files = list(runtime.files())
            except (ValueError, OSError, SyntaxError) as exc:
                return False, "", str(exc)
            for reserved in ("_runtime", "pyfasm-runtime.json", "_pyfasm_bootstrap.py"):
                if (proj_path / reserved).exists():
                    return False, "", f"Project uses reserved runtime path: {reserved}"

        # Generate Launcher Assembly with unique build stamp
        build_stamp = f".stamp_{uuid.uuid4().hex}"
        asm_content = self.generate_launcher_asm(
            entry_script=str(entry_path),
            is_gui=is_gui,
            app_title=proj_path.name,
            target=target_norm,
            onefile=onefile,
            build_stamp=build_stamp,
            icon_path=icon_path,
        )

        asm_file = out_bin.with_suffix(".asm")
        success, log = self.fasm_runner.assemble(
            asm_content=asm_content,
            output_binary=str(out_bin),
            asm_file_path=str(asm_file),
            keep_asm=True
        )

        if not success or not out_bin.exists():
            return False, "", log

        # If onefile: package project files, tools (ffmpeg, mpv), and configs into appended payload
        if onefile:
            payload_path = out_bin.parent / f".pyfasm-payload-{uuid.uuid4().hex}.zip"
            with zipfile.ZipFile(payload_path, "w", zipfile.ZIP_DEFLATED) as zf:
                # 1. Add all .py files and configs
                skip_dirs = {
                    ".git", "__pycache__", ".pytest_cache",
                    ".vscode", ".zed", "ini_backups", "logs", ".kilocode", "FASM", "dist", "build", "fasm_export",
                    "thumbnail_cache", ".cache", "cache"
                }
                # Add only the selected environment, under one consistent name.
                skip_dirs.update({".venv", "venv"})
                skip_exts = {
                    ".log", ".tmp", ".pyc", ".pdb", ".obj", ".o", ".lib", ".a", ".map", ".bak", ".temp"
                }

                # Gather files
                added_arcnames = set()
                for root, dirs, files in os.walk(proj_path):
                    dirs[:] = [d for d in dirs if d not in skip_dirs]
                    for f in files:
                        p = Path(root) / f
                        if p.suffix.lower() in skip_exts:
                            continue
                        # Skip own output binary, payload zip, and intermediate launcher asm
                        if p.resolve() in (out_bin.resolve(), payload_path.resolve(), asm_file.resolve()):
                            continue
                        rel_path = str(p.relative_to(proj_path)).replace("\\", "/")
                        if rel_path in ("run.bat", "run.sh"):
                            continue
                        if rel_path not in added_arcnames:
                            zf.write(p, arcname=rel_path)
                            added_arcnames.add(rel_path)

                if include_venv:
                    environment = find_project_venv(proj_path)
                    if environment:
                        for root, dirs, files in os.walk(environment):
                            dirs[:] = [d for d in dirs if d not in {"__pycache__", ".git", ".pytest_cache"}]
                            for filename in files:
                                path = Path(root) / filename
                                archive_name = ".venv/" + path.relative_to(environment).as_posix()
                                if archive_name not in added_arcnames:
                                    zf.write(path, arcname=archive_name)
                                    added_arcnames.add(archive_name)

                if runtime is not None:
                    import json
                    try:
                        for path, archive_name in runtime_files:
                            zf.write(path, arcname=archive_name)
                            added_arcnames.add(archive_name)
                    except (ValueError, OSError) as exc:
                        return False, "", f"Cannot collect Python runtime: {exc}"
                    zf.writestr("pyfasm-runtime.json", json.dumps({
                        "backend": "cpython", "version": runtime.info['version'],
                        "platform": "win32", "bits": 64,
                        "distributions": runtime.info['distributions'],
                    }, indent=2))

                # 2. Add runner scripts (run.bat and run.sh)
                try:
                    entry_rel_posix = str(entry_path.relative_to(proj_path)).replace("\\", "/")
                except ValueError:
                    entry_rel_posix = entry_path.name
                entry_rel_win = entry_rel_posix.replace("/", "\\")

                if is_gui:
                    py_launcher_bat = (
                        f'if exist "%~dp0.venv\\Scripts\\pythonw.exe" (\r\n'
                        f'    "%~dp0.venv\\Scripts\\pythonw.exe" "{entry_rel_win}" %*\r\n'
                        f') else if exist "%~dp0.venv\\Scripts\\python.exe" (\r\n'
                        f'    "%~dp0.venv\\Scripts\\python.exe" "{entry_rel_win}" %*\r\n'
                        f') '
                    )
                else:
                    py_launcher_bat = (
                        f'if exist "%~dp0.venv\\Scripts\\python.exe" (\r\n'
                        f'    "%~dp0.venv\\Scripts\\python.exe" "{entry_rel_win}" %*\r\n'
                        f') '
                    )

                venv_check_posix = ""

                bat_script = (
                    "@echo off\r\n"
                    "setlocal\r\n"
                    'cd /d "%~dp0"\r\n'
                    'set "PATH=%~dp0;%PATH%"\r\n'
                    'set "PYTHONPATH=%~dp0;%PYTHONPATH%"\r\n'
                    f'{py_launcher_bat}'
                    f'else if exist "%USERPROFILE%\\.local\\bin\\uv.exe" (\r\n'
                    f'    "%USERPROFILE%\\.local\\bin\\uv.exe" run python "{entry_rel_win}" %*\r\n'
                    f') else if exist "%LOCALAPPDATA%\\uv\\bin\\uv.exe" (\r\n'
                    f'    "%LOCALAPPDATA%\\uv\\bin\\uv.exe" run python "{entry_rel_win}" %*\r\n'
                    f') else (\r\n'
                    f'    python "{entry_rel_win}" %*\r\n'
                    f')\r\n'
                )
                if runtime is not None:
                    bat_script = runtime.runner(entry_rel_win, is_gui)
                    zf.writestr("_pyfasm_bootstrap.py", runtime.bootstrap(entry_rel_posix))
                zf.writestr("run.bat", bat_script)
                added_arcnames.add("run.bat")

                sh_script = (
                    "#!/bin/sh\n"
                    'DIR="$(cd "$(dirname "$0")" && pwd)"\n'
                    'export PATH="$DIR:$PATH"\n'
                    'export PYTHONPATH="$DIR:$PYTHONPATH"\n'
                    'cd "$DIR"\n'
                    f'if [ -f "$DIR/.venv/bin/python" ]; then\n'
                    f'    exec "$DIR/.venv/bin/python" "{entry_rel_posix}" "$@"\n'
                    f'{venv_check_posix}'
                    f'elif command -v uv >/dev/null 2>&1; then\n'
                    f'    exec uv run python "{entry_rel_posix}" "$@"\n'
                    f'else\n'
                    f'    exec python3 "{entry_rel_posix}" "$@"\n'
                    f'fi\n'
                )
                zf.writestr("run.sh", sh_script)
                added_arcnames.add("run.sh")

                # 3. Add explicitly requested or discovered binary tools (e.g. ffmpeg.exe, mpv-2.dll)
                if include_bins:
                    for b_path in include_bins:
                        bp = Path(b_path).resolve()
                        if bp.exists() and bp.name not in added_arcnames:
                            zf.write(bp, arcname=bp.name)
                            added_arcnames.add(bp.name)

            # Append zip payload directly to the executable
            try:
                with open(out_bin, "ab") as f_out:
                    with open(payload_path, "rb") as f_payload:
                        shutil.copyfileobj(f_payload, f_out)
            except OSError as exc:
                for incomplete in (out_bin, payload_path):
                    try:
                        incomplete.unlink()
                    except OSError:
                        pass
                return False, "", f"Cannot write bundled executable (check free disk space): {exc}"

            if export_fasm_dir:
                from pyfasm.fasm_exporter import FasmExporter
                exp_dir = Path(export_fasm_dir)
                if not exp_dir.is_absolute():
                    exp_dir = proj_path / exp_dir
                export_app_name = out_bin.stem if out_bin else proj_path.name
                FasmExporter.export(
                    asm_content=asm_content,
                    export_dir=str(exp_dir),
                    app_name=export_app_name,
                    target=target_norm,
                    payload_zip=payload_path,
                    include_compiler=True,
                )

            # Clean up intermediate zip
            try:
                payload_path.unlink()
            except Exception:
                pass
        elif export_fasm_dir:
            from pyfasm.fasm_exporter import FasmExporter
            exp_dir = Path(export_fasm_dir)
            if not exp_dir.is_absolute():
                exp_dir = proj_path / exp_dir
            export_app_name = out_bin.stem if out_bin else proj_path.name
            FasmExporter.export(
                asm_content=asm_content,
                export_dir=str(exp_dir),
                app_name=export_app_name,
                target=target_norm,
                payload_zip=None,
                include_compiler=True,
            )

        # Set permissions and code sign
        try:
            os.chmod(out_bin, 0o755)
        except Exception:
            pass

        if sys.platform == "darwin":
            try:
                subprocess.run(["codesign", "-s", "-", "-f", str(out_bin)], capture_output=True)
            except Exception:
                pass

        return True, str(out_bin), log

