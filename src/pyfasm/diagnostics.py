"""
Structured compiler diagnostics and rustc/clang-style error reporting for PyFASM64.
"""
from __future__ import annotations

import ast
import functools
import json
import os
import platform
import re
import subprocess
import sys
from dataclasses import dataclass, field, replace
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

VALID_TARGETS: Tuple[str, ...] = ("win64", "dll", "linux", "macos", "apple", "myos")

UNSUPPORTED_DUNDERS: Set[str] = {
    "__del__",
    "__getattr__",
    "__getattribute__",
    "__setattr__",
    "__delattr__",
    "__hash__",
    "__format__",
}

SUPPORTED_DUNDERS_SUMMARY: str = (
    "__init__, __new__, __add__..__xor__, __iadd__..__ixor__, __neg__, __pos__, __invert__, "
    "__eq__..__ge__, __len__, __getitem__, __setitem__, __contains__, __str__, __repr__, "
    "__bool__, __call__, __iter__, __next__, __enter__, __exit__, "
    "__radd__, __rsub__, __rmul__, __rtruediv__, __rfloordiv__, __rmod__, __abs__"
)

NATIVELY_SUPPORTED_OR_ADAPTED_MODULES: Set[str] = {
    "math",
    "cmath",
    "json",
    "bisect",
    "heapq",
    "itertools",
    "functools",
    "re",
    "os",
    "sys",
    "time",
    "typing",
    "dataclasses",
    "collections",
    "ctypes",
    "pathlib",
    "struct",
    "random",
    "string",
    "copy",
    "enum",
    "abc",
    "operator",
    "io",
    "unittest",
    "pytest",
    "__future__",
    "numpy",
    "requests",
    "bs4",
    "darkdetect",
    "tkinter",
    "customtkinter",
    "ttkbootstrap",
    "matplotlib",
    "pyqt5",
    "pyqt6",
    "pyside6",
    "pyside2",
    "pygame",
    "flet",
    "fastapi",
    "uvicorn",
    "starlette",
    "pystray",
    "pil",
    "pillow",
    "nanogemm",
    "pyfasm",
    "pyfasm64",
}

KNOWN_UNSUPPORTED_EXTERNAL_MODULES: Set[str] = {
    "asyncio",
    "pandas",
    "torch",
    "tensorflow",
    "scipy",
    "sklearn",
    "cv2",
    "sqlite3",
    "sqlalchemy",
    "flask",
    "django",
    "aiohttp",
    "httpx",
    "playwright",
    "selenium",
    "cryptography",
    "pydantic",
    "multiprocessing",
    "concurrent",
    "subprocess",
    "socket",
    "ssl",
    "urllib",
    "http",
    "logging",
    "decimal",
    "datetime",
    "fractions",
}

_FASM_LOC_RE = re.compile(r"^(.+?)\s+\[(\d+)\]:\s*$")
_FASM_ERR_RE = re.compile(r"^\s*error:\s*(.+?)\s*$", re.IGNORECASE)
_IMPORT_LINE_RE = re.compile(r"^\s*(?:import|from)\s+([A-Za-z_][A-Za-z0-9_]*)")
_PY_VER_FALLBACK = "2.7.0"
_COMMON_STDLIB_38: Set[str] = {
    "abc", "argparse", "array", "ast", "asyncio", "base64", "binascii", "bisect",
    "builtins", "calendar", "cmath", "codecs", "collections", "concurrent",
    "configparser", "contextlib", "copy", "copyreg", "csv", "ctypes", "dataclasses",
    "datetime", "decimal", "difflib", "dis", "email", "encodings", "enum", "errno",
    "faulthandler", "fcntl", "filecmp", "fnmatch", "fractions", "functools", "gc",
    "getopt", "getpass", "gettext", "glob", "gzip", "hashlib", "heapq", "hmac",
    "html", "http", "importlib", "inspect", "io", "ipaddress", "itertools", "json",
    "keyword", "linecache", "locale", "logging", "lzma", "math", "mimetypes", "mmap",
    "multiprocessing", "numbers", "operator", "os", "pathlib", "pickle", "pkgutil",
    "platform", "plistlib", "posix", "posixpath", "pprint", "profile", "py_compile",
    "queue", "random", "re", "readline", "reprlib", "resource", "runpy", "sched",
    "secrets", "select", "selectors", "shelve", "shlex", "shutil", "signal",
    "site", "socket", "sqlite3", "ssl", "stat", "statistics", "string", "struct",
    "subprocess", "sys", "sysconfig", "tarfile", "tempfile", "textwrap", "threading",
    "time", "timeit", "tkinter", "tokenize", "traceback", "tracemalloc", "tty",
    "types", "typing", "unicodedata", "unittest", "urllib", "uuid", "venv",
    "warnings", "wave", "weakref", "webbrowser", "winreg", "winsound", "wsgiref",
    "xml", "xmlrpc", "zipfile", "zipimport", "zlib", "__future__", "ntpath",
}


