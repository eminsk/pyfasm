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

    @staticmethod
    def _native_windows_bootstrap(entry: str) -> str:
        """Decode launcher arguments outside cmd.exe and run the project entry."""
        return '''import ctypes
import os
from pathlib import Path
import runpy
import sys

root = Path(__file__).resolve().parent
entry = root / ENTRY
command_line = os.environ.pop("_PYFASM_COMMAND_LINE", "")
arguments = []
if command_line:
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    shell.CommandLineToArgvW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.POINTER(ctypes.c_int),
    ]
    shell.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    count = ctypes.c_int()
    argv = shell.CommandLineToArgvW(command_line, ctypes.byref(count))
    if not argv:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        arguments = [argv[i] for i in range(1, count.value)]
    finally:
        kernel.LocalFree(ctypes.cast(argv, ctypes.c_void_p))
sys.argv = [str(entry)] + arguments
sys.path[:0] = [str(entry.parent), str(root), str(root / "src")]
runpy.run_path(str(entry), run_name="__main__")
'''.replace("ENTRY", repr(entry.replace("\\", "/")), 1)

    def generate_launcher_asm(
        self,
        entry_script: str,
        is_gui: bool = False,
        app_title: str = "PyFASM Application",
        target: str = "win64",
        onefile: bool = True,
        build_stamp: Optional[str] = None,
        icon_path: Optional[str] = None,
        project_dir: Optional[str] = None,
    ) -> str:
        """
        Generates FASM x64 assembly for a monolithic single-file or directory launcher.
        Supported targets: 'win64', 'linux', 'macos' / 'apple'.
        """
        target_norm = target.lower()
        proj_dir_path = (
            Path(project_dir).resolve()
            if project_dir
            else Path(entry_script).resolve().parent
        )
        script_posix = str(entry_script).replace("\\", "/")
        proj_dir_posix = str(proj_dir_path).replace("\\", "/")
        try:
            entry_rel = str(Path(entry_script).resolve().relative_to(proj_dir_path)).replace("\\", "/")
        except ValueError:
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
                    f'export PYTHONUNBUFFERED=1; '
                    f'BASE_CACHE="$HOME/.cache/pyfasm"; '
                    f'APP_DIR="$BASE_CACHE/{app_name_safe}"; '
                    f'if [ ! -f "$APP_DIR/.stamp" ] || [ ! -f "$APP_DIR/run.sh" ]; then '
                    f'mkdir -p "$BASE_CACHE"; '
                    f'LOCK="$BASE_CACHE/.{app_name_safe}.lock"; '
                    f'N=0; while ! mkdir "$LOCK" 2>/dev/null; do '
                    f'[ -f "$APP_DIR/.stamp" ] && [ -f "$APP_DIR/run.sh" ] && break; '
                    f'N=$((N+1)); [ "$N" -gt 600 ] && rmdir "$LOCK" 2>/dev/null; sleep 0.05; done; '
                    f'if [ ! -f "$APP_DIR/.stamp" ] || [ ! -f "$APP_DIR/run.sh" ]; then '
                    f'STAGE="$BASE_CACHE/.stage_{app_name_safe}_$$"; '
                    f'rm -rf "$STAGE" 2>/dev/null; mkdir -p "$STAGE" && '
                    f'((unzip -oq /proc/self/exe -d "$STAGE" 2>/dev/null && [ -f "$STAGE/run.sh" ]) || '
                    f'(python3 -m zipfile -e /proc/self/exe "$STAGE" 2>/dev/null && [ -f "$STAGE/run.sh" ]) || '
                    f'(tar -xf /proc/self/exe -C "$STAGE" 2>/dev/null && [ -f "$STAGE/run.sh" ])) && '
                    f'chmod +x "$STAGE/run.sh" 2>/dev/null && touch "$STAGE/.stamp" && '
                    f'rm -rf "$APP_DIR" 2>/dev/null && mv "$STAGE" "$APP_DIR"; '
                    f'fi; rmdir "$LOCK" 2>/dev/null; fi; '
                    f'exec "$APP_DIR/run.sh" "$@"'
                )
            else:
                sh_cmd = (
                    f'cd "{proj_dir_posix}"; '
                    f'if [ -f "{proj_venv_posix_str}" ]; then exec "{proj_venv_posix_str}" {gil_arg}"{script_posix}" "$@"; '
                    f'elif command -v uv >/dev/null 2>&1; then exec uv run python {gil_arg}"{script_posix}" "$@"; '
                    f'else exec python3 {gil_arg}"{script_posix}" "$@"; fi'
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
    ; argv[3...] is populated from the original process argv at startup.
    argv            dq sh_arg0, sh_arg1, sh_cmd, sh_arg0
                    rb 8192
    align 8

segment readable executable
start:
    ; Preserve all original arguments and the inherited environment.
    mov     r12, [rsp]                  ; argc
    cmp     r12, 1024                   ; argv buffer holds at most 1023 user args
    ja      .argv_overflow
    lea     r13, [rsp + 8]              ; original argv
    lea     r14, [r13 + r12 * 8 + 8]    ; original envp
    lea     rdi, [argv + 32]            ; shell $0 slot
    cmp     r12, 1
    jbe     .argv_ready
    lea     rsi, [r13 + 16]              ; skip original argv[0]
    mov     r15, r12
    dec     r15
.copy_argv:
    mov     rax, [rsi]
    mov     [rdi], rax
    add     rsi, 8
    add     rdi, 8
    dec     r15
    jnz     .copy_argv
.argv_ready:
    mov     qword [rdi], 0

    ; sys_execve (rax=59, rdi=sh_path, rsi=argv, rdx=envp)
    mov     rax, 59
    lea     rdi, [sh_path]
    lea     rsi, [argv]
    mov     rdx, r14
    syscall

    ; Fallback: exit(1)
.argv_overflow:
    mov     rax, 60
    mov     rdi, 7
    syscall
"""

        # ---------------------------------------------------------------------
        # Apple macOS Mach-O 64 Launcher
        # ---------------------------------------------------------------------
        if target_norm in ("macos", "apple"):
            if onefile:
                sh_cmd = (
                    f'export PYTHONUNBUFFERED=1; '
                    f'BASE_CACHE="$HOME/Library/Caches/pyfasm"; '
                    f'APP_DIR="$BASE_CACHE/{app_name_safe}"; '
                    f'if [ ! -f "$APP_DIR/.stamp" ] || [ ! -f "$APP_DIR/run.sh" ]; then '
                    f'mkdir -p "$BASE_CACHE"; '
                    f'LOCK="$BASE_CACHE/.{app_name_safe}.lock"; '
                    f'N=0; while ! mkdir "$LOCK" 2>/dev/null; do '
                    f'[ -f "$APP_DIR/.stamp" ] && [ -f "$APP_DIR/run.sh" ] && break; '
                    f'N=$((N+1)); [ "$N" -gt 600 ] && rmdir "$LOCK" 2>/dev/null; sleep 0.05; done; '
                    f'if [ ! -f "$APP_DIR/.stamp" ] || [ ! -f "$APP_DIR/run.sh" ]; then '
                    f'STAGE="$BASE_CACHE/.stage_{app_name_safe}_$$"; '
                    f'rm -rf "$STAGE" 2>/dev/null; mkdir -p "$STAGE" && '
                    f'((unzip -oq "$0" -d "$STAGE" 2>/dev/null && [ -f "$STAGE/run.sh" ]) || '
                    f'(tar -xf "$0" -C "$STAGE" 2>/dev/null && [ -f "$STAGE/run.sh" ])) && '
                    f'chmod +x "$STAGE/run.sh" 2>/dev/null && touch "$STAGE/.stamp" && '
                    f'rm -rf "$APP_DIR" 2>/dev/null && mv "$STAGE" "$APP_DIR"; '
                    f'fi; rmdir "$LOCK" 2>/dev/null; fi; '
                    f'[ -f "$APP_DIR/run.sh" ] && exec "$APP_DIR/run.sh" "$@"'
                )
            else:
                sh_cmd = (
                    f'cd "{proj_dir_posix}"; '
                    f'if [ -f "{proj_venv_posix_str}" ]; then exec "{proj_venv_posix_str}" {gil_arg}"{script_posix}" "$@"; '
                    f'elif command -v uv >/dev/null 2>&1; then exec uv run python {gil_arg}"{script_posix}" "$@"; '
                    f'else exec python3 {gil_arg}"{script_posix}" "$@"; fi'
                )

            return f"""; ============================================================
; PyFASM Native Monolithic Project Launcher (Apple macOS Mach-O 64)
; ============================================================
format binary as 'macho'
use64
org 0x400000

mach_header:
    dd 0xFEEDFACF           ; magic: MH_MAGIC_64
    dd 0x01000007           ; cputype: CPU_TYPE_X86_64
    dd 0x00000003           ; cpusubtype: CPU_SUBTYPE_X86_64_ALL
    dd 0x00000002           ; filetype: MH_EXECUTE
    dd 6                    ; ncmds: __PAGEZERO + __TEXT + __DATA + __LINKEDIT + LC_BUILD_VERSION + LC_UNIXTHREAD
    dd sizeof_cmds          ; sizeofcmds
    dd 0x00000001           ; flags: MH_NOUNDEFS (static x86_64 image)
    dd 0                    ; reserved

commands_start:
lc_segment_pagezero:
    dd 0x19                 ; cmd: LC_SEGMENT_64
    dd 72                   ; cmdsize
    db '__PAGEZERO', 0,0,0,0,0,0 ; segname (16 bytes)
    dq 0                    ; vmaddr
    dq mach_header          ; vmsize (4MB guard page)
    dq 0                    ; fileoff
    dq 0                    ; filesize
    dd 0                    ; maxprot: ---
    dd 0                    ; initprot: ---
    dd 0                    ; nsects
    dd 0                    ; flags

lc_segment_text:
    dd 0x19                 ; cmd: LC_SEGMENT_64
    dd 72 + 80              ; cmdsize
    db '__TEXT', 0,0,0,0,0,0,0,0,0,0
    dq mach_header          ; vmaddr (0x400000)
    dq data_start - mach_header ; vmsize (16KB page-aligned)
    dq 0                    ; fileoff
    dq data_start - mach_header ; filesize
    dd 5                    ; maxprot: r-x
    dd 5                    ; initprot: r-x
    dd 1                    ; nsects: 1
    dd 0                    ; flags

sect_text:
    db '__text', 0,0,0,0,0,0,0,0,0,0
    db '__TEXT', 0,0,0,0,0,0,0,0,0,0
    dq code_start           ; addr
    dq code_end - code_start ; size
    dd code_start - mach_header ; offset
    dd 4                    ; align (2^4 = 16)
    dd 0                    ; reloff
    dd 0                    ; nreloc
    dd 0x80000400           ; flags: S_REGULAR | S_ATTR_SOME_INSTRUCTIONS | S_ATTR_PURE_INSTRUCTIONS
    dd 0, 0, 0              ; reserved1, reserved2, reserved3

lc_segment_data:
    dd 0x19                 ; cmd: LC_SEGMENT_64
    dd 72 + 80              ; cmdsize
    db '__DATA', 0,0,0,0,0,0,0,0,0,0
    dq data_start           ; vmaddr
    dq linkedit_start - data_start ; vmsize (16KB page-aligned)
    dq data_start - mach_header ; fileoff
    dq linkedit_start - data_start ; filesize
    dd 3                    ; maxprot: rw-
    dd 3                    ; initprot: rw-
    dd 1                    ; nsects: 1
    dd 0                    ; flags

sect_data:
    db '__data', 0,0,0,0,0,0,0,0,0,0
    db '__DATA', 0,0,0,0,0,0,0,0,0,0
    dq data_start           ; addr
    dq data_end - data_start ; size
    dd data_start - mach_header ; offset
    dd 4                    ; align (2^4 = 16)
    dd 0                    ; reloff
    dd 0                    ; nreloc
    dd 0                    ; flags: S_REGULAR
    dd 0, 0, 0              ; reserved1, reserved2, reserved3

lc_segment_linkedit:
    dd 0x19                 ; cmd: LC_SEGMENT_64
    dd 72                   ; cmdsize
    db '__LINKEDIT', 0,0,0,0,0,0
    dq linkedit_start       ; vmaddr
    dq 0x4000               ; vmsize (16KB page-aligned)
    dq linkedit_start - mach_header ; fileoff
    dq file_end - linkedit_start ; filesize
    dd 1                    ; maxprot: r--
    dd 1                    ; initprot: r--
    dd 0                    ; nsects
    dd 0                    ; flags

lc_build_version:
    dd 0x32                 ; cmd: LC_BUILD_VERSION
    dd 24                   ; cmdsize
    dd 1                    ; platform: PLATFORM_MACOS
    dd 0x000B0000           ; minos: macOS 11.0.0
    dd 0x000B0000           ; sdk: macOS 11.0.0
    dd 0                    ; ntools

lc_unixthread:
    dd 0x5                  ; cmd: LC_UNIXTHREAD
    dd 16 + 168             ; cmdsize: 184
    dd 4                    ; flavor: x86_THREAD_STATE64
    dd 42                   ; count: 42 (168 / 4 dwords)
    dq 0,0,0,0,0,0,0,0      ; rax, rbx, rcx, rdx, rdi, rsi, rbp, rsp
    dq 0,0,0,0,0,0,0,0      ; r8, r9, r10, r11, r12, r13, r14, r15
    dq start                ; rip (Entry Point VA)
    dq 0                    ; rflags
    dq 0,0,0                ; cs, fs, gs (21 qwords = 168 bytes)

sizeof_cmds = $ - commands_start
rb 32                       ; header pad for codesign_allocate (LC_CODE_SIGNATURE)

align 16
code_start = $

start:
    ; Preserve all original arguments and the inherited environment.
    mov     r12, [rsp]                  ; argc
    cmp     r12, 1024
    ja      .argv_overflow
    lea     r13, [rsp + 8]              ; original argv
    lea     r14, [r13 + r12 * 8 + 8]    ; original envp
    cld
    mov     rdx, [r13]                  ; fallback $0 = argv[0]

    ; Walk envp to Darwin's apple[] vector to extract executable_path=<path> for $0.
    mov     rsi, r14
.find_env_end:
    mov     rax, [rsi]
    add     rsi, 8
    test    rax, rax
    jnz     .find_env_end
.find_exec_path:
    mov     rax, [rsi]
    test    rax, rax
    jz      .have_self_path
    mov     r8, rsi
    mov     rsi, rax
    lea     rdi, [exec_path_pfx]
    mov     rcx, 16
    repe cmpsb
    jne     .next_apple
    lea     rdx, [rax + 16]
    jmp     .have_self_path
.next_apple:
    lea     rsi, [r8 + 8]
    jmp     .find_exec_path
.have_self_path:
    lea     rdi, [argv + 24]
    mov     [rdi], rdx                  ; $0 for /bin/sh -c
    add     rdi, 8                      ; &argv[4] ($1 for /bin/sh -c)
    cmp     r12, 1
    jbe     .argv_ready
    lea     rsi, [r13 + 16]
    mov     r15, r12
    dec     r15
.copy_argv:
    mov     rax, [rsi]
    mov     [rdi], rax
    add     rsi, 8
    add     rdi, 8
    dec     r15
    jnz     .copy_argv
.argv_ready:
    mov     qword [rdi], 0

    ; Darwin sys_execve (rax=0x200003B)
    mov     rax, 0x200003B
    lea     rdi, [sh_path]
    lea     rsi, [argv]
    mov     rdx, r14
    syscall

    ; Fallback sys_exit(7)
.argv_overflow:
    mov     rax, 0x2000001
    mov     rdi, 7
    syscall

code_end:
code_size = code_end - code_start

align 16384
data_start:
sh_path         db '/bin/sh', 0
sh_arg0         db 'sh', 0
sh_arg1         db '-c', 0
sh_cmd          db {_fasm_db_str(sh_cmd)}, 0
exec_path_pfx   db 'executable_path=', 0
align 8
; argv[3] ($0) and argv[4...] ($1...) are populated at runtime in __DATA.
argv            dq sh_arg0, sh_arg1, sh_cmd, 0
                rb 8192
data_end:

align 16384
linkedit_start:
    dq 0, 0
file_end:
file_size = file_end - mach_header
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

    ; Keep extraction isolated inside a locked staging directory and swap atomically so
    ; concurrent cold launches cannot observe partially unpacked payloads.  User
    ; arguments remain in _PYFASM_COMMAND_LINE and never enter cmd.exe syntax.
    cmd_prefix      du 'cmd.exe /d /c if not exist "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}\\{stamp_file}" ((if not exist "%LOCALAPPDATA%\\pyfasm\\apps" mkdir "%LOCALAPPDATA%\\pyfasm\\apps") & 2>nul mkdir "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}.lock" & if not errorlevel 1 ((if exist "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}.tmp" rmdir /s /q "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}.tmp") & mkdir "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}.tmp" & tar -xf "', 0
    cmd_mid         du '" -C "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}.tmp" && (if exist "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}.tmp\\run.bat" ((echo 1 > "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}.tmp\\{stamp_file}") & (if exist "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}" rmdir /s /q "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}") & move "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}.tmp" "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}" >nul)) & rmdir "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}.lock" 2>nul) else (for /L %I in (1,1,30) do @if not exist "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}\\{stamp_file}" ping -n 2 127.0.0.1 >nul)) & call "%LOCALAPPDATA%\\pyfasm\\apps\\{app_name_safe}\\run.bat"', 0
    command_env     du '_PYFASM_COMMAND_LINE', 0

    sz_self_exe     rw 32768
    sz_short_exe    rw 32768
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

    ; tar.exe may use the active ANSI code page for its archive path.  Use
    ; the short DOS path for the launcher itself so Unicode checkout/output
    ; directories cannot become '?' characters in the extraction command.
    lea     rcx, [sz_self_exe]
    lea     rdx, [sz_short_exe]
    mov     r8d, 32768
    call    [GetShortPathNameW]
    test    eax, eax
    jz      .use_long_exe_path
    cmp     eax, 32768
    jae     .use_long_exe_path
    lea     r15, [sz_short_exe]
    jmp     .build_command

.use_long_exe_path:
    lea     r15, [sz_self_exe]

    ; Build full command line: cmd_prefix + selected self path + cmd_mid
.build_command:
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

    ; rsi is set again because the prefix copy loop consumes it.
    mov     rsi, r15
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
    test    ax, ax
    jz      .finish_command
    stosw
    jmp     .copy_mid

.finish_command:
    xor     eax, eax
    stosw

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
           GetShortPathNameW, 'GetShortPathNameW', \\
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
            proj_dir = str(proj_dir_path.resolve())
            entry_rel_win = entry_rel.replace("/", "\\")
            # Directory mode can launch the interpreter directly.  Keeping
            # cmd.exe out of this path is important: the original command-line
            # tail may contain &, |, >, %, or other characters that must stay
            # argument data rather than becoming shell syntax.
            interpreter_win = (
                f'"{proj_venv_win_str}"'
                if proj_venv_win_str
                else '"python.exe"'
            )
            python_command = f'{interpreter_win} {gil_arg}"{entry_rel_win}" '

            win_asm = f"""; ============================================================
; PyFASM Native Project Bootstrapper & Launcher (Windows PE64)
; ============================================================
format PE64 {subsystem}
entry start

include 'win64a.inc'

section '.data' data readable writeable
    env_unbuf_name  du 'PYTHONUNBUFFERED', 0
    env_unbuf_val   du '1', 0

    work_dir        du {_fasm_db_str(proj_dir)}, 0
    python_cmd      du {_fasm_db_str(python_command)}, 0
    python_cmd_buf  rw 65536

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
    call    [SetEnvironmentVariableW]

    call    [GetCommandLineW]
    mov     r12, rax                    ; retain the original command line
    cld
    lea     rdi, [python_cmd_buf]
    lea     rsi, [python_cmd]
.copy_python_cmd:
    lodsw
    test    ax, ax
    jz      .append_python_args
    stosw
    jmp     .copy_python_cmd
.append_python_args:
    mov     rsi, r12
    cmp     word [rsi], 22h
    jne     .skip_unquoted_exe
    add     rsi, 2
.scan_quoted_exe:
    mov     ax, [rsi]
    test    ax, ax
    jz      .finish_python_cmd
    add     rsi, 2
    cmp     ax, 22h
    jne     .scan_quoted_exe
    jmp     .skip_command_spaces
.skip_unquoted_exe:
    mov     ax, [rsi]
    test    ax, ax
    jz      .finish_python_cmd
    cmp     ax, 20h
    je      .skip_command_spaces
    cmp     ax, 9
    je      .skip_command_spaces
    add     rsi, 2
    jmp     .skip_unquoted_exe
.skip_command_spaces:
    mov     ax, [rsi]
    cmp     ax, 20h
    je      .consume_command_space
    cmp     ax, 9
    je      .consume_command_space
    jmp     .copy_python_args
.consume_command_space:
    add     rsi, 2
    jmp     .skip_command_spaces
.copy_python_args:
    lodsw
    test    ax, ax
    jz      .finish_python_cmd
    stosw
    jmp     .copy_python_args
.finish_python_cmd:
    xor     eax, eax
    stosw

    lea     rcx, [startup_info]
    call    [GetStartupInfoW]
{gui_si_patch}
    xor     ecx, ecx
    lea     rdx, [python_cmd_buf]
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

    call    [CreateProcessW]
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
           SetEnvironmentVariableW, 'SetEnvironmentVariableW', \\
           GetCommandLineW, 'GetCommandLineW', \\
           GetStartupInfoW, 'GetStartupInfoW', \\
           CreateProcessW, 'CreateProcessW', \\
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
            project_dir=str(proj_path),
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

        # Sign the Mach-O before appending a one-file payload.  The payload is
        # intentionally outside the executable's code limit and remains
        # discoverable by unzip/tar from the end of the file.
        if target_norm in ("macos", "apple") and sys.platform == "darwin":
            try:
                os.chmod(out_bin, 0o755)
            except Exception:
                pass
            try:
                sign = subprocess.run(
                    ["codesign", "-s", "-", "-f", str(out_bin)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if sign.returncode != 0:
                    sign_log = (sign.stdout + sign.stderr).strip()
                    return False, str(out_bin), f"{log}\nAd-hoc code signing failed: {sign_log}"
            except OSError as exc:
                return False, str(out_bin), f"{log}\nAd-hoc code signing failed: {exc}"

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
                        f'    "%~dp0.venv\\Scripts\\pythonw.exe" "%~dp0_pyfasm_bootstrap.py"\r\n'
                        f') else if exist "%~dp0.venv\\Scripts\\python.exe" (\r\n'
                        f'    "%~dp0.venv\\Scripts\\python.exe" "%~dp0_pyfasm_bootstrap.py"\r\n'
                        f') '
                    )
                else:
                    py_launcher_bat = (
                        f'if exist "%~dp0.venv\\Scripts\\python.exe" (\r\n'
                        f'    "%~dp0.venv\\Scripts\\python.exe" "%~dp0_pyfasm_bootstrap.py"\r\n'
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
                    f'    "%USERPROFILE%\\.local\\bin\\uv.exe" run python "%~dp0_pyfasm_bootstrap.py"\r\n'
                    f') else if exist "%LOCALAPPDATA%\\uv\\bin\\uv.exe" (\r\n'
                    f'    "%LOCALAPPDATA%\\uv\\bin\\uv.exe" run python "%~dp0_pyfasm_bootstrap.py"\r\n'
                    f') else (\r\n'
                    f'    python "%~dp0_pyfasm_bootstrap.py"\r\n'
                    f')\r\n'
                )
                if runtime is not None:
                    bat_script = runtime.runner(entry_rel_win, is_gui)
                    zf.writestr("_pyfasm_bootstrap.py", runtime.bootstrap(entry_rel_posix))
                else:
                    zf.writestr(
                        "_pyfasm_bootstrap.py",
                        self._native_windows_bootstrap(entry_rel_posix),
                    )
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

        return True, str(out_bin), log

