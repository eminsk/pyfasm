"""Collect a Windows CPython installation and its project's installed packages.

This backend retains Python semantics. It does not translate dependencies to FASM.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tokenize
from typing import Dict, Iterator, Optional, Tuple

from pyfasm.module_discovery import find_project_venv


_PROBE = """
import importlib.metadata, importlib.util, json, platform, struct, sys, sysconfig
names = json.loads(sys.argv[1])
print(json.dumps({
    'implementation': platform.python_implementation(),
    'platform': sys.platform, 'bits': struct.calcsize('P') * 8,
    'version': platform.python_version(), 'base_prefix': sys.base_prefix,
    'stdlib': sysconfig.get_path('stdlib'),
    'sites': [p for p in sys.path if p and ('site-packages' in p or 'dist-packages' in p)],
    'search_paths': sys.path,
    'missing': [n for n in names if importlib.util.find_spec(n) is None],
    'distributions': sorted((d.metadata.get('Name', ''), d.version) for d in importlib.metadata.distributions()),
}))
"""


class WindowsPythonRuntime:
    """A relocatable CPython tree, retaining all installed distributions and data."""

    def __init__(self, project: Path, entry: Path, python_executable: Optional[str] = None):
        if os.name != "nt":
            raise ValueError("Python runtime packaging currently requires a Windows build host.")
        environment = find_project_venv(project)
        executable = Path(python_executable).resolve() if python_executable else (
            environment / "Scripts" / "python.exe" if environment else Path(sys.executable)
        )
        if not executable.is_file():
            raise ValueError(f"Project Python interpreter not found: {executable}")
        with tokenize.open(str(entry)) as source:
            tree = ast.parse(source.read().lstrip("\ufeff"), filename=str(entry))
        # Mandatory top-level imports only. Optional and function-local imports can
        # legitimately be unavailable; importing packages to test them has side effects.
        imports = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                imports.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imports.add(node.module.split('.')[0])
        imports = sorted(name for name in imports if not any(
            (base / (name + '.py')).is_file() or (base / name).is_dir()
            for base in (project, project / 'src', entry.parent)
        ))
        try:
            result = subprocess.run([str(executable), '-I', '-c', _PROBE, json.dumps(imports)],
                                    capture_output=True, text=True, encoding='utf-8', timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(f"Cannot inspect project Python: {exc}") from exc
        if result.returncode:
            raise ValueError(f"Cannot inspect project Python: {result.stderr.strip()}")
        try:
            self.info: Dict = json.loads(result.stdout)
        except ValueError as exc:
            raise ValueError("Project Python did not return valid runtime metadata.") from exc
        if (self.info['platform'], self.info['bits'], self.info['implementation']) != ('win32', 64, 'CPython'):
            raise ValueError("Runtime backend requires Windows x64 CPython; cross-platform runtimes are not supported.")
        if self.info['missing']:
            raise ValueError("Missing project dependencies in " + str(executable) + ": " + ', '.join(self.info['missing']))
        self.base = Path(self.info['base_prefix'])
        self.project = project.resolve()
        self.entry = entry.resolve()
        if not (self.base / 'python.exe').is_file():
            raise ValueError(f"Base Python installation lacks python.exe: {self.base}")
        self.is_conda = (self.base / 'conda-meta').is_dir()

    def files(self) -> Iterator[Tuple[Path, str]]:
        """Yield runtime paths; native DLLs, plugins, metadata and licenses are kept."""
        for path in sorted(self.base.iterdir()):
            if path.is_file() and path.suffix.lower() in ('.exe', '.dll', '.zip', '.txt'):
                yield path, '_runtime/' + path.name
        roots = [(Path(self.info['stdlib']), '_runtime/Lib', True)]
        roots.extend((self.base / name, '_runtime/' + name, False) for name in ('DLLs', 'tcl'))
        if getattr(self, 'is_conda', False):
            for sub_src, sub_dst in (
                ('Library/bin', '_runtime/Library/bin'),
                ('Library/ssl', '_runtime/Library/ssl'),
                ('conda-meta', '_runtime/conda-meta'),
            ):
                cand_dir = self.base / sub_src
                if cand_dir.is_dir():
                    roots.append((cand_dir, sub_dst, False))
            for tcl_cand in sorted((self.base / 'Library' / 'lib').glob('tcl*')) + sorted((self.base / 'Library' / 'lib').glob('tk*')):
                if tcl_cand.is_dir():
                    roots.append((tcl_cand, '_runtime/tcl/' + tcl_cand.name, False))
        roots.extend((Path(site), '_runtime/Lib/site-packages', False) for site in self.info['sites'])
        # Path-only editable installs add source directories to sys.path. Copy
        # those sources into the bundled site-packages instead of retaining an
        # absolute path to the development checkout.
        excluded = {self.project, self.project / 'src', self.entry.parent}
        site_roots = [Path(site).resolve() for site in self.info['sites']]
        for value in self.info['search_paths']:
            path = Path(value).resolve()
            if not path.is_dir() or path in excluded or path in site_roots:
                continue
            if path == self.base or self.base in path.parents:
                continue
            roots.append((path, '_runtime/Lib/site-packages', False))
        seen = {}
        for source, destination, stdlib in roots:
            if not source.is_dir():
                continue
            for folder, dirs, names in os.walk(source):
                dirs[:] = sorted(d for d in dirs if d not in ('__pycache__', '.git')
                                 and not (stdlib and d == 'site-packages'))
                for name in sorted(names):
                    path = Path(folder) / name
                    if path.suffix.lower() == '.pyc':
                        continue
                    # Interpreter search-path overrides and venv configs must not
                    # retain references to the build machine.
                    if name == 'pyvenv.cfg' or name.endswith('._pth'):
                        continue
                    archive = destination + '/' + path.relative_to(source).as_posix()
                    key = archive.casefold()
                    previous = seen.get(key)
                    if previous is not None:
                        if previous != path.resolve():
                            raise ValueError(f"Conflicting installed runtime files: {previous} and {path}")
                        continue
                    seen[key] = path.resolve()
                    yield path, archive

    @staticmethod
    def runner(entry: str, is_gui: bool) -> str:
        # Use python.exe even for GUI applications; the FASM GUI launcher suppresses
        # its console and this keeps exit status and redirected diagnostic streams.
        return (
            '@echo off\r\nsetlocal\r\ncd /d "%~dp0"\r\n'
            'set "PYTHONHOME=%~dp0_runtime"\r\n'
            'set "PYTHONPATH="\r\nset "PYTHONNOUSERSITE=1"\r\n'
            'set "PATH=%~dp0_runtime;%~dp0_runtime\\DLLs;%~dp0_runtime\\Library\\bin;%PATH%"\r\n'
            '"%~dp0_runtime\\python.exe" -E -s "%~dp0_pyfasm_bootstrap.py"\r\n'
            'exit /b %errorlevel%\r\n'
        )

    @staticmethod
    def bootstrap(entry: str) -> str:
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
    shell.CommandLineToArgvW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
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
tcl_root = root / "_runtime" / "tcl"
for pattern, variable in (("tcl*/init.tcl", "TCL_LIBRARY"), ("tk*/tk.tcl", "TK_LIBRARY")):
    candidates = sorted(tcl_root.glob(pattern))
    if candidates:
        os.environ[variable] = str(candidates[-1].parent)
cacert = root / "_runtime" / "Library" / "ssl" / "cacert.pem"
if cacert.is_file() and "SSL_CERT_FILE" not in os.environ:
    os.environ["SSL_CERT_FILE"] = str(cacert)
runpy.run_path(str(entry), run_name="__main__")
'''.replace('ENTRY', repr(entry.replace('\\', '/')), 1)