def get_compiler_version() -> str:
    """Return the installed/running PyFASM compiler version string."""
    pkg = sys.modules.get("pyfasm")
    if pkg is not None:
        ver = getattr(pkg, "__version__", None)
        if ver:
            return str(ver)
    try:
        return str(importlib_metadata.version("pyfasm64"))
    except Exception:
        pass
    try:
        init_py = Path(__file__).resolve().with_name("__init__.py")
        if init_py.is_file():
            m = re.search(r'^__version__\s*=\s*"([^"]+)"', init_py.read_text(encoding="utf-8"), re.M)
            if m:
                return m.group(1)
    except Exception:
        pass
    return _PY_VER_FALLBACK


def _format_local_python_version() -> str:
    impl = platform.python_implementation()
    py_ver = platform.python_version()
    extras: List[str] = []
    if hasattr(sys, "_is_gil_enabled"):
        try:
            if not sys._is_gil_enabled():
                extras.append("free-threaded No-GIL")
        except Exception:
            pass
    if impl.lower() == "pypy" and hasattr(sys, "pypy_version_info"):
        vi = sys.pypy_version_info
        extras.append(f"PyPy {vi[0]}.{vi[1]}.{vi[2]}")
    sys_name = platform.system() or sys.platform
    mach = platform.machine() or ""
    plat_tag = f"{sys_name} {mach}".strip()
    if plat_tag:
        extras.append(plat_tag)
    suffix = f" ({', '.join(extras)})" if extras else ""
    return f"{impl} {py_ver}{suffix}"


@functools.lru_cache(maxsize=32)
def _probe_external_python_version(exe_resolved: str) -> str:
    code = (
        "import json, platform, sys; "
        "gil_fn = getattr(sys, '_is_gil_enabled', None); "
        "nogil = bool(gil_fn is not None and not gil_fn()); "
        "pypy = list(getattr(sys, 'pypy_version_info', ())[:3]); "
        "print(json.dumps({'impl': platform.python_implementation(), 'ver': platform.python_version(), "
        "'nogil': nogil, 'pypy': pypy, 'sys': platform.system() or sys.platform, 'arch': platform.machine() or ''}))"
    )
    try:
        res = subprocess.run([exe_resolved, "-c", code], capture_output=True, text=True, timeout=8)
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout.strip().splitlines()[-1])
            extras: List[str] = []
            if data.get("nogil"):
                extras.append("free-threaded No-GIL")
            pypy = data.get("pypy") or []
            if len(pypy) == 3 and str(data.get("impl", "")).lower() == "pypy":
                extras.append(f"PyPy {pypy[0]}.{pypy[1]}.{pypy[2]}")
            plat = f"{data.get('sys', '')} {data.get('arch', '')}".strip()
            if plat:
                extras.append(plat)
            suffix = f" ({', '.join(extras)})" if extras else ""
            return f"{data.get('impl', 'Python')} {data.get('ver', 'unknown')}{suffix}"
    except Exception:
        pass
    return f"Python executable ({Path(exe_resolved).name})"


def describe_python_version(python_executable: Optional[str] = None) -> str:
    """Return human-readable Python runtime & version string for host or `--python` interpreter."""
    if not python_executable:
        return _format_local_python_version()
    try:
        req = str(Path(python_executable).resolve())
        cur = str(Path(sys.executable).resolve())
        if req == cur:
            return _format_local_python_version()
    except OSError:
        req = str(python_executable)
    return _probe_external_python_version(req)


def _stdlib_names() -> Set[str]:
    names = getattr(sys, "stdlib_module_names", None)
    base = set(names) if names is not None else set(_COMMON_STDLIB_38)
    base.update(sys.builtin_module_names)
    return base


