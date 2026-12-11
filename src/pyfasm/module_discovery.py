"""Filesystem-only discovery of project environments (never imports user packages)."""
from __future__ import annotations

import sys
import sysconfig
from importlib.machinery import ExtensionFileLoader, PathFinder
from pathlib import Path
from typing import List, Optional


def is_native_stdlib_module(module_name: str) -> bool:
    """Identify interpreter-native stdlib modules without importing their code.

    Search only the base interpreter's standard-library locations: looking up a
    user-supplied name through normal import hooks could execute package code.
    """
    root = module_name.split('.')[0]
    if root in sys.builtin_module_names:
        return True
    paths = [sysconfig.get_path('stdlib'), sysconfig.get_path('platstdlib'),
             sysconfig.get_config_var('DESTSHARED'), str(Path(sys.base_prefix) / 'DLLs')]
    spec = PathFinder.find_spec(root, [str(path) for path in paths if path])
    return spec is not None and isinstance(spec.loader, ExtensionFileLoader)


def find_project_venv(project_root: Path) -> Optional[Path]:
    """Use the nearest project environment instead of merging unrelated environments."""
    root = project_root.resolve()
    for parent in (root, *root.parents):
        for name in (".venv", "venv"):
            candidate = parent / name
            if candidate.is_dir() and (
                (candidate / "pyvenv.cfg").is_file()
                or (candidate / "Lib" / "site-packages").is_dir()
                or any((candidate / "lib").glob("python*/site-packages"))
            ):
                return candidate
    return None


def discover_site_packages(project_root: Optional[Path]) -> List[Path]:
    """Find environment paths, including path-only .pth entries used by editable installs.

    Executable .pth lines are deliberately ignored. An explicit project environment
    takes precedence over the compiler's own environment.
    """
    venv = find_project_venv(project_root) if project_root else None
    result: List[Path] = []

    def add(path: Path) -> None:
        resolved = path.resolve()
        if resolved.is_dir() and resolved not in result:
            result.append(resolved)

    if venv:
        add(venv / "Lib" / "site-packages")
        for lib_name in ("lib", "lib64"):
            for path in sorted((venv / lib_name).glob("python*/site-packages")):
                add(path)
    else:
        for entry in sys.path:
            if entry and Path(entry).name in ("site-packages", "dist-packages"):
                add(Path(entry))

    # Read only the original site directories; do not recursively follow .pth files.
    for site_dir in list(result):
        for pth in sorted(site_dir.glob("*.pth")):
            try:
                lines = pth.read_text(encoding="utf-8-sig").splitlines()
            except (OSError, UnicodeError):
                continue
            for line in lines:
                line = line.strip()
                if line and not line.startswith(("#", "import ", "import\t")):
                    add(site_dir / line)
    return result


def has_binary_extension(path: Path) -> bool:
    """Recognize ABI-tagged modules and extensions nested inside packages."""
    if path.is_file():
        return path.suffix.lower() in (".pyd", ".so", ".dll", ".dylib")
    if path.is_dir():
        return any(
            item.suffix.lower() in (".pyd", ".so", ".dll", ".dylib")
            for item in path.rglob("*") if item.is_file()
        )
    return False


def find_binary_module(site_dirs: List[Path], module_name: str) -> bool:
    parts = module_name.split(".")
    for site_dir in site_dirs:
        package = site_dir.joinpath(*parts)
        if has_binary_extension(package):
            return True
        if package.parent.is_dir():
            for candidate in package.parent.glob(package.name + ".*"):
                if has_binary_extension(candidate):
                    return True
    return False
