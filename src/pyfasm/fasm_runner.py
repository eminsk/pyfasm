"""
FASM execution wrapper for PyFASM compiler.
Locates FASM assembler and executes assembly jobs.
"""
from __future__ import annotations
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional, Tuple

DEFAULT_FASM_MEMORY_KB = 262144


def _fasm_memory_kb() -> int:
    """Assembler memory limit in kilobytes (override with PYFASM_FASM_MEMORY_KB)."""
    raw = os.environ.get("PYFASM_FASM_MEMORY_KB", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return DEFAULT_FASM_MEMORY_KB


class FasmRunner:
    """Manages discovery and invocation of Flat Assembler (FASM)."""

    DEFAULT_SEARCH_PATHS = [
        r"C:\FASM\FASM.EXE",
        r"C:\Program Files\FASM\fasm.exe",
        "/usr/bin/fasm",
        "/usr/local/bin/fasm",
    ]

    def __init__(self, fasm_path: Optional[str] = None, include_path: Optional[str] = None):
        self.fasm_path = self._locate_fasm(fasm_path)
        self.include_path = self._locate_include(include_path)

    def _locate_fasm(self, explicit_path: Optional[str]) -> str:
        env_fasm = os.environ.get("PYFASM_FASM_PATH") or os.environ.get("FASM_PATH")
        for cand_override in (explicit_path, env_fasm):
            if cand_override and os.path.exists(cand_override):
                return str(Path(cand_override).resolve())

        # 1. Check package bundled bin (e.g. site-packages/pyfasm/bin)
        pkg_bin_dir = Path(__file__).resolve().parent / "bin"
        if pkg_bin_dir.exists() and pkg_bin_dir.is_dir():
            if os.name == "nt":
                for cand_name in ("fasm.exe", "FASM.EXE"):
                    cand = pkg_bin_dir / cand_name
                    if cand.exists():
                        return str(cand.resolve())
            elif sys.platform == "darwin":
                for cand_name in ("fasm.darwin", "fasm"):
                    cand = pkg_bin_dir / cand_name
                    if cand.exists():
                        try:
                            os.chmod(cand, 0o755)
                        except Exception:
                            pass
                        return str(cand.resolve())
            else:
                for cand_name in ("fasm.x64", "fasm"):
                    cand = pkg_bin_dir / cand_name
                    if cand.exists():
                        try:
                            os.chmod(cand, 0o755)
                        except Exception:
                            pass
                        return str(cand.resolve())

        # 2. Check bundled repository tools/fasm
        repo_tools_dir = Path(__file__).resolve().parents[2] / "tools" / "fasm"
        if os.name == "nt":
            cand = repo_tools_dir / "FASM.EXE"
            if cand.exists():
                return str(cand.resolve())
        elif sys.platform == "darwin":
            for bin_name in ("fasm.darwin", "fasm"):
                cand = repo_tools_dir / bin_name
                if cand.exists():
                    try:
                        os.chmod(cand, 0o755)
                    except Exception:
                        pass
                    return str(cand.resolve())
        else:
            for bin_name in ("fasm.x64", "fasm"):
                cand = repo_tools_dir / bin_name
                if cand.exists():
                    try:
                        os.chmod(cand, 0o755)
                    except Exception:
                        pass
                    return str(cand.resolve())

        # Check fasm-modern-sdk paths
        sdk_candidates = [
            Path.home() / "fasm-modern-sdk" / "bin",
        ]
        for sdk_bin in sdk_candidates:
            if sdk_bin.exists():
                target_exe = "fasm.exe" if os.name == "nt" else ("fasm.darwin" if sys.platform == "darwin" else "fasm.x64")
                cand = sdk_bin / target_exe
                if cand.exists():
                    return str(cand.resolve())
                cand_plain = sdk_bin / "fasm"
                if cand_plain.exists():
                    return str(cand_plain.resolve())

        # Check system PATH
        path_which = shutil.which("fasm") or shutil.which("fasm.exe")
        if path_which:
            return str(Path(path_which).resolve())

        # Check default paths
        for p in self.DEFAULT_SEARCH_PATHS:
            if os.path.exists(p):
                return str(Path(p).resolve())

        # Check user cache ~/.pyfasm/fasm (including extracted SDK subdirectories)
        user_fasm_dir = Path.home() / ".pyfasm" / "fasm"
        if user_fasm_dir.exists():
            if os.name == "nt":
                cached_names = ("fasm.exe", "FASM.EXE")
            elif sys.platform == "darwin":
                cached_names = ("fasm.darwin", "fasm")
            else:
                cached_names = ("fasm.x64", "fasm")
            for cand_name in cached_names:
                for cand in user_fasm_dir.rglob(cand_name):
                    if cand.is_file():
                        if os.name != "nt":
                            try:
                                os.chmod(cand, 0o755)
                            except Exception:
                                pass
                        return str(cand.resolve())

        # Auto-download on demand if not found
        try:
            return self._auto_download_fasm(user_fasm_dir)
        except Exception:
            pass

        raise FileNotFoundError(
            "FASM executable not found! Please install FASM or specify its path."
        )

    @staticmethod
    def _download_with_timeout(url: str, dest: Path, timeout: int = 30) -> None:
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": "pyfasm64"})
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as out_f:
            shutil.copyfileobj(resp, out_f)

    @staticmethod
    def _safe_extract_zip(zf, target_dir: Path) -> None:
        base = target_dir.resolve()
        for member in zf.infolist():
            dest = (base / member.filename).resolve()
            if dest == base or base in dest.parents:
                zf.extract(member, base)

    @staticmethod
    def _safe_extract_tar(tf, target_dir: Path) -> None:
        base = target_dir.resolve()
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                continue
            dest = (base / member.name).resolve()
            if dest == base or base in dest.parents:
                tf.extract(member, base)

    def _auto_download_fasm(self, target_dir: Path) -> str:
        import zipfile
        import tarfile

        target_dir.mkdir(parents=True, exist_ok=True)
        # Download modern FASM SDK from official repository: https://github.com/eminsk/fasm-modern-sdk
        sdk_version = "v1.73.36"
        base_url = f"https://github.com/eminsk/fasm-modern-sdk/releases/download/{sdk_version}"

        if os.name == "nt":
            url = f"{base_url}/fasm-modern-sdk-windows-x64.zip"
            zip_dest = target_dir / "fasm-modern-sdk-windows.zip"
            try:
                self._download_with_timeout(url, zip_dest)
                with zipfile.ZipFile(zip_dest, "r") as zf:
                    self._safe_extract_zip(zf, target_dir)
            except Exception:
                url_fb = "https://flatassembler.net/fasmw17332.zip"
                self._download_with_timeout(url_fb, zip_dest)
                with zipfile.ZipFile(zip_dest, "r") as zf:
                    self._safe_extract_zip(zf, target_dir)

            for cand in target_dir.rglob("fasm.exe"):
                return str(cand.resolve())
            for cand in target_dir.rglob("FASM.EXE"):
                return str(cand.resolve())

        elif sys.platform == "darwin":
            url = f"{base_url}/fasm-modern-sdk-macos-x64.tar.gz"
            tgz_dest = target_dir / "fasm-modern-sdk-macos.tar.gz"
            try:
                self._download_with_timeout(url, tgz_dest)
                with tarfile.open(tgz_dest, "r:gz") as tf:
                    self._safe_extract_tar(tf, target_dir)
            except Exception:
                url_fb = "https://raw.githubusercontent.com/STLVNUB/fasm-osx/master/fasm"
                dest = target_dir / "fasm"
                self._download_with_timeout(url_fb, dest)
                try:
                    os.chmod(dest, 0o755)
                except Exception:
                    pass
                return str(dest.resolve())

            for cand in target_dir.rglob("fasm.darwin"):
                if cand.is_file():
                    try:
                        os.chmod(cand, 0o755)
                    except Exception:
                        pass
                    return str(cand.resolve())
            for cand in target_dir.rglob("fasm"):
                if cand.is_file():
                    try:
                        os.chmod(cand, 0o755)
                    except Exception:
                        pass
                    return str(cand.resolve())

        else:
            url = f"{base_url}/fasm-modern-sdk-linux-x64.tar.gz"
            tgz_dest = target_dir / "fasm-modern-sdk-linux.tar.gz"
            try:
                self._download_with_timeout(url, tgz_dest)
                with tarfile.open(tgz_dest, "r:gz") as tf:
                    self._safe_extract_tar(tf, target_dir)
            except Exception:
                url_fb = "https://flatassembler.net/fasm-1.73.32.tgz"
                self._download_with_timeout(url_fb, tgz_dest)
                with tarfile.open(tgz_dest, "r:gz") as tf:
                    self._safe_extract_tar(tf, target_dir)

            for cand in target_dir.rglob("fasm.x64"):
                if cand.is_file():
                    try:
                        os.chmod(cand, 0o755)
                    except Exception:
                        pass
                    return str(cand.resolve())
            for cand in target_dir.rglob("fasm"):
                if cand.is_file():
                    try:
                        os.chmod(cand, 0o755)
                    except Exception:
                        pass
                    return str(cand.resolve())

        raise FileNotFoundError("Could not download FASM Modern SDK from eminsk/fasm-modern-sdk")

    def _locate_include(self, explicit_include: Optional[str]) -> str:
        env_inc = os.environ.get("PYFASM_INCLUDE_PATH")
        if explicit_include and os.path.exists(explicit_include):
            inc_path = Path(explicit_include).resolve()
        elif env_inc and os.path.exists(env_inc):
            inc_path = Path(env_inc).resolve()
        else:
            fasm_dir = Path(self.fasm_path).parent
            pkg_inc = Path(__file__).resolve().parent / "include"
            repo_inc = Path(__file__).resolve().parents[2] / "tools" / "fasm" / "INCLUDE"
            candidates = [
                pkg_inc,
                fasm_dir / "INCLUDE",
                fasm_dir / "include",
                fasm_dir.parent / "include",
                fasm_dir.parent / "include" / "core",
                repo_inc,
                Path.home() / "fasm-modern-sdk" / "include",
                Path.cwd() / "asm" / "INCLUDE",
                Path.home() / ".pyfasm" / "fasm" / "INCLUDE",
                fasm_dir,
            ]
            inc_path = None
            for cand in candidates:
                if cand.exists() and cand.is_dir():
                    if (cand / "WIN64A.INC").exists() or (cand / "win64a.inc").exists():
                        inc_path = cand.resolve()
                        break
                    elif (cand / "core" / "WIN64A.INC").exists() or (cand / "core" / "win64a.inc").exists():
                        inc_path = (cand / "core").resolve()
                        break
            if not inc_path:
                for cand in candidates:
                    if cand.exists() and cand.is_dir():
                        inc_path = cand.resolve()
                        break
            if not inc_path:
                inc_path = fasm_dir.resolve()

        if os.name != "nt" and inc_path.exists() and inc_path.is_dir():
            if not self._ensure_case_folded_include(inc_path):
                mirror = Path.home() / ".cache" / "pyfasm" / "include"
                if self._build_case_folded_mirror(inc_path, mirror):
                    inc_path = mirror

        return str(inc_path)

    def locate_fasmg(self, explicit_path: Optional[str] = None) -> str:
        """Locate the FASM 2 (fasmg) engine bundled with pyfasm or fasm-modern-sdk."""
        env_fasmg = os.environ.get("PYFASM_FASMG_PATH")
        for cand_override in (explicit_path, env_fasmg):
            if cand_override and os.path.exists(cand_override):
                return str(Path(cand_override).resolve())

        pkg_bin = Path(__file__).resolve().parent / "bin"
        sdk_bin = Path(__file__).resolve().parents[3] / "fasm-modern-sdk" / "bin"
        home_sdk_bin = Path.home() / "fasm-modern-sdk" / "bin"
        if os.name == "nt":
            names = ("fasmg.exe", "FASMG.EXE")
        elif sys.platform == "darwin":
            names = ("fasmg.darwin", "fasmg")
        else:
            names = ("fasmg.x64", "fasmg")

        for folder in (pkg_bin, sdk_bin, home_sdk_bin):
            for name in names:
                cand = folder / name
                if cand.is_file():
                    if os.name != "nt":
                        try:
                            os.chmod(cand, 0o755)
                        except OSError:
                            pass
                    return str(cand.resolve())

        for name in names:
            which = shutil.which(name)
            if which:
                return str(Path(which).resolve())

        raise FileNotFoundError(
            "fasmg executable not found! Checked bundled bin/ and fasm-modern-sdk/bin/."
        )

    def locate_fasmg_include(self, explicit_include: Optional[str] = None) -> str:
        """Locate the include/fasmg macro directory for FASM 2 assembly."""
        env_inc = os.environ.get("PYFASM_FASMG_INCLUDE_PATH")
        pkg_inc = Path(__file__).resolve().parent / "include" / "fasmg"
        sdk_inc = Path(__file__).resolve().parents[3] / "fasm-modern-sdk" / "include" / "fasmg"
        home_sdk_inc = Path.home() / "fasm-modern-sdk" / "include" / "fasmg"
        for cand in (explicit_include, env_inc, pkg_inc, sdk_inc, home_sdk_inc):
            if cand and Path(cand).is_dir() and (Path(cand) / "fasm2.inc").is_file():
                return str(Path(cand).resolve())
        return str(Path(self.include_path).resolve())

    @staticmethod
    def _windows_fasm_path(path: Path) -> str:
        """Return an FASM-compatible path on Windows.

        FASM 1.73.x uses the ANSI file APIs for source, output and include
        paths.  Prefer the short DOS path when available so a Unicode user
        profile or checkout path cannot make an otherwise valid assembly
        fail with ``source file not found``.
        """
        value = str(path)
        if os.name != "nt" or all(ord(char) < 128 for char in value):
            return value
        try:
            import ctypes

            get_short_path = ctypes.windll.kernel32.GetShortPathNameW
            get_short_path.argtypes = [
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_uint32,
            ]
            get_short_path.restype = ctypes.c_uint32
            buffer = ctypes.create_unicode_buffer(32768)
            length = get_short_path(value, buffer, len(buffer))
            if length:
                short_value = buffer.value
                if all(ord(char) < 128 for char in short_value):
                    return short_value
        except Exception:
            pass
        return value

    @staticmethod
    def _ensure_case_folded_include(base_inc: Path) -> bool:
        """Creates symlinks for case-insensitive include resolution on case-sensitive filesystems (Linux)."""
        ok = True
        try:
            for root, dirs, files in os.walk(base_inc):
                r_path = Path(root)
                for d in list(dirs):
                    low_d = d.lower()
                    if low_d != d:
                        target = r_path / low_d
                        if not target.exists():
                            try:
                                os.symlink(d, target)
                            except Exception:
                                ok = False
                for f in files:
                    low_f = f.lower()
                    if low_f != f:
                        target = r_path / low_f
                        if not target.exists():
                            try:
                                os.symlink(f, target)
                            except Exception:
                                ok = False
        except Exception:
            return False
        return ok

    @staticmethod
    def _build_case_folded_mirror(src_inc: Path, dst_mirror: Path) -> bool:
        """Creates a writable case-folded symlink mirror when include dir is read-only."""
        try:
            src_inc = src_inc.resolve()
            dst_mirror.mkdir(parents=True, exist_ok=True)
            for root, dirs, files in os.walk(src_inc):
                rel = Path(root).relative_to(src_inc)
                for d in dirs:
                    (dst_mirror / rel / d).mkdir(parents=True, exist_ok=True)
                    low_d = d.lower()
                    if low_d != d:
                        link_d = dst_mirror / rel / low_d
                        if not link_d.exists():
                            try:
                                os.symlink(d, link_d)
                            except Exception:
                                pass
                for f in files:
                    src_f = Path(root) / f
                    for name_variant in {f, f.lower()}:
                        dst_f = dst_mirror / rel / name_variant
                        if not dst_f.exists():
                            try:
                                os.symlink(src_f, dst_f)
                            except Exception:
                                pass
            return True
        except Exception:
            return False

    def _run_assembler_binary(
        self,
        assembler_exe: str,
        include_dir: str,
        extra_flags: list[str],
        asm_content: Optional[str],
        output_binary: str,
        asm_file_path: Optional[str] = None,
        keep_asm: bool = True,
    ) -> Tuple[bool, str]:
        """Shared assembly helper supporting Unicode staging and Apple Silicon Rosetta fallback."""
        out_bin = Path(output_binary).resolve()
        out_bin.parent.mkdir(parents=True, exist_ok=True)
        asm_path = Path(asm_file_path).resolve() if asm_file_path else out_bin.with_suffix(".asm")
        if asm_content is not None:
            asm_path.parent.mkdir(parents=True, exist_ok=True)
            normalized = asm_content.replace("\r\n", "\n") if "\r" in asm_content else asm_content
            with open(asm_path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(normalized)

        env = os.environ.copy()
        env["INCLUDE"] = self._windows_fasm_path(Path(include_dir))

        stage_dir = None
        fasm_asm_path = asm_path
        fasm_out_bin = out_bin
        fasm_cwd = asm_path.parent
        if os.name == "nt" and any(
            any(ord(char) >= 128 for char in value)
            for value in (str(asm_path), str(out_bin), assembler_exe, include_dir)
        ):
            stage_dir = Path(tempfile.mkdtemp(prefix="pyfasm-fasm-"))
            fasm_asm_path = stage_dir / "input.asm"
            fasm_out_bin = stage_dir / "output.bin"
            shutil.copy2(asm_path, fasm_asm_path)
            fasm_cwd = stage_dir

        cmd = [
            self._windows_fasm_path(Path(assembler_exe)),
            *extra_flags,
            self._windows_fasm_path(fasm_asm_path),
            self._windows_fasm_path(fasm_out_bin),
        ]

        try:
            res = subprocess.run(
                cmd,
                env=env,
                cwd=self._windows_fasm_path(fasm_cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )
            if res.returncode != 0 and sys.platform == "darwin" and shutil.which("arch"):
                arch_res = subprocess.run(
                    ["arch", "-x86_64"] + cmd,
                    env=env,
                    cwd=str(fasm_cwd),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    check=False,
                )
                if arch_res.returncode == 0:
                    res = arch_res

            success = (res.returncode == 0) and fasm_out_bin.exists()
            if success and fasm_out_bin != out_bin:
                shutil.copyfile(fasm_out_bin, out_bin)
                success = out_bin.exists()
            log = res.stdout.strip()
            if not keep_asm and asm_file_path is None:
                try:
                    asm_path.unlink()
                except OSError:
                    pass
            return success, log
        except Exception as e:
            if sys.platform == "darwin" and shutil.which("arch"):
                try:
                    arch_res = subprocess.run(
                        ["arch", "-x86_64"] + cmd,
                        env=env,
                        cwd=str(fasm_cwd),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        check=False,
                    )
                    success = (arch_res.returncode == 0) and fasm_out_bin.exists()
                    if success and fasm_out_bin != out_bin:
                        shutil.copyfile(fasm_out_bin, out_bin)
                        success = out_bin.exists()
                    return success, arch_res.stdout.strip()
                except Exception:
                    pass
            return False, f"Execution failed: {e}"
        finally:
            if stage_dir is not None:
                shutil.rmtree(stage_dir, ignore_errors=True)

    def assemble(
        self,
        asm_content: str,
        output_binary: str,
        asm_file_path: Optional[str] = None,
        keep_asm: bool = True,
    ) -> Tuple[bool, str]:
        """Assembles asm_content into output_binary using FASM 1.73.x."""
        return self._run_assembler_binary(
            self.fasm_path,
            self.include_path,
            ["-m", str(_fasm_memory_kb())],
            asm_content,
            output_binary,
            asm_file_path=asm_file_path,
            keep_asm=keep_asm,
        )

    def assemble_fasmg(
        self,
        asm_content: str,
        output_binary: str,
        asm_file_path: Optional[str] = None,
        keep_asm: bool = True,
        fasmg_path: Optional[str] = None,
        include_path: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Assembles FASM 2 (fasmg) source into an executable or COFF/ELF/Mach-O object."""
        exe = self.locate_fasmg(fasmg_path)
        inc = self.locate_fasmg_include(include_path)
        return self._run_assembler_binary(
            exe,
            inc,
            [],
            asm_content,
            output_binary,
            asm_file_path=asm_file_path,
            keep_asm=keep_asm,
        )

    def assemble_fasmg_file(
        self,
        asm_file_path: str,
        output_binary: str,
        keep_asm: bool = False,
        fasmg_path: Optional[str] = None,
        include_path: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Assemble an existing `.asm` file on disk via `fasmg` without copying strings in RAM."""
        exe = self.locate_fasmg(fasmg_path)
        inc = self.locate_fasmg_include(include_path)
        return self._run_assembler_binary(
            exe,
            inc,
            [],
            None,
            output_binary,
            asm_file_path=asm_file_path,
            keep_asm=keep_asm,
        )