def extract_imported_package_names(
    source_text: Optional[str] = None,
    source_path: Optional[Path] = None,
) -> List[str]:
    """Extract unique third-party top-level import names from source code or path."""
    texts: List[str] = []
    local_names: Set[str] = {"pyfasm", "pyfasm64"}
    if source_text is not None:
        texts.append(source_text)
    if source_path is not None:
        p = Path(source_path)
        if p.is_file():
            local_names.add(p.stem)
            for sib in p.parent.glob("*.py"):
                local_names.add(sib.stem)
            for sub in p.parent.iterdir():
                if sub.is_dir() and (sub / "__init__.py").is_file():
                    local_names.add(sub.name)
            if source_text is None:
                try:
                    texts.append(p.read_text(encoding="utf-8-sig", errors="replace"))
                except OSError:
                    pass
        elif p.is_dir():
            for pyf in sorted(p.glob("*.py"))[:16]:
                local_names.add(pyf.stem)
                try:
                    texts.append(pyf.read_text(encoding="utf-8-sig", errors="replace"))
                except OSError:
                    pass
            for sub in p.iterdir():
                if sub.is_dir() and (sub / "__init__.py").is_file():
                    local_names.add(sub.name)

    stdlib = _stdlib_names()
    found: List[str] = []
    seen: Set[str] = set()

    def _record(top: str) -> None:
        if top and top not in stdlib and top not in local_names and top not in seen and not top.startswith("_"):
            seen.add(top)
            found.append(top)

    for text in texts:
        try:
            tree = ast.parse(text)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        _record(alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module:
                        _record(node.module.split(".")[0])
        except SyntaxError:
            for line in text.splitlines():
                m = _IMPORT_LINE_RE.match(line)
                if m:
                    _record(m.group(1))
    return found


@functools.lru_cache(maxsize=64)
def _probe_external_pkg_versions(exe_resolved: str, pkgs_key: Tuple[str, ...]) -> Dict[str, str]:
    code = (
        "import importlib, importlib.metadata as md, json, sys; "
        "pkgs = json.loads(sys.argv[1]); out = {}; "
        "pd = md.packages_distributions() if hasattr(md, 'packages_distributions') else {};\n"
        "for p in pkgs:\n"
        "    top = p.split('.')[0]\n"
        "    ver = None\n"
        "    for d in pd.get(top, ()):\n"
        "        try: ver = md.version(d); break\n"
        "        except Exception: pass\n"
        "    if not ver:\n"
        "        for cand in (p, top, top.replace('_', '-')):\n"
        "            try: ver = md.version(cand); break\n"
        "            except Exception: pass\n"
        "    if not ver:\n"
        "        import warnings\n"
        "        try:\n"
        "            m = importlib.import_module(p)\n"
        "            with warnings.catch_warnings():\n"
        "                warnings.simplefilter('ignore', DeprecationWarning)\n"
        "                v = getattr(m, '__version__', None)\n"
        "            if v: ver = str(v)\n"
        "            elif getattr(m, '__file__', None): ver = 'installed'\n"
        "        except Exception:\n"
        "            ver = None\n"
        "    if ver: out[p] = str(ver)\n"
        "print(json.dumps(out))"
    )
    try:
        res = subprocess.run([exe_resolved, "-c", code, json.dumps(list(pkgs_key))], capture_output=True, text=True, timeout=10)
        if res.returncode == 0 and res.stdout.strip():
            parsed = json.loads(res.stdout.strip().splitlines()[-1])
            if isinstance(parsed, dict):
                return {str(k): str(v) for k, v in parsed.items()}
    except Exception:
        pass
    return {}


def _scan_dist_info_versions(site_packages: Iterable[Path]) -> Dict[str, str]:
    pkg_to_ver: Dict[str, str] = {}
    for sp in site_packages:
        sp_p = Path(sp)
        if not sp_p.is_dir():
            continue
        try:
            dist_dirs = sorted(sp_p.glob("*.dist-info"))
        except OSError:
            continue
        for dist in dist_dirs:
            meta_f = dist / "METADATA"
            if not meta_f.is_file():
                continue
            try:
                text = meta_f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            dname = ""
            dver = ""
            for ln in text.splitlines()[:40]:
                if ln.startswith("Name:") and not dname:
                    dname = ln.split(":", 1)[1].strip()
                elif ln.startswith("Version:") and not dver:
                    dver = ln.split(":", 1)[1].strip()
                if dname and dver:
                    break
            if not dver:
                continue
            if dname:
                pkg_to_ver.setdefault(dname.lower(), dver)
                pkg_to_ver.setdefault(dname.lower().replace("-", "_"), dver)
            top_lvl = dist / "top_level.txt"
            if top_lvl.is_file():
                try:
                    for mod_nm in top_lvl.read_text(encoding="utf-8", errors="replace").splitlines():
                        mod_clean = mod_nm.strip().lower()
                        if mod_clean:
                            pkg_to_ver.setdefault(mod_clean, dver)
                except OSError:
                    pass
    return pkg_to_ver


def resolve_library_versions(
    package_names: Iterable[str] = (),
    *,
    python_executable: Optional[str] = None,
    site_packages: Iterable[Path] = (),
    include_stdlib_marker: bool = False,
) -> str:
    """Resolve installed library versions into a compact comma-separated descriptor."""
    unique_pkgs: List[str] = []
    seen: Set[str] = set()
    for p in package_names:
        name = (p or "").strip()
        if name and name not in seen:
            seen.add(name)
            unique_pkgs.append(name)
    if not unique_pkgs:
        return "stdlib/none"

    site_map = _scan_dist_info_versions(site_packages) if site_packages else {}
    resolved: Dict[str, str] = {}
    missing: List[str] = []
    for pkg in unique_pkgs:
        top = pkg.split(".")[0].lower()
        hit = site_map.get(top) or site_map.get(pkg.lower())
        if hit:
            resolved[pkg] = hit
        else:
            missing.append(pkg)

    if missing:
        same_interp = True
        exe_resolved = str(Path(sys.executable).resolve())
        if python_executable:
            try:
                exe_resolved = str(Path(python_executable).resolve())
                same_interp = exe_resolved == str(Path(sys.executable).resolve())
            except OSError:
                exe_resolved = str(python_executable)
                same_interp = False
        if same_interp:
            pd_fn = getattr(importlib_metadata, "packages_distributions", None)
            pd = pd_fn() if callable(pd_fn) else {}
            for pkg in missing:
                top = pkg.split(".")[0]
                ver: Optional[str] = None
                for dist_name in pd.get(top, ()):
                    try:
                        ver = str(importlib_metadata.version(dist_name))
                        break
                    except Exception:
                        pass
                if not ver:
                    for cand in (pkg, top, top.replace("_", "-")):
                        try:
                            ver = str(importlib_metadata.version(cand))
                            break
                        except Exception:
                            pass
                if not ver and top not in _stdlib_names():
                    try:
                        import importlib
                        import warnings
                        mod = importlib.import_module(pkg)
                        with warnings.catch_warnings():
                            warnings.simplefilter("ignore", DeprecationWarning)
                            v = getattr(mod, "__version__", None)
                        if v:
                            ver = str(v)
                    except Exception:
                        ver = None
                if ver:
                    resolved[pkg] = ver
        else:
            ext_map = _probe_external_pkg_versions(exe_resolved, tuple(sorted(missing)))
            resolved.update(ext_map)

    stdlib = _stdlib_names()
    parts: List[str] = []
    for pkg in unique_pkgs:
        top = pkg.split(".")[0]
        if pkg in resolved:
            parts.append(f"{pkg} {resolved[pkg]}")
        elif include_stdlib_marker and top in stdlib:
            parts.append(f"{pkg} (stdlib)")
        elif include_stdlib_marker:
            parts.append(f"{pkg} (not installed / unresolved)")
        else:
            parts.append(pkg)
    return ", ".join(parts)


def detect_third_party_packages_from_plan(
    plan: Any,
    python_executable: Optional[str] = None,
) -> str:
    """Resolve third-party library versions present inside a `DependencyPlan`."""
    site_roots = [Path(sp).resolve() for sp in getattr(plan, "site_packages", ()) or ()]
    pkg_names: List[str] = []
    seen: Set[str] = set()
    for mod in list(getattr(plan, "compiled_modules", ()) or ()) + list(getattr(plan, "extension_modules", ()) or ()):
        mpath = getattr(mod, "path", None)
        mname = str(getattr(mod, "name", "") or "")
        if not mname or mpath is None or not site_roots:
            continue
        try:
            mp_res = Path(mpath).resolve()
        except OSError:
            continue
        in_site = False
        for sp in site_roots:
            try:
                mp_res.relative_to(sp)
                in_site = True
                break
            except ValueError:
                continue
        if in_site:
            top = mname.split(".")[0]
            if top not in seen and not top.startswith("_"):
                seen.add(top)
                pkg_names.append(top)
    if not pkg_names:
        return "stdlib/none"
    return resolve_library_versions(
        pkg_names[:16],
        python_executable=python_executable,
        site_packages=site_roots,
        include_stdlib_marker=False,
    )


def format_bug_environment(
    *,
    compiler_version: Optional[str] = None,
    library_version: Optional[str] = None,
    python_version: Optional[str] = None,
    python_executable: Optional[str] = None,
    prefix: str = "[PyFASM Env]",
) -> str:
    """Format canonical Compiler + Library + Python version metadata for bug reports."""
    cv = compiler_version or f"pyfasm64 {get_compiler_version()}"
    lv = library_version or "stdlib/none"
    pv = python_version or describe_python_version(python_executable)
    return f"{prefix} Compiler={cv} | Library={lv} | Python={pv}"


def extract_source_line(
    file_path: Optional[str] = None,
    lineno: Optional[int] = None,
    source_files: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """Extracts a single 1-based source line from cache or disk."""
    if lineno is None or lineno < 1:
        return None
    if source_files and file_path and file_path in source_files:
        lines = source_files[file_path].splitlines()
        if lineno <= len(lines):
            return lines[lineno - 1]
    if file_path and file_path not in ("<source>", "<string>"):
        try:
            p = Path(file_path)
            if p.is_file():
                lines = p.read_text(encoding="utf-8-sig", errors="replace").splitlines()
                if lineno <= len(lines):
                    return lines[lineno - 1]
        except OSError:
            pass
    return None


@dataclass
class CompilerDiagnostic:
    """Single structured compiler diagnostic with source location and hint."""

    severity: str
    code: str
    message: str
    file_path: Optional[str] = None
    lineno: Optional[int] = None
    col_offset: Optional[int] = None
    end_col_offset: Optional[int] = None
    source_line: Optional[str] = None
    hint: Optional[str] = None

    def format(self) -> str:
        """Renders the diagnostic in rustc/clang style."""
        lines: List[str] = [f"{self.severity}[{self.code}]: {self.message}"]

        loc_parts: List[str] = []
        if self.file_path:
            loc_parts.append(self.file_path)
            if self.lineno is not None:
                loc_parts.append(str(self.lineno))
                if self.col_offset is not None:
                    loc_parts.append(str(self.col_offset))

        src_line = self.source_line
        if src_line is None and self.file_path and self.lineno is not None:
            src_line = extract_source_line(self.file_path, self.lineno)

        gutter_width = len(str(self.lineno)) if self.lineno is not None else 1
        gutter = " " * gutter_width

        if loc_parts:
            lines.append(f"{gutter}--> {':'.join(loc_parts)}")

        if src_line is not None and self.lineno is not None:
            display_line = src_line.rstrip("\r\n")
            lines.append(f"{gutter} |")
            lines.append(f"{self.lineno} | {display_line}")
            if self.col_offset is not None and self.col_offset >= 1:
                pad_len = min(max(0, self.col_offset - 1), len(display_line))
                pad = " " * pad_len
                if self.end_col_offset is not None and self.end_col_offset > self.col_offset:
                    span = min(self.end_col_offset - self.col_offset, max(1, len(display_line) - pad_len))
                else:
                    span = 1
                lines.append(f"{gutter} | {pad}{'^' * max(1, span)}")

        if self.hint:
            lines.append(f"{gutter} = hint: {self.hint}")

        return "\n".join(lines)

    def __str__(self) -> str:
        return self.format()


@dataclass
class DiagnosticReport:
    """Deduplicated collection of compiler errors, warnings, and notes."""

    items: List[CompilerDiagnostic] = field(default_factory=list)
    compiler_version: Optional[str] = field(default=None, compare=False, repr=False)
    library_version: Optional[str] = field(default=None, compare=False, repr=False)
    python_version: Optional[str] = field(default=None, compare=False, repr=False)
    _seen: Set[Tuple[str, str, Optional[str], Optional[int], str]] = field(
        default_factory=set, init=False, repr=False
    )

    def set_environment(
        self,
        *,
        library_version: Optional[str] = None,
        python_executable: Optional[str] = None,
        python_version: Optional[str] = None,
        compiler_version: Optional[str] = None,
    ) -> None:
        if compiler_version is not None:
            self.compiler_version = compiler_version
        if library_version is not None:
            self.library_version = library_version
        if python_version is not None:
            self.python_version = python_version
        elif python_executable is not None:
            self.python_version = describe_python_version(python_executable)

    def add(self, diag: CompilerDiagnostic) -> None:
        key = (diag.severity, diag.code, diag.file_path, diag.lineno, diag.message)
        if key not in self._seen:
            self._seen.add(key)
            self.items.append(diag)

    def add_error(
        self,
        code: str,
        message: str,
        file_path: Optional[str] = None,
        lineno: Optional[int] = None,
        col_offset: Optional[int] = None,
        end_col_offset: Optional[int] = None,
        source_line: Optional[str] = None,
        hint: Optional[str] = None,
    ) -> None:
        self.add(
            CompilerDiagnostic(
                severity="error",
                code=code,
                message=message,
                file_path=file_path,
                lineno=lineno,
                col_offset=col_offset,
                end_col_offset=end_col_offset,
                source_line=source_line,
                hint=hint,
            )
        )

    def add_warning(
        self,
        code: str,
        message: str,
        file_path: Optional[str] = None,
        lineno: Optional[int] = None,
        col_offset: Optional[int] = None,
        end_col_offset: Optional[int] = None,
        source_line: Optional[str] = None,
        hint: Optional[str] = None,
    ) -> None:
        self.add(
            CompilerDiagnostic(
                severity="warning",
                code=code,
                message=message,
                file_path=file_path,
                lineno=lineno,
                col_offset=col_offset,
                end_col_offset=end_col_offset,
                source_line=source_line,
                hint=hint,
            )
        )

    def add_note(
        self,
        code: str,
        message: str,
        file_path: Optional[str] = None,
        lineno: Optional[int] = None,
        hint: Optional[str] = None,
    ) -> None:
        self.add(
            CompilerDiagnostic(
                severity="note",
                code=code,
                message=message,
                file_path=file_path,
                lineno=lineno,
                hint=hint,
            )
        )

    def extend(self, diags: Iterable[CompilerDiagnostic]) -> None:
        for d in diags:
            self.add(d)

    def promote_warnings_to_errors(self, codes: Optional[Set[str]] = None) -> None:
        """Promotes matching warnings to errors (Wxxxx -> Exxxx) for --strict mode."""
        promoted: List[CompilerDiagnostic] = []
        self._seen.clear()
        for d in self.items:
            if d.severity == "warning" and (codes is None or d.code in codes):
                new_code = "E" + d.code[1:] if d.code.startswith("W") else d.code
                d = replace(d, severity="error", code=new_code)
            key = (d.severity, d.code, d.file_path, d.lineno, d.message)
            if key not in self._seen:
                self._seen.add(key)
                promoted.append(d)
        self.items = promoted

    @property
    def errors(self) -> List[CompilerDiagnostic]:
        return [d for d in self.items if d.severity == "error"]

    @property
    def warnings(self) -> List[CompilerDiagnostic]:
        return [d for d in self.items if d.severity == "warning"]

    @property
    def has_errors(self) -> bool:
        return any(d.severity == "error" for d in self.items)

    @property
    def has_warnings(self) -> bool:
        return any(d.severity == "warning" for d in self.items)

    def format_all(self, include_summary: bool = True) -> str:
        if not self.items:
            return ""
        rendered = "\n\n".join(d.format() for d in self.items)
        if not include_summary:
            return rendered
        n_err = len(self.errors)
        n_warn = len(self.warnings)
        if n_err > 0:
            env_line = format_bug_environment(
                compiler_version=self.compiler_version,
                library_version=self.library_version,
                python_version=self.python_version,
            )
            return f"{rendered}\n\ncompilation failed: {n_err} error(s), {n_warn} warning(s)\n{env_line}"
        if n_warn > 0:
            return f"{rendered}\n\ncompilation finished with {n_warn} warning(s)"
        return rendered


class PyFasmCompileError(Exception):
    """Raised when AOT compilation fails with structured compiler diagnostics."""

    def __init__(self, report: DiagnosticReport):
        self.report: DiagnosticReport = report
        self.diagnostics: List[CompilerDiagnostic] = list(report.items)
        super().__init__(report.format_all())


def from_syntax_error(
    exc: SyntaxError,
    file_path: Optional[str] = None,
    source_text: Optional[str] = None,
) -> CompilerDiagnostic:
    """Converts a Python SyntaxError into an E1001 CompilerDiagnostic."""
    path = file_path or getattr(exc, "filename", None) or "<source>"
    lineno = getattr(exc, "lineno", None)
    offset = getattr(exc, "offset", None)
    end_offset = getattr(exc, "end_offset", None)

    src_line: Optional[str] = None
    if source_text is not None and lineno is not None and lineno >= 1:
        lines = source_text.splitlines()
        if lineno <= len(lines):
            src_line = lines[lineno - 1]
    elif getattr(exc, "text", None):
        src_line = str(exc.text).rstrip("\r\n")

    msg = getattr(exc, "msg", None) or str(exc)
    return CompilerDiagnostic(
        severity="error",
        code="E1001",
        message=f"Python syntax error: {msg}",
        file_path=path,
        lineno=lineno,
        col_offset=offset if (isinstance(offset, int) and offset >= 1) else None,
        end_col_offset=end_offset if (isinstance(end_offset, int) and end_offset >= 1) else None,
        source_line=src_line,
        hint="Fix the Python syntax error before compiling with PyFASM64.",
    )


def format_fasm_error(raw_log: str, asm_path: Optional[str] = None) -> CompilerDiagnostic:
    """Parses FASM assembler logs into an actionable E4001/E4002 diagnostic."""
    raw = (raw_log or "").strip()
    if raw.startswith("Execution failed:") or not raw:
        return CompilerDiagnostic(
            severity="error",
            code="E4002",
            message=raw or "FASM assembler binary could not be executed or produced no output.",
            file_path=asm_path,
            hint=(
                "Verify the FASM binary is executable and accessible, or set the "
                "`PYFASM_FASM_PATH` and `PYFASM_INCLUDE_PATH` environment variables."
            ),
        )

    parsed_file: Optional[str] = asm_path
    parsed_line: Optional[int] = None
    offending_stmt: Optional[str] = None
    err_reason: Optional[str] = None

    log_lines = raw.splitlines()
    for idx, line in enumerate(log_lines):
        m_loc = _FASM_LOC_RE.match(line.strip())
        if m_loc:
            parsed_file = m_loc.group(1).strip()
            try:
                parsed_line = int(m_loc.group(2))
            except ValueError:
                parsed_line = None
            if idx + 1 < len(log_lines):
                cand_stmt = log_lines[idx + 1].rstrip()
                if not _FASM_ERR_RE.match(cand_stmt) and not cand_stmt.startswith("processed:"):
                    offending_stmt = cand_stmt.lstrip()
        m_err = _FASM_ERR_RE.match(line)
        if m_err:
            err_reason = m_err.group(1).strip()

    reason_text = err_reason or raw
    low = reason_text.lower()
    if "undefined symbol" in low:
        hint = (
            "An external function or variable symbol has no assembly definition. "
            "Check imports/spelling or run `pyfasm64 check --strict` to locate the Python origin."
        )
    elif "error reading file" in low or "file not found" in low:
        hint = (
            "FASM could not open a referenced include or resource file. "
            "Check `PYFASM_INCLUDE_PATH` / asset paths and ensure files exist."
        )
    elif "invalid operand" in low or "illegal instruction" in low or "invalid expression" in low:
        hint = (
            "Invalid x86-64 operand or syntax emitted in assembly. "
            "Run `pyfasm64 emit-asm` to inspect the generated FASM source around the reported line."
        )
    elif "out of memory" in low:
        hint = "FASM ran out of assembler memory while assembling large data or unrolled sections."
    else:
        hint = "Inspect the generated `.asm` file around the reported line or run `pyfasm64 check --strict`."

    message = f"FASM assembly error: {reason_text}\nFASM output:\n{raw}"
    return CompilerDiagnostic(
        severity="error",
        code="E4001",
        message=message,
        file_path=parsed_file,
        lineno=parsed_line,
        source_line=offending_stmt,
        hint=hint,
    )
