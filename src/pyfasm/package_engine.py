"""Universal Python Project & Third-Party Package Dependency Engine.

Discovers, classifies, and resolves full project dependency graphs (inspired by
Nuitka's recursion + package config manifests + delvewheel/PE DLL scanning):

- Classifies modules into:
  * `COMPILED_FASM`: project and pure-Python package modules compiled via IR -> `fasmg`
    into native x86-64 machine code registered through PyFASM's in-binary `sys.meta_path`
    Finder/Loader (no `.py` source files executed for compiled modules).
  * `EXTENSION_BINARY`: binary C/C++/Cython extensions (`.pyd` / `.so` / `.dll`).
  * `STDLIB`: Python standard library modules (`Lib/`, `DLLs/`).
  * `DATA_AND_DLLS`: data assets (`.json`, `.ttf`, `.png`, etc.), `<pkg>.libs` DLLs
    (delvewheel), transitive PE32/PE32+ DLL dependencies, and `tcl`/`tk` trees.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
from enum import Enum
import os
from pathlib import Path
import re
import struct
import sys
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from pyfasm.module_discovery import find_project_venv


class PackageUnitKind(str, Enum):
    COMPILED_FASM = "compiled_fasm"
    EXTENSION_BINARY = "extension_binary"
    STDLIB = "stdlib"
    DATA_AND_DLLS = "data_and_dlls"


@dataclass(frozen=True)
class PackageManifest:
    """Declarative package rules (assets, hidden/implicit imports, delvewheel libs)."""

    name: str
    implicit_imports: Tuple[str, ...] = ()
    data_dirs: Tuple[str, ...] = ()
    delvewheel_libs: Tuple[str, ...] = ()
    requires_tcl_tk: bool = False
    binary_only_submodules: Tuple[str, ...] = ()


PACKAGE_RULES: Dict[str, PackageManifest] = {
    "customtkinter": PackageManifest(
        name="customtkinter",
        implicit_imports=(
            "darkdetect",
            "packaging",
            "tkinter",
            "tkinter.ttk",
            "tkinter.filedialog",
            "tkinter.font",
            "PIL",
            "PIL.Image",
            "PIL.ImageTk",
        ),
        data_dirs=("assets",),
        requires_tcl_tk=True,
    ),
    "tkinter": PackageManifest(
        name="tkinter",
        implicit_imports=("_tkinter",),
        requires_tcl_tk=True,
    ),
    "pygame": PackageManifest(
        name="pygame",
        implicit_imports=("pygame.locals", "pygame.base", "pygame.display", "pygame.font", "pygame.image"),
        data_dirs=(".",),
        delvewheel_libs=("pygame.libs",),
    ),
    "pygame_ce": PackageManifest(
        name="pygame_ce",
        implicit_imports=("pygame.locals",),
        data_dirs=(".",),
        delvewheel_libs=("pygame_ce.libs",),
    ),
    "numpy": PackageManifest(
        name="numpy",
        implicit_imports=(
            "numpy._core",
            "numpy.core",
            "numpy.linalg",
            "numpy.fft",
            "numpy.random",
            "numpy.ctypeslib",
        ),
        delvewheel_libs=("numpy.libs",),
    ),
    "scipy": PackageManifest(
        name="scipy",
        implicit_imports=("numpy",),
        delvewheel_libs=("scipy.libs",),
    ),
    "PIL": PackageManifest(
        name="PIL",
        implicit_imports=("PIL._imaging", "PIL.Image"),
        delvewheel_libs=("pillow.libs",),
    ),
    "matplotlib": PackageManifest(
        name="matplotlib",
        implicit_imports=(
            "numpy",
            "PIL",
            "matplotlib.backends.backend_agg",
            "matplotlib.backends.backend_tkagg",
        ),
        data_dirs=("mpl-data",),
        delvewheel_libs=("matplotlib.libs",),
        requires_tcl_tk=True,
    ),
    "sqlite3": PackageManifest(
        name="sqlite3",
        implicit_imports=("_sqlite3",),
    ),
    "ctypes": PackageManifest(
        name="ctypes",
        implicit_imports=("_ctypes",),
    ),
    "ssl": PackageManifest(
        name="ssl",
        implicit_imports=("_ssl",),
    ),
    "certifi": PackageManifest(
        name="certifi",
        data_dirs=(".",),
    ),
    "pandas": PackageManifest(
        name="pandas",
        implicit_imports=("numpy", "pytz", "dateutil"),
        delvewheel_libs=("pandas.libs",),
    ),
    "cv2": PackageManifest(
        name="cv2",
        implicit_imports=("numpy",),
        data_dirs=(".",),
        delvewheel_libs=("opencv_python.libs",),
    ),
}


def _parse_simple_toml(text: str) -> Dict[str, Any]:
    """Minimal pure-Python TOML reader fallback for Python <3.11 without `tomli`."""
    try:
        import tomllib  # type: ignore

        return tomllib.loads(text)
    except ImportError:
        pass
    try:
        import tomli  # type: ignore

        return tomli.loads(text)
    except ImportError:
        pass

    root: Dict[str, Any] = {}
    cur: Dict[str, Any] = root
    buf_lines = text.splitlines()
    idx = 0
    while idx < len(buf_lines):
        raw = buf_lines[idx]
        idx += 1
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            sect = line[1:-1].strip()
            target_d = root
            for part in sect.split("."):
                k = part.strip().strip('"').strip("'")
                nxt = target_d.setdefault(k, {})
                if not isinstance(nxt, dict):
                    nxt = {}
                    target_d[k] = nxt
                target_d = nxt
            cur = target_d
            continue
        if "=" not in line:
            continue
        k_raw, v_raw = line.split("=", 1)
        k = k_raw.strip().strip('"').strip("'")
        v_str = v_raw.strip()
        while v_str.startswith("[") and not v_str.endswith("]") and idx < len(buf_lines):
            nxt_line = buf_lines[idx].split("#", 1)[0].strip()
            idx += 1
            v_str += " " + nxt_line
        try:
            cur[k] = ast.literal_eval(v_str)
        except Exception:
            if v_str.lower() == "true":
                cur[k] = True
            elif v_str.lower() == "false":
                cur[k] = False
            else:
                cur[k] = v_str.strip('"').strip("'")
    return root


def _manifest_from_mapping(name: str, cfg: Dict[str, Any], base: Optional[PackageManifest] = None) -> PackageManifest:
    def _as_tuple(key: str, default: Tuple[str, ...]) -> Tuple[str, ...]:
        val = cfg.get(key)
        if val is None:
            return default
        if isinstance(val, str):
            merged = list(default)
            if val not in merged:
                merged.append(val)
            return tuple(merged)
        if isinstance(val, (list, tuple)):
            merged = list(default)
            for item in val:
                s = str(item)
                if s not in merged:
                    merged.append(s)
            return tuple(merged)
        return default

    return PackageManifest(
        name=name,
        implicit_imports=_as_tuple("implicit_imports", base.implicit_imports if base else ()),
        data_dirs=_as_tuple("data_dirs", base.data_dirs if base else ()),
        delvewheel_libs=_as_tuple("delvewheel_libs", base.delvewheel_libs if base else ()),
        requires_tcl_tk=bool(cfg["requires_tcl_tk"]) if "requires_tcl_tk" in cfg else (base.requires_tcl_tk if base else False),
        binary_only_submodules=_as_tuple("binary_only_submodules", base.binary_only_submodules if base else ()),
    )


def load_external_package_manifests(
    project_root: Path,
    site_roots: Sequence[Path] = (),
) -> Tuple[Dict[str, PackageManifest], Dict[str, Any]]:
    """Load external TOML/YAML package & project rules from `pyproject.toml` / `pyfasm.toml` / `pyfasm.yaml`."""
    rules: Dict[str, PackageManifest] = dict(PACKAGE_RULES)
    project_cfg: Dict[str, Any] = {}

    def _merge_config_dict(raw_cfg: Dict[str, Any]) -> None:
        if not isinstance(raw_cfg, dict):
            return
        for key in ("implicit_imports", "data_dirs", "extra_search_paths", "no_compile", "dlls"):
            if key in raw_cfg:
                prev = list(project_cfg.get(key, []))
                val = raw_cfg[key]
                items = [val] if isinstance(val, str) else list(val or ())
                for item in items:
                    if item not in prev:
                        prev.append(item)
                project_cfg[key] = prev
        pkgs = raw_cfg.get("packages")
        if isinstance(pkgs, dict):
            for pkg_name, pkg_data in pkgs.items():
                if isinstance(pkg_data, dict):
                    rules[pkg_name] = _manifest_from_mapping(pkg_name, pkg_data, rules.get(pkg_name))

    cand_files = [
        project_root / "pyproject.toml",
        project_root / "pyfasm.toml",
        project_root / "pyfasm.yaml",
        project_root / "pyfasm.yml",
    ]
    for cfg_path in cand_files:
        if not cfg_path.is_file():
            continue
        try:
            text = cfg_path.read_text(encoding="utf-8")
        except OSError:
            continue
        if cfg_path.suffix.lower() == ".toml":
            parsed = _parse_simple_toml(text)
            if cfg_path.name == "pyproject.toml":
                tool_cfg = parsed.get("tool", {}).get("pyfasm")
                if isinstance(tool_cfg, dict):
                    _merge_config_dict(tool_cfg)
            else:
                _merge_config_dict(parsed)
        else:
            try:
                import yaml  # type: ignore

                parsed_yaml = yaml.safe_load(text)
                if isinstance(parsed_yaml, dict):
                    _merge_config_dict(parsed_yaml)
            except Exception:
                pass

    # Also allow third-party site-packages to ship `<pkg>/pyfasm.toml` metadata.
    for sp in site_roots:
        if not sp.is_dir():
            continue
        for pkg_toml in sorted(sp.glob("*/pyfasm.toml")):
            pkg_name = pkg_toml.parent.name
            try:
                pkg_parsed = _parse_simple_toml(pkg_toml.read_text(encoding="utf-8"))
                pkg_section = pkg_parsed.get("package", pkg_parsed)
                if isinstance(pkg_section, dict):
                    rules[pkg_name] = _manifest_from_mapping(pkg_name, pkg_section, rules.get(pkg_name))
            except Exception:
                continue

    return rules, project_cfg


_WINDOWS_SYSTEM_DLLS: Set[str] = {
    "kernel32.dll",
    "kernelbase.dll",
    "user32.dll",
    "gdi32.dll",
    "gdiplus.dll",
    "advapi32.dll",
    "shell32.dll",
    "shlwapi.dll",
    "ole32.dll",
    "oleaut32.dll",
    "comctl32.dll",
    "comdlg32.dll",
    "msvcrt.dll",
    "ucrtbase.dll",
    "ntdll.dll",
    "ws2_32.dll",
    "iphlpapi.dll",
    "bcrypt.dll",
    "crypt32.dll",
    "secur32.dll",
    "rpcrt4.dll",
    "winmm.dll",
    "imm32.dll",
    "setupapi.dll",
    "dwmapi.dll",
    "uxtheme.dll",
    "version.dll",
    "dbghelp.dll",
    "psapi.dll",
    "userenv.dll",
    "powrprof.dll",
    "opengl32.dll",
    "glu32.dll",
    "d3d9.dll",
    "d3d11.dll",
    "dxgi.dll",
    "xinput1_4.dll",
    "xinput9_1_0.dll",
    "cfgmgr32.dll",
    "wintrust.dll",
    "netapi32.dll",
    "mpr.dll",
    "winhttp.dll",
    "wininet.dll",
}

_ASSET_SKIP_SUFFIXES: Set[str] = {".py", ".pyw", ".pyc", ".pyo", ".pyi"}
_COMPILED_BIN_SUFFIXES: Set[str] = {".pyd", ".dll", ".so", ".dylib"}


def _is_windows_api_set(dll_name_lower: str) -> bool:
    return (
        dll_name_lower in _WINDOWS_SYSTEM_DLLS
        or dll_name_lower.startswith(("api-ms-win-", "ext-ms-win-", "python3"))
    )


def inspect_pe_imports(pe_path: Path) -> List[str]:
    """Read imported + delay-loaded DLL names from a PE32/PE32+ binary without `pefile`."""
    try:
        data = Path(pe_path).read_bytes()
    except OSError:
        return []
    if len(data) < 0x40 or data[:2] != b"MZ":
        return []
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_off + 24 > len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
        return []

    num_sec = struct.unpack_from("<H", data, pe_off + 6)[0]
    opt_sz = struct.unpack_from("<H", data, pe_off + 20)[0]
    opt_off = pe_off + 24
    if opt_off + 2 > len(data):
        return []
    magic = struct.unpack_from("<H", data, opt_off)[0]
    if magic == 0x20B:  # PE32+
        dd_off = opt_off + 112
    elif magic == 0x10B:  # PE32
        dd_off = opt_off + 96
    else:
        return []

    sec_off = opt_off + opt_sz
    if sec_off + num_sec * 40 > len(data):
        return []
    sections: List[Tuple[int, int, int]] = []
    for i in range(num_sec):
        vsz, va, rsz, rp = struct.unpack_from("<IIII", data, sec_off + i * 40 + 8)
        span = max(vsz, rsz)
        if span > 0:
            sections.append((va, span, rp))

    def rva_to_off(rva: int) -> Optional[int]:
        if rva == 0:
            return None
        for va, span, rp in sections:
            if va <= rva < va + span:
                off = rp + (rva - va)
                return off if off < len(data) else None
        return None

    def read_cstr(rva: int) -> Optional[str]:
        off = rva_to_off(rva)
        if off is None:
            return None
        try:
            end = data.index(b"\x00", off)
        except ValueError:
            return None
        return data[off:end].decode("ascii", errors="ignore")

    dlls: List[str] = []
    seen: Set[str] = set()

    # Standard Import Directory (DataDirectory[1])
    if dd_off + 16 <= sec_off:
        imp_rva, imp_size = struct.unpack_from("<II", data, dd_off + 8)
        imp_off = rva_to_off(imp_rva)
        if imp_off is not None and imp_size > 0:
            cursor = imp_off
            while cursor + 20 <= len(data):
                ilt, ts, fwd, name_rva, iat = struct.unpack_from("<IIIII", data, cursor)
                if ilt == 0 and name_rva == 0 and iat == 0:
                    break
                if name_rva:
                    name = read_cstr(name_rva)
                    if name and name.lower() not in seen:
                        seen.add(name.lower())
                        dlls.append(name)
                cursor += 20

    # Delay-Load Import Directory (DataDirectory[13])
    if dd_off + 14 * 8 <= sec_off:
        dly_rva, dly_size = struct.unpack_from("<II", data, dd_off + 13 * 8)
        dly_off = rva_to_off(dly_rva)
        if dly_off is not None and dly_size > 0:
            cursor = dly_off
            while cursor + 32 <= len(data):
                gr_attrs, rva_name, rva_hmod, rva_iat = struct.unpack_from("<IIII", data, cursor)
                if gr_attrs == 0 and rva_name == 0 and rva_hmod == 0 and rva_iat == 0:
                    break
                if rva_name:
                    name = read_cstr(rva_name)
                    if name and name.lower() not in seen:
                        seen.add(name.lower())
                        dlls.append(name)
                cursor += 32

    return dlls


def collect_transitive_pe_dlls(
    root_binaries: Iterable[Path],
    search_dirs: Sequence[Path],
) -> Dict[str, Path]:
    """Resolve non-system DLL dependencies transitively for `.pyd`/`.dll` files."""
    return collect_transitive_native_deps(root_binaries, search_dirs, target="win64")


_LINUX_SYSTEM_LIBS_RE = re.compile(
    r"^(libc\.so|libm\.so|libdl\.so|libpthread\.so|librt\.so|libutil\.so|libnsl\.so|"
    r"libresolv\.so|ld-linux|linux-vdso|libgcc_s\.so|libstdc\+\+\.so|libpython3)"
)


def _is_posix_system_lib(name: str, target: str) -> bool:
    if target == "linux":
        leaf = name.rsplit("/", 1)[-1].lower()
        return bool(_LINUX_SYSTEM_LIBS_RE.match(leaf))
    # macOS: system frameworks & /usr/lib dylibs live in dyld shared cache
    low = name.lower()
    if low.startswith(("/usr/lib/", "/system/library/")):
        return True
    leaf = low.rsplit("/", 1)[-1]
    return leaf in ("libsystem.b.dylib", "libc++.1.dylib", "libc++abi.dylib") or leaf.startswith("libpython3")


def inspect_elf_imports(elf_path: Path) -> List[str]:
    """Extract `DT_NEEDED` shared library names from a 64-bit ELF binary without `ldd`/`readelf`."""
    try:
        data = Path(elf_path).read_bytes()
    except OSError:
        return []
    if len(data) < 64 or data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
        return []
    e_shoff = struct.unpack_from("<Q", data, 40)[0]
    e_shentsize, e_shnum = struct.unpack_from("<HH", data, 58)
    e_phoff = struct.unpack_from("<Q", data, 32)[0]
    e_phentsize, e_phnum = struct.unpack_from("<HH", data, 54)

    # Prefer SHT_DYNAMIC (type 6) with linked SHT_STRTAB
    dyn_off: Optional[int] = None
    dyn_size: int = 0
    strtab_off: Optional[int] = None
    strtab_size: int = 0
    if e_shoff and e_shentsize >= 64 and e_shoff + e_shnum * e_shentsize <= len(data):
        shdrs = [struct.unpack_from("<IIQQQQIIQQ", data, e_shoff + i * e_shentsize) for i in range(e_shnum)]
        for sh_name, sh_type, sh_flags, sh_addr, sh_offset, sh_size, sh_link, sh_info, _, _ in shdrs:
            if sh_type == 6 and sh_link < len(shdrs):
                dyn_off, dyn_size = sh_offset, sh_size
                _, _, _, _, st_off, st_sz, *_ = shdrs[sh_link]
                strtab_off, strtab_size = st_off, st_sz
                break

    if dyn_off is not None and strtab_off is not None and dyn_off + dyn_size <= len(data):
        needed: List[str] = []
        seen: Set[str] = set()
        for off in range(dyn_off, dyn_off + dyn_size - 15, 16):
            d_tag, d_val = struct.unpack_from("<qQ", data, off)
            if d_tag == 0:
                break
            if d_tag == 1 and strtab_off + d_val < len(data):  # DT_NEEDED
                end = data.find(b"\x00", strtab_off + d_val)
                if end > strtab_off + d_val:
                    name = data[strtab_off + d_val : end].decode("utf-8", errors="ignore")
                    if name and name not in seen:
                        seen.add(name)
                        needed.append(name)
        return needed

    # Fallback: PT_DYNAMIC + PT_LOAD mapping when section headers are stripped
    if e_phoff and e_phoff + e_phnum * e_phentsize <= len(data):
        loads: List[Tuple[int, int, int]] = []
        pt_dyn: Optional[Tuple[int, int]] = None
        for i in range(e_phnum):
            p_type, _, p_offset, p_vaddr, _, p_filesz, _, _ = struct.unpack_from("<IIQQQQQQ", data, e_phoff + i * e_phentsize)
            if p_type == 1 and p_filesz > 0:
                loads.append((p_vaddr, p_vaddr + p_filesz, p_offset))
            elif p_type == 2 and p_filesz > 0:
                pt_dyn = (p_offset, p_filesz)
        if pt_dyn is None:
            return []
        d_off, d_sz = pt_dyn
        strtab_va: Optional[int] = None
        needed_offs: List[int] = []
        for off in range(d_off, min(len(data), d_off + d_sz) - 15, 16):
            d_tag, d_val = struct.unpack_from("<qQ", data, off)
            if d_tag == 0:
                break
            if d_tag == 1:
                needed_offs.append(d_val)
            elif d_tag == 5:  # DT_STRTAB
                strtab_va = d_val
        if strtab_va is None:
            return []
        str_off: Optional[int] = None
        for lo, hi, foff in loads:
            if lo <= strtab_va < hi:
                str_off = foff + (strtab_va - lo)
                break
        if str_off is None:
            return []
        out_needed: List[str] = []
        for n_off in needed_offs:
            pos = str_off + n_off
            if pos < len(data):
                end = data.find(b"\x00", pos)
                if end > pos:
                    val = data[pos:end].decode("utf-8", errors="ignore")
                    if val and val not in out_needed:
                        out_needed.append(val)
        return out_needed
    return []


def inspect_macho_imports(macho_path: Path) -> List[str]:
    """Extract `LC_LOAD_DYLIB` / `LC_REEXPORT_DYLIB` paths from a Mach-O 64 binary without `otool`."""
    try:
        data = Path(macho_path).read_bytes()
    except OSError:
        return []
    if len(data) < 32:
        return []
    base = 0
    magic_le = struct.unpack_from("<I", data, 0)[0]
    if magic_le == 0xBEBAFECA:  # fat binary (big endian header)
        nfat = struct.unpack_from(">I", data, 4)[0]
        for i in range(min(nfat, 16)):
            if 8 + (i + 1) * 20 > len(data):
                break
            cputype, _, offset, _, _ = struct.unpack_from(">IIIII", data, 8 + i * 20)
            if cputype == 0x01000007 and offset + 32 <= len(data):
                base = offset
                magic_le = struct.unpack_from("<I", data, base)[0]
                break
    if magic_le != 0xFEEDFACF or base + 32 > len(data):
        return []
    _, _, _, _, ncmds, _, _ = struct.unpack_from("<7I", data, base)
    off = base + 32
    dylibs: List[str] = []
    seen: Set[str] = set()
    for _ in range(min(ncmds, 2048)):
        if off + 8 > len(data):
            break
        cmd, cmdsize = struct.unpack_from("<II", data, off)
        if cmdsize < 8 or off + cmdsize > len(data):
            break
        if cmd in (0xC, 0x80000018, 0x8000001F, 0x80000022) and cmdsize >= 24:
            str_off = struct.unpack_from("<I", data, off + 8)[0]
            if 24 <= str_off < cmdsize:
                end = data.find(b"\x00", off + str_off, off + cmdsize)
                if end == -1:
                    end = off + cmdsize
                path_str = data[off + str_off : end].decode("utf-8", errors="ignore")
                if path_str and path_str not in seen:
                    seen.add(path_str)
                    dylibs.append(path_str)
        off += cmdsize
    return dylibs


def collect_transitive_native_deps(
    root_binaries: Iterable[Path],
    search_dirs: Sequence[Path],
    target: str = "win64",
) -> Dict[str, Path]:
    """Resolve non-system native shared libraries transitively across PE, ELF, and Mach-O."""
    norm_t = (target or "win64").lower()
    if norm_t in ("win64", "windows", "pe64"):
        norm_t = "win64"
    elif norm_t in ("macos", "darwin", "apple", "macho64", "macos-arm64", "macos-aarch64", "apple-silicon", "arm64-macos", "arm64", "macos-universal", "universal", "apple-universal"):
        norm_t = "macos"
    else:
        norm_t = "linux"

    found: Dict[str, Path] = {}
    scanned: Set[Path] = set()
    queue: List[Path] = [Path(p).resolve() for p in root_binaries if Path(p).is_file()]
    clean_dirs = [Path(d).resolve() for d in search_dirs if Path(d).is_dir()]

    while queue:
        cur = queue.pop(0)
        if cur in scanned:
            continue
        scanned.add(cur)

        local_dirs = [cur.parent, *clean_dirs]
        if norm_t == "win64":
            deps = inspect_pe_imports(cur)
        elif norm_t == "linux":
            deps = inspect_elf_imports(cur)
        else:
            deps = inspect_macho_imports(cur)
            for extra_sub in (".dylibs", "Frameworks", "../Frameworks"):
                sd = (cur.parent / extra_sub).resolve()
                if sd.is_dir() and sd not in local_dirs:
                    local_dirs.append(sd)

        for dep in deps:
            if norm_t == "win64":
                key = dep.lower()
                if _is_windows_api_set(key) or key in found:
                    continue
                leaf = dep
            else:
                if _is_posix_system_lib(dep, norm_t):
                    continue
                leaf = dep.rsplit("/", 1)[-1]
                key = leaf
                if key in found:
                    continue
                if dep.startswith("/") and Path(dep).is_file():
                    resolved = Path(dep).resolve()
                    found[key] = resolved
                    queue.append(resolved)
                    continue
                if dep.startswith("@loader_path/"):
                    rel_cand = (cur.parent / dep[len("@loader_path/") :]).resolve()
                    if rel_cand.is_file():
                        found[key] = rel_cand
                        queue.append(rel_cand)
                        continue
            for directory in local_dirs:
                cand = directory / leaf
                if cand.is_file():
                    resolved = cand.resolve()
                    found[key] = resolved
                    queue.append(resolved)
                    break
    return found


@dataclass
class DiscoveredModule:
    name: str
    kind: PackageUnitKind
    path: Optional[Path]
    is_package: bool = False
    rel_dest: str = ""
    source_code: Optional[str] = None


@dataclass
class AssetFile:
    src: Path
    rel_dest: str
    kind: str = "data"  # "data", "dll", "pyd"


@dataclass
class DependencyPlan:
    entry_script: Path
    project_root: Path
    python_base: Path
    site_packages: List[Path]
    stdlib_dir: Optional[Path] = None
    dlls_dir: Optional[Path] = None
    target_py_ver: Tuple[int, int] = (3, 12)
    is_pypy: bool = False
    compiled_modules: List[DiscoveredModule] = field(default_factory=list)
    extension_modules: List[DiscoveredModule] = field(default_factory=list)
    stdlib_modules: Set[str] = field(default_factory=set)
    assets: List[AssetFile] = field(default_factory=list)
    dlls: List[AssetFile] = field(default_factory=list)
    requires_tcl_tk: bool = False
    warnings: List[str] = field(default_factory=list)


class ProjectDependencyAnalyzer:
    """Recursively builds a complete compilation & packaging plan for a Python project."""

    def __init__(
        self,
        python_executable: Optional[str] = None,
        compile_third_party: bool = True,
        target: str = "win64",
    ) -> None:
        self.python_executable = python_executable
        self.compile_third_party = compile_third_party
        norm_t = (target or "win64").lower()
        self.target = (
            "macos"
            if norm_t in ("macos", "darwin", "apple", "macho64", "macos-arm64", "macos-aarch64", "apple-silicon", "arm64-macos", "arm64", "macos-universal", "universal", "apple-universal")
            else ("linux" if norm_t in ("linux", "elf", "elf64", "linux-arm64", "linux-aarch64", "arm64-linux", "aarch64") else "win64")
        )
        self.python_base, self.stdlib_dir, self.dlls_dir, self.site_packages, self.target_py_ver, self.is_pypy = self._inspect_python_env(
            python_executable
        )
        self.stdlib_names: Set[str] = self._collect_stdlib_module_names()

    @staticmethod
    def _inspect_python_env(
        python_executable: Optional[str],
    ) -> Tuple[Path, Path, Path, List[Path], Tuple[int, int], bool]:
        if python_executable:
            py_exe = Path(python_executable).resolve()
            if py_exe.is_file():
                import json
                import subprocess

                probe = (
                    "import json, sys, sysconfig; "
                    "sp = [p for p in sys.path if p and ('site-packages' in p.lower() or 'dist-packages' in p.lower())]; "
                    "print(json.dumps({"
                    "'base': sys.base_prefix, "
                    "'prefix': sys.prefix, "
                    "'ver': [sys.version_info.major, sys.version_info.minor], "
                    "'impl': sys.implementation.name, "
                    "'stdlib': sysconfig.get_path('stdlib') or '', "
                    "'platstdlib': sysconfig.get_path('platstdlib') or '', "
                    "'sp': sp}))"
                )
                out = subprocess.check_output([str(py_exe), "-c", probe], text=True, encoding="utf-8")
                info = json.loads(out)
                base = Path(info["base"]).resolve()
                ver_list = info.get("ver") or [3, 12]
                t_ver = (int(ver_list[0]), int(ver_list[1]))
                is_pypy = str(info.get("impl") or "").lower() == "pypy"
                stdlib_dir = Path(info["stdlib"]).resolve() if info.get("stdlib") else (base / "Lib")
                plat_dir = Path(info["platstdlib"]).resolve() if info.get("platstdlib") else (base / "DLLs")
                dynload = plat_dir / "lib-dynload"
                dlls_dir = dynload if dynload.is_dir() else (base / "DLLs")
                sp_list = [Path(p).resolve() for p in info["sp"] if Path(p).is_dir()]
                return base, stdlib_dir, dlls_dir, sp_list, t_ver, is_pypy

        import sysconfig

        base = Path(sys.base_prefix).resolve()
        stdlib_str = sysconfig.get_path("stdlib") or ""
        stdlib_dir = Path(stdlib_str).resolve() if stdlib_str and Path(stdlib_str).is_dir() else (base / "Lib")
        plat_str = sysconfig.get_path("platstdlib") or ""
        plat_dir = Path(plat_str).resolve() if plat_str else (base / "DLLs")
        dynload = plat_dir / "lib-dynload"
        dlls_dir = dynload if dynload.is_dir() else (base / "DLLs")

        sp_dirs: List[Path] = []
        for p_str in sys.path:
            low = (p_str or "").lower()
            if p_str and ("site-packages" in low or "dist-packages" in low):
                p = Path(p_str)
                if p.is_dir() and p.resolve() not in sp_dirs:
                    sp_dirs.append(p.resolve())
        for prefix_sp in (
            Path(sys.prefix) / "Lib" / "site-packages",
            Path(sys.prefix) / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages",
        ):
            if prefix_sp.is_dir() and prefix_sp.resolve() not in sp_dirs:
                sp_dirs.append(prefix_sp.resolve())
        return base, stdlib_dir, dlls_dir, sp_dirs, (sys.version_info.major, sys.version_info.minor), (sys.implementation.name == "pypy")

    def _collect_stdlib_module_names(self) -> Set[str]:
        names: Set[str] = set(getattr(sys, "stdlib_module_names", ())) | set(sys.builtin_module_names)
        if self.stdlib_dir.is_dir():
            for child in self.stdlib_dir.iterdir():
                if child.name == "site-packages":
                    continue
                if child.is_file() and child.suffix == ".py":
                    names.add(child.stem)
                elif child.is_dir() and (child / "__init__.py").is_file():
                    names.add(child.name)
        if self.dlls_dir.is_dir():
            for child in self.dlls_dir.iterdir():
                if child.is_file() and child.suffix.lower() in (".pyd", ".dll"):
                    names.add(child.name.split(".")[0])
        return names

    def _extend_project_venv_sites(self, project_root: Path, search_sites: List[Path]) -> List[Path]:
        result = list(search_sites)
        venv_dir = find_project_venv(project_root)
        if venv_dir is not None:
            cand = (venv_dir / "Lib" / "site-packages").resolve()
            if cand.is_dir() and cand not in result:
                result.insert(0, cand)
            for lib_sub in venv_dir.glob("lib/python*/site-packages"):
                r = lib_sub.resolve()
                if r.is_dir() and r not in result:
                    result.insert(0, r)
        return result

    @staticmethod
    def _parse_imports_from_source(source: str, mod_name: str, is_pkg: bool) -> List[str]:
        tree = ast.parse(source.lstrip("\ufeff"))
        found: List[str] = []
        pkg_ctx = mod_name if is_pkg else (mod_name.rpartition(".")[0] if "." in mod_name else "")

        def resolve_rel(module: Optional[str], level: int) -> Optional[str]:
            if level == 0:
                return module
            parts = pkg_ctx.split(".") if pkg_ctx else []
            up = level - 1
            if up > len(parts):
                return None
            base = parts[: len(parts) - up]
            if module:
                base.extend(module.split("."))
            return ".".join(base)

        def is_type_checking_guard(test: ast.AST) -> bool:
            if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
                return True
            if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
                return True
            return False

        stack: List[ast.AST] = list(tree.body)
        while stack:
            node = stack.pop()
            if isinstance(node, ast.If) and is_type_checking_guard(node.test):
                stack.extend(node.orelse)
                continue
            if isinstance(node, ast.Import):
                for alias in node.names:
                    found.append(alias.name)
            elif isinstance(node, ast.ImportFrom):
                base = resolve_rel(node.module, node.level)
                if base:
                    found.append(base)
                    for alias in node.names:
                        if alias.name != "*":
                            found.append(f"{base}.{alias.name}")
                elif node.level > 0:
                    for alias in node.names:
                        if alias.name != "*":
                            found.append(alias.name)
            else:
                stack.extend(ast.iter_child_nodes(node))
        return found

    @staticmethod
    def _find_extension_in_dir(parent_dir: Path, mod_leaf: str) -> Optional[Path]:
        if not parent_dir.is_dir():
            return None
        for suffix in (".pyd", ".so", ".dylib"):
            exact = parent_dir / f"{mod_leaf}{suffix}"
            if exact.is_file():
                return exact
        for pattern in (f"{mod_leaf}.*.pyd", f"{mod_leaf}.*.so", f"{mod_leaf}.*.dylib"):
            for cand in sorted(parent_dir.glob(pattern)):
                if cand.is_file():
                    return cand
        return None

    def _locate_module_on_roots(
        self,
        mod_name: str,
        project_roots: Sequence[Path],
        site_roots: Sequence[Path],
    ) -> Optional[Tuple[PackageUnitKind, Path, bool]]:
        top = mod_name.split(".")[0]
        parts = mod_name.split(".")
        rel_pkg = Path(*parts)
        rel_py = Path(*parts[:-1], parts[-1] + ".py") if len(parts) > 1 else Path(parts[0] + ".py")

        # 1. Project roots take priority unless clearly external
        for root in project_roots:
            pkg_init = root / rel_pkg / "__init__.py"
            if pkg_init.is_file():
                return PackageUnitKind.COMPILED_FASM, pkg_init.resolve(), True
            py_file = root / rel_py
            if py_file.is_file():
                return PackageUnitKind.COMPILED_FASM, py_file.resolve(), False
            ext = self._find_extension_in_dir(root / Path(*parts[:-1]), parts[-1])
            if ext is not None:
                return PackageUnitKind.EXTENSION_BINARY, ext.resolve(), False

        # 2. Check stdlib BEFORE site-packages if top-level is pure stdlib (unless shadowed intentionally)
        is_stdlib = top in self.stdlib_names
        if is_stdlib:
            return PackageUnitKind.STDLIB, self.stdlib_dir, False

        # 3. Third-party packages in site-packages
        for sp in site_roots:
            pkg_dir = sp / rel_pkg
            pkg_init = pkg_dir / "__init__.py"
            if pkg_init.is_file():
                kind = PackageUnitKind.COMPILED_FASM if self.compile_third_party else PackageUnitKind.DATA_AND_DLLS
                return kind, pkg_init.resolve(), True
            ext = self._find_extension_in_dir(sp / Path(*parts[:-1]), parts[-1])
            if ext is not None:
                return PackageUnitKind.EXTENSION_BINARY, ext.resolve(), False
            py_file = sp / rel_py
            if py_file.is_file():
                kind = PackageUnitKind.COMPILED_FASM if self.compile_third_party else PackageUnitKind.DATA_AND_DLLS
                return kind, py_file.resolve(), False
            # Support PEP 420 namespace packages containing submodules or `.pyd` extensions
            if pkg_dir.is_dir():
                return PackageUnitKind.COMPILED_FASM, pkg_dir.resolve(), True

        return None

    def analyze(
        self,
        entry_script: str | Path,
        project_root: Optional[str | Path] = None,
        extra_search_paths: Sequence[str | Path] = (),
        compile_full_packages: bool = True,
    ) -> DependencyPlan:
        """Analyze entry script and compute full dependency, C-extension, and asset closure."""
        entry_p = Path(entry_script).resolve()
        proj_root = Path(project_root).resolve() if project_root else entry_p.parent
        project_roots: List[Path] = []
        for cand in [entry_p.parent, proj_root, proj_root / "src", *[Path(p).resolve() for p in extra_search_paths]]:
            if cand.is_dir() and cand not in project_roots:
                project_roots.append(cand)

        site_roots = (
            self._extend_project_venv_sites(proj_root, self.site_packages)
            if self.python_executable is None
            else list(self.site_packages)
        )
        raw_pypath = os.environ.get("PYTHONPATH", "")
        if raw_pypath:
            for env_entry in raw_pypath.split(os.pathsep):
                env_entry = env_entry.strip()
                if env_entry:
                    env_p = Path(env_entry)
                    if env_p.is_dir() and env_p.resolve() not in site_roots:
                        site_roots.append(env_p.resolve())
        package_rules, project_cfg = load_external_package_manifests(proj_root, site_roots)
        for sp_rel in project_cfg.get("extra_search_paths", ()):
            p = (proj_root / str(sp_rel)).resolve()
            if p.is_dir() and p not in project_roots:
                project_roots.append(p)
        no_compile_tops: Set[str] = {str(x).split(".")[0] for x in project_cfg.get("no_compile", ())}

        plan = DependencyPlan(
            entry_script=entry_p,
            project_root=proj_root,
            python_base=self.python_base,
            site_packages=site_roots,
            stdlib_dir=self.stdlib_dir,
            dlls_dir=self.dlls_dir,
            target_py_ver=self.target_py_ver,
            is_pypy=self.is_pypy,
        )

        visited: Set[str] = set()
        seen_top_pkgs: Set[str] = set()
        queue: List[Tuple[str, bool]] = []  # (mod_name, enqueue_parent_pkgs)

        entry_src = entry_p.read_text(encoding="utf-8-sig")
        plan.compiled_modules.append(
            DiscoveredModule(
                name="__main__",
                kind=PackageUnitKind.COMPILED_FASM,
                path=entry_p,
                is_package=False,
                rel_dest="__main__.py",
                source_code=entry_src,
            )
        )
        visited.add("__main__")

        def enqueue_name(mod_name: str) -> None:
            if not mod_name or mod_name in visited:
                return
            parts = mod_name.split(".")
            for i in range(1, len(parts) + 1):
                prefix = ".".join(parts[:i])
                if prefix not in visited:
                    queue.append((prefix, True))

        for dep in self._parse_imports_from_source(entry_src, "__main__", is_pkg=False):
            enqueue_name(dep)
        for dep in project_cfg.get("implicit_imports", ()):
            enqueue_name(str(dep))

        seen_asset_dests: Set[str] = set()

        def add_asset(src: Path, rel_dest: str, kind: str = "data") -> None:
            norm = rel_dest.replace("\\", "/")
            if norm.casefold() in seen_asset_dests or not src.is_file():
                return
            seen_asset_dests.add(norm.casefold())
            target_list = plan.dlls if kind == "dll" else plan.assets
            target_list.append(AssetFile(src=src.resolve(), rel_dest=norm, kind=kind))

        for dd in project_cfg.get("data_dirs", ()):
            scan_dir = proj_root if str(dd) == "." else (proj_root / str(dd))
            if scan_dir.is_dir():
                for f in sorted(scan_dir.rglob("*")):
                    if f.is_file() and f.suffix.lower() not in _ASSET_SKIP_SUFFIXES:
                        add_asset(f, f.relative_to(proj_root).as_posix(), kind="data")
        for extra_dll in project_cfg.get("dlls", ()):
            dp = Path(str(extra_dll))
            if not dp.is_absolute():
                dp = (proj_root / dp).resolve()
            if dp.is_file():
                add_asset(dp, dp.name, kind="dll")

        while queue:
            mod_name, _ = queue.pop(0)
            if mod_name in visited:
                continue
            visited.add(mod_name)
            top = mod_name.split(".")[0]

            # Apply built-in + external package manifest rules once per top-level package
            if top not in seen_top_pkgs:
                seen_top_pkgs.add(top)
                rule = package_rules.get(top)
                if rule is not None:
                    if rule.requires_tcl_tk:
                        plan.requires_tcl_tk = True
                    for imp in rule.implicit_imports:
                        enqueue_name(imp)
                    for sp in site_roots:
                        pkg_root = sp / top
                        if pkg_root.is_dir():
                            for dd in rule.data_dirs:
                                scan_dir = pkg_root if dd == "." else (pkg_root / dd)
                                if scan_dir.is_dir():
                                    for f in sorted(scan_dir.rglob("*")):
                                        if f.is_file() and f.suffix.lower() not in _ASSET_SKIP_SUFFIXES:
                                            rel = f.relative_to(sp).as_posix()
                                            add_asset(f, rel, kind="data")
                        for dl_dir_name in rule.delvewheel_libs:
                            dl_dir = sp / dl_dir_name
                            if dl_dir.is_dir():
                                for dllf in sorted(dl_dir.iterdir()):
                                    if dllf.is_file() and dllf.suffix.lower() in (".dll", ".so", ".dylib"):
                                        add_asset(dllf, f"{dl_dir_name}/{dllf.name}", kind="dll")
                                load_order = dl_dir / ".load-order"
                                if load_order.is_file():
                                    add_asset(load_order, f"{dl_dir_name}/.load-order", kind="data")

            loc = self._locate_module_on_roots(mod_name, project_roots, site_roots)
            if loc is None:
                continue

            kind, path, is_pkg = loc
            if top in no_compile_tops and kind == PackageUnitKind.COMPILED_FASM:
                kind = PackageUnitKind.DATA_AND_DLLS
            if kind == PackageUnitKind.DATA_AND_DLLS and path.is_file():
                rel_p = mod_name.replace(".", "/")
                rel_dest = f"{rel_p}/__init__.py" if is_pkg else f"{rel_p}.py"
                add_asset(path, rel_dest, kind="data")
                continue

            if kind == PackageUnitKind.STDLIB:
                plan.stdlib_modules.add(top)
                if mod_name == "tkinter" or top == "tkinter":
                    plan.requires_tcl_tk = True
                # Include stdlib binary extension if one exists in DLLs/ or lib-dynload/
                ext = self._find_extension_in_dir(self.dlls_dir, mod_name.split(".")[-1])
                if ext is not None:
                    ext_dir = "lib-dynload" if self.dlls_dir.name == "lib-dynload" else "DLLs"
                    add_asset(ext, f"{ext_dir}/{ext.name}", kind="pyd")
                continue

            if kind == PackageUnitKind.EXTENSION_BINARY:
                rel_p = mod_name.replace(".", "/")
                parent_rel = rel_p.rpartition("/")[0]
                rel_dest = f"{parent_rel}/{path.name}" if parent_rel else path.name
                plan.extension_modules.append(
                    DiscoveredModule(
                        name=mod_name,
                        kind=PackageUnitKind.EXTENSION_BINARY,
                        path=path,
                        is_package=False,
                        rel_dest=rel_dest,
                    )
                )
                add_asset(path, rel_dest, kind="pyd")
                continue

            if path.is_dir():
                # Namespace package: no `__init__.py`; emit empty virtual package module and scan `.pyd`/data
                plan.compiled_modules.append(
                    DiscoveredModule(
                        name=mod_name,
                        kind=PackageUnitKind.COMPILED_FASM,
                        path=None,
                        is_package=True,
                        rel_dest=f"{mod_name.replace('.', '/')}/__init__.py",
                        source_code="",
                    )
                )
            else:
                src_text = path.read_text(encoding="utf-8-sig", errors="ignore")
                rel_base = mod_name.replace(".", "/")
                rel_dest = f"{rel_base}/__init__.py" if is_pkg else f"{rel_base}.py"
                plan.compiled_modules.append(
                    DiscoveredModule(
                        name=mod_name,
                        kind=PackageUnitKind.COMPILED_FASM,
                        path=path,
                        is_package=is_pkg,
                        rel_dest=rel_dest,
                        source_code=src_text,
                    )
                )
                for dep in self._parse_imports_from_source(src_text, mod_name, is_pkg=is_pkg):
                    enqueue_name(dep)

            # For any resolved package (`is_pkg`), sweep package assets, `<pkg>.libs`/`.dylibs`, and C extensions
            if is_pkg:
                pkg_dir = path if path.is_dir() else path.parent
                base_root = pkg_dir
                for _ in mod_name.split("."):
                    base_root = base_root.parent
                for libs_suffix in (".libs", ".dylibs"):
                    auto_libs = base_root / f"{top}{libs_suffix}"
                    if auto_libs.is_dir():
                        for f in sorted(auto_libs.iterdir()):
                            if f.is_file():
                                kind_l = "dll" if f.suffix.lower() in (".dll", ".so", ".dylib") else "data"
                                add_asset(f, f"{top}{libs_suffix}/{f.name}", kind=kind_l)

                for f in sorted(pkg_dir.rglob("*")):
                    if not f.is_file():
                        continue
                    low_suf = f.suffix.lower()
                    if low_suf in _COMPILED_BIN_SUFFIXES:
                        rel_asset = f.relative_to(base_root).as_posix()
                        is_py_ext = low_suf == ".pyd" or (
                            low_suf in (".so", ".dylib")
                            and any(tag in f.name for tag in (".cpython-", ".pypy", ".abi3"))
                        )
                        if is_py_ext:
                            sub_parts = list(f.relative_to(base_root).with_suffix("").parts)
                            sub_parts[-1] = f.name.split(".")[0]
                            sub_mod = ".".join(sub_parts)
                            if sub_mod not in visited:
                                visited.add(sub_mod)
                                plan.extension_modules.append(
                                    DiscoveredModule(
                                        name=sub_mod,
                                        kind=PackageUnitKind.EXTENSION_BINARY,
                                        path=f.resolve(),
                                        is_package=False,
                                        rel_dest=rel_asset,
                                    )
                                )
                            add_asset(f, rel_asset, kind="pyd")
                        else:
                            add_asset(f, rel_asset, kind="dll")
                    elif compile_full_packages and low_suf == ".py":
                        rel_py_parts = list(f.relative_to(base_root).parts)
                        if rel_py_parts[-1] == "__init__.py":
                            sub_mname = ".".join(rel_py_parts[:-1])
                        else:
                            sub_mname = ".".join(Path(*rel_py_parts).with_suffix("").parts)
                        if sub_mname and sub_mname not in visited:
                            enqueue_name(sub_mname)
                    elif low_suf not in _ASSET_SKIP_SUFFIXES:
                        rel_asset = f.relative_to(base_root).as_posix()
                        add_asset(f, rel_asset, kind="data")

        # Scan transitive PE/ELF/Mach-O native library dependencies across discovered extensions & libs
        binary_roots: List[Path] = [a.src for a in plan.assets if a.src.suffix.lower() in _COMPILED_BIN_SUFFIXES]
        binary_roots.extend(a.src for a in plan.dlls)
        extra_dll_search = [self.python_base, self.dlls_dir, self.python_base / "Library" / "bin", self.python_base / "lib", *site_roots]
        for a in list(plan.assets) + list(plan.dlls):
            if a.src.parent not in extra_dll_search:
                extra_dll_search.append(a.src.parent)

        transitive = collect_transitive_native_deps(binary_roots, extra_dll_search, target=self.target)
        for _lib_key, lib_path in sorted(transitive.items()):
            # Place runtime shared libs next to libpython at `_runtime/` root so Loader finds them
            if not any(d.src.resolve() == lib_path for d in plan.dlls):
                add_asset(lib_path, lib_path.name, kind="dll")

        return plan
