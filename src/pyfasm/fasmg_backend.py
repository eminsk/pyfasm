"""FASM 2 (`fasmg`) backend targeting Dual-ABI IR (`ir.py`) + CPython C-ABI.

Supports:
1. Multi-module `ir.IRProgram` & single-module `ir.IRModule` lowering to standalone
   PE64 `.exe` executables (`format PE64` via `fasmg`) with an embedded in-binary
   `sys.meta_path` Finder/Loader — zero `.py` source files required at runtime.
2. Full Dual-ABI x86-64 code generation: unboxed scalar hot-paths (`INT64`, `FLOAT64`,
   `BOOL`) alongside full CPython C-ABI interop (`PYOBJ`), structured exception
   handling (`try`/`except`/`else`/`finally`/`with`/`raise`), closures/defaults/
   `*args`/`**kwargs`, and classes (`BuildClass`, `PyInstanceMethod_New`, `super()`).
3. Relocatable `MS64 COFF` (`.obj`) emission (`format MS64 COFF`) for modular linking.
"""
from __future__ import annotations

from pathlib import Path
import re
import struct
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from pyfasm import ir


_PYAPI_SYMBOLS: Tuple[str, ...] = (
    "_Py_NoneStruct",
    "PyExc_Exception",
    "PyExc_RuntimeError",
    "PyExc_TypeError",
    "PyExc_NameError",
    "PyExc_ValueError",
    "PyExc_KeyError",
    "PyExc_AttributeError",
    "PyExc_ImportError",
    "PyExc_AssertionError",
    "PyExc_ZeroDivisionError",
    "PyExc_StopIteration",
    "PyExc_SystemExit",
    "Py_InitializeEx",
    "Py_FinalizeEx",
    "Py_IncRef",
    "Py_DecRef",
    "PyErr_Occurred",
    "PyErr_Print",
    "PyErr_Clear",
    "PyErr_SetNone",
    "PyErr_SetString",
    "PyErr_SetObject",
    "PyErr_Fetch",
    "PyErr_Restore",
    "PyErr_NormalizeException",
    "PyErr_GivenExceptionMatches",
    "PyException_SetCause",
    "PyImport_ImportModule",
    "PyImport_ImportModuleLevel",
    "PyImport_AddModule",
    "PyModule_GetDict",
    "PyModule_GetName",
    "PyEval_GetBuiltins",
    "PySys_GetObject",
    "PySys_SetObject",
    "PyObject_Type",
    "PyObject_IsInstance",
    "PyObject_HasAttrString",
    "PyObject_GetAttr",
    "PyObject_GetAttrString",
    "PyObject_SetAttrString",
    "PyObject_GetItem",
    "PyObject_SetItem",
    "PyObject_DelItem",
    "PyObject_Call",
    "PyObject_IsTrue",
    "PyObject_GetIter",
    "PyIter_Next",
    "PyCallIter_New",
    "PyObject_RichCompare",
    "PyObject_RichCompareBool",
    "PySequence_Tuple",
    "PySequence_Contains",
    "PyLong_FromLongLong",
    "PyLong_AsLongLong",
    "PyFloat_FromDouble",
    "PyFloat_AsDouble",
    "PyBool_FromLong",
    "PyUnicode_FromString",
    "PyUnicode_FromWideChar",
    "PyUnicode_AsUTF8",
    "PyUnicode_Concat",
    "PyBytes_FromStringAndSize",
    "PyTuple_New",
    "PyTuple_Size",
    "PyTuple_GetItem",
    "PyTuple_GetSlice",
    "PyTuple_SetItem",
    "PyList_New",
    "PyList_Append",
    "PyList_SetItem",
    "PyList_Insert",
    "PySet_New",
    "PySet_Add",
    "PyDict_New",
    "PyDict_GetItem",
    "PyDict_GetItemString",
    "PyDict_SetItem",
    "PyDict_SetItemString",
    "PyDict_DelItemString",
    "PyDict_Merge",
    "PyDict_Next",
    "PyCFunction_NewEx",
    "PyInstanceMethod_New",
    "PyMethod_New",
    "PyNumber_Add",
    "PyNumber_Subtract",
    "PyNumber_Multiply",
    "PyNumber_MatrixMultiply",
    "PyNumber_TrueDivide",
    "PyNumber_FloorDivide",
    "PyNumber_Remainder",
    "PyNumber_Power",
    "PyNumber_And",
    "PyNumber_Or",
    "PyNumber_Xor",
    "PyNumber_Lshift",
    "PyNumber_Rshift",
    "PyNumber_Negative",
    "PyNumber_Positive",
    "PyNumber_Invert",
    "PyErr_SetExcInfo",
    "PyException_SetTraceback",
)

_PYAPI_OPT_SYMBOLS: Tuple[str, ...] = (
    "PyCMethod_New",
    "PyImport_ImportModuleLevelObject",
    "PyObject_Vectorcall",
    "PyObject_CallNoArgs",
    "PyObject_CallOneArg",
    "PyRun_StringFlags",
    "Py_UTF8Mode",
    "Py_SetPythonHome",
    "_PyTraceback_Add",
    "rpython_startup_code",
    "pypy_setup_home",
    "pypy_init_threads",
)

_PYAPI_SOFT_SYMBOLS = frozenset(
    {
        "Py_InitializeEx",
        "Py_FinalizeEx",
        "PyCFunction_NewEx",
        "PyImport_ImportModuleLevel",
        "PyErr_SetExcInfo",
        "PyException_SetTraceback",
    }
)


def _pyapi_alt_symbol(sym: str) -> Optional[str]:
    if sym == "_Py_NoneStruct":
        return "_PyPy_NoneStruct"
    if sym.startswith("Py"):
        return "PyPy" + sym[2:]
    return None


_PY_BINOP_APIS: Dict[str, str] = {
    "+": "PyNumber_Add",
    "-": "PyNumber_Subtract",
    "*": "PyNumber_Multiply",
    "@": "PyNumber_MatrixMultiply",
    "/": "PyNumber_TrueDivide",
    "//": "PyNumber_FloorDivide",
    "%": "PyNumber_Remainder",
    "**": "PyNumber_Power",
    "&": "PyNumber_And",
    "|": "PyNumber_Or",
    "^": "PyNumber_Xor",
    "<<": "PyNumber_Lshift",
    ">>": "PyNumber_Rshift",
}

_PY_UNARY_APIS: Dict[str, str] = {
    "-": "PyNumber_Negative",
    "+": "PyNumber_Positive",
    "~": "PyNumber_Invert",
}

_CMP_OP_IDS: Dict[str, int] = {
    "<": 0,
    "<=": 1,
    "==": 2,
    "!=": 3,
    ">": 4,
    ">=": 5,
}

_IRTYPE_CODES: Dict[ir.IRType, int] = {
    ir.IRType.VOID: 0,
    ir.IRType.INT64: 1,
    ir.IRType.FLOAT64: 2,
    ir.IRType.BOOL: 3,
    ir.IRType.PYOBJ: 4,
}

_WIN64_GPR_ARGS = ("rcx", "rdx", "r8", "r9")
_WIN64_GPR32_ARGS = ("ecx", "edx", "r8d", "r9d")
_WIN64_XMM_ARGS = ("xmm0", "xmm1", "xmm2", "xmm3")

_SYSV_GPR_ARGS = ("rdi", "rsi", "rdx", "rcx", "r8", "r9")
_SYSV_GPR32_ARGS = ("edi", "esi", "edx", "ecx", "r8d", "r9d")
_SYSV_XMM_ARGS = tuple(f"xmm{i}" for i in range(8))

_TARGET_ALIASES = {
    "win64": "win64",
    "windows": "win64",
    "win": "win64",
    "pe64": "win64",
    "linux": "linux",
    "elf": "linux",
    "elf64": "linux",
    "linux-arm64": "linux-arm64",
    "linux-aarch64": "linux-arm64",
    "arm64-linux": "linux-arm64",
    "aarch64": "linux-arm64",
    "macos": "macos",
    "darwin": "macos",
    "apple": "macos",
    "macho": "macos",
    "macho64": "macos",
    "macos-arm64": "macos-arm64",
    "macos-aarch64": "macos-arm64",
    "apple-silicon": "macos-arm64",
    "arm64-macos": "macos-arm64",
    "arm64": "macos-arm64",
    "macos-universal": "macos-universal",
    "universal": "macos-universal",
    "apple-universal": "macos-universal",
}


def normalize_backend_target(target: Optional[str]) -> str:
    """Normalize target selector to ``'win64'``, ``'linux'``, ``'linux-arm64'``, ``'macos'``, ``'macos-arm64'``, or ``'macos-universal'``."""
    raw = (target or "win64").strip().lower()
    if raw not in _TARGET_ALIASES:
        raise ValueError(f"Unsupported backend target: {target!r}")
    return _TARGET_ALIASES[raw]


def target_os_family(target: Optional[str]) -> str:
    """Return canonical OS family (``'win64'``, ``'linux'``, or ``'macos'``)."""
    norm = normalize_backend_target(target)
    if norm == "win64":
        return "win64"
    if norm in ("linux", "linux-arm64"):
        return "linux"
    return "macos"


def is_arm64_target(target: Optional[str]) -> bool:
    """Return True if target emits or includes AArch64 machine code."""
    return normalize_backend_target(target) in ("linux-arm64", "macos-arm64", "macos-universal")


def _safe_ident(name: str) -> str:
    chars = [ch if (ch.isalnum() or ch == "_") else "_" for ch in name]
    res = "".join(chars) or "mod"
    if res[0].isdigit():
        res = "_" + res
    return res


def _uleb128(n: int) -> List[int]:
    out: List[int] = []
    val = int(n)
    while True:
        byte = val & 0x7F
        val >>= 7
        if val != 0:
            byte |= 0x80
        out.append(byte)
        if val == 0:
            break
    return out


def _sleb128(n: int) -> List[int]:
    out: List[int] = []
    val = int(n)
    more = True
    while more:
        byte = val & 0x7F
        val >>= 7
        if (val == 0 and (byte & 0x40) == 0) or (val == -1 and (byte & 0x40) != 0):
            more = False
        else:
            byte |= 0x80
        out.append(byte)
    return out


def _dwarf_bytes_lines(data: bytes, chunk: int = 16) -> List[str]:
    if not data:
        return []
    lines: List[str] = []
    for i in range(0, len(data), chunk):
        lines.append("    db " + ", ".join(f"0x{b:02X}" for b in data[i : i + chunk]))
    return lines


def _mod_slot_label(module_name: str) -> str:
    return f"pyfasm_mod_{_safe_ident(module_name)}"


def _abi_params(fn: ir.IRFunction) -> List[ir.IRValue]:
    params = list(fn.params)
    if fn.vararg_slot is not None:
        params.append(fn.vararg_slot)
    if fn.kwarg_slot is not None:
        params.append(fn.kwarg_slot)
    return params


def emit_stack_probe_sub(
    lines: List[str],
    frame_size: int,
    loop_label: str,
    *,
    is_win64: bool,
) -> None:
    """Allocate `frame_size` stack bytes, probing 4 KB Win64 guard pages when `frame_size >= 4096`."""
    if is_win64 and frame_size >= 4096:
        # Windows commits guard pages one 4 KB page at a time; touch each page before writing [rbp - soff].
        lines.extend(
            [
                f"    mov r11d, {frame_size}",
                "    mov r10, rsp",
                f"{loop_label}:",
                "    sub r10, 4096",
                "    cmp dword [r10], 0",
                "    sub r11d, 4096",
                "    cmp r11d, 4096",
                f"    jae {loop_label}",
            ]
        )
    lines.append(f"    sub rsp, {frame_size}")
    if is_win64 and frame_size >= 4096:
        lines.append("    cmp dword [rsp], 0")


def _emit_db_bytes(label: str, raw: bytes) -> List[str]:
    """Format arbitrary bytes as fasmg `db` lines without string-escaping issues."""
    lines: List[str] = [f"{label}:"]
    if not raw:
        lines.append("    db 0")
        return lines
    for i in range(0, len(raw), 16):
        chunk = ", ".join(f"0x{b:02X}" for b in raw[i : i + 16])
        lines.append(f"    db {chunk}")
    return lines


def detect_python_dll_path(python_executable: Optional[str] = None) -> Path:
    """Locate the CPython/PyPy DLL (`python3XX.dll`, `python3XXt.dll`, `libpypy3*-c.dll`)."""
    import sys

    search_dirs: List[Path] = []
    prefer_freethreaded = False
    if python_executable:
        py_path = Path(python_executable).resolve()
        if py_path.is_file():
            import subprocess

            try:
                out = subprocess.check_output(
                    [
                        str(py_path),
                        "-c",
                        "import sys, sysconfig; print(sys.base_prefix); print(int(bool(sysconfig.get_config_var('Py_GIL_DISABLED'))))",
                    ],
                    text=True,
                    encoding="utf-8",
                ).splitlines()
                if out:
                    search_dirs.append(Path(out[0].strip()))
                if len(out) > 1:
                    prefer_freethreaded = out[1].strip() == "1"
            except Exception:
                pass
            search_dirs.append(py_path.parent)
    else:
        import sysconfig

        search_dirs.append(Path(sys.base_prefix))
        prefer_freethreaded = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))

    candidates: List[Path] = []
    pypy_candidates: List[Path] = []
    for d in search_dirs:
        if not d.is_dir():
            continue
        candidates.extend(sorted(d.glob("python3[0-9]*.dll")))
        pypy_candidates.extend(sorted(d.glob("libpypy3*.dll")))

    def _dll_sort_key(cand: Path) -> Tuple[int, str]:
        low = cand.stem.lower()
        is_t = low.endswith("t")
        # Match ABI flavor (standard vs free-threaded 't') first, then avoid generic python3.dll stub
        generic_pen = 2 if low in ("python3", "python3t") else 0
        flavor_pen = 0 if (is_t == prefer_freethreaded) else 1
        return (generic_pen + flavor_pen, low)

    for cand in sorted((c for c in candidates if c.is_file()), key=_dll_sort_key):
        return cand.resolve()
    for cand in pypy_candidates:
        if cand.is_file():
            return cand.resolve()
    raise FileNotFoundError("Could not locate python3XX.dll or libpypy3*.dll for C-ABI linking.")


def detect_python_lib_path(
    python_executable: Optional[str] = None,
    target: Optional[str] = None,
    allow_soname_fallback: bool = True,
) -> Path:
    """Locate CPython/PyPy shared library (`.dll` / `.so` / `.dylib`) or cross-target soname."""
    import json
    import subprocess
    import sys
    import sysconfig

    norm_target = normalize_backend_target(target or ("win64" if sys.platform == "win32" else ("macos" if sys.platform == "darwin" else "linux")))
    os_family = target_os_family(norm_target)
    if os_family == "win64":
        try:
            return detect_python_dll_path(python_executable)
        except FileNotFoundError:
            if not allow_soname_fallback:
                raise
            return Path(f"python{sys.version_info.major}{sys.version_info.minor}.dll")

    info: Dict[str, Any] = {}
    if python_executable:
        py_path = Path(python_executable).resolve()
        if py_path.is_file():
            probe = (
                "import json, sys, sysconfig; "
                "print(json.dumps({"
                "'base': sys.base_prefix, "
                "'ver': f'{sys.version_info.major}.{sys.version_info.minor}', "
                "'impl': sys.implementation.name, "
                "'abiflags': sysconfig.get_config_var('ABIFLAGS') or getattr(sys, 'abiflags', ''), "
                "'instsoname': sysconfig.get_config_var('INSTSONAME') or '', "
                "'ldlibrary': sysconfig.get_config_var('LDLIBRARY') or '', "
                "'libdir': sysconfig.get_config_var('LIBDIR') or '', "
                "'multiarch': sysconfig.get_config_var('MULTIARCH') or ''"
                "}))"
            )
            try:
                out = subprocess.check_output([str(py_path), "-c", probe], text=True, encoding="utf-8")
                info = json.loads(out)
            except Exception:
                info = {}
    if not info:
        info = {
            "base": sys.base_prefix,
            "ver": f"{sys.version_info.major}.{sys.version_info.minor}",
            "impl": sys.implementation.name,
            "abiflags": sysconfig.get_config_var("ABIFLAGS") or getattr(sys, "abiflags", ""),
            "instsoname": sysconfig.get_config_var("INSTSONAME") or "",
            "ldlibrary": sysconfig.get_config_var("LDLIBRARY") or "",
            "libdir": sysconfig.get_config_var("LIBDIR") or "",
            "multiarch": sysconfig.get_config_var("MULTIARCH") or "",
        }

    ver = str(info.get("ver") or f"{sys.version_info.major}.{sys.version_info.minor}")
    impl = str(info.get("impl") or "cpython").lower()
    abi = str(info.get("abiflags") or "")
    base = Path(str(info.get("base") or sys.base_prefix))
    libdir_str = str(info.get("libdir") or "")
    multiarch = str(info.get("multiarch") or "")

    search_dirs: List[Path] = []
    for d in (
        Path(libdir_str) if libdir_str else None,
        Path(libdir_str) / multiarch if libdir_str and multiarch else None,
        base / "bin",
        base / "lib",
        base / "lib64",
        base,
    ):
        if d is not None and d not in search_dirs:
            search_dirs.append(d)

    names: List[str] = []
    for key in ("instsoname", "ldlibrary"):
        val = str(info.get(key) or "").strip()
        if val and not val.endswith(".a") and val not in names:
            names.append(val)
    if os_family == "linux":
        if impl == "pypy":
            names.extend([f"libpypy{ver}-c.so", "libpypy3-c.so"])
        for cand_name in (f"libpython{ver}{abi}.so.1.0", f"libpython{ver}{abi}.so", f"libpython{ver}.so.1.0"):
            if cand_name not in names:
                names.append(cand_name)
    else:
        if impl == "pypy":
            names.extend([f"libpypy{ver}-c.dylib", "libpypy3-c.dylib"])
        for cand_name in (f"libpython{ver}{abi}.dylib", f"libpython{ver}.dylib", "Python"):
            if cand_name not in names:
                names.append(cand_name)

    for d in search_dirs:
        if not d.is_dir():
            continue
        for name in names:
            cand = d / name
            if cand.is_file():
                return cand.resolve()

    if allow_soname_fallback:
        if impl == "pypy":
            fallback_name = f"libpypy{ver}-c.so" if os_family == "linux" else f"libpypy{ver}-c.dylib"
        else:
            fallback_name = f"libpython{ver}{abi}.so.1.0" if os_family == "linux" else f"libpython{ver}{abi}.dylib"
        return Path(fallback_name)
    raise FileNotFoundError(f"Could not locate CPython/PyPy shared library for target {norm_target!r}.")


class FasmgPythonBackend:
    """Lowers verified `ir.IRProgram` / `ir.IRModule` to x86-64 FASM 2 (`fasmg`) assembly."""

    def __init__(self, target: str = "win64") -> None:
        self._cstr_pool: Dict[bytes, str] = {}
        self._wstr_pool: Dict[bytes, str] = {}
        self._bytes_pool: Dict[bytes, str] = {}
        self._f64_pool: Dict[int, str] = {}
        self._pystr_obj_map: Dict[str, str] = {}
        self._pybytes_obj_map: Dict[str, Tuple[int, str]] = {}
        self._pyint_obj_map: Dict[int, str] = {}
        self._pyfloat_obj_map: Dict[int, str] = {}
        self._pybool_obj_map: Dict[bool, str] = {}
        self._use_const_obj_cache: bool = False
        self._uid_counter: int = 0
        self._cur_gpr_regs: Dict[int, str] = {}
        self._cur_xmm_regs: Dict[int, str] = {}
        self._cur_slot_offsets: Dict[int, int] = {}
        self._cur_skip_old_decref: set[int] = set()
        self._cur_const_scalars: Dict[int, Tuple[str, Any]] = {}
        self._cur_vec_base: int = 0
        self._cur_tb_off: int = 0
        self._cur_fn_cstr: str = ""
        self._cur_file_cstr: str = ""
        self._cur_last_lineno: int = 0
        self._emit_tb_hooks: bool = True
        self._emit_debug_lines: bool = False
        self._func_debug_records: List[Dict[str, Any]] = []
        self._cur_line_points: List[Tuple[str, int, str]] = []
        self._set_target(target)

    def _set_target(self, target: str = "win64") -> None:
        norm = target_os_family(target)
        self._target: str = norm
        self._is_sysv: bool = norm in ("linux", "macos")
        if self._is_sysv:
            self._gpr_args = _SYSV_GPR_ARGS
            self._gpr32_args = _SYSV_GPR32_ARGS
            self._xmm_args = _SYSV_XMM_ARGS
            self._shadow = 0
            self._in_stack_base = 16
        else:
            self._gpr_args = _WIN64_GPR_ARGS
            self._gpr32_args = _WIN64_GPR32_ARGS
            self._xmm_args = _WIN64_XMM_ARGS
            self._shadow = 32
            self._in_stack_base = 48

    def _a(self, index: int) -> str:
        return self._gpr_args[index]

    def _a32(self, index: int) -> str:
        return self._gpr32_args[index]

    def _align_sub(self, pushes: int, min_bytes: int = 0) -> int:
        """Compute `sub rsp, N` ensuring 16-byte stack alignment before `call`."""
        base = self._shadow + min_bytes
        if pushes % 2 == 0:
            return ((max(base, 8) + 7) // 16) * 16 + 8
        return ((base + 15) // 16) * 16

    def _frame_sub(self, locals_end_from_rbp: int, saved_regs: int, extra_stack_args: int = 0) -> int:
        """Compute `sub rsp, N` for an `rbp`-framed helper where `saved_regs` qwords sit under `[rbp]`."""
        saved_bytes = saved_regs * 8
        total = locals_end_from_rbp + self._shadow + extra_stack_args * 8
        aligned = ((total + 15) // 16) * 16
        return max(0, aligned - saved_bytes)

    def _next_uid(self) -> int:
        self._uid_counter += 1
        return self._uid_counter

    def _reset_pools(self) -> None:
        self._cstr_pool.clear()
        self._wstr_pool.clear()
        self._bytes_pool.clear()
        self._f64_pool.clear()
        self._pystr_obj_map.clear()
        self._pybytes_obj_map.clear()
        self._pyint_obj_map.clear()
        self._pyfloat_obj_map.clear()
        self._pybool_obj_map.clear()
        self._uid_counter = 0
        self._func_debug_records.clear()

    def get_last_source_map(self) -> Dict[str, Any]:
        """Return structured Python-to-ASM source map from the most recent codegen run."""
        return {
            "target": self._target,
            "functions": [
                {
                    "ir_name": rec["ir_name"],
                    "py_name": rec["py_name"],
                    "module_name": rec["module_name"],
                    "source_file": rec["source_file"],
                    "asm_symbol": rec["start_label"],
                    "lines": sorted({ln for _, ln, _ in rec["line_points"]}),
                }
                for rec in self._func_debug_records
            ],
        }

    def _pystr_obj_slot(self, cstr_lbl: str) -> str:
        if cstr_lbl not in self._pystr_obj_map:
            self._pystr_obj_map[cstr_lbl] = f"_pyco_s_{len(self._pystr_obj_map)}"
        return self._pystr_obj_map[cstr_lbl]

    def _pybytes_obj_slot(self, bytes_lbl: str, length: int) -> str:
        if bytes_lbl not in self._pybytes_obj_map:
            self._pybytes_obj_map[bytes_lbl] = (length, f"_pyco_b_{len(self._pybytes_obj_map)}")
        return self._pybytes_obj_map[bytes_lbl][1]

    def _pyint_obj_slot(self, value: int) -> str:
        if value not in self._pyint_obj_map:
            self._pyint_obj_map[value] = f"_pyco_i_{len(self._pyint_obj_map)}"
        return self._pyint_obj_map[value]

    def _pyfloat_obj_slot(self, value: float) -> Tuple[str, str]:
        f64_lbl = self._f64(value)
        bits = struct.unpack("<Q", struct.pack("<d", value))[0]
        if bits not in self._pyfloat_obj_map:
            self._pyfloat_obj_map[bits] = f"_pyco_f_{len(self._pyfloat_obj_map)}"
        return f64_lbl, self._pyfloat_obj_map[bits]

    def _pybool_obj_slot(self, value: bool) -> str:
        bval = bool(value)
        if bval not in self._pybool_obj_map:
            self._pybool_obj_map[bval] = f"_pyco_tf_{1 if bval else 0}"
        return self._pybool_obj_map[bval]

    def _cstr(self, text: str) -> str:
        raw = text.encode("utf-8", errors="surrogatepass") + b"\x00"
        if raw not in self._cstr_pool:
            self._cstr_pool[raw] = f"_cstr_{len(self._cstr_pool)}"
        return self._cstr_pool[raw]

    def _wstr(self, text: str) -> str:
        raw = text.encode("utf-16-le") + b"\x00\x00"
        if raw not in self._wstr_pool:
            self._wstr_pool[raw] = f"_wstr_{len(self._wstr_pool)}"
        return self._wstr_pool[raw]

    def _bytes_lit(self, data: bytes) -> str:
        if data not in self._bytes_pool:
            self._bytes_pool[data] = f"_blit_{len(self._bytes_pool)}"
        return self._bytes_pool[data]

    def _f64(self, value: float) -> str:
        bits = struct.unpack("<Q", struct.pack("<d", value))[0]
        if bits not in self._f64_pool:
            self._f64_pool[bits] = f"_f64_{len(self._f64_pool)}"
        return self._f64_pool[bits]

    def _slot_off(self, slot: ir.IRValue) -> int:
        # Reserve [rbp - 8] (ret_save), [rbp - 16] (tmp1), [rbp - 24] (tmp2), [rbp - 32] (tmp3).
        if slot.slot_id in self._cur_slot_offsets:
            return self._cur_slot_offsets[slot.slot_id]
        return 8 * (slot.slot_id + 5)

    def _gpr_reg(self, slot: ir.IRValue) -> Optional[str]:
        return self._cur_gpr_regs.get(slot.slot_id)

    def _xmm_reg(self, slot: ir.IRValue) -> Optional[str]:
        return self._cur_xmm_regs.get(slot.slot_id)

    @staticmethod
    def _reg32(reg64: str) -> str:
        return {"rbx": "ebx", "r12": "r12d", "r13": "r13d", "r14": "r14d", "r15": "r15d"}[reg64]

    def _gpr_op(self, slot: ir.IRValue) -> str:
        reg = self._cur_gpr_regs.get(slot.slot_id)
        if reg is not None:
            return reg
        return f"qword [rbp - {self._slot_off(slot)}]"

    def _gpr_op32(self, slot: ir.IRValue) -> str:
        reg = self._cur_gpr_regs.get(slot.slot_id)
        if reg is not None:
            return self._reg32(reg)
        return f"dword [rbp - {self._slot_off(slot)}]"

    def _xmm_op(self, slot: ir.IRValue) -> str:
        xreg = self._cur_xmm_regs.get(slot.slot_id)
        if xreg is not None:
            return xreg
        return f"qword [rbp - {self._slot_off(slot)}]"

    def _load_gpr(self, out: List[str], dst_reg: str, slot: ir.IRValue) -> None:
        reg = self._cur_gpr_regs.get(slot.slot_id)
        if reg != dst_reg:
            out.append(f"    mov {dst_reg}, {self._gpr_op(slot)}")

    def _store_gpr(self, out: List[str], slot: ir.IRValue, src_reg: str) -> None:
        reg = self._cur_gpr_regs.get(slot.slot_id)
        if reg != src_reg:
            out.append(f"    mov {self._gpr_op(slot)}, {src_reg}")

    def _load_xmm(self, out: List[str], dst_xmm: str, slot: ir.IRValue) -> None:
        xreg = self._cur_xmm_regs.get(slot.slot_id)
        if xreg != dst_xmm:
            out.append(f"    movsd {dst_xmm}, {self._xmm_op(slot)}")

    def _store_xmm(self, out: List[str], slot: ir.IRValue, src_xmm: str) -> None:
        xreg = self._cur_xmm_regs.get(slot.slot_id)
        if xreg != src_xmm:
            out.append(f"    movsd {self._xmm_op(slot)}, {src_xmm}")

    def _assign_abi_locations(self, ir_types: Sequence[ir.IRType]) -> Tuple[List[Tuple[str, Any]], int]:
        """Map argument IRTypes to `(kind, reg_or_stack_idx)` and return stack slot count."""
        locs: List[Tuple[str, Any]] = []
        if not self._is_sysv:
            stk = 0
            for idx, tp in enumerate(ir_types):
                if idx < 4:
                    if tp == ir.IRType.FLOAT64:
                        locs.append(("xmm", _WIN64_XMM_ARGS[idx]))
                    else:
                        locs.append(("gpr", _WIN64_GPR_ARGS[idx]))
                else:
                    locs.append(("stack", idx - 4))
                    stk = max(stk, idx - 3)
            return locs, stk

        gpr_idx = 0
        xmm_idx = 0
        stk_idx = 0
        for tp in ir_types:
            if tp == ir.IRType.FLOAT64:
                if xmm_idx < len(_SYSV_XMM_ARGS):
                    locs.append(("xmm", _SYSV_XMM_ARGS[xmm_idx]))
                    xmm_idx += 1
                else:
                    locs.append(("stack", stk_idx))
                    stk_idx += 1
            else:
                if gpr_idx < len(_SYSV_GPR_ARGS):
                    locs.append(("gpr", _SYSV_GPR_ARGS[gpr_idx]))
                    gpr_idx += 1
                else:
                    locs.append(("stack", stk_idx))
                    stk_idx += 1
        return locs, stk_idx

    def _max_stack_call_slots(self, fn: ir.IRFunction) -> int:
        max_slots = 1  # Need >=1 slot for 5-arg Win64 calls (ImportModuleLevel / _pyfasm_build_class)
        for blk in fn.blocks.values():
            for inst in blk.instructions:
                if isinstance(inst, ir.CallNative):
                    _, stk = self._assign_abi_locations([a.ir_type for a in inst.args])
                    max_slots = max(max_slots, stk)
        return max_slots

    def _emit_abi_call_args(
        self,
        out: List[str],
        arg_specs: Sequence[Tuple[ir.IRValue, int]],
    ) -> None:
        """Pass arguments per active x86-64 ABI (Win64 or SysV64)."""
        locs, _ = self._assign_abi_locations([v.ir_type for v, _ in arg_specs])
        for (val, _offset), (kind, loc) in zip(arg_specs, locs):
            if kind != "stack":
                continue
            stack_disp = self._shadow + 8 * loc
            if val.ir_type == ir.IRType.FLOAT64:
                self._load_xmm(out, "xmm0", val)
                out.append(f"    movsd qword [rsp + {stack_disp}], xmm0")
            else:
                self._load_gpr(out, "rax", val)
                out.append(f"    mov qword [rsp + {stack_disp}], rax")

        for (val, _offset), (kind, loc) in zip(arg_specs, locs):
            if kind == "xmm":
                self._load_xmm(out, loc, val)
            elif kind == "gpr":
                self._load_gpr(out, loc, val)

    def _emit_assign_pyobj(self, out: List[str], slot: ir.IRValue, reg: str = "rax") -> None:
        """Store NEW_REF in `reg` into `slot` and decref previous ref unless statically zero."""
        off = self._slot_off(slot)
        if slot.slot_id in self._cur_skip_old_decref:
            out.append(f"    mov qword [rbp - {off}], {reg}")
            return
        out.append(f"    mov r10, qword [rbp - {off}]")
        out.append(f"    mov qword [rbp - {off}], {reg}")
        out.append(f"    mov {self._a(0)}, r10")
        out.append("    call _pyfasm_xdecref")

    def _emit_set_py_error(self, out: List[str], exc_sym: str, msg: str, err_target: str) -> None:
        msg_lbl = self._cstr(msg)
        a0, a1 = self._a(0), self._a(1)
        out.append(f"    mov {a0}, qword [pyapi_{exc_sym}]")
        out.append(f"    mov {a0}, qword [{a0}]")
        out.append(f"    lea {a1}, [{msg_lbl}]")
        out.append("    call qword [pyapi_PyErr_SetString]")
        out.append(f"    jmp {err_target}")

    def _emit_build_tuple_to_slot(
        self,
        out: List[str],
        items: Sequence[ir.IRValue],
        target_reg_slot: str,
        err_target: str,
    ) -> None:
        a0, a1, a2 = self._a(0), self._a(1), self._a(2)
        out.append(f"    mov {a0}, {len(items)}")
        out.append("    call qword [pyapi_PyTuple_New]")
        out.append("    test rax, rax")
        out.append(f"    jz {err_target}")
        out.append(f"    mov qword {target_reg_slot}, rax")
        for idx, item in enumerate(items):
            ioff = self._slot_off(item)
            out.append(f"    mov {a0}, qword [rbp - {ioff}]")
            out.append("    call qword [pyapi_Py_IncRef]")
            out.append(f"    mov {a0}, qword {target_reg_slot}")
            out.append(f"    mov {a1}, {idx}")
            out.append(f"    mov {a2}, qword [rbp - {ioff}]")
            out.append("    call qword [pyapi_PyTuple_SetItem]")

    @staticmethod
    def _analyze_function_cfg_and_weights(
        fn: ir.IRFunction,
    ) -> Tuple[set[str], Dict[int, int], Dict[int, int]]:
        """Return `(cycle_blocks, def_counts, slot_heat_weights)` over full CFG + unwind edges."""
        adj: Dict[str, List[str]] = {lbl: [] for lbl in fn.blocks}
        for lbl, blk in fn.blocks.items():
            if blk.unwind_target and blk.unwind_target in fn.blocks:
                adj[lbl].append(blk.unwind_target)
            if blk.instructions:
                term = blk.instructions[-1]
                if isinstance(term, ir.Jump) and term.target in fn.blocks:
                    adj[lbl].append(term.target)
                elif isinstance(term, ir.Branch):
                    if term.true_target in fn.blocks:
                        adj[lbl].append(term.true_target)
                    if term.false_target in fn.blocks:
                        adj[lbl].append(term.false_target)
                elif isinstance(term, ir.IterNext):
                    if term.body_target in fn.blocks:
                        adj[lbl].append(term.body_target)
                    if term.exit_target in fn.blocks:
                        adj[lbl].append(term.exit_target)

        # Compute exact cycle membership (every block reachable back to itself in >= 1 step)
        cycle_blocks: set[str] = set()
        for start in adj:
            seen: set[str] = set()
            stack = list(adj[start])
            while stack:
                cur = stack.pop()
                if cur == start:
                    cycle_blocks.add(start)
                    break
                if cur not in seen:
                    seen.add(cur)
                    stack.extend(adj.get(cur, ()))

        def_counts: Dict[int, int] = {}
        for p in _abi_params(fn):
            def_counts[p.slot_id] = def_counts.get(p.slot_id, 0) + 1

        heat: Dict[int, int] = {}
        from pyfasm import ir_opt as _ir_opt

        for lbl, blk in fn.blocks.items():
            w = 16 if lbl in cycle_blocks else 1
            for inst in blk.instructions:
                for d in _ir_opt._inst_extra_defs(inst):
                    def_counts[d.slot_id] = def_counts.get(d.slot_id, 0) + 1
                    heat[d.slot_id] = heat.get(d.slot_id, 0) + w
                for r in _ir_opt._inst_reads(inst):
                    heat[r.slot_id] = heat.get(r.slot_id, 0) + w
        return cycle_blocks, def_counts, heat

    @staticmethod
    def _is_pure_xmm_leaf(fn: ir.IRFunction) -> bool:
        """True if `fn` never makes a normally-returning ABI call (safe to pin xmm8..13 on SysV64)."""
        for blk in fn.blocks.values():
            for inst in blk.instructions:
                if not isinstance(
                    inst,
                    (
                        ir.ConstInt,
                        ir.ConstFloat,
                        ir.ConstBool,
                        ir.CopyVal,
                        ir.IntToFloat,
                        ir.BoolToInt,
                        ir.ScalarUnaryOp,
                        ir.ScalarCmp,
                        ir.Jump,
                        ir.Branch,
                        ir.Return,
                    ),
                ):
                    if isinstance(inst, ir.ScalarBinOp) and inst.op not in ("/", "//", "%"):
                        continue
                    return False
        return True

    def _emit_function(self, fn: ir.IRFunction) -> List[str]:
        out: List[str] = []
        fn_label = f"_pyfasm_fn_{fn.name}"
        err_label = f".{fn.name}_err"
        clean_label = f".{fn.name}_cleanup"
        pyobj_slots = [s for s in fn.slots if s.ir_type == ir.IRType.PYOBJ]
        abi_params = _abi_params(fn)
        mod_slot = _mod_slot_label(fn.module_name)

        cycle_blocks, def_counts, heat = self._analyze_function_cfg_and_weights(fn)

        # Pin hottest INT64/BOOL slots in shared callee-saved GPRs (`rbx, r12..r15`)
        gpr_pool = ("r12", "r13", "r14", "r15", "rbx")
        int_cands = sorted(
            (s for s in fn.slots if s.ir_type in (ir.IRType.INT64, ir.IRType.BOOL) and heat.get(s.slot_id, 0) > 0),
            key=lambda s: (heat.get(s.slot_id, 0), -s.slot_id),
            reverse=True,
        )
        gpr_regs: Dict[int, str] = {
            s.slot_id: reg for s, reg in zip(int_cands, gpr_pool)
        }

        # Pin hottest FLOAT64 slots in callee-saved XMMs (`xmm6..11` on Win64, `xmm8..13` on leaf SysV64)
        xmm_regs: Dict[int, str] = {}
        if (not self._is_sysv) or self._is_pure_xmm_leaf(fn):
            xmm_pool = ("xmm8", "xmm9", "xmm10", "xmm11", "xmm12", "xmm13") if self._is_sysv else ("xmm6", "xmm7", "xmm8", "xmm9", "xmm10", "xmm11")
            flt_cands = sorted(
                (s for s in fn.slots if s.ir_type == ir.IRType.FLOAT64 and heat.get(s.slot_id, 0) > 0),
                key=lambda s: (heat.get(s.slot_id, 0), -s.slot_id),
                reverse=True,
            )
            xmm_regs = {s.slot_id: xreg for s, xreg in zip(flt_cands, xmm_pool)}

        # Compute single-def non-cycle PYOBJ slots whose old value at write is statically guaranteed 0
        from pyfasm import ir_opt as _ir_opt

        param_ids = {p.slot_id for p in abi_params}
        skip_old_decref: set[int] = set()
        const_scalars: Dict[int, Tuple[str, Any]] = {}
        for lbl, blk in fn.blocks.items():
            for inst in blk.instructions:
                dst = _ir_opt._inst_dst(inst)
                if dst is not None and def_counts.get(dst.slot_id, 0) == 1:
                    if isinstance(inst, ir.ConstInt):
                        const_scalars[dst.slot_id] = ("int", int(inst.value))
                    elif isinstance(inst, ir.ConstFloat):
                        const_scalars[dst.slot_id] = ("float", float(inst.value))
                    elif isinstance(inst, ir.ConstBool):
                        const_scalars[dst.slot_id] = ("bool", bool(inst.value))
                if (
                    lbl not in cycle_blocks
                    and dst is not None
                    and dst.ir_type == ir.IRType.PYOBJ
                    and dst.slot_id not in param_ids
                    and def_counts.get(dst.slot_id, 0) == 1
                ):
                    skip_old_decref.add(dst.slot_id)
        self._cur_const_scalars = const_scalars

        # Pack remaining stack-resident slots densely starting at [rbp - 40],
        # coalescing non-overlapping single-block unboxed temporaries cleanly.
        scalar_rep = _ir_opt.compute_scalar_stack_groups(fn, set(gpr_regs) | set(xmm_regs))
        group_offs: Dict[int, int] = {}
        slot_offsets: Dict[int, int] = {}
        next_off = 40
        for s in fn.slots:
            if s.slot_id in gpr_regs or s.slot_id in xmm_regs:
                continue
            rep = scalar_rep.get(s.slot_id, s.slot_id)
            if rep in group_offs:
                slot_offsets[s.slot_id] = group_offs[rep]
            else:
                slot_offsets[s.slot_id] = next_off
                group_offs[rep] = next_off
                next_off += 8

        saved_gprs = sorted(set(gpr_regs.values()))
        saved_xmms = sorted(set(xmm_regs.values()))
        gpr_save_offs: List[Tuple[str, int]] = []
        for reg in saved_gprs:
            gpr_save_offs.append((reg, next_off))
            next_off += 8
        xmm_save_offs: List[Tuple[str, int]] = []
        for xreg in saved_xmms:
            xmm_save_offs.append((xreg, next_off))
            next_off += 8

        max_vec_args = max(
            (
                len(inst.args)
                for blk in fn.blocks.values()
                for inst in blk.instructions
                if isinstance(inst, ir.CallPy) and not inst.star_args and not inst.kw_parts and not inst.kwargs
            ),
            default=0,
        )
        vec_base = 0
        if max_vec_args > 0:
            vec_base = next_off + (max_vec_args - 1) * 8
            next_off += max_vec_args * 8

        tb_off = 0
        fn_src_file = next(
            (
                inst.span.file_path
                for blk in fn.blocks.values()
                for inst in blk.instructions
                if inst.span is not None and inst.span.file_path and inst.span.file_path != "<source>"
            ),
            "",
        )
        if not fn_src_file:
            fn_src_file = f"{fn.module_name}.py"
        if self._emit_tb_hooks:
            tb_off = next_off
            next_off += 8
            self._cur_fn_cstr = self._cstr(fn.py_name)
            self._cur_file_cstr = self._cstr(fn_src_file)
        else:
            self._cur_fn_cstr = ""
            self._cur_file_cstr = ""

        self._cur_gpr_regs = gpr_regs
        self._cur_xmm_regs = xmm_regs
        self._cur_slot_offsets = slot_offsets
        self._cur_skip_old_decref = skip_old_decref
        self._cur_vec_base = vec_base
        self._cur_tb_off = tb_off
        self._cur_last_lineno = 0
        self._cur_line_points = []

        max_stack_slots = self._max_stack_call_slots(fn)
        slots_bytes = next_off - 8
        call_area_bytes = self._shadow + max_stack_slots * 8
        frame_size = ((slots_bytes + call_area_bytes + 15) // 16) * 16

        out.append(
            f"; --- Compiled Function {fn.name} ({len(abi_params)} ABI params -> {fn.return_type.value}, "
            f"regs={len(gpr_regs)}g+{len(xmm_regs)}x) ---"
        )
        out.append(f"{fn_label}:")
        out.append("    push rbp")
        out.append("    mov rbp, rsp")
        emit_stack_probe_sub(out, frame_size, f".sp_lp_{self._next_uid()}", is_win64=bool(self._shadow))

        for reg, soff in gpr_save_offs:
            out.append(f"    mov qword [rbp - {soff}], {reg}")
        for xreg, soff in xmm_save_offs:
            out.append(f"    movsd qword [rbp - {soff}], {xreg}")
        if tb_off > 0:
            out.append(f"    mov qword [rbp - {tb_off}], 0")

        if pyobj_slots:
            out.append("    xor eax, eax")
            for slot in pyobj_slots:
                out.append(f"    mov qword [rbp - {self._slot_off(slot)}], rax")

        # Spill ALL incoming parameters from ABI registers/stack FIRST
        # before any C-API IncRef call clobbers volatile arg registers.
        in_locs, _ = self._assign_abi_locations([p.ir_type for p in abi_params])
        for param, (kind, loc) in zip(abi_params, in_locs):
            if kind == "xmm":
                self._store_xmm(out, param, loc)
            elif kind == "gpr":
                self._store_gpr(out, param, loc)
            else:
                in_disp = self._in_stack_base + 8 * loc
                if param.ir_type == ir.IRType.FLOAT64:
                    out.append(f"    movsd xmm0, qword [rbp + {in_disp}]")
                    self._store_xmm(out, param, "xmm0")
                else:
                    out.append(f"    mov rax, qword [rbp + {in_disp}]")
                    self._store_gpr(out, param, "rax")
        a0 = self._a(0)
        for param in abi_params:
            if param.ir_type == ir.IRType.PYOBJ:
                off = self._slot_off(param)
                out.append(f"    mov {a0}, qword [rbp - {off}]")
                out.append("    call _pyfasm_xincref")

        def blk_lbl(label: str) -> str:
            return f".{fn.name}_blk_{label}"

        for label, blk in fn.blocks.items():
            out.append(f"{blk_lbl(label)}:")
            self._cur_last_lineno = 0
            blk_err_target = blk_lbl(blk.unwind_target) if blk.unwind_target else err_label
            for inst in blk.instructions:
                self._emit_inst(out, fn, inst, blk_lbl, blk_err_target, clean_label, mod_slot)

        out.append(f"{err_label}:")
        if tb_off > 0:
            skip_tb = f".{fn.name}_skip_tb"
            out.append("    cmp qword [pyapi_opt__PyTraceback_Add], 0")
            out.append(f"    jz {skip_tb}")
            out.append(f"    mov eax, dword [rbp - {tb_off}]")
            out.append("    test eax, eax")
            out.append(f"    jz {skip_tb}")
            out.append(f"    mov {self._a32(2)}, eax")
            out.append(f"    lea {a0}, [{self._cur_fn_cstr}]")
            out.append(f"    lea {self._a(1)}, [{self._cur_file_cstr}]")
            out.append("    call qword [pyapi_opt__PyTraceback_Add]")
            out.append(f"{skip_tb}:")
        for slot in pyobj_slots:
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(slot)}]")
            out.append("    call _pyfasm_xdecref")
        for xreg, soff in reversed(xmm_save_offs):
            out.append(f"    movsd {xreg}, qword [rbp - {soff}]")
        for reg, soff in reversed(gpr_save_offs):
            out.append(f"    mov {reg}, qword [rbp - {soff}]")
        out.append("    xor eax, eax")
        out.append("    mov edx, 1")
        out.append("    leave")
        out.append("    ret")

        out.append(f"{clean_label}:")
        for slot in pyobj_slots:
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(slot)}]")
            out.append("    call _pyfasm_xdecref")
        if fn.return_type == ir.IRType.FLOAT64:
            out.append("    movsd xmm0, qword [rbp - 8]")
        elif fn.return_type != ir.IRType.VOID:
            out.append("    mov rax, qword [rbp - 8]")
        else:
            out.append("    xor eax, eax")
        for xreg, soff in reversed(xmm_save_offs):
            out.append(f"    movsd {xreg}, qword [rbp - {soff}]")
        for reg, soff in reversed(gpr_save_offs):
            out.append(f"    mov {reg}, qword [rbp - {soff}]")
        out.append("    xor edx, edx")
        out.append("    leave")
        out.append("    ret")

        end_lbl = f"_pyfasm_fn_end_{fn.name}"
        out.append(f"{end_lbl}:")
        if fn.export_to_python:
            out.append(f"_pyfasm_pywrap_{fn.name}:")
            out.append(f"    lea r10, [_pyfasm_fdesc_{fn.name}]")
            out.append("    jmp _pyfasm_bind_call")

        self._func_debug_records.append(
            {
                "ir_name": fn.name,
                "py_name": fn.py_name,
                "module_name": fn.module_name,
                "source_file": fn_src_file,
                "start_label": fn_label,
                "end_label": end_lbl,
                "line_points": list(self._cur_line_points),
            }
        )
        self._cur_gpr_regs = {}
        self._cur_xmm_regs = {}
        self._cur_slot_offsets = {}
        self._cur_skip_old_decref = set()
        self._cur_vec_base = 0
        self._cur_tb_off = 0
        self._cur_fn_cstr = ""
        self._cur_file_cstr = ""
        self._cur_last_lineno = 0
        self._cur_line_points = []
        return out

    def _emit_inst(
        self,
        out: List[str],
        fn: ir.IRFunction,
        inst: ir.IRInst,
        blk_lbl,
        err_target: str,
        clean_label: str,
        mod_slot: str,
    ) -> None:
        a0, a1, a2 = self._a(0), self._a(1), self._a(2)
        a0_32, a1_32, a2_32 = self._a32(0), self._a32(1), self._a32(2)

        if inst.span is not None and inst.span.lineno > 0:
            ln = inst.span.lineno
            is_fast_nonfail = isinstance(
                inst,
                (
                    ir.ConstInt,
                    ir.ConstFloat,
                    ir.ConstBool,
                    ir.CopyVal,
                    ir.IntToFloat,
                    ir.BoolToInt,
                    ir.ScalarCmp,
                    ir.ScalarUnaryOp,
                    ir.Jump,
                    ir.Branch,
                ),
            ) or (isinstance(inst, ir.ScalarBinOp) and inst.op not in ("/", "//", "%"))
            if ln != self._cur_last_lineno:
                self._cur_last_lineno = ln
                src_f = inst.span.file_path or f"{fn.module_name}.py"
                if self._emit_debug_lines:
                    local_dl = f"._dl_{self._next_uid()}"
                    full_dl = f"_pyfasm_fn_{fn.name}{local_dl}"
                    out.append(f"{local_dl}: ; line {ln}")
                    self._cur_line_points.append((full_dl, ln, src_f))
                else:
                    self._cur_line_points.append(("", ln, src_f))
                    if not is_fast_nonfail:
                        out.append(f"    ; line {ln}")
            if self._cur_tb_off > 0 and not is_fast_nonfail:
                out.append(f"    mov dword [rbp - {self._cur_tb_off}], {ln}")

        if isinstance(inst, ir.ConstInt):
            reg = self._gpr_reg(inst.dst)
            if reg is not None:
                if inst.value == 0:
                    out.append(f"    xor {self._reg32(reg)}, {self._reg32(reg)}")
                elif 0 < inst.value <= 0xFFFFFFFF:
                    out.append(f"    mov {self._reg32(reg)}, {inst.value}")
                else:
                    out.append(f"    mov {reg}, {inst.value}")
                return
            off = self._slot_off(inst.dst)
            if -2147483648 <= inst.value <= 2147483647:
                out.append(f"    mov qword [rbp - {off}], {inst.value}")
            else:
                out.append(f"    mov rax, {inst.value}")
                out.append(f"    mov qword [rbp - {off}], rax")
            return

        if isinstance(inst, ir.ConstFloat):
            lbl = self._f64(inst.value)
            xreg = self._xmm_reg(inst.dst)
            if xreg is not None:
                out.append(f"    movsd {xreg}, qword [{lbl}]")
            else:
                out.append(f"    movsd xmm0, qword [{lbl}]")
                out.append(f"    movsd qword [rbp - {self._slot_off(inst.dst)}], xmm0")
            return

        if isinstance(inst, ir.ConstBool):
            reg = self._gpr_reg(inst.dst)
            if reg is not None:
                if inst.value:
                    out.append(f"    mov {self._reg32(reg)}, 1")
                else:
                    out.append(f"    xor {self._reg32(reg)}, {self._reg32(reg)}")
            else:
                out.append(f"    mov qword [rbp - {self._slot_off(inst.dst)}], {1 if inst.value else 0}")
            return

        if isinstance(inst, ir.ConstNone):
            out.append(f"    mov {a0}, qword [pyapi__Py_NoneStruct]")
            out.append("    call qword [pyapi_Py_IncRef]")
            out.append("    mov rax, qword [pyapi__Py_NoneStruct]")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.ConstStr):
            lbl = self._cstr(inst.value)
            if self._use_const_obj_cache:
                cache_slot = self._pystr_obj_slot(lbl)
                out.append(f"    mov {a0}, qword [{cache_slot}]")
                out.append("    call qword [pyapi_Py_IncRef]")
                out.append(f"    mov rax, qword [{cache_slot}]")
                self._emit_assign_pyobj(out, inst.dst, "rax")
            else:
                out.append(f"    lea {a0}, [{lbl}]")
                out.append("    call qword [pyapi_PyUnicode_FromString]")
                out.append("    test rax, rax")
                out.append(f"    jz {err_target}")
                self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.ConstBytes):
            lbl = self._bytes_lit(inst.value)
            if self._use_const_obj_cache:
                cache_slot = self._pybytes_obj_slot(lbl, len(inst.value))
                out.append(f"    mov {a0}, qword [{cache_slot}]")
                out.append("    call qword [pyapi_Py_IncRef]")
                out.append(f"    mov rax, qword [{cache_slot}]")
                self._emit_assign_pyobj(out, inst.dst, "rax")
            else:
                out.append(f"    lea {a0}, [{lbl}]")
                out.append(f"    mov {a1}, {len(inst.value)}")
                out.append("    call qword [pyapi_PyBytes_FromStringAndSize]")
                out.append("    test rax, rax")
                out.append(f"    jz {err_target}")
                self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.CopyVal):
            if inst.src.slot_id == inst.dst.slot_id:
                return
            if inst.dst.ir_type == ir.IRType.PYOBJ:
                src_off = self._slot_off(inst.src)
                out.append(f"    mov {a0}, qword [rbp - {src_off}]")
                out.append("    call _pyfasm_xincref")
                out.append(f"    mov rax, qword [rbp - {src_off}]")
                self._emit_assign_pyobj(out, inst.dst, "rax")
            elif inst.dst.ir_type == ir.IRType.FLOAT64:
                dx = self._xmm_reg(inst.dst)
                sx = self._xmm_reg(inst.src)
                if dx is not None and dx == sx:
                    return
                if dx is not None:
                    out.append(f"    movsd {dx}, {self._xmm_op(inst.src)}")
                elif sx is not None:
                    out.append(f"    movsd qword [rbp - {self._slot_off(inst.dst)}], {sx}")
                else:
                    out.append(f"    movsd xmm0, qword [rbp - {self._slot_off(inst.src)}]")
                    out.append(f"    movsd qword [rbp - {self._slot_off(inst.dst)}], xmm0")
            else:
                dr = self._gpr_reg(inst.dst)
                sr = self._gpr_reg(inst.src)
                if dr is not None and dr == sr:
                    return
                if dr is not None:
                    out.append(f"    mov {dr}, {self._gpr_op(inst.src)}")
                elif sr is not None:
                    out.append(f"    mov qword [rbp - {self._slot_off(inst.dst)}], {sr}")
                else:
                    out.append(f"    mov rax, qword [rbp - {self._slot_off(inst.src)}]")
                    out.append(f"    mov qword [rbp - {self._slot_off(inst.dst)}], rax")
            return

        if isinstance(inst, ir.Box):
            if self._use_const_obj_cache and inst.src.slot_id in self._cur_const_scalars:
                ckind, cval = self._cur_const_scalars[inst.src.slot_id]
                if ckind == "int":
                    c_slot = self._pyint_obj_slot(cval)
                elif ckind == "bool":
                    c_slot = self._pybool_obj_slot(cval)
                else:
                    _, c_slot = self._pyfloat_obj_slot(cval)
                out.append(f"    mov {a0}, qword [{c_slot}]")
                out.append("    call qword [pyapi_Py_IncRef]")
                out.append(f"    mov rax, qword [{c_slot}]")
                self._emit_assign_pyobj(out, inst.dst, "rax")
                return
            if inst.src.ir_type == ir.IRType.INT64:
                self._load_gpr(out, a0, inst.src)
                out.append("    call qword [pyapi_PyLong_FromLongLong]")
            elif inst.src.ir_type == ir.IRType.FLOAT64:
                self._load_xmm(out, "xmm0", inst.src)
                out.append("    call qword [pyapi_PyFloat_FromDouble]")
            else:
                out.append(f"    mov {a0_32}, {self._gpr_op32(inst.src)}")
                out.append("    call qword [pyapi_PyBool_FromLong]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.Unbox):
            src_off = self._slot_off(inst.src)
            out.append(f"    mov {a0}, qword [rbp - {src_off}]")
            if inst.dst.ir_type == ir.IRType.INT64:
                out.append("    call qword [pyapi_PyLong_AsLongLong]")
                self._store_gpr(out, inst.dst, "rax")
                out.append("    cmp rax, -1")
                skip = f".ub_{self._next_uid()}"
                out.append(f"    jne {skip}")
                out.append("    call qword [pyapi_PyErr_Occurred]")
                out.append("    test rax, rax")
                out.append(f"    jnz {err_target}")
                out.append(f"{skip}:")
            elif inst.dst.ir_type == ir.IRType.FLOAT64:
                out.append("    call qword [pyapi_PyFloat_AsDouble]")
                self._store_xmm(out, inst.dst, "xmm0")
                out.append("    call qword [pyapi_PyErr_Occurred]")
                out.append("    test rax, rax")
                out.append(f"    jnz {err_target}")
            else:
                out.append("    call qword [pyapi_PyObject_IsTrue]")
                out.append("    test eax, eax")
                out.append(f"    js {err_target}")
                out.append("    movzx eax, al")
                self._store_gpr(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.IntToFloat):
            dx = self._xmm_reg(inst.dst)
            tgt_xmm = dx if dx is not None else "xmm0"
            out.append(f"    cvtsi2sd {tgt_xmm}, {self._gpr_op(inst.src)}")
            if dx is None:
                out.append(f"    movsd qword [rbp - {self._slot_off(inst.dst)}], xmm0")
            return

        if isinstance(inst, ir.BoolToInt):
            dr = self._gpr_reg(inst.dst)
            sr = self._gpr_reg(inst.src)
            if dr is not None and dr == sr:
                return
            if dr is not None:
                out.append(f"    mov {dr}, {self._gpr_op(inst.src)}")
            elif sr is not None:
                out.append(f"    mov qword [rbp - {self._slot_off(inst.dst)}], {sr}")
            else:
                out.append(f"    mov rax, qword [rbp - {self._slot_off(inst.src)}]")
                out.append(f"    mov qword [rbp - {self._slot_off(inst.dst)}], rax")
            return

        if isinstance(inst, ir.ScalarBinOp):
            self._emit_scalar_binop(out, inst, err_target)
            return

        if isinstance(inst, ir.ScalarUnaryOp):
            if inst.dst.ir_type == ir.IRType.BOOL and inst.op == "not":
                self._load_gpr(out, "rax", inst.operand)
                out.append("    xor eax, 1")
                out.append("    and eax, 1")
                self._store_gpr(out, inst.dst, "rax")
            elif inst.dst.ir_type == ir.IRType.FLOAT64:
                self._load_xmm(out, "xmm0", inst.operand)
                if inst.op == "-":
                    out.append("    mov rax, 0x8000000000000000")
                    out.append("    movq xmm1, rax")
                    out.append("    xorpd xmm0, xmm1")
                self._store_xmm(out, inst.dst, "xmm0")
            else:
                self._load_gpr(out, "rax", inst.operand)
                if inst.op == "-":
                    out.append("    neg rax")
                elif inst.op == "~":
                    out.append("    not rax")
                self._store_gpr(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.ScalarCmp):
            self._emit_scalar_cmp(out, inst)
            return

        if isinstance(inst, ir.ImportModule):
            self._emit_import_module(out, inst, err_target, mod_slot)
            return

        if isinstance(inst, ir.ImportStar):
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.mod_obj)}]")
            if inst.target_ns is not None:
                out.append(f"    mov {a1}, qword [rbp - {self._slot_off(inst.target_ns)}]")
                out.append(f"    xor {a2_32}, {a2_32}")
            else:
                out.append(f"    mov {a1}, qword [{mod_slot}]")
                out.append(f"    mov {a2_32}, 1")
            out.append("    call _pyfasm_import_star")
            out.append("    test eax, eax")
            out.append(f"    js {err_target}")
            return

        if isinstance(inst, ir.GetModuleObj):
            out.append(f"    mov {a0}, qword [{mod_slot}]")
            out.append("    call _pyfasm_xincref")
            out.append(f"    mov rax, qword [{mod_slot}]")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.GetGlobal):
            lbl = self._cstr(inst.name)
            if self._use_const_obj_cache:
                key_slot = self._pystr_obj_slot(lbl)
                out.append(f"    mov {a0}, qword [{mod_slot}]")
                out.append(f"    mov {a1}, qword [{key_slot}]")
                out.append(f"    lea {a2}, [{lbl}]")
                out.append("    call _pyfasm_get_global_cached")
            else:
                out.append(f"    mov {a0}, qword [{mod_slot}]")
                out.append(f"    lea {a1}, [{lbl}]")
                out.append("    call _pyfasm_get_global_in")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.GetAttr):
            lbl = self._cstr(inst.attr)
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.obj)}]")
            if getattr(inst, "allow_submodule_fallback", False):
                out.append(f"    lea {a1}, [{lbl}]")
                out.append("    call _pyfasm_import_from")
            elif self._use_const_obj_cache:
                attr_slot = self._pystr_obj_slot(lbl)
                out.append(f"    mov {a1}, qword [{attr_slot}]")
                out.append("    call qword [pyapi_PyObject_GetAttr]")
            else:
                out.append(f"    lea {a1}, [{lbl}]")
                out.append("    call qword [pyapi_PyObject_GetAttrString]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.SetAttr):
            lbl = self._cstr(inst.attr)
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.obj)}]")
            out.append(f"    lea {a1}, [{lbl}]")
            out.append(f"    mov {a2}, qword [rbp - {self._slot_off(inst.value)}]")
            out.append("    call qword [pyapi_PyObject_SetAttrString]")
            out.append("    test eax, eax")
            out.append(f"    js {err_target}")
            return

        if isinstance(inst, ir.DelAttr):
            lbl = self._cstr(inst.attr)
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.obj)}]")
            out.append(f"    lea {a1}, [{lbl}]")
            out.append(f"    xor {a2_32}, {a2_32}")  # NULL deletes attribute cleanly across 3.8..3.16
            out.append("    call qword [pyapi_PyObject_SetAttrString]")
            out.append("    test eax, eax")
            out.append(f"    js {err_target}")
            return

        if isinstance(inst, ir.GetItem):
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.obj)}]")
            out.append(f"    mov {a1}, qword [rbp - {self._slot_off(inst.key)}]")
            out.append("    call qword [pyapi_PyObject_GetItem]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.SetItem):
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.obj)}]")
            out.append(f"    mov {a1}, qword [rbp - {self._slot_off(inst.key)}]")
            out.append(f"    mov {a2}, qword [rbp - {self._slot_off(inst.value)}]")
            out.append("    call qword [pyapi_PyObject_SetItem]")
            out.append("    test eax, eax")
            out.append(f"    js {err_target}")
            return

        if isinstance(inst, ir.DelItem):
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.obj)}]")
            out.append(f"    mov {a1}, qword [rbp - {self._slot_off(inst.key)}]")
            out.append("    call qword [pyapi_PyObject_DelItem]")
            out.append("    test eax, eax")
            out.append(f"    js {err_target}")
            return

        if isinstance(inst, (ir.MakeTuple, ir.MakeList)):
            is_tuple = isinstance(inst, ir.MakeTuple)
            new_api = "pyapi_PyTuple_New" if is_tuple else "pyapi_PyList_New"
            set_api = "pyapi_PyTuple_SetItem" if is_tuple else "pyapi_PyList_SetItem"
            out.append(f"    mov {a0}, {len(inst.items)}")
            out.append(f"    call qword [{new_api}]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            dst_off = self._slot_off(inst.dst)
            for idx, item in enumerate(inst.items):
                item_off = self._slot_off(item)
                out.append(f"    mov {a0}, qword [rbp - {item_off}]")
                out.append("    call qword [pyapi_Py_IncRef]")
                out.append(f"    mov {a0}, qword [rbp - {dst_off}]")
                out.append(f"    mov {a1}, {idx}")
                out.append(f"    mov {a2}, qword [rbp - {item_off}]")
                out.append(f"    call qword [{set_api}]")
            return

        if isinstance(inst, ir.MakeSet):
            out.append(f"    xor {a0_32}, {a0_32}")
            out.append("    call qword [pyapi_PySet_New]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            dst_off = self._slot_off(inst.dst)
            for item in inst.items:
                out.append(f"    mov {a0}, qword [rbp - {dst_off}]")
                out.append(f"    mov {a1}, qword [rbp - {self._slot_off(item)}]")
                out.append("    call qword [pyapi_PySet_Add]")
                out.append("    test eax, eax")
                out.append(f"    js {err_target}")
            return

        if isinstance(inst, ir.MakeDict):
            out.append("    call qword [pyapi_PyDict_New]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            dst_off = self._slot_off(inst.dst)
            for k, v in inst.pairs:
                if k is None:
                    out.append(f"    mov {a0}, qword [rbp - {dst_off}]")
                    out.append(f"    mov {a1}, qword [rbp - {self._slot_off(v)}]")
                    out.append(f"    mov {a2_32}, 1")
                    out.append("    call qword [pyapi_PyDict_Merge]")
                else:
                    out.append(f"    mov {a0}, qword [rbp - {dst_off}]")
                    out.append(f"    mov {a1}, qword [rbp - {self._slot_off(k)}]")
                    out.append(f"    mov {a2}, qword [rbp - {self._slot_off(v)}]")
                    out.append("    call qword [pyapi_PyDict_SetItem]")
                out.append("    test eax, eax")
                out.append(f"    js {err_target}")
            return

        if isinstance(inst, ir.MakeFuncRef):
            self._emit_make_func_ref(out, inst, err_target, fn.module_name)
            return

        if isinstance(inst, ir.GetClosureCell):
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.env)}]")
            out.append(f"    mov {a1}, {inst.cell_index}")
            out.append("    call qword [pyapi_PyTuple_GetItem]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            out.append("    mov qword [rbp - 16], rax")
            out.append(f"    mov {a0}, rax")
            out.append("    call qword [pyapi_Py_IncRef]")
            out.append("    mov rax, qword [rbp - 16]")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.MakeInstanceMethod):
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.func)}]")
            out.append("    call _pyfasm_ensure_method")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.BuildClass):
            self._emit_build_class(out, inst, err_target, mod_slot)
            return

        if isinstance(inst, ir.MakeGenerator):
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.step_func)}]")
            out.append(f"    mov {a1}, qword [rbp - {self._slot_off(inst.state)}]")
            out.append(f"    mov {a2_32}, {1 if inst.is_coroutine else 0}")
            out.append("    call _pyfasm_make_generator")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.CallPy):
            self._emit_call_py(out, inst, err_target)
            return

        if isinstance(inst, ir.PyBinOp):
            api = _PY_BINOP_APIS[inst.op]
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.lhs)}]")
            out.append(f"    mov {a1}, qword [rbp - {self._slot_off(inst.rhs)}]")
            if inst.op == "**":
                out.append(f"    mov {a2}, qword [pyapi__Py_NoneStruct]")
            out.append(f"    call qword [pyapi_{api}]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.PyUnaryOp):
            api = _PY_UNARY_APIS[inst.op]
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.operand)}]")
            out.append(f"    call qword [pyapi_{api}]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.PyCompare):
            op_id = _CMP_OP_IDS[inst.op]
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.lhs)}]")
            out.append(f"    mov {a1}, qword [rbp - {self._slot_off(inst.rhs)}]")
            out.append(f"    mov {a2_32}, {op_id}")
            out.append("    call qword [pyapi_PyObject_RichCompare]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            out.append("    mov qword [rbp - 16], rax")
            out.append(f"    mov {a0}, rax")
            out.append("    call qword [pyapi_PyObject_IsTrue]")
            out.append("    mov dword [rbp - 24], eax")
            out.append(f"    mov {a0}, qword [rbp - 16]")
            out.append("    call _pyfasm_xdecref")
            out.append("    mov eax, dword [rbp - 24]")
            out.append("    test eax, eax")
            out.append(f"    js {err_target}")
            out.append("    movzx eax, al")
            self._store_gpr(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.PyContains):
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.container)}]")
            out.append(f"    mov {a1}, qword [rbp - {self._slot_off(inst.item)}]")
            out.append("    call qword [pyapi_PySequence_Contains]")
            out.append("    test eax, eax")
            out.append(f"    js {err_target}")
            if inst.negate:
                out.append("    xor eax, 1")
            out.append("    movzx eax, al")
            self._store_gpr(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.PyIs):
            out.append(f"    mov rax, qword [rbp - {self._slot_off(inst.lhs)}]")
            out.append(f"    cmp rax, qword [rbp - {self._slot_off(inst.rhs)}]")
            out.append("    setne al" if inst.negate else "    sete al")
            out.append("    movzx eax, al")
            self._store_gpr(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.GetIter):
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.iterable)}]")
            out.append("    call qword [pyapi_PyObject_GetIter]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.FetchException):
            # Scratch [rbp - 16]=t, [rbp - 24]=v, [rbp - 32]=tb
            out.append("    xor eax, eax")
            out.append("    mov qword [rbp - 16], rax")
            out.append("    mov qword [rbp - 24], rax")
            out.append("    mov qword [rbp - 32], rax")
            out.append(f"    lea {a0}, [rbp - 16]")
            out.append(f"    lea {a1}, [rbp - 24]")
            out.append(f"    lea {a2}, [rbp - 32]")
            out.append("    call qword [pyapi_PyErr_Fetch]")
            if self._cur_tb_off > 0:
                skip_local_tb = f".fe_hastb_{self._next_uid()}"
                out.append("    cmp qword [pyapi_opt__PyTraceback_Add], 0")
                out.append(f"    jz {skip_local_tb}")
                out.append(f"    cmp dword [rbp - {self._cur_tb_off}], 0")
                out.append(f"    jz {skip_local_tb}")
                out.append(f"    mov {a0}, qword [rbp - 16]")
                out.append(f"    mov {a1}, qword [rbp - 24]")
                out.append(f"    mov {a2}, qword [rbp - 32]")
                out.append("    call qword [pyapi_PyErr_Restore]")
                out.append(f"    lea {a0}, [{self._cur_fn_cstr}]")
                out.append(f"    lea {a1}, [{self._cur_file_cstr}]")
                out.append(f"    mov {a2_32}, dword [rbp - {self._cur_tb_off}]")
                out.append("    call qword [pyapi_opt__PyTraceback_Add]")
                out.append("    xor eax, eax")
                out.append("    mov qword [rbp - 16], rax")
                out.append("    mov qword [rbp - 24], rax")
                out.append("    mov qword [rbp - 32], rax")
                out.append(f"    lea {a0}, [rbp - 16]")
                out.append(f"    lea {a1}, [rbp - 24]")
                out.append(f"    lea {a2}, [rbp - 32]")
                out.append("    call qword [pyapi_PyErr_Fetch]")
                out.append(f"{skip_local_tb}:")
            out.append(f"    lea {a0}, [rbp - 16]")
            out.append(f"    lea {a1}, [rbp - 24]")
            out.append(f"    lea {a2}, [rbp - 32]")
            out.append("    call qword [pyapi_PyErr_NormalizeException]")
            skip_set_tb = f".fe_nosettb_{self._next_uid()}"
            out.append("    cmp qword [pyapi_PyException_SetTraceback], 0")
            out.append(f"    jz {skip_set_tb}")
            out.append("    cmp qword [rbp - 24], 0")
            out.append(f"    jz {skip_set_tb}")
            out.append("    cmp qword [rbp - 32], 0")
            out.append(f"    jz {skip_set_tb}")
            out.append(f"    mov {a0}, qword [rbp - 24]")
            out.append(f"    mov {a1}, qword [rbp - 32]")
            out.append("    call qword [pyapi_PyException_SetTraceback]")
            out.append(f"{skip_set_tb}:")
            skip_exc_info = f".fe_noei_{self._next_uid()}"
            out.append("    cmp qword [pyapi_PyErr_SetExcInfo], 0")
            out.append(f"    jz {skip_exc_info}")
            for off_ref in (16, 24, 32):
                out.append(f"    mov {a0}, qword [rbp - {off_ref}]")
                out.append("    call _pyfasm_xincref")
            out.append(f"    mov {a0}, qword [rbp - 16]")
            out.append(f"    mov {a1}, qword [rbp - 24]")
            out.append(f"    mov {a2}, qword [rbp - 32]")
            out.append("    call qword [pyapi_PyErr_SetExcInfo]")
            out.append(f"{skip_exc_info}:")
            for scratch_off, dst_slot in (
                (16, inst.exc_type),
                (24, inst.exc_val),
                (32, inst.exc_tb),
            ):
                skip = f".fe_nonnull_{self._next_uid()}"
                out.append(f"    mov rax, qword [rbp - {scratch_off}]")
                out.append("    test rax, rax")
                out.append(f"    jnz {skip}")
                out.append(f"    mov {a0}, qword [pyapi__Py_NoneStruct]")
                out.append("    call qword [pyapi_Py_IncRef]")
                out.append("    mov rax, qword [pyapi__Py_NoneStruct]")
                out.append(f"{skip}:")
                self._emit_assign_pyobj(out, dst_slot, "rax")
            return

        if isinstance(inst, ir.RestoreException):
            # PyErr_Restore steals refs; IncRef slots we keep, pass NULL if tb is Py_None.
            t_off = self._slot_off(inst.exc_type)
            v_off = self._slot_off(inst.exc_val)
            tb_off = self._slot_off(inst.exc_tb)
            out.append(f"    mov {a0}, qword [rbp - {t_off}]")
            out.append("    call _pyfasm_xincref")
            out.append(f"    mov {a0}, qword [rbp - {v_off}]")
            out.append("    call _pyfasm_xincref")
            tb_skip = f".re_tb_null_{self._next_uid()}"
            tb_done = f".re_tb_done_{self._next_uid()}"
            out.append(f"    mov rax, qword [rbp - {tb_off}]")
            out.append("    test rax, rax")
            out.append(f"    jz {tb_skip}")
            out.append("    cmp rax, qword [pyapi__Py_NoneStruct]")
            out.append(f"    je {tb_skip}")
            out.append(f"    mov {a0}, rax")
            out.append("    call qword [pyapi_Py_IncRef]")
            out.append(f"    mov {a2}, qword [rbp - {tb_off}]")
            out.append(f"    jmp {tb_done}")
            out.append(f"{tb_skip}:")
            out.append(f"    xor {a2_32}, {a2_32}")
            out.append(f"{tb_done}:")
            out.append(f"    mov {a0}, qword [rbp - {t_off}]")
            out.append(f"    mov {a1}, qword [rbp - {v_off}]")
            out.append("    call qword [pyapi_PyErr_Restore]")
            return

        if isinstance(inst, ir.MatchException):
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.exc_type)}]")
            out.append(f"    mov {a1}, qword [rbp - {self._slot_off(inst.handler_type)}]")
            out.append("    call qword [pyapi_PyErr_GivenExceptionMatches]")
            out.append("    test eax, eax")
            out.append("    setnz al")
            out.append("    movzx eax, al")
            self._store_gpr(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.ClearException):
            out.append("    call qword [pyapi_PyErr_Clear]")
            return

        if isinstance(inst, ir.CallNative):
            arg_specs = [(a, self._slot_off(a)) for a in inst.args]
            self._emit_abi_call_args(out, arg_specs)
            out.append(f"    call _pyfasm_fn_{inst.func_name}")
            out.append("    test rdx, rdx")
            out.append(f"    jnz {err_target}")
            if inst.dst is not None:
                if inst.dst.ir_type == ir.IRType.PYOBJ:
                    self._emit_assign_pyobj(out, inst.dst, "rax")
                elif inst.dst.ir_type == ir.IRType.FLOAT64:
                    self._store_xmm(out, inst.dst, "xmm0")
                else:
                    self._store_gpr(out, inst.dst, "rax")
            return

        if isinstance(inst, ir.Jump):
            out.append(f"    jmp {blk_lbl(inst.target)}")
            return

        if isinstance(inst, ir.Branch):
            creg = self._gpr_reg(inst.cond)
            if creg is not None:
                out.append(f"    test {creg}, {creg}")
            else:
                out.append(f"    cmp qword [rbp - {self._slot_off(inst.cond)}], 0")
            out.append(f"    je {blk_lbl(inst.false_target)}")
            out.append(f"    jmp {blk_lbl(inst.true_target)}")
            return

        if isinstance(inst, ir.IterNext):
            out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.iterator)}]")
            out.append("    call qword [pyapi_PyIter_Next]")
            out.append("    test rax, rax")
            got_lbl = f".inext_{self._next_uid()}"
            out.append(f"    jnz {got_lbl}")
            out.append("    call qword [pyapi_PyErr_Occurred]")
            out.append("    test rax, rax")
            out.append(f"    jnz {err_target}")
            out.append(f"    jmp {blk_lbl(inst.exit_target)}")
            out.append(f"{got_lbl}:")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            out.append(f"    jmp {blk_lbl(inst.body_target)}")
            return

        if isinstance(inst, ir.Raise):
            if inst.exc is not None:
                out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.exc)}]")
                if inst.cause is not None:
                    out.append(f"    mov {a1}, qword [rbp - {self._slot_off(inst.cause)}]")
                else:
                    out.append(f"    xor {a1_32}, {a1_32}")
                out.append("    call _pyfasm_raise")
            out.append(f"    jmp {err_target}")
            return

        if isinstance(inst, ir.Return):
            if inst.value is not None:
                if fn.return_type == ir.IRType.FLOAT64:
                    self._load_xmm(out, "xmm0", inst.value)
                    out.append("    movsd qword [rbp - 8], xmm0")
                elif fn.return_type == ir.IRType.PYOBJ:
                    off = self._slot_off(inst.value)
                    out.append(f"    mov rax, qword [rbp - {off}]")
                    out.append(f"    mov qword [rbp - {off}], 0")
                    out.append("    mov qword [rbp - 8], rax")
                else:
                    self._load_gpr(out, "rax", inst.value)
                    out.append("    mov qword [rbp - 8], rax")
            out.append(f"    jmp {clean_label}")
            return

        raise NotImplementedError(f"Unhandled IR instruction: {type(inst).__name__}")

    def _emit_import_module(
        self,
        out: List[str],
        inst: ir.ImportModule,
        err_target: str,
        mod_slot: str,
    ) -> None:
        a0, a1, a2, a3 = self._a(0), self._a(1), self._a(2), self._a(3)
        lbl = self._cstr(inst.module_name)
        if not inst.from_list and inst.level == 0:
            out.append(f"    lea {a0}, [{lbl}]")
            out.append("    call qword [pyapi_PyImport_ImportModule]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        # from_list import: build tuple of UTF-8 names in [rbp - 16], then PyImport_ImportModuleLevel
        uid = self._next_uid()
        out.append(f"    mov {a0}, {len(inst.from_list)}")
        out.append("    call qword [pyapi_PyTuple_New]")
        out.append("    test rax, rax")
        out.append(f"    jz {err_target}")
        out.append("    mov qword [rbp - 16], rax")
        for idx, name in enumerate(inst.from_list):
            nlbl = self._cstr(name)
            out.append(f"    lea {a0}, [{nlbl}]")
            out.append("    call qword [pyapi_PyUnicode_FromString]")
            out.append("    test rax, rax")
            out.append(f"    jnz .imp_sok_{uid}_{idx}")
            out.append(f"    mov {a0}, qword [rbp - 16]")
            out.append("    call qword [pyapi_Py_DecRef]")
            out.append(f"    jmp {err_target}")
            out.append(f".imp_sok_{uid}_{idx}:")
            out.append(f"    mov {a0}, qword [rbp - 16]")
            out.append(f"    mov {a1}, {idx}")
            out.append(f"    mov {a2}, rax")
            out.append("    call qword [pyapi_PyTuple_SetItem]")
        out.append(f"    mov {a0}, qword [{mod_slot}]")
        out.append("    call qword [pyapi_PyModule_GetDict]")
        out.append("    mov qword [rbp - 24], rax")  # borrowed globals dict
        if self._is_sysv:
            out.append(f"    mov {self._a(4)}, {inst.level}")
        else:
            out.append(f"    mov qword [rsp + 32], {inst.level}")
        out.append(f"    lea {a0}, [{lbl}]")
        out.append(f"    mov {a1}, qword [rbp - 24]")
        out.append(f"    mov {a2}, qword [pyapi__Py_NoneStruct]")
        out.append(f"    mov {a3}, qword [rbp - 16]")
        out.append("    call qword [pyapi_PyImport_ImportModuleLevel]")
        out.append("    mov qword [rbp - 8], rax")
        out.append(f"    mov {a0}, qword [rbp - 16]")
        out.append("    call qword [pyapi_Py_DecRef]")
        out.append("    mov rax, qword [rbp - 8]")
        out.append("    test rax, rax")
        out.append(f"    jz {err_target}")
        self._emit_assign_pyobj(out, inst.dst, "rax")

    def _emit_make_func_ref(
        self,
        out: List[str],
        inst: ir.MakeFuncRef,
        err_target: str,
        module_name: str = "__main__",
    ) -> None:
        a0, a1, a2, a3 = self._a(0), self._a(1), self._a(2), self._a(3)
        a1_32, a2_32, a3_32 = self._a32(1), self._a32(2), self._a32(3)
        wrap_user = "__cls_" not in inst.func_name and not inst.func_name.endswith("_step")
        mod_lbl = self._cstr(module_name)
        if not inst.cells and not inst.pos_defaults and not inst.kw_defaults:
            out.append(f"    lea {a0}, [_pymdef_{inst.func_name}]")
            out.append(f"    xor {a1_32}, {a1_32}")
            out.append(f"    xor {a2_32}, {a2_32}")
            out.append("    call qword [pyapi_PyCFunction_NewEx]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            if wrap_user:
                out.append(f"    mov {a0}, rax")
                out.append(f"    lea {a1}, [{mod_lbl}]")
                out.append(f"    lea {a2}, [_pyfasm_fdesc_{inst.func_name}]")
                out.append(f"    xor {a3_32}, {a3_32}")
                out.append("    call _pyfasm_wrap_func_obj")
                out.append("    test rax, rax")
                out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return

        uid = self._next_uid()
        cleanup_lbl = f".mf_fail_{uid}"
        done_lbl = f".mf_done_{uid}"
        # [rbp - 16] holds 3-tuple (cells_or_None, pos_defs_or_None, kw_defs_or_None)
        out.append(f"    mov {a0}, 3")
        out.append("    call qword [pyapi_PyTuple_New]")
        out.append("    test rax, rax")
        out.append(f"    jz {err_target}")
        out.append("    mov qword [rbp - 16], rax")

        # Item 0: cells tuple or None
        if inst.cells:
            out.append(f"    mov {a0}, {len(inst.cells)}")
            out.append("    call qword [pyapi_PyTuple_New]")
            out.append("    test rax, rax")
            out.append(f"    jz {cleanup_lbl}")
            out.append("    mov qword [rbp - 24], rax")
            for idx, c in enumerate(inst.cells):
                coff = self._slot_off(c)
                out.append(f"    mov {a0}, qword [rbp - {coff}]")
                out.append("    call qword [pyapi_Py_IncRef]")
                out.append(f"    mov {a0}, qword [rbp - 24]")
                out.append(f"    mov {a1}, {idx}")
                out.append(f"    mov {a2}, qword [rbp - {coff}]")
                out.append("    call qword [pyapi_PyTuple_SetItem]")
            out.append(f"    mov {a2}, qword [rbp - 24]")
        else:
            out.append(f"    mov {a0}, qword [pyapi__Py_NoneStruct]")
            out.append("    call qword [pyapi_Py_IncRef]")
            out.append(f"    mov {a2}, qword [pyapi__Py_NoneStruct]")
        out.append(f"    mov {a0}, qword [rbp - 16]")
        out.append(f"    xor {a1_32}, {a1_32}")
        out.append("    call qword [pyapi_PyTuple_SetItem]")

        # Item 1: pos_defaults tuple or None
        if inst.pos_defaults:
            out.append(f"    mov {a0}, {len(inst.pos_defaults)}")
            out.append("    call qword [pyapi_PyTuple_New]")
            out.append("    test rax, rax")
            out.append(f"    jz {cleanup_lbl}")
            out.append("    mov qword [rbp - 24], rax")
            for idx, dv in enumerate(inst.pos_defaults):
                doff = self._slot_off(dv)
                out.append(f"    mov {a0}, qword [rbp - {doff}]")
                out.append("    call qword [pyapi_Py_IncRef]")
                out.append(f"    mov {a0}, qword [rbp - 24]")
                out.append(f"    mov {a1}, {idx}")
                out.append(f"    mov {a2}, qword [rbp - {doff}]")
                out.append("    call qword [pyapi_PyTuple_SetItem]")
            out.append(f"    mov {a2}, qword [rbp - 24]")
        else:
            out.append(f"    mov {a0}, qword [pyapi__Py_NoneStruct]")
            out.append("    call qword [pyapi_Py_IncRef]")
            out.append(f"    mov {a2}, qword [pyapi__Py_NoneStruct]")
        out.append(f"    mov {a0}, qword [rbp - 16]")
        out.append(f"    mov {a1}, 1")
        out.append("    call qword [pyapi_PyTuple_SetItem]")

        # Item 2: kw_defaults dict or None
        if inst.kw_defaults:
            out.append("    call qword [pyapi_PyDict_New]")
            out.append("    test rax, rax")
            out.append(f"    jz {cleanup_lbl}")
            out.append("    mov qword [rbp - 24], rax")
            for kname, kval in inst.kw_defaults:
                klbl = self._cstr(kname)
                out.append(f"    mov {a0}, qword [rbp - 24]")
                out.append(f"    lea {a1}, [{klbl}]")
                out.append(f"    mov {a2}, qword [rbp - {self._slot_off(kval)}]")
                out.append("    call qword [pyapi_PyDict_SetItemString]")
                out.append("    test eax, eax")
                k_safe = _safe_ident(kname)
                out.append(f"    jns .mf_kw_ok_{uid}_{k_safe}")
                out.append(f"    mov {a0}, qword [rbp - 24]")
                out.append("    call qword [pyapi_Py_DecRef]")
                out.append(f"    jmp {cleanup_lbl}")
                out.append(f".mf_kw_ok_{uid}_{k_safe}:")
            out.append(f"    mov {a2}, qword [rbp - 24]")
        else:
            out.append(f"    mov {a0}, qword [pyapi__Py_NoneStruct]")
            out.append("    call qword [pyapi_Py_IncRef]")
            out.append(f"    mov {a2}, qword [pyapi__Py_NoneStruct]")
        out.append(f"    mov {a0}, qword [rbp - 16]")
        out.append(f"    mov {a1}, 2")
        out.append("    call qword [pyapi_PyTuple_SetItem]")

        out.append(f"    lea {a0}, [_pymdef_{inst.func_name}]")
        out.append(f"    mov {a1}, qword [rbp - 16]")
        out.append(f"    xor {a2_32}, {a2_32}")
        out.append("    call qword [pyapi_PyCFunction_NewEx]")
        if wrap_user:
            out.append("    test rax, rax")
            out.append(f"    jz {cleanup_lbl}")
            out.append(f"    mov {a0}, rax")
            out.append(f"    lea {a1}, [{mod_lbl}]")
            out.append(f"    lea {a2}, [_pyfasm_fdesc_{inst.func_name}]")
            out.append(f"    mov {a3}, qword [rbp - 16]")
            out.append("    call _pyfasm_wrap_func_obj")
            out.append("    mov qword [rbp - 8], rax")
            out.append(f"    mov {a0}, qword [rbp - 16]")
            out.append("    call qword [pyapi_Py_DecRef]")
            out.append("    mov rax, qword [rbp - 8]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
        else:
            out.append("    mov qword [rbp - 8], rax")
            out.append(f"    mov {a0}, qword [rbp - 16]")
            out.append("    call qword [pyapi_Py_DecRef]")
            out.append("    mov rax, qword [rbp - 8]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
        self._emit_assign_pyobj(out, inst.dst, "rax")
        out.append(f"    jmp {done_lbl}")

        out.append(f"{cleanup_lbl}:")
        out.append(f"    mov {a0}, qword [rbp - 16]")
        out.append("    call qword [pyapi_Py_DecRef]")
        out.append(f"    jmp {err_target}")
        out.append(f"{done_lbl}:")

    def _emit_build_class(
        self,
        out: List[str],
        inst: ir.BuildClass,
        err_target: str,
        mod_slot: str,
    ) -> None:
        a0, a1, a2, a3 = self._a(0), self._a(1), self._a(2), self._a(3)
        a2_32 = self._a32(2)
        uid = self._next_uid()
        fail_b = f".bc_fail_b_{uid}"
        fail_kw = f".bc_fail_kw_{uid}"
        name_lbl = self._cstr(inst.name)

        # Build bases tuple in [rbp - 16]
        self._emit_build_tuple_to_slot(out, inst.bases, "[rbp - 16]", err_target)

        # Build kwargs dict in [rbp - 24]
        out.append("    call qword [pyapi_PyDict_New]")
        out.append("    test rax, rax")
        out.append(f"    jz {fail_b}")
        out.append("    mov qword [rbp - 24], rax")
        for kname, kval in inst.kwargs:
            if kname is None:
                out.append(f"    mov {a0}, qword [rbp - 24]")
                out.append(f"    mov {a1}, qword [rbp - {self._slot_off(kval)}]")
                out.append(f"    mov {a2_32}, 1")
                out.append("    call qword [pyapi_PyDict_Merge]")
            else:
                klbl = self._cstr(kname)
                out.append(f"    mov {a0}, qword [rbp - 24]")
                out.append(f"    lea {a1}, [{klbl}]")
                out.append(f"    mov {a2}, qword [rbp - {self._slot_off(kval)}]")
                out.append("    call qword [pyapi_PyDict_SetItemString]")
            out.append("    test eax, eax")
            out.append(f"    js {fail_kw}")

        # _pyfasm_build_class(name_cstr, body_fn, bases_tup, kw_dict, mod_obj)
        if self._is_sysv:
            out.append(f"    mov {self._a(4)}, qword [{mod_slot}]")
        else:
            out.append(f"    mov rax, qword [{mod_slot}]")
            out.append("    mov qword [rsp + 32], rax")
        out.append(f"    lea {a0}, [{name_lbl}]")
        out.append(f"    mov {a1}, qword [rbp - {self._slot_off(inst.body_func)}]")
        out.append(f"    mov {a2}, qword [rbp - 16]")
        out.append(f"    mov {a3}, qword [rbp - 24]")
        out.append("    call _pyfasm_build_class")
        out.append("    mov qword [rbp - 8], rax")
        out.append(f"    mov {a0}, qword [rbp - 24]")
        out.append("    call qword [pyapi_Py_DecRef]")
        out.append(f"    mov {a0}, qword [rbp - 16]")
        out.append("    call qword [pyapi_Py_DecRef]")
        out.append("    mov rax, qword [rbp - 8]")
        out.append("    test rax, rax")
        out.append(f"    jz {err_target}")
        self._emit_assign_pyobj(out, inst.dst, "rax")
        skip_fail = f".bc_done_{uid}"
        out.append(f"    jmp {skip_fail}")

        out.append(f"{fail_kw}:")
        out.append(f"    mov {a0}, qword [rbp - 24]")
        out.append("    call qword [pyapi_Py_DecRef]")
        out.append(f"{fail_b}:")
        out.append(f"    mov {a0}, qword [rbp - 16]")
        out.append("    call qword [pyapi_Py_DecRef]")
        out.append(f"    jmp {err_target}")
        out.append(f"{skip_fail}:")

    def _emit_scalar_binop(self, out: List[str], inst: ir.ScalarBinOp, err_target: str) -> None:
        if inst.dst.ir_type == ir.IRType.FLOAT64:
            dx = self._xmm_reg(inst.dst)
            lx = self._xmm_reg(inst.lhs)
            rx = self._xmm_reg(inst.rhs)
            rop = self._xmm_op(inst.rhs)
            fop_map = {"+": "addsd", "-": "subsd", "*": "mulsd", "/": "divsd"}
            fop_ins = fop_map[inst.op]
            if inst.op == "/":
                zero_f = self._f64(0.0)
                ok_lbl = f".fdiv_ok_{self._next_uid()}"
                if rx is not None:
                    out.append(f"    ucomisd {rx}, qword [{zero_f}]")
                else:
                    out.append(f"    movsd xmm1, {rop}")
                    out.append(f"    ucomisd xmm1, qword [{zero_f}]")
                out.append(f"    jp {ok_lbl}")
                out.append(f"    jne {ok_lbl}")
                self._emit_set_py_error(out, "PyExc_ZeroDivisionError", "float division by zero", err_target)
                out.append(f"{ok_lbl}:")
                if dx is not None and dx == lx and dx != rx:
                    out.append(f"    divsd {dx}, {rop}")
                    return
                self._load_xmm(out, "xmm0", inst.lhs)
                out.append(f"    divsd xmm0, {rop}")
                self._store_xmm(out, inst.dst, "xmm0")
                return

            if dx is not None and dx == lx and dx != rx:
                out.append(f"    {fop_ins} {dx}, {rop}")
                return
            self._load_xmm(out, "xmm0", inst.lhs)
            out.append(f"    {fop_ins} xmm0, {rop}")
            self._store_xmm(out, inst.dst, "xmm0")
            return

        dr = self._gpr_reg(inst.dst)
        lr = self._gpr_reg(inst.lhs)
        rr = self._gpr_reg(inst.rhs)
        rop = self._gpr_op(inst.rhs)
        gop_map = {"+": "add", "-": "sub", "*": "imul", "&": "and", "|": "or", "^": "xor"}
        if dr is not None and dr == lr and dr != rr and inst.op in gop_map:
            out.append(f"    {gop_map[inst.op]} {dr}, {rop}")
            return

        if inst.op in ("//", "%"):
            # Read operands cleanly via temporary rax before setting a0/a1 (Win64 a1==rdx)
            self._load_gpr(out, "rax", inst.lhs)
            self._load_gpr(out, self._a(1), inst.rhs)
            out.append(f"    mov {self._a(0)}, rax")
            out.append("    call _pyfasm_int_floordiv" if inst.op == "//" else "    call _pyfasm_int_mod")
            out.append("    test edx, edx")
            out.append(f"    jnz {err_target}")
            self._store_gpr(out, inst.dst, "rax")
            return

        self._load_gpr(out, "rax", inst.lhs)
        if inst.op in ("<<", ">>"):
            out.append(f"    mov rcx, {rop}")
            out.append("    shl rax, cl" if inst.op == "<<" else "    sar rax, cl")
        else:
            out.append(f"    {gop_map[inst.op]} rax, {rop}")
        self._store_gpr(out, inst.dst, "rax")

    def _emit_scalar_cmp(self, out: List[str], inst: ir.ScalarCmp) -> None:
        if inst.lhs.ir_type == ir.IRType.FLOAT64:
            lx = self._xmm_reg(inst.lhs)
            rop = self._xmm_op(inst.rhs)
            if lx is not None:
                out.append(f"    ucomisd {lx}, {rop}")
            else:
                out.append(f"    movsd xmm0, {self._xmm_op(inst.lhs)}")
                out.append(f"    ucomisd xmm0, {rop}")
            set_map = {"==": "sete", "!=": "setne", "<": "setb", "<=": "setbe", ">": "seta", ">=": "setae"}
            if inst.op == "!=":
                out.append("    setne al")
                out.append("    setp cl")
                out.append("    or al, cl")
            elif inst.op == "==":
                out.append("    sete al")
                out.append("    setnp cl")
                out.append("    and al, cl")
            else:
                out.append(f"    {set_map[inst.op]} al")
                if inst.op in ("<", "<=", ">", ">="):
                    out.append("    setnp cl")
                    out.append("    and al, cl")
            out.append("    movzx eax, al")
            self._store_gpr(out, inst.dst, "rax")
            return

        lr = self._gpr_reg(inst.lhs)
        rop = self._gpr_op(inst.rhs)
        if lr is not None:
            out.append(f"    cmp {lr}, {rop}")
        else:
            out.append(f"    mov rax, {self._gpr_op(inst.lhs)}")
            out.append(f"    cmp rax, {rop}")
        set_map = {"==": "sete", "!=": "setne", "<": "setl", "<=": "setle", ">": "setg", ">=": "setge"}
        out.append(f"    {set_map[inst.op]} al")
        out.append("    movzx eax, al")
        self._store_gpr(out, inst.dst, "rax")

    def _emit_call_py(self, out: List[str], inst: ir.CallPy, err_target: str) -> None:
        a0, a1, a2 = self._a(0), self._a(1), self._a(2)
        a0_32, a1_32, a2_32 = self._a32(0), self._a32(1), self._a32(2)
        has_star = bool(inst.star_args or inst.kw_parts)
        if not has_star and not inst.kwargs:
            nargs = len(inst.args)
            if nargs == 0:
                out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.callee)}]")
                out.append(f"    xor {a1_32}, {a1_32}")
                out.append(f"    xor {a2_32}, {a2_32}")
            else:
                base_off = self._cur_vec_base if self._cur_vec_base > 0 else self._slot_off(inst.callee)
                for idx, arg in enumerate(inst.args):
                    out.append(f"    mov rax, qword [rbp - {self._slot_off(arg)}]")
                    out.append(f"    mov qword [rbp - {base_off - idx * 8}], rax")
                out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.callee)}]")
                out.append(f"    lea {a1}, [rbp - {base_off}]")
                out.append(f"    mov {a2}, {nargs}")
            out.append("    call _pyfasm_call_pos")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            self._emit_assign_pyobj(out, inst.dst, "rax")
            return
        uid = self._next_uid()
        tup_err = f".cp_tup_err_{uid}"
        kw_err = f".cp_kw_err_{uid}"

        if not has_star:
            self._emit_build_tuple_to_slot(out, inst.args, "[rbp - 16]", err_target)
            has_kw = bool(inst.kwargs)
            if has_kw:
                out.append("    call qword [pyapi_PyDict_New]")
                out.append("    test rax, rax")
                out.append(f"    jz {tup_err}")
                out.append("    mov qword [rbp - 24], rax")
                for kname, kval in inst.kwargs:
                    klbl = self._cstr(kname)
                    out.append(f"    mov {a0}, qword [rbp - 24]")
                    out.append(f"    lea {a1}, [{klbl}]")
                    out.append(f"    mov {a2}, qword [rbp - {self._slot_off(kval)}]")
                    out.append("    call qword [pyapi_PyDict_SetItemString]")
                    out.append("    test eax, eax")
                    out.append(f"    js {kw_err}")
        else:
            # Build list dynamically in [rbp - 32], convert via PySequence_Tuple to [rbp - 16]
            out.append(f"    xor {a0_32}, {a0_32}")
            out.append("    call qword [pyapi_PyList_New]")
            out.append("    test rax, rax")
            out.append(f"    jz {err_target}")
            out.append("    mov qword [rbp - 32], rax")
            lst_err = f".cp_lst_err_{uid}"
            for is_star, aval in inst.star_args:
                aoff = self._slot_off(aval)
                if is_star:
                    out.append(f"    mov {a0}, qword [rbp - 32]")
                    out.append(f"    mov {a1}, qword [rbp - {aoff}]")
                    out.append("    call _pyfasm_list_extend")
                else:
                    out.append(f"    mov {a0}, qword [rbp - 32]")
                    out.append(f"    mov {a1}, qword [rbp - {aoff}]")
                    out.append("    call qword [pyapi_PyList_Append]")
                out.append("    test eax, eax")
                out.append(f"    js {lst_err}")
            out.append(f"    mov {a0}, qword [rbp - 32]")
            out.append("    call qword [pyapi_PySequence_Tuple]")
            out.append("    mov qword [rbp - 16], rax")
            out.append(f"    mov {a0}, qword [rbp - 32]")
            out.append("    call qword [pyapi_Py_DecRef]")
            out.append("    cmp qword [rbp - 16], 0")
            out.append(f"    jz {err_target}")
            skip_lerr = f".cp_tups_ok_{uid}"
            out.append(f"    jmp {skip_lerr}")
            out.append(f"{lst_err}:")
            out.append(f"    mov {a0}, qword [rbp - 32]")
            out.append("    call qword [pyapi_Py_DecRef]")
            out.append(f"    jmp {err_target}")
            out.append(f"{skip_lerr}:")

            has_kw = bool(inst.kw_parts)
            if has_kw:
                out.append("    call qword [pyapi_PyDict_New]")
                out.append("    test rax, rax")
                out.append(f"    jz {tup_err}")
                out.append("    mov qword [rbp - 24], rax")
                for kname, kval in inst.kw_parts:
                    voff = self._slot_off(kval)
                    if kname is None:
                        out.append(f"    mov {a0}, qword [rbp - 24]")
                        out.append(f"    mov {a1}, qword [rbp - {voff}]")
                        out.append(f"    mov {a2_32}, 1")
                        out.append("    call qword [pyapi_PyDict_Merge]")
                    else:
                        klbl = self._cstr(kname)
                        out.append(f"    mov {a0}, qword [rbp - 24]")
                        out.append(f"    lea {a1}, [{klbl}]")
                        out.append(f"    mov {a2}, qword [rbp - {voff}]")
                        out.append("    call qword [pyapi_PyDict_SetItemString]")
                    out.append("    test eax, eax")
                    out.append(f"    js {kw_err}")

        out.append(f"    mov {a0}, qword [rbp - {self._slot_off(inst.callee)}]")
        out.append(f"    mov {a1}, qword [rbp - 16]")
        out.append(f"    mov {a2}, qword [rbp - 24]" if has_kw else f"    xor {a2_32}, {a2_32}")
        out.append("    call qword [pyapi_PyObject_Call]")
        out.append("    mov qword [rbp - 8], rax")
        out.append(f"    mov {a0}, qword [rbp - 16]")
        out.append("    call qword [pyapi_Py_DecRef]")
        if has_kw:
            out.append(f"    mov {a0}, qword [rbp - 24]")
            out.append("    call qword [pyapi_Py_DecRef]")
        out.append("    mov rax, qword [rbp - 8]")
        out.append("    test rax, rax")
        out.append(f"    jz {err_target}")
        self._emit_assign_pyobj(out, inst.dst, "rax")
        done_lbl = f".cp_done_{uid}"
        out.append(f"    jmp {done_lbl}")

        if has_kw:
            out.append(f"{kw_err}:")
            out.append(f"    mov {a0}, qword [rbp - 24]")
            out.append("    call qword [pyapi_Py_DecRef]")
            out.append(f"{tup_err}:")
            out.append(f"    mov {a0}, qword [rbp - 16]")
            out.append("    call qword [pyapi_Py_DecRef]")
            out.append(f"    jmp {err_target}")
        out.append(f"{done_lbl}:")

    def _emit_runtime_helpers(self, max_bind_params: int = 16, obj_mode: bool = False) -> List[str]:
        """Shared Win64 + SysV64 ABI runtime helpers (zero callee-saved RSI/RDI)."""
        a0, a1, a2, a3 = self._a(0), self._a(1), self._a(2), self._a(3)
        a0_32, a1_32, a2_32 = self._a32(0), self._a32(1), self._a32(2)

        max_p = max(8, max_bind_params + (max_bind_params % 2))
        vals_size = max_p * 8
        # Frame locals in _pyfasm_bind_call after saving (rbp + rbx, r12..r15 = 5 qwords):
        #   -48: self_env, -56: args_tup, -64: kwargs, -72: desc, -80: pos_defs,
        #   -88: kw_defs, -96: vararg_tup, -104: kwarg_dict, -112: cursor,
        #   -120: dict_k, -128: dict_v, -136: n_passed, -144: pos_def_cnt,
        #   -152: kw_name_cstr, -160: user_total / N, -168: stk_cnt
        #   SysV64 marshal arrays: -216..-176 gpr_buf[6], -280..-224 xmm_buf[8]
        meta_end = 280 if self._is_sysv else 168
        vals_base = meta_end + vals_size
        if self._is_sysv:
            stack_args_bytes = max_p * 8
            extra_slots = max_p
        else:
            extra_slots = max(0, max_p - 4)
            stack_args_bytes = extra_slots * 8
        bind_sub = self._frame_sub(vals_base, saved_regs=5, extra_stack_args=extra_slots)
        # Silence unused variable lint on stack_args_bytes
        _ = stack_args_bytes

        def opt_sub(n: int) -> List[str]:
            return [f"    sub rsp, {n}"] if n else []

        def opt_add(n: int) -> List[str]:
            return [f"    add rsp, {n}"] if n else []

        sub1 = self._align_sub(1)
        sub2 = self._align_sub(2)
        sub3 = self._align_sub(3)
        sub4 = self._align_sub(4)
        sub5 = self._align_sub(5)
        sub0 = self._align_sub(0)
        raise_inner_sub = 8 + self._shadow

        c_name_err = self._cstr("name is not defined")
        c_zero_div = self._cstr("integer division or modulo by zero")
        c_builtins = self._cstr("builtins")
        c_type = self._cstr("type")
        c_issub = self._cstr("issubclass")
        c_prepare = self._cstr("__prepare__")
        c_meta = self._cstr("metaclass")
        c_classcell = self._cstr("__pyfasm_classcell__")
        c_dunder_mod = self._cstr("__module__")
        c_dunder_name = self._cstr("__name__")
        c_dunder_all = self._cstr("__all__")
        c_dot = self._cstr(".")
        c_modules = self._cstr("modules")
        c_base_exc = self._cstr("BaseException")
        c_too_many = self._cstr("too many positional arguments")
        c_dup_kw = self._cstr("got multiple values for keyword argument")
        c_unexp_kw = self._cstr("got an unexpected keyword argument")
        c_missing_arg = self._cstr("missing required argument")
        c_types_mod = self._cstr("types")
        c_res_bases = self._cstr("resolve_bases")
        c_orig_bases = self._cstr("__orig_bases__")
        c_cfunc_attr = self._cstr("_cfunc")
        c_qualname = self._cstr("__qualname__")
        c_gen_step = self._cstr("_step")
        c_gen_state = self._cstr("_state")
        c_gen_pc = self._cstr("__pc__")
        c_gen_send = self._cstr("__send__")
        c_gen_throw = self._cstr("__throw__")
        c_gen_exit = self._cstr("GeneratorExit")
        c_gen_send_non_none = self._cstr("can't send non-None value to a just-started generator")
        c_gen_ignored_exit = self._cstr("generator ignored GeneratorExit")

        bc_sub = self._frame_sub(136, saved_regs=5, extra_stack_args=0)
        gs_sub = self._frame_sub(32, saved_regs=4, extra_stack_args=0)
        gt_sub = self._frame_sub(80, saved_regs=5, extra_stack_args=0)
        gc_sub = self._frame_sub(56, saved_regs=3, extra_stack_args=0)
        is_sub = self._frame_sub(72, saved_regs=5, extra_stack_args=0)
        wf_sub = self._frame_sub(80, saved_regs=5, extra_stack_args=0)

        if not self._is_sysv:
            bc_load_mod = [
                "    mov rax, qword [rbp + 48]",
                "    mov qword [rbp - 120], rax",
            ]
            bd_invoke_lines = [
                ".bd_invoke:",
                "    mov r15d, 4",
                "    mov r13, qword [rbx + 32]",
                ".bd_stk_loop:",
                "    cmp r15, r13",
                "    jge .bd_regs",
                "    mov rax, qword [r12 + r15*8]",
                "    lea r14, [r15 - 4]",
                "    mov qword [rsp + 32 + r14*8], rax",
                "    inc r15",
                "    jmp .bd_stk_loop",
                ".bd_regs:",
                "    mov rcx, qword [r12 + 0]",
                "    movq xmm0, rcx",
                "    mov rdx, qword [r12 + 8]",
                "    movq xmm1, rdx",
                "    mov r8, qword [r12 + 16]",
                "    movq xmm2, r8",
                "    mov r9, qword [r12 + 24]",
                "    movq xmm3, r9",
                "    call qword [rbx + 8]",
            ]
        else:
            bc_load_mod = [
                f"    mov qword [rbp - 120], {self._a(4)}",
            ]
            bd_invoke_lines = [
                ".bd_invoke:",
                "    ; SysV64: distribute N args independently into gpr_buf[0..5], xmm_buf[0..7], or [rsp + stk*8]",
                "    mov r13, qword [rbx + 32]",  # N
                "    xor r14d, r14d",             # gpr_cnt
                "    xor r15d, r15d",             # xmm_cnt
                "    mov qword [rbp - 168], 0",   # stk_cnt
                "    xor ecx, ecx",               # i
                ".bd_sysv_loop:",
                "    cmp rcx, r13",
                "    jge .bd_sysv_load",
                "    mov rax, rcx",
                "    shl rax, 4",
                "    mov eax, dword [rbx + 40 + rax + 8]",
                "    mov r8, qword [r12 + rcx*8]",
                "    cmp eax, 2",
                "    je .bd_sysv_flt",
                "    cmp r14d, 6",
                "    jge .bd_sysv_stk",
                "    mov rax, r14",
                "    neg rax",
                "    mov qword [rbp - 216 + r14*8], r8",
                "    inc r14",
                "    jmp .bd_sysv_next",
                ".bd_sysv_flt:",
                "    cmp r15d, 8",
                "    jge .bd_sysv_stk",
                "    mov qword [rbp - 280 + r15*8], r8",
                "    inc r15",
                "    jmp .bd_sysv_next",
                ".bd_sysv_stk:",
                "    mov r9, qword [rbp - 168]",
                "    mov qword [rsp + r9*8], r8",
                "    inc r9",
                "    mov qword [rbp - 168], r9",
                ".bd_sysv_next:",
                "    inc rcx",
                "    jmp .bd_sysv_loop",
                ".bd_sysv_load:",
                "    mov rdi, qword [rbp - 216]",
                "    mov rsi, qword [rbp - 208]",
                "    mov rdx, qword [rbp - 200]",
                "    mov rcx, qword [rbp - 192]",
                "    mov r8,  qword [rbp - 184]",
                "    mov r9,  qword [rbp - 176]",
                "    movsd xmm0, qword [rbp - 280]",
                "    movsd xmm1, qword [rbp - 272]",
                "    movsd xmm2, qword [rbp - 264]",
                "    movsd xmm3, qword [rbp - 256]",
                "    movsd xmm4, qword [rbp - 248]",
                "    movsd xmm5, qword [rbp - 240]",
                "    movsd xmm6, qword [rbp - 232]",
                "    movsd xmm7, qword [rbp - 224]",
                "    call qword [rbx + 8]",
            ]

        il_sub = self._frame_sub(64, saved_regs=5, extra_stack_args=1 if not self._is_sysv else 0)
        fast_pos_vec_lines = (
            []
            if obj_mode
            else [
                f"    test {a2}, {a2}",
                "    jnz .cp_pos_chk_vec",
                "    cmp qword [pyapi_opt_PyObject_CallNoArgs], 0",
                "    jz .cp_pos_chk_vec",
                "    jmp qword [pyapi_opt_PyObject_CallNoArgs]",
                ".cp_pos_chk_vec:",
                "    cmp qword [pyapi_opt_PyObject_Vectorcall], 0",
                "    jz .cp_pos_slow",
                f"    xor {self._a32(3)}, {self._a32(3)}",
                "    jmp qword [pyapi_opt_PyObject_Vectorcall]",
            ]
        )
        compat_lines = (
            []
            if obj_mode
            else [
                "_pyfasm_compat_cfunction_new_ex:",
                f"    xor {self._a32(3)}, {self._a32(3)}",  # cls = NULL
                "    jmp qword [pyapi_opt_PyCMethod_New]",
                "",
                "_pyfasm_compat_import_level:",
                "    push rbp",
                "    mov rbp, rsp",
                "    push rbx",
                "    push r12",
                "    push r13",
                "    push r14",
                "    push r15",
                *opt_sub(il_sub),
                f"    mov rbx, {a1}",   # globals
                f"    mov r12, {a2}",   # locals
                f"    mov r13, {a3}",   # fromlist
                *(
                    [f"    mov r14, {self._a(4)}"]
                    if self._is_sysv
                    else ["    mov r14, qword [rbp + 48]"]
                ),
                "    call qword [pyapi_PyUnicode_FromString]",
                "    test rax, rax",
                "    jz .cil_err",
                "    mov r15, rax",
                *(
                    [f"    mov {self._a(4)}, r14"]
                    if self._is_sysv
                    else ["    mov qword [rsp + 32], r14"]
                ),
                f"    mov {a0}, r15",
                f"    mov {a1}, rbx",
                f"    mov {a2}, r12",
                f"    mov {a3}, r13",
                "    call qword [pyapi_opt_PyImport_ImportModuleLevelObject]",
                "    mov rbx, rax",
                f"    mov {a0}, r15",
                "    call qword [pyapi_Py_DecRef]",
                "    mov rax, rbx",
                "    jmp .cil_ret",
                ".cil_err:",
                "    xor eax, eax",
                ".cil_ret:",
                "    lea rsp, [rbp - 40]",
                "    pop r15",
                "    pop r14",
                "    pop r13",
                "    pop r12",
                "    pop rbx",
                "    pop rbp",
                "    ret",
                "",
                "_pyfasm_post_resolve_compat:",
                "    cmp qword [pyapi_PyCFunction_NewEx], 0",
                "    jnz .prc_chk_imp",
                "    cmp qword [pyapi_opt_PyCMethod_New], 0",
                "    jz .prc_fail",
                "    lea rax, [_pyfasm_compat_cfunction_new_ex]",
                "    mov qword [pyapi_PyCFunction_NewEx], rax",
                ".prc_chk_imp:",
                "    cmp qword [pyapi_PyImport_ImportModuleLevel], 0",
                "    jnz .prc_chk_init",
                "    cmp qword [pyapi_opt_PyImport_ImportModuleLevelObject], 0",
                "    jz .prc_fail",
                "    lea rax, [_pyfasm_compat_import_level]",
                "    mov qword [pyapi_PyImport_ImportModuleLevel], rax",
                ".prc_chk_init:",
                "    cmp qword [pyapi_opt_rpython_startup_code], 0",
                "    jz .prc_need_cp_init",
                "    cmp qword [pyapi_opt_pypy_setup_home], 0",
                "    jnz .prc_ok",
                ".prc_need_cp_init:",
                "    cmp qword [pyapi_Py_InitializeEx], 0",
                "    jz .prc_fail",
                "    cmp qword [pyapi_Py_FinalizeEx], 0",
                "    jz .prc_fail",
                ".prc_ok:",
                "    xor eax, eax",
                "    ret",
                ".prc_fail:",
                "    mov eax, -1",
                "    ret",
                "",
            ]
        )
        return [
            "_pyfasm_call_pos:",
            *fast_pos_vec_lines,
            ".cp_pos_slow:",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            "    push r15",
            *opt_sub(sub5),
            f"    mov rbx, {a0}",
            f"    mov r12, {a1}",
            f"    mov r13, {a2}",
            f"    mov {a0}, r13",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .cp_pos_err",
            "    mov r14, rax",
            "    xor r15d, r15d",
            ".cp_pos_loop:",
            "    cmp r15, r13",
            "    jge .cp_pos_do",
            f"    mov {a0}, qword [r12 + r15*8]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, r14",
            f"    mov {a1}, r15",
            f"    mov {a2}, qword [r12 + r15*8]",
            "    call qword [pyapi_PyTuple_SetItem]",
            "    inc r15",
            "    jmp .cp_pos_loop",
            ".cp_pos_do:",
            f"    mov {a0}, rbx",
            f"    mov {a1}, r14",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyObject_Call]",
            "    mov r12, rax",
            f"    mov {a0}, r14",
            "    call qword [pyapi_Py_DecRef]",
            "    mov rax, r12",
            *opt_add(sub5),
            "    pop r15",
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            ".cp_pos_err:",
            "    xor eax, eax",
            *opt_add(sub5),
            "    pop r15",
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            "",
            *compat_lines,
            "_pyfasm_xincref:",
            f"    test {a0}, {a0}",
            "    jz .xinc_done",
            "    jmp qword [pyapi_Py_IncRef]",
            ".xinc_done:",
            "    ret",
            "",
            "_pyfasm_xdecref:",
            f"    test {a0}, {a0}",
            "    jz .xdec_done",
            "    jmp qword [pyapi_Py_DecRef]",
            ".xdec_done:",
            "    ret",
            "",
            "_pyfasm_ensure_method:",
            "    push rbx",
            *opt_sub(sub1),
            f"    mov rbx, {a0}",
            f"    mov {a1}, qword [pyfasm_func_type_obj]",
            f"    test {a1}, {a1}",
            "    jz .em_fallback",
            "    call qword [pyapi_PyObject_IsInstance]",
            "    test eax, eax",
            "    js .em_err",
            "    jz .em_fallback",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_IncRef]",
            "    mov rax, rbx",
            *opt_add(sub1),
            "    pop rbx",
            "    ret",
            ".em_fallback:",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_PyInstanceMethod_New]",
            *opt_add(sub1),
            "    pop rbx",
            "    ret",
            ".em_err:",
            "    xor eax, eax",
            *opt_add(sub1),
            "    pop rbx",
            "    ret",
            "",
            "_pyfasm_wrap_func_obj:",
            "    push rbp",
            "    mov rbp, rsp",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            "    push r15",
            f"    sub rsp, {wf_sub}",
            f"    mov rbx, {a0}",
            f"    mov r12, {a1}",
            f"    mov r13, {a2}",
            f"    mov qword [rbp - 72], {a3}",
            "    xor eax, eax",
            "    mov qword [rbp - 48], rax",
            "    mov qword [rbp - 56], rax",
            "    mov qword [rbp - 64], rax",
            "    mov qword [rbp - 80], rax",
            "    mov r14, qword [pyfasm_wrap_builder_obj]",
            "    test r14, r14",
            "    jz .wf_raw",
            "    test r13, r13",
            "    jz .wf_raw",
            f"    mov {a0}, 10",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .wf_err",
            "    mov qword [rbp - 48], rax",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, qword [rbp - 48]",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyTuple_SetItem]",
            "    test r12, r12",
            "    jz .wf_mn_none",
            f"    mov {a0}, r12",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .wf_err",
            "    jmp .wf_set_mn",
            ".wf_mn_none:",
            f"    mov {a0}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_Py_IncRef]",
            "    mov rax, qword [pyapi__Py_NoneStruct]",
            ".wf_set_mn:",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, 1",
            f"    mov {a2}, rax",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [r13 + 0]",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .wf_err",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, 2",
            f"    mov {a2}, rax",
            "    call qword [pyapi_PyTuple_SetItem]",
            "    mov eax, dword [r13 + 16]",
            f"    mov {a0}, rax",
            "    call qword [pyapi_PyLong_FromLongLong]",
            "    test rax, rax",
            "    jz .wf_err",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, 3",
            f"    mov {a2}, rax",
            "    call qword [pyapi_PyTuple_SetItem]",
            "    mov eax, dword [r13 + 20]",
            f"    mov {a0}, rax",
            "    call qword [pyapi_PyLong_FromLongLong]",
            "    test rax, rax",
            "    jz .wf_err",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, 4",
            f"    mov {a2}, rax",
            "    call qword [pyapi_PyTuple_SetItem]",
            "    mov eax, dword [r13 + 24]",
            f"    mov {a0}, rax",
            "    call qword [pyapi_PyLong_FromLongLong]",
            "    test rax, rax",
            "    jz .wf_err",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, 5",
            f"    mov {a2}, rax",
            "    call qword [pyapi_PyTuple_SetItem]",
            "    mov eax, dword [r13 + 28]",
            f"    mov {a0}, rax",
            "    call qword [pyapi_PyLong_FromLongLong]",
            "    test rax, rax",
            "    jz .wf_err",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, 6",
            f"    mov {a2}, rax",
            "    call qword [pyapi_PyTuple_SetItem]",
            "    mov r14, qword [r13 + 32]",
            "    mov qword [rbp - 64], r14",
            f"    mov {a0}, r14",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .wf_err",
            "    mov qword [rbp - 56], rax",
            "    xor r15d, r15d",
            ".wf_ploop:",
            "    cmp r15, qword [rbp - 64]",
            "    jge .wf_pdone",
            "    mov rax, r15",
            "    shl rax, 4",
            f"    mov {a0}, qword [r13 + 40 + rax]",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .wf_err",
            f"    mov {a0}, qword [rbp - 56]",
            f"    mov {a1}, r15",
            f"    mov {a2}, rax",
            "    call qword [pyapi_PyTuple_SetItem]",
            "    inc r15",
            "    jmp .wf_ploop",
            ".wf_pdone:",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, 7",
            f"    mov {a2}, qword [rbp - 56]",
            "    call qword [pyapi_PyTuple_SetItem]",
            "    mov qword [rbp - 56], 0",
            "    mov rax, qword [rbp - 64]",
            "    shl rax, 4",
            f"    mov {a0}, qword [r13 + 40 + rax]",
            f"    test {a0}, {a0}",
            "    jz .wf_doc_none",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .wf_err",
            "    jmp .wf_set_doc",
            ".wf_doc_none:",
            f"    mov {a0}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_Py_IncRef]",
            "    mov rax, qword [pyapi__Py_NoneStruct]",
            ".wf_set_doc:",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, 8",
            f"    mov {a2}, rax",
            "    call qword [pyapi_PyTuple_SetItem]",
            "    mov rax, qword [rbp - 72]",
            "    test rax, rax",
            "    jnz .wf_env_set",
            "    mov rax, qword [pyapi__Py_NoneStruct]",
            ".wf_env_set:",
            "    mov qword [rbp - 80], rax",
            f"    mov {a0}, rax",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, 9",
            f"    mov {a2}, qword [rbp - 80]",
            "    call qword [pyapi_PyTuple_SetItem]",
            "    mov qword [rbp - 80], 0",
            f"    mov {a0}, qword [pyfasm_wrap_builder_obj]",
            f"    mov {a1}, qword [rbp - 48]",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyObject_Call]",
            "    mov r14, rax",
            f"    mov {a0}, qword [rbp - 48]",
            "    call _pyfasm_xdecref",
            "    mov qword [rbp - 48], 0",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    mov rax, r14",
            "    jmp .wf_done",
            ".wf_raw:",
            "    mov rax, rbx",
            "    jmp .wf_done",
            ".wf_err:",
            f"    mov {a0}, qword [rbp - 56]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 48]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    xor eax, eax",
            ".wf_done:",
            "    lea rsp, [rbp - 40]",
            "    pop r15",
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    pop rbp",
            "    ret",
            "",
            "_pyfasm_make_generator:",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            *opt_sub(sub4),
            f"    mov rbx, {a0}",
            f"    mov r12, {a1}",
            f"    test {a2_32}, {a2_32}",
            "    jnz .mg_use_coro",
            "    mov r13, qword [pyfasm_gen_type_obj]",
            "    jmp .mg_have_cls",
            ".mg_use_coro:",
            "    mov r13, qword [pyfasm_coro_type_obj]",
            ".mg_have_cls:",
            "    test r13, r13",
            "    jz .mg_err",
            f"    xor {a0_32}, {a0_32}",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .mg_err",
            "    mov r14, rax",
            f"    mov {a0}, r13",
            f"    mov {a1}, r14",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyObject_Call]",
            "    mov r13, rax",
            f"    mov {a0}, r14",
            "    call qword [pyapi_Py_DecRef]",
            "    test r13, r13",
            "    jz .mg_err",
            f"    mov {a0}, r13",
            f"    lea {a1}, [{c_gen_step}]",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyObject_SetAttrString]",
            "    test eax, eax",
            "    js .mg_drop_obj",
            f"    mov {a0}, r13",
            f"    lea {a1}, [{c_gen_state}]",
            f"    mov {a2}, r12",
            "    call qword [pyapi_PyObject_SetAttrString]",
            "    test eax, eax",
            "    js .mg_drop_obj",
            "    mov rax, r13",
            *opt_add(sub4),
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            ".mg_drop_obj:",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            ".mg_err:",
            "    xor eax, eax",
            *opt_add(sub4),
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            "",
            "_pyfasm_gen_invoke_step:",
            "    push rbx",
            "    push r12",
            "    push r13",
            *opt_sub(sub3),
            f"    lea {a1}, [{c_gen_step}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    test rax, rax",
            "    jz .gis_err",
            "    mov rbx, rax",
            f"    xor {a0_32}, {a0_32}",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .gis_drop_s",
            "    mov r13, rax",
            f"    mov {a0}, rbx",
            f"    mov {a1}, r13",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyObject_Call]",
            "    mov r12, rax",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    mov rax, r12",
            *opt_add(sub3),
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            ".gis_drop_s:",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            ".gis_err:",
            "    xor eax, eax",
            *opt_add(sub3),
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            "",
            "_pyfasm_gen_iter:",
            "    push rbx",
            *opt_sub(sub1),
            f"    mov rbx, {a1}",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_PyTuple_Size]",
            "    cmp rax, 1",
            "    jl .gi_err",
            f"    mov {a0}, rbx",
            f"    xor {a1_32}, {a1_32}",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    mov rbx, rax",
            f"    mov {a0}, rax",
            "    call qword [pyapi_Py_IncRef]",
            "    mov rax, rbx",
            *opt_add(sub1),
            "    pop rbx",
            "    ret",
            ".gi_err:",
            "    xor eax, eax",
            *opt_add(sub1),
            "    pop rbx",
            "    ret",
            "",
            "_pyfasm_gen_next:",
            "    push rbx",
            "    push r12",
            "    push r13",
            *opt_sub(sub3),
            f"    mov {a0}, {a1}",
            f"    xor {a1_32}, {a1_32}",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    test rax, rax",
            "    jz .gn_err",
            "    mov rbx, rax",
            f"    mov {a0}, rbx",
            f"    lea {a1}, [{c_gen_state}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    test rax, rax",
            "    jz .gn_err",
            "    mov r12, rax",
            f"    mov {a0}, r12",
            f"    lea {a1}, [{c_gen_send}]",
            f"    mov {a2}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_PyDict_SetItemString]",
            f"    mov {a0}, r12",
            f"    lea {a1}, [{c_gen_throw}]",
            f"    mov {a2}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_PyDict_SetItemString]",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, rbx",
            "    call _pyfasm_gen_invoke_step",
            *opt_add(sub3),
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            ".gn_err:",
            "    xor eax, eax",
            *opt_add(sub3),
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            "",
            "_pyfasm_gen_send:",
            "    push rbp",
            "    mov rbp, rsp",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            *opt_sub(gs_sub),
            f"    mov rbx, {a1}",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_PyTuple_Size]",
            "    cmp rax, 1",
            "    jl .gs_err",
            "    mov r12, rax",
            f"    mov {a0}, rbx",
            f"    xor {a1_32}, {a1_32}",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    mov r13, rax",
            "    cmp r12, 2",
            "    jl .gs_use_none",
            f"    mov {a0}, rbx",
            f"    mov {a1}, 1",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    mov r14, rax",
            "    jmp .gs_have_val",
            ".gs_use_none:",
            "    mov r14, qword [pyapi__Py_NoneStruct]",
            ".gs_have_val:",
            f"    mov {a0}, r13",
            f"    lea {a1}, [{c_gen_state}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    test rax, rax",
            "    jz .gs_err",
            "    mov rbx, rax",
            "    cmp r14, qword [pyapi__Py_NoneStruct]",
            "    je .gs_set_state",
            f"    mov {a0}, rbx",
            f"    lea {a1}, [{c_gen_pc}]",
            "    call qword [pyapi_PyDict_GetItemString]",
            "    test rax, rax",
            "    jz .gs_set_state",
            f"    mov {a0}, rax",
            "    call qword [pyapi_PyLong_AsLongLong]",
            "    test rax, rax",
            "    jnz .gs_set_state",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, qword [pyapi_PyExc_TypeError]",
            f"    mov {a0}, qword [{a0}]",
            f"    lea {a1}, [{c_gen_send_non_none}]",
            "    call qword [pyapi_PyErr_SetString]",
            "    jmp .gs_err",
            ".gs_set_state:",
            f"    mov {a0}, rbx",
            f"    lea {a1}, [{c_gen_send}]",
            f"    mov {a2}, r14",
            "    call qword [pyapi_PyDict_SetItemString]",
            f"    mov {a0}, rbx",
            f"    lea {a1}, [{c_gen_throw}]",
            f"    mov {a2}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_PyDict_SetItemString]",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, r13",
            "    call _pyfasm_gen_invoke_step",
            "    jmp .gs_ret",
            ".gs_err:",
            "    xor eax, eax",
            ".gs_ret:",
            "    lea rsp, [rbp - 32]",
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    pop rbp",
            "    ret",
            "",
            "_pyfasm_gen_throw:",
            "    push rbp",
            "    mov rbp, rsp",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            "    push r15",
            *opt_sub(gt_sub),
            f"    mov qword [rbp - 48], {a1}",  # args
            f"    mov {a0}, {a1}",
            "    call qword [pyapi_PyTuple_Size]",
            "    cmp rax, 2",
            "    jl .gt_err",
            "    mov r12, rax",
            f"    mov {a0}, qword [rbp - 48]",
            f"    xor {a1_32}, {a1_32}",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    mov qword [rbp - 64], rax",  # self
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, 1",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    mov qword [rbp - 72], rax",  # typ
            "    mov r13, qword [pyapi__Py_NoneStruct]",
            "    mov r14, qword [pyapi__Py_NoneStruct]",
            "    cmp r12, 3",
            "    jl .gt_have_exc",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, 2",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    mov r13, rax",
            "    cmp r12, 4",
            "    jl .gt_have_exc",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, 3",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    mov r14, rax",
            ".gt_have_exc:",
            f"    mov {a0}, qword [rbp - 64]",
            f"    lea {a1}, [{c_gen_state}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    test rax, rax",
            "    jz .gt_err",
            "    mov qword [rbp - 56], rax",  # state_dict
            f"    mov {a0}, rax",
            f"    lea {a1}, [{c_gen_pc}]",
            "    call qword [pyapi_PyDict_GetItemString]",
            "    test rax, rax",
            "    jz .gt_set_thr",
            f"    mov {a0}, rax",
            "    call qword [pyapi_PyLong_AsLongLong]",
            "    test rax, rax",
            "    jns .gt_set_thr",
            f"    mov {a0}, qword [rbp - 56]",
            "    call qword [pyapi_Py_DecRef]",
            "    cmp r13, qword [pyapi__Py_NoneStruct]",
            "    jne .gt_closed_3",
            f"    mov {a0}, qword [rbp - 72]",
            f"    xor {a1_32}, {a1_32}",
            "    call _pyfasm_raise",
            "    jmp .gt_err",
            ".gt_closed_3:",
            f"    mov {a0}, qword [rbp - 72]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_IncRef]",
            "    cmp r14, qword [pyapi__Py_NoneStruct]",
            "    je .gt_c3_notb",
            f"    mov {a0}, r14",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a2}, r14",
            "    jmp .gt_c3_res",
            ".gt_c3_notb:",
            f"    xor {a2_32}, {a2_32}",
            ".gt_c3_res:",
            f"    mov {a0}, qword [rbp - 72]",
            f"    mov {a1}, r13",
            "    call qword [pyapi_PyErr_Restore]",
            "    jmp .gt_err",
            ".gt_set_thr:",
            f"    mov {a0}, 3",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .gt_drop_state",
            "    mov rbx, rax",
            "    mov r15, qword [rbp - 72]",
            f"    mov {a0}, r15",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, rbx",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, r15",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, rbx",
            f"    mov {a1}, 1",
            f"    mov {a2}, r13",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, r14",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, rbx",
            f"    mov {a1}, 2",
            f"    mov {a2}, r14",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [rbp - 56]",
            f"    lea {a1}, [{c_gen_throw}]",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyDict_SetItemString]",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, qword [rbp - 56]",
            f"    lea {a1}, [{c_gen_send}]",
            f"    mov {a2}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_PyDict_SetItemString]",
            f"    mov {a0}, qword [rbp - 56]",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, qword [rbp - 64]",
            "    call _pyfasm_gen_invoke_step",
            "    jmp .gt_ret",
            ".gt_drop_state:",
            f"    mov {a0}, qword [rbp - 56]",
            "    call qword [pyapi_Py_DecRef]",
            ".gt_err:",
            "    xor eax, eax",
            ".gt_ret:",
            "    lea rsp, [rbp - 40]",
            "    pop r15",
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    pop rbp",
            "    ret",
            "",
            "_pyfasm_gen_close:",
            "    push rbp",
            "    mov rbp, rsp",
            "    push rbx",
            "    push r12",
            "    push r13",
            *opt_sub(gc_sub),
            "    mov qword [rbp - 32], 0",  # state
            f"    mov {a0}, {a1}",
            f"    xor {a1_32}, {a1_32}",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    test rax, rax",
            "    jz .gc_err",
            "    mov r13, rax",  # self
            f"    mov {a0}, r13",
            f"    lea {a1}, [{c_gen_state}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    test rax, rax",
            "    jz .gc_err",
            "    mov qword [rbp - 32], rax",
            f"    mov {a0}, rax",
            f"    lea {a1}, [{c_gen_pc}]",
            "    call qword [pyapi_PyDict_GetItemString]",
            "    test rax, rax",
            "    jz .gc_throw",
            f"    mov {a0}, rax",
            "    call qword [pyapi_PyLong_AsLongLong]",
            "    test rax, rax",
            "    js .gc_ok_drop",
            ".gc_throw:",
            f"    xor {a0_32}, {a0_32}",
            f"    lea {a1}, [{c_gen_exit}]",
            "    call _pyfasm_get_global_in",
            "    test rax, rax",
            "    jz .gc_drop_st_err",
            "    mov r12, rax",
            f"    mov {a0}, 3",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .gc_drop_ge_err",
            "    mov rbx, rax",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, rbx",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, r12",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, rbx",
            f"    mov {a1}, 1",
            f"    mov {a2}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, rbx",
            f"    mov {a1}, 2",
            f"    mov {a2}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [rbp - 32]",
            f"    lea {a1}, [{c_gen_throw}]",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyDict_SetItemString]",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, qword [rbp - 32]",
            f"    lea {a1}, [{c_gen_send}]",
            f"    mov {a2}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_PyDict_SetItemString]",
            f"    mov {a0}, qword [rbp - 32]",
            "    call qword [pyapi_Py_DecRef]",
            "    mov qword [rbp - 32], 0",
            f"    mov {a0}, r13",
            "    call _pyfasm_gen_invoke_step",
            "    test rax, rax",
            "    jz .gc_chk_exc",
            f"    mov {a0}, rax",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, qword [pyapi_PyExc_RuntimeError]",
            f"    mov {a0}, qword [{a0}]",
            f"    lea {a1}, [{c_gen_ignored_exit}]",
            "    call qword [pyapi_PyErr_SetString]",
            "    jmp .gc_err",
            ".gc_chk_exc:",
            "    mov qword [rbp - 40], 0",
            "    mov qword [rbp - 48], 0",
            "    mov qword [rbp - 56], 0",
            f"    lea {a0}, [rbp - 40]",
            f"    lea {a1}, [rbp - 48]",
            f"    lea {a2}, [rbp - 56]",
            "    call qword [pyapi_PyErr_Fetch]",
            f"    mov {a0}, qword [rbp - 40]",
            f"    mov {a1}, r12",
            "    call qword [pyapi_PyErr_GivenExceptionMatches]",
            "    test eax, eax",
            "    jnz .gc_swallow",
            f"    mov {a0}, qword [rbp - 40]",
            f"    mov {a1}, qword [pyapi_PyExc_StopIteration]",
            f"    mov {a1}, qword [{a1}]",
            "    call qword [pyapi_PyErr_GivenExceptionMatches]",
            "    test eax, eax",
            "    jnz .gc_swallow",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, qword [rbp - 40]",
            f"    mov {a1}, qword [rbp - 48]",
            f"    mov {a2}, qword [rbp - 56]",
            "    call qword [pyapi_PyErr_Restore]",
            "    jmp .gc_err",
            ".gc_swallow:",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, qword [rbp - 40]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 48]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 56]",
            "    call _pyfasm_xdecref",
            "    jmp .gc_ok",
            ".gc_ok_drop:",
            f"    mov {a0}, qword [rbp - 32]",
            "    call _pyfasm_xdecref",
            ".gc_ok:",
            f"    mov {a0}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_Py_IncRef]",
            "    mov rax, qword [pyapi__Py_NoneStruct]",
            "    jmp .gc_ret",
            ".gc_drop_ge_err:",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            ".gc_drop_st_err:",
            f"    mov {a0}, qword [rbp - 32]",
            "    call _pyfasm_xdecref",
            ".gc_err:",
            "    xor eax, eax",
            ".gc_ret:",
            "    lea rsp, [rbp - 24]",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    pop rbp",
            "    ret",
            "",
            "_pyfasm_cstr_eq:",
            ".ceq_loop:",
            f"    mov al, byte [{a0}]",
            f"    cmp al, byte [{a1}]",
            "    jne .ceq_no",
            "    test al, al",
            "    jz .ceq_yes",
            f"    inc {a0}",
            f"    inc {a1}",
            "    jmp .ceq_loop",
            ".ceq_yes:",
            "    mov eax, 1",
            "    ret",
            ".ceq_no:",
            "    xor eax, eax",
            "    ret",
            "",
            "_pyfasm_get_global_in:",
            "    push rbx",
            "    push r12",
            *opt_sub(sub2),
            f"    mov rbx, {a1}",
            f"    test {a0}, {a0}",
            "    jz .gg_builtins",
            "    call qword [pyapi_PyModule_GetDict]",
            "    test rax, rax",
            "    jz .gg_builtins",
            f"    mov {a0}, rax",
            f"    mov {a1}, rbx",
            "    call qword [pyapi_PyDict_GetItemString]",
            "    test rax, rax",
            "    jnz .gg_found",
            ".gg_builtins:",
            "    call qword [pyapi_PyEval_GetBuiltins]",
            "    test rax, rax",
            "    jz .gg_notfound",
            f"    mov {a0}, rax",
            f"    mov {a1}, rbx",
            "    call qword [pyapi_PyDict_GetItemString]",
            "    test rax, rax",
            "    jnz .gg_found",
            ".gg_notfound:",
            f"    mov {a0}, qword [pyapi_PyExc_NameError]",
            f"    mov {a0}, qword [{a0}]",
            f"    mov {a1}, rbx",
            "    call qword [pyapi_PyErr_SetString]",
            "    xor eax, eax",
            *opt_add(sub2),
            "    pop r12",
            "    pop rbx",
            "    ret",
            ".gg_found:",
            "    mov r12, rax",
            f"    mov {a0}, rax",
            "    call qword [pyapi_Py_IncRef]",
            "    mov rax, r12",
            *opt_add(sub2),
            "    pop r12",
            "    pop rbx",
            "    ret",
            "",
            "_pyfasm_get_global_cached:",
            f"    ; a0 = mod_obj, a1 = key_pyobj, a2 = name_cstr",
            "    push rbx",
            "    push r12",
            *opt_sub(sub2),
            f"    mov rbx, {a1}",
            f"    mov r12, {a2}",
            f"    test {a0}, {a0}",
            "    jz .ggc_builtins",
            "    call qword [pyapi_PyModule_GetDict]",
            "    test rax, rax",
            "    jz .ggc_builtins",
            f"    mov {a0}, rax",
            f"    mov {a1}, rbx",
            "    call qword [pyapi_PyDict_GetItem]",
            "    test rax, rax",
            "    jnz .ggc_found",
            ".ggc_builtins:",
            "    call qword [pyapi_PyEval_GetBuiltins]",
            "    test rax, rax",
            "    jz .ggc_notfound",
            f"    mov {a0}, rax",
            f"    mov {a1}, rbx",
            "    call qword [pyapi_PyDict_GetItem]",
            "    test rax, rax",
            "    jnz .ggc_found",
            ".ggc_notfound:",
            f"    mov {a0}, qword [pyapi_PyExc_NameError]",
            f"    mov {a0}, qword [{a0}]",
            f"    mov {a1}, r12",
            "    call qword [pyapi_PyErr_SetString]",
            "    xor eax, eax",
            *opt_add(sub2),
            "    pop r12",
            "    pop rbx",
            "    ret",
            ".ggc_found:",
            "    mov r12, rax",
            f"    mov {a0}, rax",
            "    call qword [pyapi_Py_IncRef]",
            "    mov rax, r12",
            *opt_add(sub2),
            "    pop r12",
            "    pop rbx",
            "    ret",
            "",
            "_pyfasm_list_extend:",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            *opt_sub(sub4),
            f"    mov r12, {a0}",
            f"    mov {a0}, {a1}",
            "    call qword [pyapi_PyObject_GetIter]",
            "    test rax, rax",
            "    jz .le_err",
            "    mov r13, rax",
            ".le_loop:",
            f"    mov {a0}, r13",
            "    call qword [pyapi_PyIter_Next]",
            "    test rax, rax",
            "    jz .le_eof",
            "    mov r14, rax",
            f"    mov {a0}, r12",
            f"    mov {a1}, rax",
            "    call qword [pyapi_PyList_Append]",
            "    mov ebx, eax",
            f"    mov {a0}, r14",
            "    call qword [pyapi_Py_DecRef]",
            "    test ebx, ebx",
            "    js .le_decref_iter_err",
            "    jmp .le_loop",
            ".le_eof:",
            "    call qword [pyapi_PyErr_Occurred]",
            "    test rax, rax",
            "    jnz .le_decref_iter_err",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            "    xor eax, eax",
            *opt_add(sub4),
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            ".le_decref_iter_err:",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            ".le_err:",
            "    mov eax, -1",
            *opt_add(sub4),
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            "",
            "_pyfasm_import_star:",
            "    push rbp",
            "    mov rbp, rsp",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            "    push r15",
            *opt_sub(is_sub),
            f"    mov rbx, {a0}",
            f"    mov r12, {a1}",
            f"    test {a2_32}, {a2_32}",
            "    jz .is_have_tdict",
            f"    mov {a0}, {a1}",
            "    call qword [pyapi_PyModule_GetDict]",
            "    test rax, rax",
            "    jz .is_err",
            "    mov r12, rax",
            ".is_have_tdict:",
            f"    mov {a0}, rbx",
            f"    lea {a1}, [{c_dunder_all}]",
            "    call qword [pyapi_PyObject_HasAttrString]",
            "    test eax, eax",
            "    jz .is_no_all",
            f"    mov {a0}, rbx",
            f"    lea {a1}, [{c_dunder_all}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    test rax, rax",
            "    jz .is_err",
            "    mov r15, rax",
            f"    mov {a0}, rax",
            "    call qword [pyapi_PyObject_GetIter]",
            "    mov qword [rbp - 72], rax",
            f"    mov {a0}, r15",
            "    call qword [pyapi_Py_DecRef]",
            "    cmp qword [rbp - 72], 0",
            "    jz .is_err",
            ".is_all_loop:",
            f"    mov {a0}, qword [rbp - 72]",
            "    call qword [pyapi_PyIter_Next]",
            "    test rax, rax",
            "    jz .is_all_eof",
            "    mov r13, rax",
            f"    mov {a0}, rbx",
            f"    mov {a1}, rax",
            "    call qword [pyapi_PyObject_GetAttr]",
            "    mov r14, rax",
            "    test rax, rax",
            "    jz .is_all_drop_k",
            f"    mov {a0}, r12",
            f"    mov {a1}, r13",
            f"    mov {a2}, r14",
            "    call qword [pyapi_PyDict_SetItem]",
            "    mov r15d, eax",
            f"    mov {a0}, r14",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            "    test r15d, r15d",
            "    js .is_all_drop_iter",
            "    jmp .is_all_loop",
            ".is_all_drop_k:",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            ".is_all_drop_iter:",
            f"    mov {a0}, qword [rbp - 72]",
            "    call qword [pyapi_Py_DecRef]",
            "    jmp .is_err",
            ".is_all_eof:",
            "    call qword [pyapi_PyErr_Occurred]",
            "    test rax, rax",
            "    jnz .is_all_drop_iter",
            f"    mov {a0}, qword [rbp - 72]",
            "    call qword [pyapi_Py_DecRef]",
            "    jmp .is_ok",
            ".is_no_all:",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_PyModule_GetDict]",
            "    test rax, rax",
            "    jz .is_err",
            "    mov rbx, rax",
            "    mov qword [rbp - 48], 0",
            ".is_dict_loop:",
            f"    mov {a0}, rbx",
            f"    lea {a1}, [rbp - 48]",
            f"    lea {a2}, [rbp - 56]",
            f"    lea {a3}, [rbp - 64]",
            "    call qword [pyapi_PyDict_Next]",
            "    test eax, eax",
            "    jz .is_ok",
            f"    mov {a0}, qword [rbp - 56]",
            "    call qword [pyapi_PyUnicode_AsUTF8]",
            "    test rax, rax",
            "    jnz .is_chk_u",
            "    call qword [pyapi_PyErr_Clear]",
            "    jmp .is_dict_loop",
            ".is_chk_u:",
            "    cmp byte [rax], 0x5F",
            "    je .is_dict_loop",
            f"    mov {a0}, r12",
            f"    mov {a1}, qword [rbp - 56]",
            f"    mov {a2}, qword [rbp - 64]",
            "    call qword [pyapi_PyDict_SetItem]",
            "    test eax, eax",
            "    js .is_err",
            "    jmp .is_dict_loop",
            ".is_ok:",
            "    xor eax, eax",
            "    jmp .is_ret",
            ".is_err:",
            "    mov eax, -1",
            ".is_ret:",
            "    lea rsp, [rbp - 40]",
            "    pop r15",
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    pop rbp",
            "    ret",
            "",
            "_pyfasm_raise:",
            "    push rbx",
            "    push r12",
            "    push r13",
            *opt_sub(sub3),
            f"    mov rbx, {a0}",
            f"    mov r12, {a1}",
            f"    xor {a0_32}, {a0_32}",
            f"    lea {a1}, [{c_base_exc}]",
            "    call _pyfasm_get_global_in",
            "    test rax, rax",
            "    jz .rs_done",
            "    mov r13, rax",
            f"    mov {a0}, rbx",
            f"    mov {a1}, rax",
            "    call qword [pyapi_PyObject_IsInstance]",
            "    push rax",
            f"    sub rsp, {raise_inner_sub}",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            f"    add rsp, {raise_inner_sub}",
            "    pop rax",
            "    test eax, eax",
            "    js .rs_done",
            "    jnz .rs_have_inst",
            f"    xor {a0_32}, {a0_32}",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .rs_done",
            "    mov r13, rax",
            f"    mov {a0}, rbx",
            f"    mov {a1}, rax",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyObject_Call]",
            "    mov rbx, rax",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            "    test rbx, rbx",
            "    jz .rs_done",
            "    mov r13, rbx",
            "    jmp .rs_set_cause",
            ".rs_have_inst:",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_IncRef]",
            "    mov r13, rbx",
            ".rs_set_cause:",
            "    test r12, r12",
            "    jz .rs_set_err",
            "    cmp r12, qword [pyapi__Py_NoneStruct]",
            "    je .rs_cause_none",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a1}, r12",
            "    jmp .rs_do_cause",
            ".rs_cause_none:",
            f"    xor {a1_32}, {a1_32}",
            ".rs_do_cause:",
            f"    mov {a0}, r13",
            "    call qword [pyapi_PyException_SetCause]",
            ".rs_set_err:",
            f"    mov {a0}, r13",
            "    call qword [pyapi_PyObject_Type]",
            "    mov r12, rax",
            f"    mov {a0}, rax",
            f"    mov {a1}, r13",
            "    call qword [pyapi_PyErr_SetObject]",
            f"    mov {a0}, r12",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            ".rs_done:",
            *opt_add(sub3),
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            "",
            "_pyfasm_build_class:",
            "    push rbp",
            "    mov rbp, rsp",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            "    push r15",
            *opt_sub(bc_sub),
            "    mov qword [rbp - 64], 0",
            f"    mov qword [rbp - 72], {a1}",
            f"    mov qword [rbp - 80], {a2}",
            f"    mov qword [rbp - 88], {a3}",
            "    mov qword [rbp - 96], 0",
            "    mov qword [rbp - 104], 0",
            "    mov qword [rbp - 112], 0",
            *bc_load_mod,
            f"    mov qword [rbp - 128], {a2}",
            "    mov qword [rbp - 136], 0",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .bc_err",
            "    mov qword [rbp - 64], rax",
            f"    mov {a0}, qword [rbp - 80]",
            "    call qword [pyapi_PyTuple_Size]",
            "    test rax, rax",
            "    jz .bc_chk_kw_meta",
            f"    lea {a0}, [{c_types_mod}]",
            "    call qword [pyapi_PyImport_ImportModule]",
            "    test rax, rax",
            "    jz .bc_err",
            "    mov rbx, rax",
            f"    mov {a0}, rax",
            f"    lea {a1}, [{c_res_bases}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    mov r12, rax",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    test r12, r12",
            "    jz .bc_err",
            f"    mov {a0}, 1",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .bc_drop_rb_err",
            "    mov rbx, rax",
            f"    mov {a0}, qword [rbp - 80]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, rbx",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, qword [rbp - 80]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, r12",
            f"    mov {a1}, rbx",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyObject_Call]",
            "    mov qword [rbp - 136], rax",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            "    mov rax, qword [rbp - 136]",
            "    test rax, rax",
            "    jz .bc_err",
            "    mov qword [rbp - 80], rax",
            "    jmp .bc_chk_kw_meta",
            ".bc_drop_rb_err:",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            "    jmp .bc_err",
            ".bc_chk_kw_meta:",
            f"    mov {a0}, qword [rbp - 88]",
            f"    lea {a1}, [{c_meta}]",
            "    call qword [pyapi_PyDict_GetItemString]",
            "    test rax, rax",
            "    jz .bc_meta_from_bases",
            "    mov r12, rax",
            f"    mov {a0}, rax",
            "    call qword [pyapi_Py_IncRef]",
            "    mov qword [rbp - 96], r12",
            f"    mov {a0}, qword [rbp - 88]",
            f"    lea {a1}, [{c_meta}]",
            "    call qword [pyapi_PyDict_DelItemString]",
            "    test eax, eax",
            "    js .bc_err",
            "    jmp .bc_have_meta",
            ".bc_meta_from_bases:",
            f"    mov {a0}, qword [rbp - 80]",
            "    call qword [pyapi_PyTuple_Size]",
            "    test rax, rax",
            "    jz .bc_meta_type",
            "    mov r13, rax",
            f"    mov {a0}, qword [rbp - 80]",
            f"    xor {a1_32}, {a1_32}",
            "    call qword [pyapi_PyTuple_GetItem]",
            f"    mov {a0}, rax",
            "    call qword [pyapi_PyObject_Type]",
            "    test rax, rax",
            "    jz .bc_err",
            "    mov qword [rbp - 96], rax",
            "    cmp r13, 1",
            "    jle .bc_have_meta",
            f"    xor {a0_32}, {a0_32}",
            f"    lea {a1}, [{c_issub}]",
            "    call _pyfasm_get_global_in",
            "    test rax, rax",
            "    jz .bc_err",
            "    mov r14, rax",
            "    mov r15d, 1",
            ".bc_meta_loop:",
            "    cmp r15, r13",
            "    jge .bc_meta_loop_done",
            f"    mov {a0}, qword [rbp - 80]",
            f"    mov {a1}, r15",
            "    call qword [pyapi_PyTuple_GetItem]",
            f"    mov {a0}, rax",
            "    call qword [pyapi_PyObject_Type]",
            "    test rax, rax",
            "    jz .bc_drop_is_err",
            "    mov rbx, rax",
            f"    mov {a0}, 2",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .bc_drop_cand_err",
            "    mov r12, rax",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, r12",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [rbp - 96]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, r12",
            f"    mov {a1}, 1",
            f"    mov {a2}, qword [rbp - 96]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, r14",
            f"    mov {a1}, r12",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyObject_Call]",
            "    mov qword [rbp - 48], rax",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            "    cmp qword [rbp - 48], 0",
            "    jz .bc_drop_cand_err",
            f"    mov {a0}, qword [rbp - 48]",
            "    call qword [pyapi_PyObject_IsTrue]",
            "    mov r12d, eax",
            f"    mov {a0}, qword [rbp - 48]",
            "    call qword [pyapi_Py_DecRef]",
            "    test r12d, r12d",
            "    js .bc_drop_cand_err",
            "    jz .bc_next_base",
            f"    mov {a0}, qword [rbp - 96]",
            "    call qword [pyapi_Py_DecRef]",
            "    mov qword [rbp - 96], rbx",
            "    inc r15",
            "    jmp .bc_meta_loop",
            ".bc_next_base:",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    inc r15",
            "    jmp .bc_meta_loop",
            ".bc_drop_cand_err:",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            ".bc_drop_is_err:",
            f"    mov {a0}, r14",
            "    call qword [pyapi_Py_DecRef]",
            "    jmp .bc_err",
            ".bc_meta_loop_done:",
            f"    mov {a0}, r14",
            "    call qword [pyapi_Py_DecRef]",
            "    jmp .bc_have_meta",
            ".bc_meta_type:",
            f"    xor {a0_32}, {a0_32}",
            f"    lea {a1}, [{c_type}]",
            "    call _pyfasm_get_global_in",
            "    test rax, rax",
            "    jz .bc_err",
            "    mov qword [rbp - 96], rax",
            ".bc_have_meta:",
            f"    mov {a0}, qword [rbp - 96]",
            f"    lea {a1}, [{c_prepare}]",
            "    call qword [pyapi_PyObject_HasAttrString]",
            "    test eax, eax",
            "    jz .bc_new_dict",
            f"    mov {a0}, qword [rbp - 96]",
            f"    lea {a1}, [{c_prepare}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    test rax, rax",
            "    jz .bc_err",
            "    mov rbx, rax",
            f"    mov {a0}, 2",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .bc_prep_err",
            "    mov r12, rax",
            f"    mov {a0}, qword [rbp - 64]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, r12",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, qword [rbp - 64]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [rbp - 80]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, r12",
            f"    mov {a1}, 1",
            f"    mov {a2}, qword [rbp - 80]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, rbx",
            f"    mov {a1}, r12",
            f"    mov {a2}, qword [rbp - 88]",
            "    call qword [pyapi_PyObject_Call]",
            "    mov qword [rbp - 104], rax",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    cmp qword [rbp - 104], 0",
            "    jz .bc_err",
            "    jmp .bc_set_mod",
            ".bc_prep_err:",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    jmp .bc_err",
            ".bc_new_dict:",
            "    call qword [pyapi_PyDict_New]",
            "    test rax, rax",
            "    jz .bc_err",
            "    mov qword [rbp - 104], rax",
            ".bc_set_mod:",
            f"    mov {a0}, qword [rbp - 120]",
            f"    test {a0}, {a0}",
            "    jz .bc_call_body",
            f"    lea {a1}, [{c_dunder_name}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    test rax, rax",
            "    jz .bc_clr_m2",
            "    mov rbx, rax",
            f"    lea {a0}, [{c_dunder_mod}]",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .bc_drop_m2",
            "    mov r12, rax",
            f"    mov {a0}, qword [rbp - 104]",
            f"    mov {a1}, rax",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyObject_SetItem]",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            ".bc_drop_m2:",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    jmp .bc_call_body",
            ".bc_clr_m2:",
            "    call qword [pyapi_PyErr_Clear]",
            ".bc_call_body:",
            "    mov rax, qword [rbp - 136]",
            "    test rax, rax",
            "    jz .bc_call_body_go",
            "    cmp rax, qword [rbp - 128]",
            "    je .bc_call_body_go",
            f"    lea {a0}, [{c_orig_bases}]",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .bc_call_body_go",
            "    mov r12, rax",
            f"    mov {a0}, qword [rbp - 104]",
            f"    mov {a1}, rax",
            f"    mov {a2}, qword [rbp - 128]",
            "    call qword [pyapi_PyObject_SetItem]",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            ".bc_call_body_go:",
            f"    mov {a0}, 1",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .bc_err",
            "    mov rbx, rax",
            f"    mov {a0}, qword [rbp - 104]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, rbx",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, qword [rbp - 104]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [rbp - 72]",
            f"    mov {a1}, rbx",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyObject_Call]",
            "    mov r12, rax",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    test r12, r12",
            "    jz .bc_err",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            f"    lea {a0}, [{c_classcell}]",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .bc_err",
            "    mov rbx, rax",
            f"    mov {a0}, qword [rbp - 104]",
            f"    mov {a1}, rbx",
            "    call qword [pyapi_PyObject_GetItem]",
            "    test rax, rax",
            "    jz .bc_no_cell",
            "    mov qword [rbp - 112], rax",
            f"    mov {a0}, qword [rbp - 104]",
            f"    mov {a1}, rbx",
            "    call qword [pyapi_PyObject_DelItem]",
            "    test eax, eax",
            "    jns .bc_cell_done",
            "    call qword [pyapi_PyErr_Clear]",
            "    jmp .bc_cell_done",
            ".bc_no_cell:",
            "    call qword [pyapi_PyErr_Clear]",
            ".bc_cell_done:",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, 3",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .bc_err",
            "    mov rbx, rax",
            f"    mov {a0}, qword [rbp - 64]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, rbx",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, qword [rbp - 64]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [rbp - 80]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, rbx",
            f"    mov {a1}, 1",
            f"    mov {a2}, qword [rbp - 80]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [rbp - 104]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, rbx",
            f"    mov {a1}, 2",
            f"    mov {a2}, qword [rbp - 104]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [rbp - 96]",
            f"    mov {a1}, rbx",
            f"    mov {a2}, qword [rbp - 88]",
            "    call qword [pyapi_PyObject_Call]",
            "    mov r12, rax",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    test r12, r12",
            "    jz .bc_err",
            "    mov rax, qword [rbp - 112]",
            "    test rax, rax",
            "    jz .bc_ret_ok",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, qword [rbp - 112]",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, r12",
            "    call qword [pyapi_PyList_SetItem]",
            ".bc_ret_ok:",
            "    mov rax, r12",
            "    jmp .bc_cleanup",
            ".bc_err:",
            "    xor eax, eax",
            ".bc_cleanup:",
            "    mov qword [rbp - 120], rax",
            f"    mov {a0}, qword [rbp - 136]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 112]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 104]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 96]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 64]",
            "    call _pyfasm_xdecref",
            "    mov rax, qword [rbp - 120]",
            "    lea rsp, [rbp - 40]",
            "    pop r15",
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    pop rbp",
            "    ret",
            "",
            "_pyfasm_bind_call:",
            "    ; a0 = self_env_or_NULL, a1 = args_tup, a2 = kwargs_or_NULL, r10 = PyFasmFuncDesc *",
            "    push rbp",
            "    mov rbp, rsp",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            "    push r15",
            *opt_sub(bind_sub),
            f"    lea r12, [rbp - {vals_base}]",
            f"    mov qword [rbp - 48], {a0}",
            f"    mov qword [rbp - 56], {a1}",
            f"    mov qword [rbp - 64], {a2}",
            "    mov qword [rbp - 72], r10",
            "    mov rbx, r10",
            "    xor eax, eax",
            "    mov qword [rbp - 80], rax",
            "    mov qword [rbp - 88], rax",
            "    mov qword [rbp - 96], rax",
            "    mov qword [rbp - 104], rax",
            "    mov qword [rbp - 144], rax",
            f"    mov ecx, {max_p}",
            "    xor edx, edx",
            ".bd_zero:",
            "    mov qword [r12 + rdx*8], rax",
            "    inc rdx",
            "    cmp edx, ecx",
            "    jl .bd_zero",
            "    mov r14d, dword [rbx + 28]",
            "    and r14d, 1",
            f"    mov {a0}, qword [rbp - 48]",
            f"    test {a0}, {a0}",
            "    jz .bd_pos",
            "    test r14d, r14d",
            "    jz .bd_chk_pdef",
            f"    xor {a1_32}, {a1_32}",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    mov qword [r12], rax",
            ".bd_chk_pdef:",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, 1",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    cmp rax, qword [pyapi__Py_NoneStruct]",
            "    je .bd_chk_kwdef",
            "    mov qword [rbp - 80], rax",
            f"    mov {a0}, rax",
            "    call qword [pyapi_PyTuple_Size]",
            "    mov qword [rbp - 144], rax",
            ".bd_chk_kwdef:",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, 2",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    cmp rax, qword [pyapi__Py_NoneStruct]",
            "    je .bd_pos",
            "    mov qword [rbp - 88], rax",
            ".bd_pos:",
            f"    mov {a0}, qword [rbp - 56]",
            "    call qword [pyapi_PyTuple_Size]",
            "    mov qword [rbp - 136], rax",
            "    mov r13d, dword [rbx + 20]",
            "    xor r15d, r15d",
            ".bd_pos_loop:",
            "    cmp r15, qword [rbp - 136]",
            "    jge .bd_pos_excess",
            "    cmp r15, r13",
            "    jge .bd_pos_excess",
            f"    mov {a0}, qword [rbp - 56]",
            f"    mov {a1}, r15",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    lea rcx, [r14 + r15]",
            "    mov qword [r12 + rcx*8], rax",
            "    inc r15",
            "    jmp .bd_pos_loop",
            ".bd_pos_excess:",
            "    mov eax, dword [rbx + 28]",
            "    test eax, 2",
            "    jnz .bd_do_vararg",
            "    cmp qword [rbp - 136], r13",
            "    jle .bd_init_kwarg",
            f"    mov {a0}, qword [pyapi_PyExc_TypeError]",
            f"    mov {a0}, qword [{a0}]",
            f"    lea {a1}, [{c_too_many}]",
            "    call qword [pyapi_PyErr_SetString]",
            "    jmp .bd_err",
            ".bd_do_vararg:",
            "    mov rax, qword [rbp - 136]",
            "    cmp rax, r13",
            "    jle .bd_empty_vararg",
            f"    mov {a0}, qword [rbp - 56]",
            f"    mov {a1}, r13",
            f"    mov {a2}, rax",
            "    call qword [pyapi_PyTuple_GetSlice]",
            "    jmp .bd_save_vararg",
            ".bd_empty_vararg:",
            f"    xor {a0_32}, {a0_32}",
            "    call qword [pyapi_PyTuple_New]",
            ".bd_save_vararg:",
            "    test rax, rax",
            "    jz .bd_err",
            "    mov qword [rbp - 96], rax",
            "    mov edx, dword [rbx + 24]",
            "    add edx, r13d",
            "    add edx, r14d",
            "    mov qword [r12 + rdx*8], rax",
            ".bd_init_kwarg:",
            "    mov eax, dword [rbx + 28]",
            "    test eax, 4",
            "    jz .bd_kwargs",
            "    call qword [pyapi_PyDict_New]",
            "    test rax, rax",
            "    jz .bd_err",
            "    mov qword [rbp - 104], rax",
            "    mov edx, dword [rbx + 24]",
            "    add edx, r13d",
            "    add edx, r14d",
            "    mov ecx, dword [rbx + 28]",
            "    shr ecx, 1",
            "    and ecx, 1",
            "    add edx, ecx",
            "    mov qword [r12 + rdx*8], rax",
            ".bd_kwargs:",
            "    mov rax, qword [rbp - 64]",
            "    test rax, rax",
            "    jz .bd_defaults",
            "    mov qword [rbp - 112], 0",
            ".bd_kw_loop:",
            f"    mov {a0}, qword [rbp - 64]",
            f"    lea {a1}, [rbp - 112]",
            f"    lea {a2}, [rbp - 120]",
            f"    lea {a3}, [rbp - 128]",
            "    call qword [pyapi_PyDict_Next]",
            "    test eax, eax",
            "    jz .bd_defaults",
            f"    mov {a0}, qword [rbp - 120]",
            "    call qword [pyapi_PyUnicode_AsUTF8]",
            "    test rax, rax",
            "    jz .bd_err",
            "    mov qword [rbp - 152], rax",
            "    mov r15d, dword [rbx + 16]",
            "    mov eax, dword [rbx + 24]",
            "    add eax, r13d",
            "    mov dword [rbp - 160], eax",
            ".bd_kw_find:",
            "    cmp r15d, dword [rbp - 160]",
            "    jge .bd_kw_not_found",
            "    lea rax, [r14 + r15]",
            "    shl rax, 4",
            f"    mov {a0}, qword [rbx + 40 + rax]",
            f"    mov {a1}, qword [rbp - 152]",
            "    call _pyfasm_cstr_eq",
            "    test eax, eax",
            "    jnz .bd_kw_found",
            "    inc r15d",
            "    jmp .bd_kw_find",
            ".bd_kw_found:",
            "    lea rcx, [r14 + r15]",
            "    cmp qword [r12 + rcx*8], 0",
            "    je .bd_kw_store",
            f"    mov {a0}, qword [pyapi_PyExc_TypeError]",
            f"    mov {a0}, qword [{a0}]",
            f"    lea {a1}, [{c_dup_kw}]",
            "    call qword [pyapi_PyErr_SetString]",
            "    jmp .bd_err",
            ".bd_kw_store:",
            "    mov rax, qword [rbp - 128]",
            "    mov qword [r12 + rcx*8], rax",
            "    jmp .bd_kw_loop",
            ".bd_kw_not_found:",
            f"    mov {a0}, qword [rbp - 104]",
            f"    test {a0}, {a0}",
            "    jz .bd_kw_unexpected",
            f"    mov {a1}, qword [rbp - 120]",
            f"    mov {a2}, qword [rbp - 128]",
            "    call qword [pyapi_PyDict_SetItem]",
            "    test eax, eax",
            "    js .bd_err",
            "    jmp .bd_kw_loop",
            ".bd_kw_unexpected:",
            f"    mov {a0}, qword [pyapi_PyExc_TypeError]",
            f"    mov {a0}, qword [{a0}]",
            f"    lea {a1}, [{c_unexp_kw}]",
            "    call qword [pyapi_PyErr_SetString]",
            "    jmp .bd_err",
            ".bd_defaults:",
            "    xor r15d, r15d",
            "    mov eax, dword [rbx + 24]",
            "    add eax, r13d",
            "    mov dword [rbp - 160], eax",
            ".bd_def_loop:",
            "    cmp r15d, dword [rbp - 160]",
            "    jge .bd_unbox",
            "    lea rcx, [r14 + r15]",
            "    cmp qword [r12 + rcx*8], 0",
            "    jne .bd_def_next",
            "    cmp r15d, r13d",
            "    jge .bd_kw_default",
            "    mov rax, r13",
            "    sub rax, qword [rbp - 144]",
            "    cmp r15, rax",
            "    jl .bd_missing_err",
            f"    mov {a0}, qword [rbp - 80]",
            f"    test {a0}, {a0}",
            "    jz .bd_missing_err",
            f"    mov {a1}, r15",
            f"    sub {a1}, rax",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    lea rcx, [r14 + r15]",
            "    mov qword [r12 + rcx*8], rax",
            "    jmp .bd_def_next",
            ".bd_kw_default:",
            f"    mov {a0}, qword [rbp - 88]",
            f"    test {a0}, {a0}",
            "    jz .bd_missing_err",
            "    lea r10, [r14 + r15]",
            "    shl r10, 4",
            f"    mov {a1}, qword [rbx + 40 + r10]",
            "    call qword [pyapi_PyDict_GetItemString]",
            "    test rax, rax",
            "    jz .bd_missing_err",
            "    lea rcx, [r14 + r15]",
            "    mov qword [r12 + rcx*8], rax",
            "    jmp .bd_def_next",
            ".bd_missing_err:",
            f"    mov {a0}, qword [pyapi_PyExc_TypeError]",
            f"    mov {a0}, qword [{a0}]",
            f"    lea {a1}, [{c_missing_arg}]",
            "    call qword [pyapi_PyErr_SetString]",
            "    jmp .bd_err",
            ".bd_def_next:",
            "    inc r15d",
            "    jmp .bd_def_loop",
            ".bd_unbox:",
            "    xor r15d, r15d",
            "    mov r13, qword [rbx + 32]",
            ".bd_ub_loop:",
            "    cmp r15, r13",
            "    jge .bd_invoke",
            "    mov rax, r15",
            "    shl rax, 4",
            "    mov rax, qword [rbx + 40 + rax + 8]",
            "    cmp eax, 4",
            "    je .bd_ub_next",
            f"    mov {a0}, qword [r12 + r15*8]",
            "    cmp eax, 1",
            "    je .bd_ub_int",
            "    cmp eax, 2",
            "    je .bd_ub_flt",
            "    call qword [pyapi_PyObject_IsTrue]",
            "    test eax, eax",
            "    js .bd_err",
            "    movzx eax, al",
            "    mov qword [r12 + r15*8], rax",
            "    jmp .bd_ub_next",
            ".bd_ub_int:",
            "    call qword [pyapi_PyLong_AsLongLong]",
            "    mov qword [r12 + r15*8], rax",
            "    cmp rax, -1",
            "    jne .bd_ub_next",
            "    call qword [pyapi_PyErr_Occurred]",
            "    test rax, rax",
            "    jnz .bd_err",
            "    jmp .bd_ub_next",
            ".bd_ub_flt:",
            "    call qword [pyapi_PyFloat_AsDouble]",
            "    movsd qword [r12 + r15*8], xmm0",
            "    call qword [pyapi_PyErr_Occurred]",
            "    test rax, rax",
            "    jnz .bd_err",
            ".bd_ub_next:",
            "    inc r15",
            "    jmp .bd_ub_loop",
            *bd_invoke_lines,
            "    movq r13, xmm0",
            "    mov r14, rax",
            "    mov r15, rdx",
            f"    mov {a0}, qword [rbp - 96]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 104]",
            "    call _pyfasm_xdecref",
            "    test r15, r15",
            "    jnz .bd_null_ret",
            "    mov eax, dword [rbx + 28]",
            "    shr eax, 8",
            "    and eax, 0xFF",
            "    cmp eax, 4",
            "    je .bd_ret_py",
            "    cmp eax, 1",
            "    je .bd_ret_i64",
            "    cmp eax, 2",
            "    je .bd_ret_f64",
            "    cmp eax, 3",
            "    je .bd_ret_bool",
            f"    mov {a0}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_Py_IncRef]",
            "    mov rax, qword [pyapi__Py_NoneStruct]",
            "    jmp .bd_ret",
            ".bd_ret_i64:",
            f"    mov {a0}, r14",
            "    call qword [pyapi_PyLong_FromLongLong]",
            "    jmp .bd_ret",
            ".bd_ret_f64:",
            "    movq xmm0, r13",
            "    call qword [pyapi_PyFloat_FromDouble]",
            "    jmp .bd_ret",
            ".bd_ret_bool:",
            f"    mov {a0_32}, r14d",
            "    call qword [pyapi_PyBool_FromLong]",
            "    jmp .bd_ret",
            ".bd_ret_py:",
            "    mov rax, r14",
            "    jmp .bd_ret",
            ".bd_err:",
            f"    mov {a0}, qword [rbp - 96]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 104]",
            "    call _pyfasm_xdecref",
            ".bd_null_ret:",
            "    xor eax, eax",
            ".bd_ret:",
            "    lea rsp, [rbp - 40]",
            "    pop r15",
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    pop rbp",
            "    ret",
            "",
            "_pyfasm_int_floordiv:",
            *opt_sub(sub0),
            f"    test {a1}, {a1}",
            "    jz .fd_zero",
            f"    mov r8, {a1}",
            f"    mov rax, {a0}",
            "    cqo",
            "    idiv r8",
            "    test rdx, rdx",
            "    jz .fd_ok",
            "    xor rdx, r8",
            "    jns .fd_ok",
            "    dec rax",
            ".fd_ok:",
            "    xor edx, edx",
            *opt_add(sub0),
            "    ret",
            ".fd_zero:",
            f"    mov {a0}, qword [pyapi_PyExc_ZeroDivisionError]",
            f"    mov {a0}, qword [{a0}]",
            f"    lea {a1}, [{c_zero_div}]",
            "    call qword [pyapi_PyErr_SetString]",
            "    xor eax, eax",
            "    mov edx, 1",
            *opt_add(sub0),
            "    ret",
            "",
            "_pyfasm_int_mod:",
            *opt_sub(sub0),
            f"    test {a1}, {a1}",
            "    jz .im_zero",
            f"    mov r8, {a1}",
            f"    mov rax, {a0}",
            "    cqo",
            "    idiv r8",
            "    mov rax, rdx",
            "    test rax, rax",
            "    jz .im_ok",
            "    mov r9, rax",
            "    xor r9, r8",
            "    jns .im_ok",
            "    add rax, r8",
            ".im_ok:",
            "    xor edx, edx",
            *opt_add(sub0),
            "    ret",
            ".im_zero:",
            f"    mov {a0}, qword [pyapi_PyExc_ZeroDivisionError]",
            f"    mov {a0}, qword [{a0}]",
            f"    lea {a1}, [{c_zero_div}]",
            "    call qword [pyapi_PyErr_SetString]",
            "    xor eax, eax",
            "    mov edx, 1",
            *opt_add(sub0),
            "    ret",
            "",
            "_pyfasm_import_from:",
            "    push rbp",
            "    mov rbp, rsp",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            "    push r15",
            f"    sub rsp, {self._frame_sub(64, saved_regs=5)}",
            f"    mov rbx, {a0}",
            f"    mov r12, {a1}",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    test rax, rax",
            "    jnz .if_ret",
            "    xor eax, eax",
            "    mov qword [rbp - 48], rax",
            "    mov qword [rbp - 56], rax",
            "    mov qword [rbp - 64], rax",
            f"    lea {a0}, [rbp - 48]",
            f"    lea {a1}, [rbp - 56]",
            f"    lea {a2}, [rbp - 64]",
            "    call qword [pyapi_PyErr_Fetch]",
            f"    mov {a0}, qword [rbp - 48]",
            f"    test {a0}, {a0}",
            "    jz .if_restore_err",
            f"    mov {a1}, qword [pyapi_PyExc_AttributeError]",
            f"    mov {a1}, qword [{a1}]",
            "    call qword [pyapi_PyErr_GivenExceptionMatches]",
            "    test eax, eax",
            "    jz .if_restore_err",
            f"    mov {a0}, rbx",
            f"    lea {a1}, [{c_dunder_name}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    test rax, rax",
            "    jz .if_clear_import_err",
            "    mov r13, rax",
            f"    lea {a0}, [{c_dot}]",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .if_drop13_import_err",
            "    mov r14, rax",
            f"    mov {a0}, r13",
            f"    mov {a1}, r14",
            "    call qword [pyapi_PyUnicode_Concat]",
            "    mov r15, rax",
            f"    mov {a0}, r14",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, r13",
            "    call _pyfasm_xdecref",
            "    test r15, r15",
            "    jz .if_clear_import_err",
            f"    mov {a0}, r12",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .if_drop15_import_err",
            "    mov r14, rax",
            f"    mov {a0}, r15",
            f"    mov {a1}, r14",
            "    call qword [pyapi_PyUnicode_Concat]",
            "    mov r13, rax",
            f"    mov {a0}, r14",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, r15",
            "    call _pyfasm_xdecref",
            "    test r13, r13",
            "    jz .if_clear_import_err",
            f"    lea {a0}, [{c_modules}]",
            "    call qword [pyapi_PySys_GetObject]",
            "    test rax, rax",
            "    jz .if_drop13_import_err",
            f"    mov {a0}, rax",
            f"    mov {a1}, r13",
            "    call qword [pyapi_PyObject_GetItem]",
            "    mov r14, rax",
            f"    mov {a0}, r13",
            "    call _pyfasm_xdecref",
            "    test r14, r14",
            "    jz .if_clear_import_err",
            f"    mov {a0}, qword [rbp - 48]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 56]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 64]",
            "    call _pyfasm_xdecref",
            "    mov rax, r14",
            "    jmp .if_ret",
            ".if_drop15_import_err:",
            f"    mov {a0}, r15",
            "    call _pyfasm_xdecref",
            "    jmp .if_clear_import_err",
            ".if_drop13_import_err:",
            f"    mov {a0}, r13",
            "    call _pyfasm_xdecref",
            ".if_clear_import_err:",
            "    call qword [pyapi_PyErr_Clear]",
            f"    mov {a0}, qword [rbp - 48]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 56]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 64]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [pyapi_PyExc_ImportError]",
            f"    mov {a0}, qword [{a0}]",
            f"    mov {a1}, r12",
            "    call qword [pyapi_PyErr_SetString]",
            "    xor eax, eax",
            "    jmp .if_ret",
            ".if_restore_err:",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, qword [rbp - 56]",
            f"    mov {a2}, qword [rbp - 64]",
            "    call qword [pyapi_PyErr_Restore]",
            "    xor eax, eax",
            ".if_ret:",
            "    lea rsp, [rbp - 40]",
            "    pop r15",
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    pop rbp",
            "    ret",
        ]

    def _emit_metapath_helpers(self, prog: ir.IRProgram) -> List[str]:
        """Emit in-binary `sys.meta_path` Finder/Loader for multi-module `IRProgram`."""
        a0, a1, a2 = self._a(0), self._a(1), self._a(2)
        a0_32, a1_32, a2_32 = self._a32(0), self._a32(1), self._a32(2)

        sub1 = self._align_sub(1)
        sub2 = self._align_sub(2)
        sub3 = self._align_sub(3)
        sub4 = self._align_sub(4)
        sub5 = self._align_sub(5)
        sub0 = self._align_sub(0)
        mp_fs_sub = self._frame_sub(96, saved_regs=5, extra_stack_args=0)
        mp_inst_sub = self._frame_sub(56, saved_regs=4, extra_stack_args=0)
        bst_sub = self._frame_sub(72, saved_regs=5, extra_stack_args=0)
        gd_sub = self._frame_sub(64, saved_regs=4, extra_stack_args=0)
        ift_sub = self._frame_sub(64, saved_regs=4, extra_stack_args=1 if self._shadow else 0)

        def opt_sub(n: int) -> List[str]:
            return [f"    sub rsp, {n}"] if n else []

        def opt_add(n: int) -> List[str]:
            return [f"    add rsp, {n}"] if n else []

        c_imp_mach = self._cstr("importlib.machinery")
        c_modspec = self._cstr("ModuleSpec")
        c_origin = self._cstr("origin")
        c_ispkg = self._cstr("is_package")
        c_setfileattr = self._cstr("_set_fileattr")
        c_sublocs = self._cstr("submodule_search_locations")
        c_types = self._cstr("types")
        c_sns = self._cstr("SimpleNamespace")
        c_findspec = self._cstr("find_spec")
        c_createmod = self._cstr("create_module")
        c_execmod = self._cstr("exec_module")
        c_getdata = self._cstr("get_data")
        c_sys_mp = self._cstr("meta_path")
        c_ft_name = self._cstr("PyFasmFunction")
        c_gt_name = self._cstr("PyFasmGenerator")
        c_ct_name = self._cstr("PyFasmCoroutine")
        c_ft_call = self._cstr("__call__")
        c_ft_get = self._cstr("__get__")
        c_gt_iter = self._cstr("__iter__")
        c_gt_next = self._cstr("__next__")
        c_gt_send = self._cstr("send")
        c_gt_throw = self._cstr("throw")
        c_gt_close = self._cstr("close")
        c_ct_await = self._cstr("__await__")
        c_col_abc = self._cstr("collections.abc")
        c_coro_abc = self._cstr("Coroutine")
        c_reg_attr = self._cstr("register")
        c_ft_type = self._cstr("type")
        c_ft_cfunc = self._cstr("_cfunc")
        c_open = self._cstr("open")
        c_rb = self._cstr("rb")
        c_read = self._cstr("read")
        c_close = self._cstr("close")
        c_dunder_compiled = self._cstr("__compiled__")
        c_functype_attr = self._cstr("FunctionType")
        c_dunder_builtins = self._cstr("__builtins__")
        c_exec_fn = self._cstr("exec")
        c_wrap_attr = self._cstr("_wrap")
        c_wrap_src = self._cstr(
            "import sys as _s, types as _t, keyword as _k\n"
            "_C = {}\n"
            "def _wrap(cf, mn, pn, po_n, pt_n, ko_n, fl, ps, dc, env=None):\n"
            "    u = ps[1:] if (fl & 1) else ps\n"
            "    if not all(isinstance(x, str) and x.isidentifier() and not _k.iskeyword(x) for x in u):\n"
            "        return cf\n"
            "    key = (po_n, pt_n, ko_n, fl, u)\n"
            "    mk = _C.get(key)\n"
            "    if mk is None:\n"
            "        po = u[:po_n]\n"
            "        pk = u[po_n:pt_n]\n"
            "        ko = u[pt_n:pt_n + ko_n]\n"
            "        i = pt_n + ko_n\n"
            "        va = u[i] if (fl & 2) else None\n"
            "        if fl & 2:\n"
            "            i += 1\n"
            "        ka = u[i] if (fl & 4) else None\n"
            "        v = '__pyfasm_cf'\n"
            "        us = set(u)\n"
            "        while v in us:\n"
            "            v = '_' + v\n"
            "        sg = list(po)\n"
            "        ca = list(po)\n"
            "        if po:\n"
            "            sg.append('/')\n"
            "        sg.extend(pk)\n"
            "        ca.extend(pk)\n"
            "        if va is not None:\n"
            "            sg.append('*' + va)\n"
            "            ca.append('*' + va)\n"
            "        elif ko:\n"
            "            sg.append('*')\n"
            "        for x in ko:\n"
            "            sg.append(x)\n"
            "            ca.append(f'{x}={x}')\n"
            "        if ka is not None:\n"
            "            sg.append('**' + ka)\n"
            "            ca.append('**' + ka)\n"
            "        src = 'def _mk(' + v + '):\\n    def _f(' + ', '.join(sg) + '):\\n        return ' + v + '(' + ', '.join(ca) + ')\\n    return _f\\n'\n"
            "        ns = {}\n"
            "        exec(src, ns)\n"
            "        mk = ns['_mk']\n"
            "        _C[key] = mk\n"
            "    raw = mk(cf)\n"
            "    co = raw.__code__\n"
            "    if co.co_name != pn:\n"
            "        co = co.replace(co_name=pn)\n"
            "    mod = _s.modules.get(mn) if mn else None\n"
            "    if mod is not None:\n"
            "        g = mod.__dict__\n"
            "        if '__builtins__' not in g:\n"
            "            g['__builtins__'] = __builtins__\n"
            "    else:\n"
            "        g = {'__builtins__': __builtins__}\n"
            "    slf = env if (isinstance(env, tuple) and len(env) == 3) else getattr(cf, '__self__', None)\n"
            "    pd = slf[1] if (isinstance(slf, tuple) and len(slf) == 3) else None\n"
            "    kd = slf[2] if (isinstance(slf, tuple) and len(slf) == 3) else None\n"
            "    fn = _t.FunctionType(co, g, pn, pd, raw.__closure__)\n"
            "    if kd is not None:\n"
            "        fn.__kwdefaults__ = kd\n"
            "    fn.__qualname__ = pn\n"
            "    if mn:\n"
            "        fn.__module__ = mn\n"
            "    if dc is not None:\n"
            "        fn.__doc__ = dc\n"
            "    return fn\n"
        )
        uses_coro = any(
            isinstance(inst, ir.MakeGenerator) and inst.is_coroutine
            for fn in prog.all_functions.values()
            for blk in fn.blocks.values()
            for inst in blk.instructions
        )

        # Store descriptor tables in pools data section (W^X safe across PE64/ELF64/MachO64).
        self._mp_table_labels = (
            (c_ft_call, c_ft_get),
            (c_gt_iter, c_gt_next, c_gt_send, c_gt_throw, c_gt_close, c_ct_await),
        )

        lines: List[str] = [
            "_pyfasm_lookup_mod_entry:",
            "    push rbx",
            "    push r12",
            *opt_sub(sub2),
            f"    mov rbx, {a0}",
            "    lea r12, [pyfasm_compiled_modules_table]",
            ".lme_loop:",
            f"    mov {a1}, qword [r12]",
            f"    test {a1}, {a1}",
            "    jz .lme_none",
            f"    mov {a0}, rbx",
            "    call _pyfasm_cstr_eq",
            "    test eax, eax",
            "    jnz .lme_found",
            "    add r12, 48",
            "    jmp .lme_loop",
            ".lme_found:",
            "    mov rax, r12",
            "    jmp .lme_done",
            ".lme_none:",
            "    xor eax, eax",
            ".lme_done:",
            *opt_add(sub2),
            "    pop r12",
            "    pop rbx",
            "    ret",
            "",
            "_pyfasm_mp_find_spec:",
            "    push rbp",
            "    mov rbp, rsp",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            "    push r15",
            *opt_sub(mp_fs_sub),
            "    mov qword [rbp - 48], 0",
            "    mov qword [rbp - 56], 0",
            "    mov qword [rbp - 64], 0",
            "    mov qword [rbp - 72], 0",
            "    mov qword [rbp - 80], 0",
            "    mov qword [rbp - 88], 0",
            f"    mov qword [rbp - 96], {a1}",
            f"    mov {a0}, {a1}",
            "    call qword [pyapi_PyTuple_Size]",
            "    cmp rax, 1",
            "    jl .mp_fs_none",
            f"    mov {a0}, qword [rbp - 96]",
            f"    xor {a1_32}, {a1_32}",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    mov rbx, rax",
            "    mov qword [rbp - 48], rbx",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_PyUnicode_AsUTF8]",
            "    test rax, rax",
            "    jz .mp_fs_err",
            f"    mov {a0}, rax",
            "    call _pyfasm_lookup_mod_entry",
            "    test rax, rax",
            "    jz .mp_fs_none",
            "    mov qword [rbp - 56], rax",
            "    mov r14, rax",
            f"    lea {a0}, [{c_imp_mach}]",
            "    call qword [pyapi_PyImport_ImportModule]",
            "    test rax, rax",
            "    jz .mp_fs_err",
            "    mov r15, rax",
            f"    mov {a0}, rax",
            f"    lea {a1}, [{c_modspec}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    mov qword [rbp - 64], rax",
            f"    mov {a0}, r15",
            "    call qword [pyapi_Py_DecRef]",
            "    cmp qword [rbp - 64], 0",
            "    jz .mp_fs_err",
            f"    mov {a0}, 2",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .mp_fs_err",
            "    mov qword [rbp - 72], rax",
            f"    mov {a0}, qword [rbp - 48]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, qword [rbp - 72]",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, qword [rbp - 48]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [pyfasm_mp_loader]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, qword [rbp - 72]",
            f"    mov {a1}, 1",
            f"    mov {a2}, qword [pyfasm_mp_loader]",
            "    call qword [pyapi_PyTuple_SetItem]",
            "    call qword [pyapi_PyDict_New]",
            "    test rax, rax",
            "    jz .mp_fs_err",
            "    mov qword [rbp - 80], rax",
            f"    mov {a0}, qword [r14 + 24]",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .mp_fs_err",
            "    mov r15, rax",
            f"    mov {a0}, qword [pyfasm_rt_dir_pyobj]",
            f"    mov {a1}, r15",
            "    call qword [pyapi_PyUnicode_Concat]",
            "    mov r12, rax",
            f"    mov {a0}, r15",
            "    call qword [pyapi_Py_DecRef]",
            "    test r12, r12",
            "    jz .mp_fs_err",
            f"    mov {a0}, qword [rbp - 80]",
            f"    lea {a1}, [{c_origin}]",
            f"    mov {a2}, r12",
            "    call qword [pyapi_PyDict_SetItemString]",
            "    mov r15d, eax",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            "    test r15d, r15d",
            "    js .mp_fs_err",
            f"    mov {a0}, qword [r14 + 32]",
            "    call qword [pyapi_PyBool_FromLong]",
            "    test rax, rax",
            "    jz .mp_fs_err",
            "    mov r12, rax",
            f"    mov {a0}, qword [rbp - 80]",
            f"    lea {a1}, [{c_ispkg}]",
            f"    mov {a2}, r12",
            "    call qword [pyapi_PyDict_SetItemString]",
            "    mov r15d, eax",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            "    test r15d, r15d",
            "    js .mp_fs_err",
            f"    mov {a0}, qword [rbp - 64]",
            f"    mov {a1}, qword [rbp - 72]",
            f"    mov {a2}, qword [rbp - 80]",
            "    call qword [pyapi_PyObject_Call]",
            "    test rax, rax",
            "    jz .mp_fs_err",
            "    mov qword [rbp - 88], rax",
            f"    mov {a0_32}, 1",
            "    call qword [pyapi_PyBool_FromLong]",
            "    test rax, rax",
            "    jz .mp_fs_err",
            "    mov rbx, rax",
            f"    mov {a0}, qword [rbp - 88]",
            f"    lea {a1}, [{c_setfileattr}]",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyObject_SetAttrString]",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    cmp qword [r14 + 32], 0",
            "    je .mp_fs_ok",
            f"    mov {a0}, qword [r14 + 40]",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .mp_fs_err",
            "    mov r15, rax",
            f"    mov {a0}, qword [pyfasm_rt_dir_pyobj]",
            f"    mov {a1}, r15",
            "    call qword [pyapi_PyUnicode_Concat]",
            "    mov r12, rax",
            f"    mov {a0}, r15",
            "    call qword [pyapi_Py_DecRef]",
            "    test r12, r12",
            "    jz .mp_fs_err",
            f"    mov {a0}, 1",
            "    call qword [pyapi_PyList_New]",
            "    test rax, rax",
            "    jz .mp_fs_drop_p",
            "    mov r13, rax",
            f"    mov {a0}, r13",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, r12",
            "    call qword [pyapi_PyList_SetItem]",
            f"    mov {a0}, qword [rbp - 88]",
            f"    lea {a1}, [{c_sublocs}]",
            f"    mov {a2}, r13",
            "    call qword [pyapi_PyObject_SetAttrString]",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            "    jmp .mp_fs_ok",
            ".mp_fs_drop_p:",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            "    jmp .mp_fs_err",
            ".mp_fs_ok:",
            "    mov rax, qword [rbp - 88]",
            "    mov qword [rbp - 88], 0",
            "    jmp .mp_fs_cleanup",
            ".mp_fs_none:",
            f"    mov {a0}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_Py_IncRef]",
            "    mov rax, qword [pyapi__Py_NoneStruct]",
            "    jmp .mp_fs_cleanup",
            ".mp_fs_err:",
            "    xor eax, eax",
            ".mp_fs_cleanup:",
            "    mov rbx, rax",
            f"    mov {a0}, qword [rbp - 88]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 80]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 72]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 64]",
            "    call _pyfasm_xdecref",
            "    mov rax, rbx",
            "    lea rsp, [rbp - 40]",
            "    pop r15",
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    pop rbp",
            "    ret",
            "",
            "_pyfasm_mp_create_module:",
            *opt_sub(sub0),
            f"    mov {a0}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_Py_IncRef]",
            "    mov rax, qword [pyapi__Py_NoneStruct]",
            *opt_add(sub0),
            "    ret",
            "",
            "_pyfasm_mp_get_data:",
            "    ; Loader.get_data(path) -> bytes via builtins.open(path, 'rb')",
            "    push rbp",
            "    mov rbp, rsp",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            *opt_sub(gd_sub),
            "    mov qword [rbp - 40], 0",  # path_obj
            "    mov qword [rbp - 48], 0",  # file_obj
            "    mov qword [rbp - 56], 0",  # rb_str / data
            "    mov qword [rbp - 64], 0",  # args / empty_tup
            f"    mov {a0}, {a1}",
            f"    xor {a1_32}, {a1_32}",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    test rax, rax",
            "    jz .gd_err",
            "    mov qword [rbp - 40], rax",
            f"    xor {a0_32}, {a0_32}",
            f"    lea {a1}, [{c_open}]",
            "    call _pyfasm_get_global_in",
            "    test rax, rax",
            "    jz .gd_err",
            "    mov rbx, rax",  # builtins.open
            f"    lea {a0}, [{c_rb}]",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    mov r12, rax",
            "    test r12, r12",
            "    jz .gd_drop_open",
            f"    mov {a0}, 2",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .gd_drop_rb",
            "    mov r13, rax",
            f"    mov {a0}, qword [rbp - 40]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, r13",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, qword [rbp - 40]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, r13",
            f"    mov {a1}, 1",
            f"    mov {a2}, r12",  # steals r12 ref
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, rbx",
            f"    mov {a1}, r13",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyObject_Call]",
            "    mov qword [rbp - 48], rax",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    cmp qword [rbp - 48], 0",
            "    jz .gd_err",
            f"    xor {a0_32}, {a0_32}",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .gd_close_err",
            "    mov qword [rbp - 64], rax",
            f"    mov {a0}, qword [rbp - 48]",
            f"    lea {a1}, [{c_read}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    test rax, rax",
            "    jz .gd_close_err",
            "    mov r14, rax",
            f"    mov {a0}, r14",
            f"    mov {a1}, qword [rbp - 64]",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyObject_Call]",
            "    mov qword [rbp - 56], rax",
            f"    mov {a0}, r14",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, qword [rbp - 48]",
            f"    lea {a1}, [{c_close}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    test rax, rax",
            "    jz .gd_done_noclose",
            "    mov r14, rax",
            f"    mov {a0}, r14",
            f"    mov {a1}, qword [rbp - 64]",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyObject_Call]",
            f"    mov {a0}, rax",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, r14",
            "    call qword [pyapi_Py_DecRef]",
            "    jmp .gd_done_noclose",
            ".gd_close_err:",
            f"    mov {a0}, qword [rbp - 48]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 64]",
            "    call _pyfasm_xdecref",
            "    jmp .gd_err",
            ".gd_done_noclose:",
            f"    mov {a0}, qword [rbp - 48]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 64]",
            "    call _pyfasm_xdecref",
            "    mov rax, qword [rbp - 56]",
            "    jmp .gd_ret",
            ".gd_drop_rb:",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            ".gd_drop_open:",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            ".gd_err:",
            "    xor eax, eax",
            ".gd_ret:",
            "    lea rsp, [rbp - 32]",
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    pop rbp",
            "    ret",
            "",
            "_pyfasm_mp_exec_module:",
            "    push rbx",
            "    push r12",
            "    push r13",
            *opt_sub(sub3),
            f"    mov {a0}, {a1}",
            f"    xor {a1_32}, {a1_32}",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    test rax, rax",
            "    jz .mp_em_err",
            "    mov rbx, rax",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_PyModule_GetName]",
            "    test rax, rax",
            "    jz .mp_em_err",
            f"    mov {a0}, rax",
            "    call _pyfasm_lookup_mod_entry",
            "    test rax, rax",
            "    jz .mp_em_ok",
            "    mov r12, rax",
            "    mov r13, qword [r12 + 16]",
            f"    mov {a0}, qword [r13]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_IncRef]",
            "    mov qword [r13], rbx",
            f"    lea {a0}, [{c_dunder_compiled}]",
            "    call qword [pyapi_PySys_GetObject]",
            "    test rax, rax",
            "    jz .mp_em_run",
            f"    mov {a0}, rbx",
            f"    lea {a1}, [{c_dunder_compiled}]",
            f"    mov {a2}, rax",
            "    call qword [pyapi_PyObject_SetAttrString]",
            ".mp_em_run:",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_PyModule_GetDict]",
            "    test rax, rax",
            "    jz .mp_em_call",
            "    mov r13, rax",
            "    call qword [pyapi_PyEval_GetBuiltins]",
            "    test rax, rax",
            "    jz .mp_em_call",
            f"    mov {a0}, r13",
            f"    lea {a1}, [{c_dunder_builtins}]",
            f"    mov {a2}, rax",
            "    call qword [pyapi_PyDict_SetItemString]",
            ".mp_em_call:",
            "    call qword [r12 + 8]",
            "    test rdx, rdx",
            "    jnz .mp_em_err",
            ".mp_em_ok:",
            f"    mov {a0}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_Py_IncRef]",
            "    mov rax, qword [pyapi__Py_NoneStruct]",
            *opt_add(sub3),
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            ".mp_em_err:",
            "    xor eax, eax",
            *opt_add(sub3),
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            "",
            "_pyfasm_install_metapath:",
            "    push rbp",
            "    mov rbp, rsp",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            *opt_sub(mp_inst_sub),
            "    mov qword [rbp - 40], 0",
            "    mov qword [rbp - 48], 0",
            "    mov qword [rbp - 56], 0",
            f"    lea {a0}, [{c_types}]",
            "    call qword [pyapi_PyImport_ImportModule]",
            "    test rax, rax",
            "    jz .imp_err",
            "    mov rbx, rax",
            f"    mov {a0}, rbx",
            f"    lea {a1}, [{c_sns}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    mov qword [rbp - 40], rax",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    cmp qword [rbp - 40], 0",
            "    jz .imp_err",
            f"    xor {a0_32}, {a0_32}",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .imp_err",
            "    mov qword [rbp - 56], rax",
            "    call qword [pyapi_PyDict_New]",
            "    test rax, rax",
            "    jz .imp_err",
            "    mov qword [rbp - 48], rax",
            f"    lea {a0}, [_pymdef_mp_create_module]",
            f"    xor {a1_32}, {a1_32}",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyCFunction_NewEx]",
            "    test rax, rax",
            "    jz .imp_err",
            "    mov rbx, rax",
            f"    mov {a0}, qword [rbp - 48]",
            f"    lea {a1}, [{c_createmod}]",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyDict_SetItemString]",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            f"    lea {a0}, [_pymdef_mp_exec_module]",
            f"    xor {a1_32}, {a1_32}",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyCFunction_NewEx]",
            "    test rax, rax",
            "    jz .imp_err",
            "    mov rbx, rax",
            f"    mov {a0}, qword [rbp - 48]",
            f"    lea {a1}, [{c_execmod}]",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyDict_SetItemString]",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            f"    lea {a0}, [_pymdef_mp_get_data]",
            f"    xor {a1_32}, {a1_32}",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyCFunction_NewEx]",
            "    test rax, rax",
            "    jz .imp_err",
            "    mov rbx, rax",
            f"    mov {a0}, qword [rbp - 48]",
            f"    lea {a1}, [{c_getdata}]",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyDict_SetItemString]",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, qword [rbp - 40]",
            f"    mov {a1}, qword [rbp - 56]",
            f"    mov {a2}, qword [rbp - 48]",
            "    call qword [pyapi_PyObject_Call]",
            "    mov r12, rax",
            f"    mov {a0}, qword [rbp - 48]",
            "    call qword [pyapi_Py_DecRef]",
            "    mov qword [rbp - 48], 0",
            "    test r12, r12",
            "    jz .imp_err",
            "    mov qword [pyfasm_mp_loader], r12",
            "    call qword [pyapi_PyDict_New]",
            "    test rax, rax",
            "    jz .imp_err",
            "    mov qword [rbp - 48], rax",
            f"    lea {a0}, [_pymdef_mp_find_spec]",
            f"    xor {a1_32}, {a1_32}",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyCFunction_NewEx]",
            "    test rax, rax",
            "    jz .imp_err",
            "    mov rbx, rax",
            f"    mov {a0}, qword [rbp - 48]",
            f"    lea {a1}, [{c_findspec}]",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyDict_SetItemString]",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, qword [rbp - 40]",
            f"    mov {a1}, qword [rbp - 56]",
            f"    mov {a2}, qword [rbp - 48]",
            "    call qword [pyapi_PyObject_Call]",
            "    test rax, rax",
            "    jz .imp_err",
            "    mov r13, rax",
            f"    lea {a0}, [{c_sys_mp}]",
            "    call qword [pyapi_PySys_GetObject]",
            "    test rax, rax",
            "    jz .imp_drop_finder",
            f"    mov {a0}, rax",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, r13",
            "    call qword [pyapi_PyList_Insert]",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            "    xor ebx, ebx",
            "    jmp .imp_clean",
            ".imp_drop_finder:",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            ".imp_err:",
            "    mov ebx, -1",
            ".imp_clean:",
            f"    mov {a0}, qword [rbp - 48]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 56]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 40]",
            "    call _pyfasm_xdecref",
            "    test ebx, ebx",
            "    jnz .imp_ret",
            "    call _pyfasm_init_func_type",
            "    mov ebx, eax",
            ".imp_ret:",
            "    mov eax, ebx",
            "    lea rsp, [rbp - 32]",
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    pop rbp",
            "    ret",
            "",
            "_pyfasm_fobj_call:",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            *opt_sub(sub4),
            f"    mov rbx, {a1}",
            f"    mov r12, {a2}",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_PyTuple_Size]",
            "    cmp rax, 1",
            "    jl .fc_err",
            "    mov r14, rax",
            f"    mov {a0}, rbx",
            f"    xor {a1_32}, {a1_32}",
            "    call qword [pyapi_PyTuple_GetItem]",
            f"    mov {a0}, rax",
            f"    lea {a1}, [{c_ft_cfunc}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    test rax, rax",
            "    jz .fc_err",
            "    mov r13, rax",
            f"    mov {a0}, rbx",
            f"    mov {a1}, 1",
            f"    mov {a2}, r14",
            "    call qword [pyapi_PyTuple_GetSlice]",
            "    test rax, rax",
            "    jz .fc_drop_cf",
            "    mov r14, rax",
            f"    mov {a0}, r13",
            f"    mov {a1}, r14",
            f"    mov {a2}, r12",
            "    call qword [pyapi_PyObject_Call]",
            "    mov rbx, rax",
            f"    mov {a0}, r14",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            "    mov rax, rbx",
            *opt_add(sub4),
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            ".fc_drop_cf:",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            ".fc_err:",
            "    xor eax, eax",
            *opt_add(sub4),
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    ret",
            "",
            "_pyfasm_fobj_get:",
            "    push rbx",
            "    push r12",
            *opt_sub(sub2),
            f"    mov rbx, {a1}",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_PyTuple_Size]",
            "    cmp rax, 2",
            "    jl .fg_err",
            f"    mov {a0}, rbx",
            f"    xor {a1_32}, {a1_32}",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    mov r12, rax",
            f"    mov {a0}, rbx",
            f"    mov {a1}, 1",
            "    call qword [pyapi_PyTuple_GetItem]",
            "    cmp rax, qword [pyapi__Py_NoneStruct]",
            "    je .fg_unbound",
            f"    mov {a0}, r12",
            f"    mov {a1}, rax",
            "    call qword [pyapi_PyMethod_New]",
            *opt_add(sub2),
            "    pop r12",
            "    pop rbx",
            "    ret",
            ".fg_unbound:",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_IncRef]",
            "    mov rax, r12",
            *opt_add(sub2),
            "    pop r12",
            "    pop rbx",
            "    ret",
            ".fg_err:",
            "    xor eax, eax",
            *opt_add(sub2),
            "    pop r12",
            "    pop rbx",
            "    ret",
            "",
            "_pyfasm_build_simple_type:",
            "    push rbp",
            "    mov rbp, rsp",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            "    push r15",
            *opt_sub(bst_sub),
            f"    mov r12, {a0}",
            f"    mov r13, {a1}",
            "    mov qword [rbp - 48], 0",
            "    mov qword [rbp - 56], 0",
            "    mov qword [rbp - 64], 0",
            "    mov qword [rbp - 72], 0",
            "    call qword [pyapi_PyDict_New]",
            "    test rax, rax",
            "    jz .bst_err",
            "    mov qword [rbp - 48], rax",
            ".bst_loop:",
            "    cmp qword [r13], 0",
            "    je .bst_build",
            f"    mov {a0}, qword [r13 + 8]",
            f"    xor {a1_32}, {a1_32}",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyCFunction_NewEx]",
            "    test rax, rax",
            "    jz .bst_err",
            "    mov rbx, rax",
            f"    mov {a0}, rax",
            "    call qword [pyapi_PyInstanceMethod_New]",
            "    mov r14, rax",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    test r14, r14",
            "    jz .bst_err",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, qword [r13]",
            f"    mov {a2}, r14",
            "    call qword [pyapi_PyDict_SetItemString]",
            "    mov r15d, eax",
            f"    mov {a0}, r14",
            "    call qword [pyapi_Py_DecRef]",
            "    test r15d, r15d",
            "    js .bst_err",
            "    add r13, 16",
            "    jmp .bst_loop",
            ".bst_build:",
            f"    xor {a0_32}, {a0_32}",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .bst_err",
            "    mov qword [rbp - 56], rax",
            f"    mov {a0}, r12",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .bst_err",
            "    mov qword [rbp - 64], rax",
            f"    mov {a0}, 3",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .bst_err",
            "    mov qword [rbp - 72], rax",
            f"    mov {a0}, qword [rbp - 64]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, qword [rbp - 72]",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, qword [rbp - 64]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [rbp - 56]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, qword [rbp - 72]",
            f"    mov {a1}, 1",
            f"    mov {a2}, qword [rbp - 56]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [rbp - 48]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, qword [rbp - 72]",
            f"    mov {a1}, 2",
            f"    mov {a2}, qword [rbp - 48]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    xor {a0_32}, {a0_32}",
            f"    lea {a1}, [{c_ft_type}]",
            "    call _pyfasm_get_global_in",
            "    test rax, rax",
            "    jz .bst_err",
            "    mov rbx, rax",
            f"    mov {a0}, rax",
            f"    mov {a1}, qword [rbp - 72]",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyObject_Call]",
            "    mov r14, rax",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    jmp .bst_clean",
            ".bst_err:",
            "    xor r14d, r14d",
            ".bst_clean:",
            f"    mov {a0}, qword [rbp - 72]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 64]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 56]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 48]",
            "    call _pyfasm_xdecref",
            "    mov rax, r14",
            "    lea rsp, [rbp - 40]",
            "    pop r15",
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    pop rbp",
            "    ret",
            "",
            "_pyfasm_init_func_type:",
            "    push rbp",
            "    mov rbp, rsp",
            "    push rbx",
            "    push r12",
            "    push r13",
            "    push r14",
            f"    sub rsp, {ift_sub}",
            "    xor eax, eax",
            "    mov qword [rbp - 40], rax",
            "    mov qword [rbp - 48], rax",
            "    mov qword [rbp - 56], rax",
            "    mov qword [rbp - 64], rax",
            f"    lea {a0}, [{c_types}]",
            "    call qword [pyapi_PyImport_ImportModule]",
            "    test rax, rax",
            "    jz .ift_err",
            "    mov rbx, rax",
            f"    mov {a0}, rbx",
            f"    lea {a1}, [{c_functype_attr}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    mov qword [pyfasm_func_type_obj], rax",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            "    cmp qword [pyfasm_func_type_obj], 0",
            "    je .ift_err",
            "    call qword [pyapi_PyDict_New]",
            "    test rax, rax",
            "    jz .ift_err",
            "    mov qword [rbp - 40], rax",
            "    call qword [pyapi_PyEval_GetBuiltins]",
            "    test rax, rax",
            "    jz .ift_err",
            "    mov rbx, rax",
            f"    mov {a0}, qword [rbp - 40]",
            f"    lea {a1}, [{c_dunder_builtins}]",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyDict_SetItemString]",
            "    test eax, eax",
            "    js .ift_err",
            "    cmp qword [pyapi_opt_PyRun_StringFlags], 0",
            "    jz .ift_fallback_exec",
            f"    lea {a0}, [{c_wrap_src}]",
            f"    mov {a1_32}, 257",
            f"    mov {a2}, qword [rbp - 40]",
            f"    mov {self._a(3)}, qword [rbp - 40]",
            *(
                ["    mov qword [rsp + 32], 0"]
                if self._shadow
                else [f"    xor {self._a32(4)}, {self._a32(4)}"]
            ),
            "    call qword [pyapi_opt_PyRun_StringFlags]",
            "    jmp .ift_exec_done",
            ".ift_fallback_exec:",
            f"    mov {a0}, rbx",
            f"    lea {a1}, [{c_exec_fn}]",
            "    call qword [pyapi_PyDict_GetItemString]",
            "    test rax, rax",
            "    jz .ift_err",
            "    mov qword [rbp - 48], rax",
            f"    lea {a0}, [{c_wrap_src}]",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .ift_err",
            "    mov qword [rbp - 64], rax",
            f"    mov {a0}, 2",
            "    call qword [pyapi_PyTuple_New]",
            "    test rax, rax",
            "    jz .ift_err",
            "    mov qword [rbp - 56], rax",
            f"    mov {a0}, qword [rbp - 64]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, qword [rbp - 56]",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, qword [rbp - 64]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [rbp - 40]",
            "    call qword [pyapi_Py_IncRef]",
            f"    mov {a0}, qword [rbp - 56]",
            f"    mov {a1}, 1",
            f"    mov {a2}, qword [rbp - 40]",
            "    call qword [pyapi_PyTuple_SetItem]",
            f"    mov {a0}, qword [rbp - 48]",
            f"    mov {a1}, qword [rbp - 56]",
            f"    xor {a2_32}, {a2_32}",
            "    call qword [pyapi_PyObject_Call]",
            ".ift_exec_done:",
            "    test rax, rax",
            "    jz .ift_err",
            f"    mov {a0}, rax",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, qword [rbp - 40]",
            f"    lea {a1}, [{c_wrap_attr}]",
            "    call qword [pyapi_PyDict_GetItemString]",
            "    test rax, rax",
            "    jz .ift_err",
            "    mov rbx, rax",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_IncRef]",
            "    mov qword [pyfasm_wrap_builder_obj], rbx",
            f"    lea {a0}, [{c_gt_name}]",
            f"    lea {a1}, [pyfasm_gt_rows]",
            "    call _pyfasm_build_simple_type",
            "    mov qword [pyfasm_gen_type_obj], rax",
            "    test rax, rax",
            "    jz .ift_err",
            f"    lea {a0}, [{c_ct_name}]",
            f"    lea {a1}, [pyfasm_ct_rows]",
            "    call _pyfasm_build_simple_type",
            "    mov qword [pyfasm_coro_type_obj], rax",
            "    test rax, rax",
            "    jz .ift_err",
            *(
                [
                    f"    lea {a0}, [{c_col_abc}]",
                    "    call qword [pyapi_PyImport_ImportModule]",
                    "    test rax, rax",
                    "    jz .ift_err",
                    "    mov rbx, rax",
                    f"    mov {a0}, rbx",
                    f"    lea {a1}, [{c_coro_abc}]",
                    "    call qword [pyapi_PyObject_GetAttrString]",
                    "    mov r13, rax",
                    f"    mov {a0}, rbx",
                    "    call qword [pyapi_Py_DecRef]",
                    "    test r13, r13",
                    "    jz .ift_err",
                    f"    mov {a0}, r13",
                    f"    lea {a1}, [{c_reg_attr}]",
                    "    call qword [pyapi_PyObject_GetAttrString]",
                    "    mov r14, rax",
                    f"    mov {a0}, r13",
                    "    call qword [pyapi_Py_DecRef]",
                    "    test r14, r14",
                    "    jz .ift_err",
                    f"    mov {a0}, 1",
                    "    call qword [pyapi_PyTuple_New]",
                    "    test rax, rax",
                    "    jz .ift_drop_reg",
                    "    mov r12, rax",
                    f"    mov {a0}, qword [pyfasm_coro_type_obj]",
                    "    call qword [pyapi_Py_IncRef]",
                    f"    mov {a0}, r12",
                    f"    xor {a1_32}, {a1_32}",
                    f"    mov {a2}, qword [pyfasm_coro_type_obj]",
                    "    call qword [pyapi_PyTuple_SetItem]",
                    f"    mov {a0}, r14",
                    f"    mov {a1}, r12",
                    f"    xor {a2_32}, {a2_32}",
                    "    call qword [pyapi_PyObject_Call]",
                    "    mov rbx, rax",
                    f"    mov {a0}, r12",
                    "    call qword [pyapi_Py_DecRef]",
                    f"    mov {a0}, r14",
                    "    call qword [pyapi_Py_DecRef]",
                    "    test rbx, rbx",
                    "    jz .ift_err",
                    f"    mov {a0}, rbx",
                    "    call qword [pyapi_Py_DecRef]",
                ]
                if uses_coro
                else []
            ),
            "    xor ebx, ebx",
            "    jmp .ift_done",
            ".ift_drop_reg:",
            f"    mov {a0}, r14",
            "    call qword [pyapi_Py_DecRef]",
            ".ift_err:",
            "    mov ebx, -1",
            ".ift_done:",
            f"    mov {a0}, qword [rbp - 56]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 64]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 40]",
            "    call _pyfasm_xdecref",
            "    mov eax, ebx",
            "    lea rsp, [rbp - 32]",
            "    pop r14",
            "    pop r13",
            "    pop r12",
            "    pop rbx",
            "    pop rbp",
            "    ret",
        ]
        return lines

    def _emit_pools_and_method_defs(self, funcs: Sequence[ir.IRFunction], include_mp_mdefs: bool) -> List[str]:
        lines: List[str] = []
        for fn in funcs:
            if fn.export_to_python:
                name_lbl = self._cstr(fn.py_name)
                lines.append("align 8")
                lines.append(f"_pymdef_{fn.name}:")
                lines.append(f"    dq {name_lbl}")
                lines.append(f"    dq _pyfasm_pywrap_{fn.name}")
                lines.append("    dd 3, 0")  # METH_VARARGS | METH_KEYWORDS
                lines.append("    dq 0")

                abi_params = _abi_params(fn)
                user_params = fn.user_params
                pos_total = len(user_params) - fn.kw_only_count
                flags = (
                    (1 if fn.has_env_param else 0)
                    | (2 if fn.vararg_slot is not None else 0)
                    | (4 if fn.kwarg_slot is not None else 0)
                    | (_IRTYPE_CODES[fn.return_type] << 8)
                )
                lines.append("align 8")
                lines.append(f"_pyfasm_fdesc_{fn.name}:")
                lines.append(f"    dq {name_lbl}")
                lines.append(f"    dq _pyfasm_fn_{fn.name}")
                lines.append(f"    dd {fn.pos_only_count}, {pos_total}, {fn.kw_only_count}, {flags}")
                lines.append(f"    dq {len(abi_params)}")
                for p in abi_params:
                    plbl = self._cstr(p.name)
                    lines.append(f"    dq {plbl}, {_IRTYPE_CODES[p.ir_type]}")
                doc_lbl = self._cstr(fn.doc) if fn.doc is not None else "0"
                lines.append(f"    dq {doc_lbl}")

        if include_mp_mdefs:
            mp_defs = (
                ("mp_find_spec", "find_spec", "_pyfasm_mp_find_spec"),
                ("mp_create_module", "create_module", "_pyfasm_mp_create_module"),
                ("mp_exec_module", "exec_module", "_pyfasm_mp_exec_module"),
                ("mp_get_data", "get_data", "_pyfasm_mp_get_data"),
                ("fobj_call", "__call__", "_pyfasm_fobj_call"),
                ("fobj_get", "__get__", "_pyfasm_fobj_get"),
                ("gen_iter", "__iter__", "_pyfasm_gen_iter"),
                ("gen_next", "__next__", "_pyfasm_gen_next"),
                ("gen_send", "send", "_pyfasm_gen_send"),
                ("gen_throw", "throw", "_pyfasm_gen_throw"),
                ("gen_close", "close", "_pyfasm_gen_close"),
            )
            for mname, pyname, target in mp_defs:
                nlbl = self._cstr(pyname)
                lines.append("align 8")
                lines.append(f"_pymdef_{mname}:")
                lines.append(f"    dq {nlbl}")
                lines.append(f"    dq {target}")
                lines.append("    dd 3, 0")
                lines.append("    dq 0")
            (c_ft_call, c_ft_get), (c_gt_iter, c_gt_next, c_gt_send, c_gt_throw, c_gt_close, c_ct_await) = (
                self._mp_table_labels
            )
            lines.extend([
                "align 8",
                "pyfasm_ft_rows:",
                f"    dq {c_ft_call}, _pymdef_fobj_call",
                f"    dq {c_ft_get}, _pymdef_fobj_get",
                "    dq 0, 0",
                "pyfasm_gt_rows:",
                f"    dq {c_gt_iter}, _pymdef_gen_iter",
                f"    dq {c_gt_next}, _pymdef_gen_next",
                f"    dq {c_gt_send}, _pymdef_gen_send",
                f"    dq {c_gt_throw}, _pymdef_gen_throw",
                f"    dq {c_gt_close}, _pymdef_gen_close",
                "    dq 0, 0",
                "pyfasm_ct_rows:",
                f"    dq {c_ct_await}, _pymdef_gen_iter",
                f"    dq {c_gt_iter}, _pymdef_gen_iter",
                f"    dq {c_gt_next}, _pymdef_gen_next",
                f"    dq {c_gt_send}, _pymdef_gen_send",
                f"    dq {c_gt_throw}, _pymdef_gen_throw",
                f"    dq {c_gt_close}, _pymdef_gen_close",
                "    dq 0, 0",
            ])

        lines.append("align 8")
        for raw, lbl in self._cstr_pool.items():
            lines.extend(_emit_db_bytes(lbl, raw))
        lines.append("align 2")
        for raw, lbl in self._wstr_pool.items():
            lines.extend(_emit_db_bytes(lbl, raw))
        lines.append("align 8")
        for raw, lbl in self._bytes_pool.items():
            lines.extend(_emit_db_bytes(lbl, raw))
        lines.append("align 16")
        for bits, lbl in self._f64_pool.items():
            lines.append(f"{lbl} dq 0x{bits:016X}, 0x{bits:016X}")
        return lines

    def _prepare_program_tables(
        self,
        prog: ir.IRProgram,
        extra_sys_paths: Sequence[str],
        path_sep: str,
        emit_functions: bool = True,
    ) -> Dict[str, Any]:
        """Lower all program functions, helpers, metapath finder, and shared tables cleanly."""
        ir.verify_ir_program(prog)
        self._reset_pools()
        self._use_const_obj_cache = True

        all_funcs = list(prog.all_functions.values())
        max_bind_params = max((len(_abi_params(fn)) for fn in all_funcs if fn.export_to_python), default=8)
        entry_mod = prog.modules[prog.entry_module]

        func_lines: List[str] = []
        if emit_functions:
            for fn in all_funcs:
                func_lines.extend(self._emit_function(fn))
                func_lines.append("")

        helper_lines = self._emit_runtime_helpers(max_bind_params=max_bind_params, obj_mode=False)
        mp_lines = self._emit_metapath_helpers(prog)

        mp_rows: List[Tuple[str, str, str, str, int, str]] = []
        for mod_name, mod in prog.modules.items():
            if mod_name == prog.entry_module:
                continue
            rel_base = mod_name.replace(".", path_sep)
            rel_origin = f"{rel_base}{path_sep}__init__.py" if mod.is_package else f"{rel_base}.py"
            rel_dir = rel_base if mod.is_package else ""
            mp_rows.append(
                (
                    self._cstr(mod_name),
                    f"_pyfasm_fn_{mod.init_func_name}",
                    _mod_slot_label(mod_name),
                    self._cstr(rel_origin),
                    1 if mod.is_package else 0,
                    self._cstr(rel_dir),
                )
            )

        sym_rows: List[Tuple[str, str, str, int]] = []
        for sym in _PYAPI_SYMBOLS:
            alt = _pyapi_alt_symbol(sym)
            alt_lbl = self._cstr(alt) if alt else "0"
            flags = 1 if sym in _PYAPI_SOFT_SYMBOLS else 0
            sym_rows.append((self._cstr(sym), alt_lbl, f"pyapi_{sym}", flags))
        for sym in _PYAPI_OPT_SYMBOLS:
            alt = _pyapi_alt_symbol(sym)
            alt_lbl = self._cstr(alt) if alt else "0"
            sym_rows.append((self._cstr(sym), alt_lbl, f"pyapi_opt_{sym}", 1))

        info: Dict[str, Any] = {
            "all_funcs": all_funcs,
            "pool_funcs": all_funcs if emit_functions else [],
            "entry_mod": entry_mod,
            "entry_slot": _mod_slot_label(prog.entry_module),
            "mod_slots": sorted({_mod_slot_label(m) for m in prog.modules}),
            "func_lines": func_lines,
            "helper_lines": helper_lines,
            "mp_lines": mp_lines,
            "mp_rows": mp_rows,
            "sys_path_labels": [self._cstr(p) for p in extra_sys_paths],
            "sym_rows": sym_rows,
            "entry_mod_c": self._cstr(prog.entry_module),
            "entry_origin_c": self._cstr(
                f"{prog.entry_module}.py" if prog.entry_module != "__main__" else "__main__.py"
            ),
            "dunder_file_c": self._cstr("__file__"),
            "dunder_pkg_c": self._cstr("__package__"),
            "dunder_compiled_c": self._cstr("__compiled__"),
            "compiler_k_c": self._cstr("compiler"),
            "compiler_v_c": self._cstr("pyfasm"),
            "target_k_c": self._cstr("target"),
            "target_v_c": self._cstr(self._target),
            "exe_attr_c": self._cstr("executable"),
            "argv_c": self._cstr("argv"),
            "path_c": self._cstr("path"),
            "code_c": self._cstr("code"),
        }
        return info

    def _emit_python_boot_and_run(
        self,
        info: Dict[str, Any],
        emit_sys_exe_and_argv: List[str],
        rt_dir_label: str,
        rt_dir_is_wide: bool,
        posix_pre_init: Sequence[str] = (),
    ) -> List[str]:
        """Shared runtime initialization, const caching, sys.path, meta_path, __main__, and teardown."""
        a0, a1, a2 = self._a(0), self._a(1), self._a(2)
        a0_32, a1_32, a2_32 = self._a32(0), self._a32(1), self._a32(2)
        entry_mod = info["entry_mod"]
        entry_slot = info["entry_slot"]

        lines: List[str] = [
            ".resolved_all:",
            "    call _pyfasm_post_resolve_compat",
            "    test eax, eax",
            "    jnz .fatal_exit",
            "    mov qword [pyfasm_pypy_booted], 0",
            "    cmp qword [pyapi_opt_rpython_startup_code], 0",
            "    jz .boot_cpython",
            "    cmp qword [pyapi_opt_pypy_setup_home], 0",
            "    jz .boot_cpython",
            "    call qword [pyapi_opt_rpython_startup_code]",
            "    lea r12, [pyfasm_rt_dir_u8]",
            "    lea r13, [rbp - 2080]",
            "    xor ecx, ecx",
            ".pypy_cpy_h:",
            "    mov al, byte [r12 + rcx]",
            "    mov byte [r13 + rcx], al",
            "    test al, al",
            "    jz .pypy_strip_h",
            "    inc ecx",
            "    cmp ecx, 2040",
            "    jl .pypy_cpy_h",
            ".pypy_strip_h:",
            "    test ecx, ecx",
            "    jz .pypy_try_rt_h",
            "    mov al, byte [r13 + rcx - 1]",
            "    cmp al, 0x2F",
            "    je .pypy_pop_h",
            "    cmp al, 0x5C",
            "    jne .pypy_try_rt_h",
            ".pypy_pop_h:",
            "    dec ecx",
            "    mov byte [r13 + rcx], 0",
            "    jmp .pypy_strip_h",
            ".pypy_try_rt_h:",
            f"    lea {a0}, [rbp - 2080]",
            f"    xor {a1_32}, {a1_32}",
            "    call qword [pyapi_opt_pypy_setup_home]",
            "    test eax, eax",
            "    jz .pypy_home_ok",
            f"    lea {a0}, [{info['pybase_c']}]",
            f"    xor {a1_32}, {a1_32}",
            "    call qword [pyapi_opt_pypy_setup_home]",
            "    test eax, eax",
            "    jnz .fatal_exit",
            ".pypy_home_ok:",
            "    mov qword [pyfasm_pypy_booted], 1",
            "    cmp qword [pyapi_opt_pypy_init_threads], 0",
            "    jz .boot_consts",
            "    call qword [pyapi_opt_pypy_init_threads]",
            "    jmp .boot_consts",
            ".boot_cpython:",
            *posix_pre_init,
            f"    xor {a0_32}, {a0_32}",
            "    call qword [pyapi_Py_InitializeEx]",
            ".boot_consts:",
            "    ; Materialize interned/cached str, bytes, and boxed scalar constants once before program entry",
            "    lea r12, [pyfasm_const_init_table]",
            ".init_consts_loop:",
            "    cmp qword [r12 + 16], 0",
            "    jz .init_consts_done",
            f"    mov {a0}, qword [r12]",
            f"    mov {a1}, qword [r12 + 8]",
            f"    cmp {a1}, -1",
            "    je .init_const_str",
            f"    cmp {a1}, -2",
            "    je .init_const_int",
            f"    cmp {a1}, -3",
            "    je .init_const_bool",
            f"    cmp {a1}, -4",
            "    je .init_const_float",
            "    call qword [pyapi_PyBytes_FromStringAndSize]",
            "    jmp .init_const_store",
            ".init_const_str:",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    jmp .init_const_store",
            ".init_const_int:",
            "    call qword [pyapi_PyLong_FromLongLong]",
            "    jmp .init_const_store",
            ".init_const_bool:",
            "    call qword [pyapi_PyBool_FromLong]",
            "    jmp .init_const_store",
            ".init_const_float:",
            f"    movsd xmm0, qword [{a0}]",
            "    call qword [pyapi_PyFloat_FromDouble]",
            ".init_const_store:",
            "    test rax, rax",
            "    jz .fatal_exit",
            "    mov r10, qword [r12 + 16]",
            "    mov qword [r10], rax",
            "    add r12, 24",
            "    jmp .init_consts_loop",
            ".init_consts_done:",
            f"    lea {a0}, [{rt_dir_label}]",
            *(
                [f"    mov {a1}, -1", "    call qword [pyapi_PyUnicode_FromWideChar]"]
                if rt_dir_is_wide
                else ["    call qword [pyapi_PyUnicode_FromString]"]
            ),
            "    test rax, rax",
            "    jz .fatal_exit",
            "    mov qword [pyfasm_rt_dir_pyobj], rax",
            *emit_sys_exe_and_argv,
            ".after_sys_setup:",
            f"    lea {a0}, [{info['path_c']}]",
            "    call qword [pyapi_PySys_GetObject]",
            "    test rax, rax",
            "    jz .paths_done",
            "    mov qword [rbp - 8], rax",
            f"    mov {a0}, qword [rbp - 8]",
            f"    xor {a1_32}, {a1_32}",
            f"    mov {a2}, qword [pyfasm_rt_dir_pyobj]",
            "    call qword [pyapi_PyList_Insert]",
        ]

        for plbl in reversed(info["sys_path_labels"]):
            lines.extend([
                f"    lea {a0}, [{plbl}]",
                "    call qword [pyapi_PyUnicode_FromString]",
                "    test rax, rax",
                "    jz .paths_done",
                "    mov qword [rbp - 16], rax",
                f"    mov {a0}, qword [rbp - 8]",
                f"    xor {a1_32}, {a1_32}",
                f"    mov {a2}, rax",
                "    call qword [pyapi_PyList_Insert]",
                f"    mov {a0}, qword [rbp - 16]",
                "    call qword [pyapi_Py_DecRef]",
            ])

        lines.extend([
            ".paths_done:",
            "    call _pyfasm_install_metapath",
            "    test eax, eax",
            "    js .fatal_exit",
            "    ; Set sys.__compiled__ marker dict",
            "    call qword [pyapi_PyDict_New]",
            "    test rax, rax",
            "    jz .after_compiled_marker",
            "    mov r12, rax",
            f"    lea {a0}, [{info['compiler_v_c']}]",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .cm_set_tgt",
            "    mov rbx, rax",
            f"    mov {a0}, r12",
            f"    lea {a1}, [{info['compiler_k_c']}]",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyDict_SetItemString]",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            ".cm_set_tgt:",
            f"    lea {a0}, [{info['target_v_c']}]",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .cm_reg",
            "    mov rbx, rax",
            f"    mov {a0}, r12",
            f"    lea {a1}, [{info['target_k_c']}]",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyDict_SetItemString]",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            ".cm_reg:",
            f"    lea {a0}, [{info['dunder_compiled_c']}]",
            f"    mov {a1}, r12",
            "    call qword [pyapi_PySys_SetObject]",
            f"    mov {a0}, r12",
            "    call qword [pyapi_Py_DecRef]",
            ".after_compiled_marker:",
            f"    lea {a0}, [{info['entry_mod_c']}]",
            "    call qword [pyapi_PyImport_AddModule]",
            "    test rax, rax",
            "    jz .fatal_exit",
            f"    mov qword [{entry_slot}], rax",
            f"    mov {a0}, rax",
            "    call qword [pyapi_Py_IncRef]",
            f"    lea {a0}, [{info['entry_origin_c']}]",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .call_entry",
            "    mov r13, rax",
            f"    mov {a0}, qword [pyfasm_rt_dir_pyobj]",
            f"    mov {a1}, r13",
            "    call qword [pyapi_PyUnicode_Concat]",
            "    mov rbx, rax",
            f"    mov {a0}, r13",
            "    call qword [pyapi_Py_DecRef]",
            "    test rbx, rbx",
            "    jz .call_entry",
            f"    mov {a0}, qword [{entry_slot}]",
            f"    lea {a1}, [{info['dunder_file_c']}]",
            f"    mov {a2}, rbx",
            "    call qword [pyapi_PyObject_SetAttrString]",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            f"    mov {a0}, qword [{entry_slot}]",
            f"    lea {a1}, [{info['dunder_pkg_c']}]",
            f"    mov {a2}, qword [pyapi__Py_NoneStruct]",
            "    call qword [pyapi_PyObject_SetAttrString]",
            f"    lea {a0}, [{info['dunder_compiled_c']}]",
            "    call qword [pyapi_PySys_GetObject]",
            "    test rax, rax",
            "    jz .call_entry",
            f"    mov {a0}, qword [{entry_slot}]",
            f"    lea {a1}, [{info['dunder_compiled_c']}]",
            f"    mov {a2}, rax",
            "    call qword [pyapi_PyObject_SetAttrString]",
            ".call_entry:",
            f"    call _pyfasm_fn_{entry_mod.init_func_name}",
            "    test rdx, rdx",
            "    jz .normal_exit",
            "    ; Handle SystemExit cleanly vs unhandled traceback",
            f"    lea {a0}, [rbp - 16]",
            f"    lea {a1}, [rbp - 24]",
            f"    lea {a2}, [rbp - 32]",
            "    call qword [pyapi_PyErr_Fetch]",
            f"    mov {a0}, qword [rbp - 16]",
            f"    mov {a1}, qword [pyapi_PyExc_SystemExit]",
            f"    mov {a1}, qword [{a1}]",
            "    call qword [pyapi_PyErr_GivenExceptionMatches]",
            "    test eax, eax",
            "    jz .print_exc",
            f"    lea {a0}, [rbp - 16]",
            f"    lea {a1}, [rbp - 24]",
            f"    lea {a2}, [rbp - 32]",
            "    call qword [pyapi_PyErr_NormalizeException]",
            "    mov qword [rbp - 8], 0",
            f"    mov {a0}, qword [rbp - 24]",
            f"    lea {a1}, [{info['code_c']}]",
            "    call qword [pyapi_PyObject_GetAttrString]",
            "    test rax, rax",
            "    jz .sysexit_drop",
            "    mov rbx, rax",
            "    cmp rbx, qword [pyapi__Py_NoneStruct]",
            "    je .sysexit_drop_c",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_PyLong_AsLongLong]",
            "    mov qword [rbp - 8], rax",
            "    cmp rax, -1",
            "    jne .sysexit_drop_c",
            "    call qword [pyapi_PyErr_Occurred]",
            "    test rax, rax",
            "    jz .sysexit_drop_c",
            "    call qword [pyapi_PyErr_Clear]",
            "    mov qword [rbp - 8], 1",
            ".sysexit_drop_c:",
            f"    mov {a0}, rbx",
            "    call qword [pyapi_Py_DecRef]",
            ".sysexit_drop:",
            f"    mov {a0}, qword [rbp - 16]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 24]",
            "    call _pyfasm_xdecref",
            f"    mov {a0}, qword [rbp - 32]",
            "    call _pyfasm_xdecref",
            "    jmp .finalize_exit",
            ".print_exc:",
            f"    mov {a0}, qword [rbp - 16]",
            f"    mov {a1}, qword [rbp - 24]",
            f"    mov {a2}, qword [rbp - 32]",
            "    call qword [pyapi_PyErr_Restore]",
            "    call qword [pyapi_PyErr_Print]",
            "    mov qword [rbp - 8], 1",
            "    jmp .finalize_exit",
            ".normal_exit:",
            "    mov qword [rbp - 8], 0",
            ".finalize_exit:",
            "    ; Keep mod_slots, func/gen types, and const cache valid through Py_FinalizeEx",
            "    ; (atexit hooks, __del__ finalizers, and daemon threads may run during finalize).",
            "    cmp qword [pyfasm_pypy_booted], 0",
            "    jnz .exit_with_code",
            "    cmp qword [pyapi_Py_FinalizeEx], 0",
            "    jz .exit_with_code",
            "    call qword [pyapi_Py_FinalizeEx]",
            "    test eax, eax",
            "    jns .exit_with_code",
            "    mov qword [rbp - 8], 1",
            ".exit_with_code:",
        ])
        return lines

    def _emit_program_tables_and_bss(self, info: Dict[str, Any]) -> Tuple[List[str], List[str]]:
        """Return `(rodata_lines, data_lines)` shared across PE64, ELF64, and MachO64."""
        pool_lines = self._emit_pools_and_method_defs(info["pool_funcs"], include_mp_mdefs=True)
        ro: List[str] = [
            "align 8",
            "pyapi_resolve_table:",
        ]
        for sym_lbl, alt_lbl, slot_lbl, flags in info["sym_rows"]:
            ro.append(f"    dq {sym_lbl}, {alt_lbl}, {slot_lbl}, {flags}")
        ro.append("    dq 0, 0, 0, 0")
        ro.append("align 8")
        ro.append("pyfasm_compiled_modules_table:")
        for mcstr, initfn, mslot, rel_orig, is_pkg, rel_dir in info["mp_rows"]:
            ro.append(f"    dq {mcstr}, {initfn}, {mslot}, {rel_orig}, {is_pkg}, {rel_dir}")
        ro.append("    dq 0, 0, 0, 0, 0, 0")
        ro.append("align 8")
        ro.append("pyfasm_const_init_table:")
        for cstr_lbl, cache_slot in self._pystr_obj_map.items():
            ro.append(f"    dq {cstr_lbl}, -1, {cache_slot}")
        for bytes_lbl, (blen, cache_slot) in self._pybytes_obj_map.items():
            ro.append(f"    dq {bytes_lbl}, {blen}, {cache_slot}")
        for ival, cache_slot in self._pyint_obj_map.items():
            ro.append(f"    dq {ival}, -2, {cache_slot}")
        for bval, cache_slot in self._pybool_obj_map.items():
            ro.append(f"    dq {1 if bval else 0}, -3, {cache_slot}")
        for bits, cache_slot in self._pyfloat_obj_map.items():
            f64_lbl = self._f64_pool[bits]
            ro.append(f"    dq {f64_lbl}, -4, {cache_slot}")
        ro.append("    dq 0, 0, 0")
        ro.extend(pool_lines)

        rw: List[str] = [
            "align 8",
            "pyfasm_python_hmodule dq 0",
            "pyfasm_pypy_booted dq 0",
            "pyfasm_mp_loader dq 0",
            "pyfasm_func_type_obj dq 0",
            "pyfasm_wrap_builder_obj dq 0",
            "pyfasm_gen_type_obj dq 0",
            "pyfasm_coro_type_obj dq 0",
            "pyfasm_rt_dir_pyobj dq 0",
            "pyfasm_exe_path_u8 rb 2048",
            "pyfasm_rt_dir_u8 rb 2048",
        ]
        for cache_slot in self._pystr_obj_map.values():
            rw.append(f"{cache_slot} dq 0")
        for _, cache_slot in self._pybytes_obj_map.values():
            rw.append(f"{cache_slot} dq 0")
        for cache_slot in self._pyint_obj_map.values():
            rw.append(f"{cache_slot} dq 0")
        for cache_slot in self._pybool_obj_map.values():
            rw.append(f"{cache_slot} dq 0")
        for cache_slot in self._pyfloat_obj_map.values():
            rw.append(f"{cache_slot} dq 0")
        for slot in info["mod_slots"]:
            rw.append(f"{slot} dq 0")
        for sym in _PYAPI_SYMBOLS:
            rw.append(f"pyapi_{sym} dq 0")
        for sym in _PYAPI_OPT_SYMBOLS:
            rw.append(f"pyapi_opt_{sym} dq 0")
        return ro, rw

    def generate_pe64_exe(
        self,
        mod: ir.IRModule,
        python_dll: Path,
        extra_sys_paths: Sequence[str] = (),
        gui: bool = False,
        runtime_rel_dir: str = "_runtime",
    ) -> str:
        """Emit complete standalone FASM 2 (`fasmg`) PE64 assembly for a single `IRModule`."""
        ir.verify_ir_module(mod)
        prog = ir.IRProgram(
            modules={mod.name: mod},
            entry_module=mod.name,
            all_functions=dict(mod.functions),
        )
        return self.generate_program_pe64_exe(
            prog,
            python_dll=python_dll,
            extra_sys_paths=extra_sys_paths,
            gui=gui,
            runtime_rel_dir=runtime_rel_dir,
        )

    def generate_program_pe64_exe(
        self,
        prog: ir.IRProgram,
        python_dll: Path,
        extra_sys_paths: Sequence[str] = (),
        gui: bool = False,
        runtime_rel_dir: str = "_runtime",
    ) -> str:
        """Emit standalone PE64 assembly for a full multi-module `IRProgram` with `sys.meta_path` loader."""
        self._set_target("win64")
        info = self._prepare_program_tables(prog, extra_sys_paths=extra_sys_paths, path_sep="\\")
        info["pybase_c"] = self._cstr(str(python_dll.parent))
        dll_full_w = self._wstr(str(python_dll))
        dll_name_w = self._wstr(python_dll.name)
        env_var_w = self._wstr("PYFASM_PYTHON_DLL")
        cmd_env_w = self._wstr("_PYFASM_COMMAND_LINE")
        rt_rel_clean = runtime_rel_dir.strip("\\/").replace("/", "\\")
        rt_prefix_w = self._wstr((rt_rel_clean + "\\") if rt_rel_clean else "")

        win_sys_argv = [
            "    lea rcx, [pyfasm_exe_path_w]",
            "    mov rdx, -1",
            "    call qword [pyapi_PyUnicode_FromWideChar]",
            "    test rax, rax",
            "    jz .after_sys_setup",
            "    mov rbx, rax",
            f"    lea rcx, [{info['exe_attr_c']}]",
            "    mov rdx, rbx",
            "    call qword [pyapi_PySys_SetObject]",
            "    xor ecx, ecx",
            "    call qword [pyapi_PyList_New]",
            "    test rax, rax",
            "    jz .drop_exestr",
            "    mov rsi, rax",
            "    mov rcx, rsi",
            "    mov rdx, rbx",
            "    call qword [pyapi_PyList_Append]",
            f"    lea rcx, [{cmd_env_w}]",
            "    lea rdx, [rbp - 2080]",
            "    mov r8d, 1024",
            "    call qword [GetEnvironmentVariableW]",
            "    test eax, eax",
            "    jz .use_getcmd",
            "    cmp eax, 1024",
            "    jae .use_getcmd",
            "    lea rax, [rbp - 2080]",
            "    jmp .parse_argv",
            ".use_getcmd:",
            "    call qword [GetCommandLineW]",
            ".parse_argv:",
            "    test rax, rax",
            "    jz .set_sys_argv",
            "    mov qword [rbp - 16], 0",
            "    mov rcx, rax",
            "    lea rdx, [rbp - 16]",
            "    call qword [CommandLineToArgvW]",
            "    test rax, rax",
            "    jz .set_sys_argv",
            "    mov r12, rax",
            "    mov r13d, 1",
            "    mov r14d, dword [rbp - 16]",
            ".argv_loop:",
            "    cmp r13d, r14d",
            "    jge .argv_free",
            "    mov rcx, qword [r12 + r13*8]",
            "    mov rdx, -1",
            "    call qword [pyapi_PyUnicode_FromWideChar]",
            "    test rax, rax",
            "    jz .argv_next",
            "    mov r15, rax",
            "    mov rcx, rsi",
            "    mov rdx, r15",
            "    call qword [pyapi_PyList_Append]",
            "    mov rcx, r15",
            "    call qword [pyapi_Py_DecRef]",
            ".argv_next:",
            "    inc r13d",
            "    jmp .argv_loop",
            ".argv_free:",
            "    mov rcx, r12",
            "    call qword [LocalFree]",
            ".set_sys_argv:",
            f"    lea rcx, [{info['argv_c']}]",
            "    mov rdx, rsi",
            "    call qword [pyapi_PySys_SetObject]",
            "    mov rcx, rsi",
            "    call qword [pyapi_Py_DecRef]",
            ".drop_exestr:",
            "    mov rcx, rbx",
            "    call qword [pyapi_Py_DecRef]",
        ]
        win_pre = self._emit_win64_pre_init(python_dll)
        boot_lines = self._emit_python_boot_and_run(
            info,
            emit_sys_exe_and_argv=win_sys_argv,
            rt_dir_label="pyfasm_rt_dir_w",
            rt_dir_is_wide=True,
            posix_pre_init=win_pre,
        )
        ro_lines, rw_lines = self._emit_program_tables_and_bss(info)

        subsystem = "GUI" if gui else "console"
        lines: List[str] = [
            "; ============================================================================",
            "; PyFASM2 Dual-ABI Native PE64 Executable (`fasmg` / CPython C-ABI)",
            f"; Entry module: {prog.entry_module} ({len(prog.modules)} compiled modules)",
            "; ============================================================================",
            "include 'fasm2.inc'",
            "include 'macro/import64.inc'",
            f"format PE64 {subsystem}",
            "entry _pyfasm_entry",
            "",
            "section '.text' code readable executable",
            "_pyfasm_entry:",
            "    push rbp",
            "    mov rbp, rsp",
            "    sub rsp, 2240",
            "    xor ecx, ecx",
            "    lea rdx, [pyfasm_exe_path_w]",
            "    mov r8d, 1024",
            "    call qword [GetModuleFileNameW]",
            "    lea rsi, [pyfasm_exe_path_w]",
            "    lea rdi, [pyfasm_rt_dir_w]",
            "    mov ecx, eax",
            ".find_eslash:",
            "    dec ecx",
            "    js .after_rt_dir",
            "    mov dx, word [rsi + rcx*2]",
            "    cmp dx, 0x005C",
            "    je .found_eslash",
            "    cmp dx, 0x002F",
            "    je .found_eslash",
            "    jmp .find_eslash",
            ".found_eslash:",
            "    inc ecx",
            "    xor edx, edx",
            ".cpy_basedir:",
            "    cmp edx, ecx",
            "    jge .cpy_rt_suffix",
            "    mov ax, word [rsi + rdx*2]",
            "    mov word [rdi + rdx*2], ax",
            "    inc edx",
            "    jmp .cpy_basedir",
            ".cpy_rt_suffix:",
            "    lea rdi, [rdi + rdx*2]",
            f"    lea rsi, [{rt_prefix_w}]",
            ".cpy_rs_loop:",
            "    mov ax, word [rsi]",
            "    mov word [rdi], ax",
            "    add rsi, 2",
            "    add rdi, 2",
            "    test ax, ax",
            "    jnz .cpy_rs_loop",
            ".after_rt_dir:",
            "    sub rsp, 64",
            "    ; WideCharToMultiByte(CP_UTF8=65001, 0, pyfasm_rt_dir_w, -1, pyfasm_rt_dir_u8, 2048, NULL, NULL)",
            "    mov ecx, 65001",
            "    xor edx, edx",
            "    lea r8, [pyfasm_rt_dir_w]",
            "    mov r9d, -1",
            "    lea rax, [pyfasm_rt_dir_u8]",
            "    mov qword [rsp + 32], rax",
            "    mov dword [rsp + 40], 2048",
            "    mov qword [rsp + 48], 0",
            "    mov qword [rsp + 56], 0",
            "    call qword [WideCharToMultiByte]",
            "    add rsp, 64",
            "    lea rcx, [pyfasm_rt_dir_w]",
            "    call qword [SetDllDirectoryW]",
            f"    lea rcx, [{env_var_w}]",
            "    lea rdx, [rbp - 2080]",
            "    mov r8d, 1024",
            "    call qword [GetEnvironmentVariableW]",
            "    test eax, eax",
            "    jz .try_runtime_adj",
            "    cmp eax, 1024",
            "    jae .try_runtime_adj",
            "    lea rcx, [rbp - 2080]",
            "    xor edx, edx",
            "    mov r8d, 8",
            "    call qword [LoadLibraryExW]",
            "    test rax, rax",
            "    jnz .dll_loaded",
            ".try_runtime_adj:",
            "    lea rsi, [pyfasm_rt_dir_w]",
            "    lea rdi, [rbp - 2080]",
            ".cpy_rtd:",
            "    mov ax, word [rsi]",
            "    test ax, ax",
            "    jz .cpy_dlln",
            "    mov word [rdi], ax",
            "    add rsi, 2",
            "    add rdi, 2",
            "    jmp .cpy_rtd",
            ".cpy_dlln:",
            f"    lea rsi, [{dll_name_w}]",
            ".cpy_dln_loop:",
            "    mov ax, word [rsi]",
            "    mov word [rdi], ax",
            "    add rsi, 2",
            "    add rdi, 2",
            "    test ax, ax",
            "    jnz .cpy_dln_loop",
            "    lea rcx, [rbp - 2080]",
            "    xor edx, edx",
            "    mov r8d, 8",
            "    call qword [LoadLibraryExW]",
            "    test rax, rax",
            "    jnz .dll_loaded",
            ".try_compiled_dll:",
            f"    lea rcx, [{dll_full_w}]",
            "    xor edx, edx",
            "    mov r8d, 8",
            "    call qword [LoadLibraryExW]",
            "    test rax, rax",
            "    jnz .dll_loaded",
            f"    lea rcx, [{dll_name_w}]",
            "    call qword [LoadLibraryW]",
            "    test rax, rax",
            "    jz .fatal_exit",
            ".dll_loaded:",
            "    mov qword [pyfasm_python_hmodule], rax",
            "    mov rbx, rax",
            "    lea rsi, [pyapi_resolve_table]",
            ".resolve_loop:",
            "    mov rdx, qword [rsi]",
            "    test rdx, rdx",
            "    jz .resolved_all",
            "    mov rcx, rbx",
            "    call qword [GetProcAddress]",
            "    test rax, rax",
            "    jnz .resolve_store",
            "    mov rdx, qword [rsi + 8]",
            "    test rdx, rdx",
            "    jz .resolve_miss",
            "    mov rcx, rbx",
            "    call qword [GetProcAddress]",
            "    test rax, rax",
            "    jnz .resolve_store",
            ".resolve_miss:",
            "    cmp qword [rsi + 24], 0",
            "    je .fatal_exit",
            "    xor eax, eax",
            ".resolve_store:",
            "    mov r8, qword [rsi + 16]",
            "    mov qword [r8], rax",
            "    add rsi, 32",
            "    jmp .resolve_loop",
            *boot_lines,
            "    mov rcx, qword [rbp - 8]",
            "    call qword [ExitProcess]",
            ".fatal_exit:",
            "    mov ecx, 255",
            "    call qword [ExitProcess]",
            "",
            *info["helper_lines"],
            "",
            *info["mp_lines"],
            "",
            *info["func_lines"],
            "",
            "section '.rdata' data readable",
            *ro_lines,
            "",
            "section '.data' data readable writeable",
            *rw_lines,
            "align 2",
            "pyfasm_exe_path_w rw 1024",
            "pyfasm_rt_dir_w rw 1024",
            "pyfasm_pyhome_w rw 1024",
            "",
            "section '.idata' import data readable writeable",
            "    library kernel32, 'KERNEL32.DLL', shell32, 'SHELL32.DLL'",
            "    import kernel32, \\",
            "        ExitProcess, 'ExitProcess', \\",
            "        GetCommandLineW, 'GetCommandLineW', \\",
            "        GetEnvironmentVariableW, 'GetEnvironmentVariableW', \\",
            "        GetFileAttributesW, 'GetFileAttributesW', \\",
            "        GetModuleFileNameW, 'GetModuleFileNameW', \\",
            "        GetProcAddress, 'GetProcAddress', \\",
            "        LoadLibraryExW, 'LoadLibraryExW', \\",
            "        LoadLibraryW, 'LoadLibraryW', \\",
            "        LocalFree, 'LocalFree', \\",
            "        SetDllDirectoryW, 'SetDllDirectoryW', \\",
            "        WideCharToMultiByte, 'WideCharToMultiByte'",
            "    import shell32, \\",
            "        CommandLineToArgvW, 'CommandLineToArgvW'",
        ]
        return "\n".join(lines) + "\n"

    def generate_program_pe64_sharded(
        self,
        prog: ir.IRProgram,
        python_dll: Path,
        extra_sys_paths: Sequence[str] = (),
        gui: bool = False,
        runtime_rel_dir: str = "_runtime",
        shard_funcs_limit: int = 600,
        project_modules: Optional[Sequence[str]] = None,
    ) -> Tuple[str, List[str]]:
        """Generate `(boot_coff64_asm, [shard_coff64_asm, ...])` for large PE64 programs."""
        self._set_target("win64")
        info = self._prepare_program_tables(
            prog,
            extra_sys_paths=extra_sys_paths,
            path_sep="\\",
            emit_functions=False,
        )
        info["pybase_c"] = self._cstr(str(python_dll.parent))
        dll_full_w = self._wstr(str(python_dll))
        dll_name_w = self._wstr(python_dll.name)
        env_var_w = self._wstr("PYFASM_PYTHON_DLL")
        cmd_env_w = self._wstr("_PYFASM_COMMAND_LINE")
        rt_rel_clean = runtime_rel_dir.strip("\\/").replace("/", "\\")
        rt_prefix_w = self._wstr((rt_rel_clean + "\\") if rt_rel_clean else "")

        win_sys_argv = [
            "    lea rcx, [pyfasm_exe_path_w]",
            "    mov rdx, -1",
            "    call qword [pyapi_PyUnicode_FromWideChar]",
            "    test rax, rax",
            "    jz .after_sys_setup",
            "    mov rbx, rax",
            f"    lea rcx, [{info['exe_attr_c']}]",
            "    mov rdx, rbx",
            "    call qword [pyapi_PySys_SetObject]",
            "    xor ecx, ecx",
            "    call qword [pyapi_PyList_New]",
            "    test rax, rax",
            "    jz .drop_exestr",
            "    mov rsi, rax",
            "    mov rcx, rsi",
            "    mov rdx, rbx",
            "    call qword [pyapi_PyList_Append]",
            f"    lea rcx, [{cmd_env_w}]",
            "    lea rdx, [rbp - 2080]",
            "    mov r8d, 1024",
            "    call qword [GetEnvironmentVariableW]",
            "    test eax, eax",
            "    jz .use_getcmd",
            "    cmp eax, 1024",
            "    jae .use_getcmd",
            "    lea rax, [rbp - 2080]",
            "    jmp .parse_argv",
            ".use_getcmd:",
            "    call qword [GetCommandLineW]",
            ".parse_argv:",
            "    test rax, rax",
            "    jz .set_sys_argv",
            "    mov qword [rbp - 16], 0",
            "    mov rcx, rax",
            "    lea rdx, [rbp - 16]",
            "    call qword [CommandLineToArgvW]",
            "    test rax, rax",
            "    jz .set_sys_argv",
            "    mov r12, rax",
            "    mov r13d, 1",
            "    mov r14d, dword [rbp - 16]",
            ".argv_loop:",
            "    cmp r13d, r14d",
            "    jge .argv_free",
            "    mov rcx, qword [r12 + r13*8]",
            "    mov rdx, -1",
            "    call qword [pyapi_PyUnicode_FromWideChar]",
            "    test rax, rax",
            "    jz .argv_next",
            "    mov r15, rax",
            "    mov rcx, rsi",
            "    mov rdx, r15",
            "    call qword [pyapi_PyList_Append]",
            "    mov rcx, r15",
            "    call qword [pyapi_Py_DecRef]",
            ".argv_next:",
            "    inc r13d",
            "    jmp .argv_loop",
            ".argv_free:",
            "    mov rcx, r12",
            "    call qword [LocalFree]",
            ".set_sys_argv:",
            f"    lea rcx, [{info['argv_c']}]",
            "    mov rdx, rsi",
            "    call qword [pyapi_PySys_SetObject]",
            "    mov rcx, rsi",
            "    call qword [pyapi_Py_DecRef]",
            ".drop_exestr:",
            "    mov rcx, rbx",
            "    call qword [pyapi_Py_DecRef]",
        ]
        win_pre = self._emit_win64_pre_init(python_dll)
        boot_lines = self._emit_python_boot_and_run(
            info,
            emit_sys_exe_and_argv=win_sys_argv,
            rt_dir_label="pyfasm_rt_dir_w",
            rt_dir_is_wide=True,
            posix_pre_init=win_pre,
        )
        ro_lines, rw_lines = self._emit_program_tables_and_bss(info)

        boot_text = [
            "_pyfasm_entry:",
            "    push rbp",
            "    mov rbp, rsp",
            "    sub rsp, 2240",
            "    xor ecx, ecx",
            "    lea rdx, [pyfasm_exe_path_w]",
            "    mov r8d, 1024",
            "    call qword [GetModuleFileNameW]",
            "    lea rsi, [pyfasm_exe_path_w]",
            "    lea rdi, [pyfasm_rt_dir_w]",
            "    mov ecx, eax",
            ".find_eslash:",
            "    dec ecx",
            "    js .after_rt_dir",
            "    mov dx, word [rsi + rcx*2]",
            "    cmp dx, 0x005C",
            "    je .found_eslash",
            "    cmp dx, 0x002F",
            "    jne .find_eslash",
            ".found_eslash:",
            "    inc ecx",
            "    xor edx, edx",
            ".cpy_rt_dir:",
            "    cmp edx, ecx",
            "    jge .cpy_rt_suffix",
            "    mov ax, word [rsi + rdx*2]",
            "    mov word [rdi + rdx*2], ax",
            "    inc edx",
            "    jmp .cpy_rt_dir",
            ".cpy_rt_suffix:",
            f"    lea rsi, [{rt_prefix_w}]",
            "    lea rdi, [rdi + rcx*2]",
            ".cpy_rs_loop:",
            "    mov ax, word [rsi]",
            "    mov word [rdi], ax",
            "    add rsi, 2",
            "    add rdi, 2",
            "    test ax, ax",
            "    jnz .cpy_rs_loop",
            ".after_rt_dir:",
            "    sub rsp, 64",
            "    mov ecx, 65001",
            "    xor edx, edx",
            "    lea r8, [pyfasm_rt_dir_w]",
            "    mov r9d, -1",
            "    lea rax, [pyfasm_rt_dir_u8]",
            "    mov qword [rsp + 32], rax",
            "    mov dword [rsp + 40], 2048",
            "    mov qword [rsp + 48], 0",
            "    mov qword [rsp + 56], 0",
            "    call qword [WideCharToMultiByte]",
            "    add rsp, 64",
            "    lea rcx, [pyfasm_rt_dir_w]",
            "    call qword [SetDllDirectoryW]",
            f"    lea rcx, [{env_var_w}]",
            "    lea rdx, [rbp - 2080]",
            "    mov r8d, 1024",
            "    call qword [GetEnvironmentVariableW]",
            "    test eax, eax",
            "    jz .try_runtime_adj",
            "    cmp eax, 1024",
            "    jae .try_runtime_adj",
            "    lea rcx, [rbp - 2080]",
            "    xor edx, edx",
            "    mov r8d, 8",
            "    call qword [LoadLibraryExW]",
            "    test rax, rax",
            "    jnz .dll_loaded",
            ".try_runtime_adj:",
            "    lea rsi, [pyfasm_rt_dir_w]",
            "    lea rdi, [rbp - 2080]",
            ".cpy_rtd:",
            "    mov ax, word [rsi]",
            "    test ax, ax",
            "    jz .cpy_dlln",
            "    mov word [rdi], ax",
            "    add rsi, 2",
            "    add rdi, 2",
            "    jmp .cpy_rtd",
            ".cpy_dlln:",
            f"    lea rsi, [{dll_name_w}]",
            ".cpy_dln_loop:",
            "    mov ax, word [rsi]",
            "    mov word [rdi], ax",
            "    add rsi, 2",
            "    add rdi, 2",
            "    test ax, ax",
            "    jnz .cpy_dln_loop",
            "    lea rcx, [rbp - 2080]",
            "    xor edx, edx",
            "    mov r8d, 8",
            "    call qword [LoadLibraryExW]",
            "    test rax, rax",
            "    jnz .dll_loaded",
            ".try_compiled_dll:",
            f"    lea rcx, [{dll_full_w}]",
            "    xor edx, edx",
            "    mov r8d, 8",
            "    call qword [LoadLibraryExW]",
            "    test rax, rax",
            "    jnz .dll_loaded",
            f"    lea rcx, [{dll_name_w}]",
            "    call qword [LoadLibraryW]",
            "    test rax, rax",
            "    jz .fatal_exit",
            ".dll_loaded:",
            "    mov qword [pyfasm_python_hmodule], rax",
            "    mov rbx, rax",
            "    lea rsi, [pyapi_resolve_table]",
            ".resolve_loop:",
            "    mov rdx, qword [rsi]",
            "    test rdx, rdx",
            "    jz .resolved_all",
            "    mov rcx, rbx",
            "    call qword [GetProcAddress]",
            "    test rax, rax",
            "    jnz .resolve_store",
            "    mov rdx, qword [rsi + 8]",
            "    test rdx, rdx",
            "    jz .resolve_miss",
            "    mov rcx, rbx",
            "    call qword [GetProcAddress]",
            "    test rax, rax",
            "    jnz .resolve_store",
            ".resolve_miss:",
            "    cmp qword [rsi + 24], 0",
            "    je .fatal_exit",
            "    xor eax, eax",
            ".resolve_store:",
            "    mov r8, qword [rsi + 16]",
            "    mov qword [r8], rax",
            "    add rsi, 32",
            "    jmp .resolve_loop",
            *boot_lines,
            "    mov rcx, qword [rbp - 8]",
            "    call qword [ExitProcess]",
            ".fatal_exit:",
            "    mov ecx, 255",
            "    call qword [ExitProcess]",
            "",
            *info["helper_lines"],
            "",
            *info["mp_lines"],
        ]
        boot_data = [
            *rw_lines,
            "align 2",
            "pyfasm_exe_path_w rw 1024",
            "pyfasm_rt_dir_w rw 1024",
            "pyfasm_pyhome_w rw 1024",
        ]

        def_lbl_re = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):")
        def_data_re = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s+(?:db|dw|dd|dq|rb|rw|rd|rq)\b")
        ext_fn_re = re.compile(r"\b(_pyfasm_fn_[A-Za-z0-9_]+)\b")
        ext_any_re = re.compile(r"\b(?:_pyfasm_[A-Za-z0-9_]+|pyfasm_[A-Za-z0-9_]+|pyapi_[A-Za-z0-9_]+|pyapi_opt_[A-Za-z0-9_]+|_mod_slot_[A-Za-z0-9_]+)\b")

        boot_publics: Set[str] = set()
        for ln in [*boot_text, *ro_lines, *boot_data]:
            code = ln.split(";", 1)[0].strip()
            m1 = def_lbl_re.match(code) or def_data_re.match(code)
            if m1:
                nm = m1.group(1)
                if nm.startswith(("_pyfasm_", "pyfasm_", "pyapi_", "_mod_slot_")):
                    boot_publics.add(nm)

        boot_fn_extrns: Set[str] = set()
        for ln in [*boot_text, *ro_lines]:
            code = ln.split(";", 1)[0]
            for fn_ref in ext_fn_re.findall(code):
                if fn_ref not in boot_publics:
                    boot_fn_extrns.add(fn_ref)

        win_imports = (
            "ExitProcess",
            "GetCommandLineW",
            "GetEnvironmentVariableW",
            "GetFileAttributesW",
            "GetModuleFileNameW",
            "GetProcAddress",
            "LoadLibraryExW",
            "LoadLibraryW",
            "LocalFree",
            "SetDllDirectoryW",
            "WideCharToMultiByte",
            "CommandLineToArgvW",
        )
        boot_asm = "\n".join([
            "include 'fasm2.inc'",
            "format MS64 COFF",
            "",
            *(f"public {s}" for s in sorted(boot_publics)),
            *(f"extrn {s}" for s in win_imports),
            *(f"extrn {s}" for s in sorted(boot_fn_extrns)),
            "",
            "section '.text' code readable executable align 16",
            *boot_text,
            "",
            "section '.rdata' data readable align 16",
            *ro_lines,
            "",
            "section '.data' data readable writeable align 16",
            *boot_data,
        ]) + "\n"

        # Partition library/stdlib modules first (deterministically sorted) and isolate
        # project/entry modules into trailing shard(s) so incremental rebuilds hit library cache.
        proj_set = set(project_modules) if project_modules is not None else {prog.entry_module}
        stable_mods = [prog.modules[k] for k in sorted(prog.modules) if k not in proj_set]
        volatile_mods = [prog.modules[k] for k in sorted(prog.modules) if k in proj_set]

        shards: List[List[ir.IRFunction]] = []
        for group_mods in (stable_mods, volatile_mods):
            cur_shard: List[ir.IRFunction] = []
            for mod_obj in group_mods:
                m_funcs = list(mod_obj.functions.values())
                if cur_shard and len(cur_shard) + len(m_funcs) > shard_funcs_limit:
                    shards.append(cur_shard)
                    cur_shard = []
                cur_shard.extend(m_funcs)
            if cur_shard:
                shards.append(cur_shard)

        all_debug_records = list(self._func_debug_records)
        shard_asms: List[str] = []
        for s_funcs in shards:
            self._reset_pools()
            self._use_const_obj_cache = False
            s_func_lines: List[str] = []
            for fn in s_funcs:
                s_func_lines.extend(self._emit_function(fn))
                s_func_lines.append("")
            all_debug_records.extend(self._func_debug_records)
            s_pool_lines = self._emit_pools_and_method_defs(s_funcs, include_mp_mdefs=False)

            local_defs: Set[str] = set()
            for ln in [*s_func_lines, *s_pool_lines]:
                code = ln.split(";", 1)[0].strip()
                m1 = def_lbl_re.match(code) or def_data_re.match(code)
                if m1:
                    local_defs.add(m1.group(1))

            ext_refs: Set[str] = set()
            for ln in [*s_func_lines, *s_pool_lines]:
                code = ln.split(";", 1)[0]
                for ref in ext_any_re.findall(code):
                    if ref not in local_defs:
                        ext_refs.add(ref)

            pub_lines = [f"public _pyfasm_fn_{fn.name}" for fn in s_funcs]
            pub_lines.extend(f"public _pyfasm_fn_end_{fn.name}" for fn in s_funcs)
            pub_lines.extend(f"public _pyfasm_pywrap_{fn.name}" for fn in s_funcs if fn.export_to_python)
            shard_asms.append(
                "\n".join([
                    "include 'fasm2.inc'",
                    "format MS64 COFF",
                    "",
                    *pub_lines,
                    *(f"extrn {s}" for s in sorted(ext_refs)),
                    "",
                    "section '.text' code readable executable align 16",
                    *s_func_lines,
                    "",
                    "section '.rdata' data readable align 16",
                    *s_pool_lines,
                ]) + "\n"
            )

        self._func_debug_records = all_debug_records
        return boot_asm, shard_asms

    def _emit_posix_dl_and_argv(
        self,
        info: Dict[str, Any],
        *,
        dlopen_slot: str,
        dlsym_slot: str,
        getenv_slot: str,
        dlopen_flags: int,
        lib_full_c: str,
        lib_name_c: str,
        env_lib_c: str,
        env_dll_c: str,
        rt_prefix_c: str,
    ) -> Tuple[List[str], List[str]]:
        """Emit POSIX shared runtime_dir builder, dlopen/dlsym resolution, and sys.executable/sys.argv."""
        dl_resolve = [
            "    ; Compute pyfasm_rt_dir_u8 = dirname(pyfasm_exe_path_u8) + '/' + rt_prefix_u8",
            "    lea r12, [pyfasm_exe_path_u8]",
            "    lea r13, [pyfasm_rt_dir_u8]",
            "    xor ecx, ecx",
            ".px_len:",
            "    cmp byte [r12 + rcx], 0",
            "    je .px_scan",
            "    inc ecx",
            "    cmp ecx, 2040",
            "    jl .px_len",
            ".px_scan:",
            "    dec ecx",
            "    js .px_rt_fallback",
            "    cmp byte [r12 + rcx], 0x2F",
            "    je .px_found_slash",
            "    jmp .px_scan",
            ".px_found_slash:",
            "    inc ecx",
            "    xor edx, edx",
            ".px_cpy_base:",
            "    cmp edx, ecx",
            "    jge .px_cpy_prefix",
            "    mov al, byte [r12 + rdx]",
            "    mov byte [r13 + rdx], al",
            "    inc edx",
            "    jmp .px_cpy_base",
            ".px_rt_fallback:",
            "    mov edx, 2",
            "    mov byte [r13], 0x2E",
            "    mov byte [r13 + 1], 0x2F",
            ".px_cpy_prefix:",
            "    lea r13, [r13 + rdx]",
            f"    lea r12, [{rt_prefix_c}]",
            ".px_cpy_pf:",
            "    mov al, byte [r12]",
            "    mov byte [r13], al",
            "    inc r12",
            "    inc r13",
            "    test al, al",
            "    jnz .px_cpy_pf",
            "    ; Resolve CPython shared library via dlopen(path, RTLD_LAZY | RTLD_GLOBAL)",
            f"    lea rdi, [{env_lib_c}]",
            f"    call qword [{getenv_slot}]",
            "    test rax, rax",
            "    jnz .px_try_env",
            f"    lea rdi, [{env_dll_c}]",
            f"    call qword [{getenv_slot}]",
            "    test rax, rax",
            "    jz .px_try_rt_lib",
            ".px_try_env:",
            "    cmp byte [rax], 0",
            "    je .px_try_rt_lib",
            "    mov rdi, rax",
            f"    mov esi, {dlopen_flags}",
            f"    call qword [{dlopen_slot}]",
            "    test rax, rax",
            "    jnz .px_lib_loaded",
            ".px_try_rt_lib:",
            "    lea r12, [pyfasm_rt_dir_u8]",
            "    lea r13, [rbp - 2080]",
            ".px_cpy_rtd:",
            "    mov al, byte [r12]",
            "    test al, al",
            "    jz .px_cpy_libn",
            "    mov byte [r13], al",
            "    inc r12",
            "    inc r13",
            "    jmp .px_cpy_rtd",
            ".px_cpy_libn:",
            f"    lea r12, [{lib_name_c}]",
            ".px_cpy_ln:",
            "    mov al, byte [r12]",
            "    mov byte [r13], al",
            "    inc r12",
            "    inc r13",
            "    test al, al",
            "    jnz .px_cpy_ln",
            "    lea rdi, [rbp - 2080]",
            f"    mov esi, {dlopen_flags}",
            f"    call qword [{dlopen_slot}]",
            "    test rax, rax",
            "    jnz .px_lib_loaded",
            f"    lea rdi, [{lib_full_c}]",
            f"    mov esi, {dlopen_flags}",
            f"    call qword [{dlopen_slot}]",
            "    test rax, rax",
            "    jnz .px_lib_loaded",
            f"    lea rdi, [{lib_name_c}]",
            f"    mov esi, {dlopen_flags}",
            f"    call qword [{dlopen_slot}]",
            "    test rax, rax",
            "    jz .fatal_exit",
            ".px_lib_loaded:",
            "    mov qword [pyfasm_python_hmodule], rax",
            "    mov rbx, rax",
            "    lea r12, [pyapi_resolve_table]",
            ".px_resolve_loop:",
            "    mov rsi, qword [r12]",
            "    test rsi, rsi",
            "    jz .resolved_all",
            "    mov rdi, rbx",
            f"    call qword [{dlsym_slot}]",
            "    test rax, rax",
            "    jnz .px_resolve_store",
            "    mov rsi, qword [r12 + 8]",
            "    test rsi, rsi",
            "    jz .px_resolve_miss",
            "    mov rdi, rbx",
            f"    call qword [{dlsym_slot}]",
            "    test rax, rax",
            "    jnz .px_resolve_store",
            ".px_resolve_miss:",
            "    cmp qword [r12 + 24], 0",
            "    je .fatal_exit",
            "    xor eax, eax",
            ".px_resolve_store:",
            "    mov r10, qword [r12 + 16]",
            "    mov qword [r10], rax",
            "    add r12, 32",
            "    jmp .px_resolve_loop",
        ]

        sys_argv = [
            "    lea rdi, [pyfasm_exe_path_u8]",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .after_sys_setup",
            "    mov rbx, rax",
            f"    lea rdi, [{info['exe_attr_c']}]",
            "    mov rsi, rbx",
            "    call qword [pyapi_PySys_SetObject]",
            "    xor edi, edi",
            "    call qword [pyapi_PyList_New]",
            "    test rax, rax",
            "    jz .drop_exestr",
            "    mov r12, rax",
            "    mov r14, qword [rbp - 2200]",  # original RSP (&argc)
            "    mov r15, qword [r14]",         # argc
            "    cmp r15, 0",
            "    jg .px_has_argv",
            "    mov rdi, r12",
            "    mov rsi, rbx",
            "    call qword [pyapi_PyList_Append]",
            "    jmp .px_set_argv",
            ".px_has_argv:",
            "    xor r13d, r13d",
            ".px_argv_loop:",
            "    cmp r13, r15",
            "    jge .px_set_argv",
            "    mov rdi, qword [r14 + 8 + r13*8]",
            "    test rdi, rdi",
            "    jz .px_argv_next",
            "    call qword [pyapi_PyUnicode_FromString]",
            "    test rax, rax",
            "    jz .px_argv_next",
            "    mov rdi, r12",
            "    mov rsi, rax",
            "    mov qword [rbp - 16], rax",
            "    call qword [pyapi_PyList_Append]",
            "    mov rdi, qword [rbp - 16]",
            "    call qword [pyapi_Py_DecRef]",
            ".px_argv_next:",
            "    inc r13",
            "    jmp .px_argv_loop",
            ".px_set_argv:",
            f"    lea rdi, [{info['argv_c']}]",
            "    mov rsi, r12",
            "    call qword [pyapi_PySys_SetObject]",
            "    mov rdi, r12",
            "    call qword [pyapi_Py_DecRef]",
            ".drop_exestr:",
            "    mov rdi, rbx",
            "    call qword [pyapi_Py_DecRef]",
        ]
        return dl_resolve, sys_argv

    def _emit_win64_pre_init(self, python_dll: Path) -> List[str]:
        """Configure `Py_UTF8Mode` (`PYTHONUTF8=1`) and `Py_SetPythonHome` before `Py_InitializeEx`."""
        env_utf8_w = self._wstr("PYTHONUTF8")
        env_home_w = self._wstr("PYTHONHOME")
        lib_os_w = self._wstr("Lib\\os.py")
        pybase_dir = python_dll.parent
        pybase_w = self._wstr(str(pybase_dir))
        pybase_os_w = self._wstr(str(pybase_dir / "Lib" / "os.py"))
        return [
            "    mov rax, qword [pyapi_opt_Py_UTF8Mode]",
            "    test rax, rax",
            "    jz .w_after_utf8",
            f"    lea rcx, [{env_utf8_w}]",
            "    lea rdx, [rbp - 2080]",
            "    mov r8d, 16",
            "    call qword [GetEnvironmentVariableW]",
            "    cmp eax, 1",
            "    jne .w_after_utf8",
            "    cmp word [rbp - 2080], 0x0031",
            "    jne .w_after_utf8",
            "    mov rax, qword [pyapi_opt_Py_UTF8Mode]",
            "    mov dword [rax], 1",
            ".w_after_utf8:",
            "    mov rax, qword [pyapi_opt_Py_SetPythonHome]",
            "    test rax, rax",
            "    jz .w_home_done",
            f"    lea rcx, [{env_home_w}]",
            "    lea rdx, [rbp - 2080]",
            "    mov r8d, 4",
            "    call qword [GetEnvironmentVariableW]",
            "    test eax, eax",
            "    jnz .w_home_done",
            "    ; 1) Prefer staged <rt_dir>Lib\\os.py",
            "    lea rsi, [pyfasm_rt_dir_w]",
            "    lea rdi, [rbp - 2080]",
            "    xor ecx, ecx",
            ".wh_rt_c:",
            "    cmp ecx, 900",
            "    jge .wh_try_dll",
            "    mov ax, word [rsi + rcx*2]",
            "    test ax, ax",
            "    jz .wh_rt_os",
            "    mov word [rdi + rcx*2], ax",
            "    inc ecx",
            "    jmp .wh_rt_c",
            ".wh_rt_os:",
            "    test ecx, ecx",
            "    jz .wh_try_dll",
            "    mov r14d, ecx",
            f"    lea r12, [{lib_os_w}]",
            "    xor edx, edx",
            ".wh_rt_cat:",
            "    mov ax, word [r12 + rdx*2]",
            "    mov word [rdi + rcx*2], ax",
            "    inc ecx",
            "    inc edx",
            "    test ax, ax",
            "    jnz .wh_rt_cat",
            "    lea rcx, [rbp - 2080]",
            "    call qword [GetFileAttributesW]",
            "    cmp eax, -1",
            "    je .wh_try_dll",
            "    lea rsi, [pyfasm_rt_dir_w]",
            "    lea rdi, [pyfasm_pyhome_w]",
            "    xor ecx, ecx",
            ".wh_rt_sv:",
            "    cmp ecx, r14d",
            "    jge .wh_strip_st",
            "    mov ax, word [rsi + rcx*2]",
            "    mov word [rdi + rcx*2], ax",
            "    inc ecx",
            "    jmp .wh_rt_sv",
            ".wh_strip_st:",
            "    mov word [rdi + rcx*2], 0",
            ".wh_strip_lp:",
            "    cmp ecx, 3",
            "    jle .wh_call_set",
            "    mov ax, word [rdi + rcx*2 - 2]",
            "    cmp ax, 0x005C",
            "    je .wh_strip_dec",
            "    cmp ax, 0x002F",
            "    jne .wh_call_set",
            ".wh_strip_dec:",
            "    dec ecx",
            "    mov word [rdi + rcx*2], 0",
            "    jmp .wh_strip_lp",
            ".wh_call_set:",
            "    lea rcx, [pyfasm_pyhome_w]",
            "    call qword [pyapi_opt_Py_SetPythonHome]",
            "    jmp .w_home_done",
            ".wh_try_dll:",
            "    ; 2) Probe directory of actually loaded python3X.dll",
            "    mov rcx, qword [pyfasm_python_hmodule]",
            "    lea rdx, [pyfasm_pyhome_w]",
            "    mov r8d, 900",
            "    call qword [GetModuleFileNameW]",
            "    test eax, eax",
            "    jz .wh_try_base",
            "    cmp eax, 900",
            "    jae .wh_try_base",
            "    lea rdi, [pyfasm_pyhome_w]",
            "    mov ecx, eax",
            ".wh_dl_sl:",
            "    dec ecx",
            "    js .wh_try_base",
            "    mov ax, word [rdi + rcx*2]",
            "    cmp ax, 0x005C",
            "    je .wh_dl_found",
            "    cmp ax, 0x002F",
            "    je .wh_dl_found",
            "    jmp .wh_dl_sl",
            ".wh_dl_found:",
            "    inc ecx",
            "    mov r14d, ecx",
            "    lea rdi, [rbp - 2080]",
            "    lea rsi, [pyfasm_pyhome_w]",
            "    xor edx, edx",
            ".wh_dl_cp:",
            "    cmp edx, ecx",
            "    jge .wh_dl_os",
            "    mov ax, word [rsi + rdx*2]",
            "    mov word [rdi + rdx*2], ax",
            "    inc edx",
            "    jmp .wh_dl_cp",
            ".wh_dl_os:",
            f"    lea r12, [{lib_os_w}]",
            "    xor edx, edx",
            ".wh_dl_cat:",
            "    mov ax, word [r12 + rdx*2]",
            "    mov word [rdi + rcx*2], ax",
            "    inc ecx",
            "    inc edx",
            "    test ax, ax",
            "    jnz .wh_dl_cat",
            "    lea rcx, [rbp - 2080]",
            "    call qword [GetFileAttributesW]",
            "    cmp eax, -1",
            "    je .wh_try_base",
            "    lea rdi, [pyfasm_pyhome_w]",
            "    mov ecx, r14d",
            "    jmp .wh_strip_st",
            ".wh_try_base:",
            "    ; 3) Fallback to compile-time host base prefix if valid",
            f"    lea rcx, [{pybase_os_w}]",
            "    call qword [GetFileAttributesW]",
            "    cmp eax, -1",
            "    je .w_home_done",
            f"    lea rcx, [{pybase_w}]",
            "    call qword [pyapi_opt_Py_SetPythonHome]",
            ".w_home_done:",
        ]

    def _emit_posix_pythonhome_setup(
        self,
        py_lib: Path,
        *,
        getenv_slot: str,
        setenv_slot: str,
        access_slot: str,
    ) -> List[str]:
        """Configure PYTHONHOME from staged `_runtime/lib/pythonX.Y` (or host fallback) before `Py_InitializeEx`."""
        m_ver = re.search(r"python(\d+)\.(\d+)(t?)", py_lib.name)
        ver_base = f"python{m_ver.group(1)}.{m_ver.group(2)}" if m_ver else f"python{sys.version_info.major}.{sys.version_info.minor}"
        if py_lib.parent.name in ("lib", "lib64", "bin"):
            py_home_path = py_lib.parent.parent
        elif py_lib.parent.parent.name in ("lib", "lib64"):
            py_home_path = py_lib.parent.parent.parent
        else:
            py_home_path = py_lib.parent
        ver_t = f"{ver_base}t" if (m_ver and m_ver.group(3)) or py_lib.stem.endswith("t") else ver_base
        if ver_t != ver_base and (py_home_path / "lib" / ver_t / "os.py").is_file():
            ver_tag = ver_t
        elif (py_home_path / "lib" / ver_base / "os.py").is_file():
            ver_tag = ver_base
        else:
            ver_tag = ver_t
        py_home_str = str(py_home_path).replace("\\", "/")
        env_pyhome_c = self._cstr("PYTHONHOME")
        env_utf8_c = self._cstr("PYTHONUTF8")
        os_rel_c = self._cstr(f"lib/{ver_tag}/os.py")
        py_home_c = self._cstr(py_home_str)
        py_home_os_c = self._cstr(f"{py_home_str.rstrip('/')}/lib/{ver_tag}/os.py")

        return [
            "    ; Probe staged <pyfasm_rt_dir_u8>lib/pythonX.Y/os.py before Py_InitializeEx",
            "    lea r12, [pyfasm_rt_dir_u8]",
            "    lea r13, [rbp - 2080]",
            "    xor ecx, ecx",
            ".pxh_cpy1:",
            "    cmp ecx, 1900",
            "    jge .pxh_try_host",
            "    mov al, byte [r12 + rcx]",
            "    test al, al",
            "    jz .pxh_cat_os",
            "    mov byte [r13 + rcx], al",
            "    inc ecx",
            "    jmp .pxh_cpy1",
            ".pxh_cat_os:",
            "    mov r14d, ecx",
            f"    lea r12, [{os_rel_c}]",
            "    xor edx, edx",
            ".pxh_cpy2:",
            "    mov al, byte [r12 + rdx]",
            "    mov byte [r13 + rcx], al",
            "    inc ecx",
            "    inc edx",
            "    test al, al",
            "    jnz .pxh_cpy2",
            "    mov rdi, r13",
            "    xor esi, esi",
            f"    call qword [{access_slot}]",
            "    test eax, eax",
            "    jnz .pxh_try_host",
            "    mov ecx, r14d",
            "    mov byte [r13 + rcx], 0",
            ".pxh_strip_sl:",
            "    cmp ecx, 1",
            "    jle .pxh_set_rt",
            "    mov al, byte [r13 + rcx - 1]",
            "    cmp al, 0x2F",
            "    jne .pxh_set_rt",
            "    dec ecx",
            "    mov byte [r13 + rcx], 0",
            "    jmp .pxh_strip_sl",
            ".pxh_set_rt:",
            f"    lea rdi, [{env_pyhome_c}]",
            "    mov rsi, r13",
            "    mov edx, 1",
            f"    call qword [{setenv_slot}]",
            "    jmp .pxh_done",
            ".pxh_try_host:",
            f"    lea rdi, [{env_pyhome_c}]",
            f"    call qword [{getenv_slot}]",
            "    test rax, rax",
            "    jz .pxh_probe_host",
            "    cmp byte [rax], 0",
            "    jne .pxh_done",
            ".pxh_probe_host:",
            f"    lea rdi, [{py_home_os_c}]",
            "    xor esi, esi",
            f"    call qword [{access_slot}]",
            "    test eax, eax",
            "    jnz .pxh_done",
            f"    lea rdi, [{env_pyhome_c}]",
            f"    lea rsi, [{py_home_c}]",
            "    xor edx, edx",
            f"    call qword [{setenv_slot}]",
            ".pxh_done:",
            "    mov rax, qword [pyapi_opt_Py_UTF8Mode]",
            "    test rax, rax",
            "    jz .pxh_after_utf8",
            f"    lea rdi, [{env_utf8_c}]",
            f"    call qword [{getenv_slot}]",
            "    test rax, rax",
            "    jz .pxh_after_utf8",
            "    cmp byte [rax], 0x31",
            "    jne .pxh_after_utf8",
            "    cmp byte [rax + 1], 0",
            "    jne .pxh_after_utf8",
            "    mov rax, qword [pyapi_opt_Py_UTF8Mode]",
            "    mov dword [rax], 1",
            ".pxh_after_utf8:",
        ]

    def generate_elf64_exe(
        self,
        mod: ir.IRModule,
        python_lib: Optional[Path] = None,
        extra_sys_paths: Sequence[str] = (),
        runtime_rel_dir: str = "_runtime",
    ) -> str:
        """Emit standalone dynamic ELF64 (`fasmg`) assembly for a single `IRModule` on Linux x86-64."""
        ir.verify_ir_module(mod)
        prog = ir.IRProgram(modules={mod.name: mod}, entry_module=mod.name, all_functions=dict(mod.functions))
        return self.generate_program_elf64_exe(
            prog,
            python_lib=python_lib,
            extra_sys_paths=extra_sys_paths,
            runtime_rel_dir=runtime_rel_dir,
        )

    def generate_program_elf64_exe(
        self,
        prog: ir.IRProgram,
        python_lib: Optional[Path] = None,
        extra_sys_paths: Sequence[str] = (),
        runtime_rel_dir: str = "_runtime",
    ) -> str:
        """Emit standalone dynamic ELF64 (`fasmg`, zero external linker) executable for Linux x86-64."""
        self._set_target("linux")
        py_lib = python_lib if python_lib is not None else detect_python_lib_path(target="linux")
        info = self._prepare_program_tables(prog, extra_sys_paths=extra_sys_paths, path_sep="/")
        info["pybase_c"] = self._cstr(str(py_lib.parent))
        lib_full_c = self._cstr(str(py_lib))
        lib_name_c = self._cstr(py_lib.name)
        env_lib_c = self._cstr("PYFASM_PYTHON_LIB")
        env_dll_c = self._cstr("PYFASM_PYTHON_DLL")
        rt_rel_clean = runtime_rel_dir.strip("\\/").replace("\\", "/")
        rt_prefix_c = self._cstr((rt_rel_clean + "/") if rt_rel_clean else "")
        proc_exe_c = self._cstr("/proc/self/exe")

        dl_resolve, sys_argv = self._emit_posix_dl_and_argv(
            info,
            dlopen_slot="imp_dlopen",
            dlsym_slot="imp_dlsym",
            getenv_slot="imp_getenv",
            dlopen_flags=0x101,  # Linux glibc: RTLD_LAZY | RTLD_GLOBAL
            lib_full_c=lib_full_c,
            lib_name_c=lib_name_c,
            env_lib_c=env_lib_c,
            env_dll_c=env_dll_c,
            rt_prefix_c=rt_prefix_c,
        )
        posix_pre = self._emit_posix_pythonhome_setup(
            py_lib, getenv_slot="imp_getenv", setenv_slot="imp_setenv", access_slot="imp_access"
        )
        boot_lines = self._emit_python_boot_and_run(
            info,
            emit_sys_exe_and_argv=sys_argv,
            rt_dir_label="pyfasm_rt_dir_u8",
            rt_dir_is_wide=False,
            posix_pre_init=posix_pre,
        )
        ro_lines, rw_lines = self._emit_program_tables_and_bss(info)

        lines: List[str] = [
            "; ============================================================================",
            "; PyFASM2 Dual-ABI Native ELF64 Dynamic Executable (`fasmg` / Linux x86-64)",
            f"; Entry module: {prog.entry_module} ({len(prog.modules)} compiled modules)",
            "; ============================================================================",
            "include 'fasm2.inc'",
            "format ELF64 executable 3 at 0x400000",
            "entry _pyfasm_entry",
            "",
            "segment interpreter readable",
            "    db '/lib64/ld-linux-x86-64.so.2', 0",
            "",
            "segment readable executable",
            "_pyfasm_entry:",
            "    mov r15, rsp",
            "    push rbp",
            "    mov rbp, rsp",
            "    and rsp, -16",
            "    sub rsp, 2240",
            "    mov qword [rbp - 2200], r15",
            f"    lea rdi, [{proc_exe_c}]",
            "    lea rsi, [pyfasm_exe_path_u8]",
            "    mov edx, 2047",
            "    call qword [imp_readlink]",
            "    test rax, rax",
            "    jle .elf_fallback_argv0",
            "    mov byte [pyfasm_exe_path_u8 + rax], 0",
            "    jmp .elf_exe_ready",
            ".elf_fallback_argv0:",
            "    mov r14, qword [rbp - 2200]",
            "    cmp qword [r14], 0",
            "    jle .elf_exe_empty",
            "    mov rsi, qword [r14 + 8]",
            "    test rsi, rsi",
            "    jz .elf_exe_empty",
            "    lea rdi, [pyfasm_exe_path_u8]",
            "    xor ecx, ecx",
            ".elf_cpy_a0:",
            "    mov al, byte [rsi + rcx]",
            "    mov byte [rdi + rcx], al",
            "    test al, al",
            "    jz .elf_exe_ready",
            "    inc ecx",
            "    cmp ecx, 2040",
            "    jl .elf_cpy_a0",
            ".elf_exe_empty:",
            "    mov byte [pyfasm_exe_path_u8], 0",
            ".elf_exe_ready:",
            *dl_resolve,
            *boot_lines,
            "    mov edi, dword [rbp - 8]",
            "    call qword [imp_exit]",
            ".fatal_exit:",
            "    mov edi, 255",
            "    call qword [imp_exit]",
            "",
            *info["helper_lines"],
            "",
            *info["mp_lines"],
            "",
            *info["func_lines"],
            "",
            "segment readable",
            *ro_lines,
            "",
            "; Dynamic linking metadata for ld-linux-x86-64.so.2",
            "align 8",
            "elf_dynstr:",
            "    db 0",
            "elf_str_libdl db 'libdl.so.2', 0",
            "elf_str_libc db 'libc.so.6', 0",
            "elf_str_dlopen db 'dlopen', 0",
            "elf_str_dlsym db 'dlsym', 0",
            "elf_str_readlink db 'readlink', 0",
            "elf_str_getenv db 'getenv', 0",
            "elf_str_exit db 'exit', 0",
            "elf_str_setenv db 'setenv', 0",
            "elf_str_access db 'access', 0",
            "ELF_DYNSTR_SIZE = $ - elf_dynstr",
            "",
            "align 8",
            "elf_dynsym:",
            "    dq 0, 0, 0",
            "    dd elf_str_dlopen - elf_dynstr",
            "    db 0x12, 0",
            "    dw 0",
            "    dq 0, 0",
            "    dd elf_str_dlsym - elf_dynstr",
            "    db 0x12, 0",
            "    dw 0",
            "    dq 0, 0",
            "    dd elf_str_readlink - elf_dynstr",
            "    db 0x12, 0",
            "    dw 0",
            "    dq 0, 0",
            "    dd elf_str_getenv - elf_dynstr",
            "    db 0x12, 0",
            "    dw 0",
            "    dq 0, 0",
            "    dd elf_str_exit - elf_dynstr",
            "    db 0x12, 0",
            "    dw 0",
            "    dq 0, 0",
            "    dd elf_str_setenv - elf_dynstr",
            "    db 0x12, 0",
            "    dw 0",
            "    dq 0, 0",
            "    dd elf_str_access - elf_dynstr",
            "    db 0x12, 0",
            "    dw 0",
            "    dq 0, 0",
            "",
            "align 8",
            "elf_hash:",
            "    dd 1, 8",
            "    dd 1",
            "    dd 0, 2, 3, 4, 5, 6, 7, 0",
            "",
            "align 8",
            "elf_rela:",
            "    dq imp_dlopen,   (1 shl 32) or 6, 0",
            "    dq imp_dlsym,    (2 shl 32) or 6, 0",
            "    dq imp_readlink, (3 shl 32) or 6, 0",
            "    dq imp_getenv,   (4 shl 32) or 6, 0",
            "    dq imp_exit,     (5 shl 32) or 6, 0",
            "    dq imp_setenv,   (6 shl 32) or 6, 0",
            "    dq imp_access,   (7 shl 32) or 6, 0",
            "ELF_RELA_SIZE = $ - elf_rela",
            "",
            "segment dynamic readable writeable",
            "    dq 1, elf_str_libdl - elf_dynstr",  # DT_NEEDED
            "    dq 1, elf_str_libc - elf_dynstr",   # DT_NEEDED
            "    dq 4, elf_hash",                    # DT_HASH
            "    dq 5, elf_dynstr",                  # DT_STRTAB
            "    dq 6, elf_dynsym",                  # DT_SYMTAB
            "    dq 10, ELF_DYNSTR_SIZE",            # DT_STRSZ
            "    dq 11, 24",                         # DT_SYMENT
            "    dq 7, elf_rela",                    # DT_RELA
            "    dq 8, ELF_RELA_SIZE",               # DT_RELASZ
            "    dq 9, 24",                          # DT_RELAENT
            "    dq 0, 0",                           # DT_NULL
            "",
            "segment readable writeable",
            "align 8",
            "imp_dlopen dq 0",
            "imp_dlsym dq 0",
            "imp_readlink dq 0",
            "imp_getenv dq 0",
            "imp_exit dq 0",
            "imp_setenv dq 0",
            "imp_access dq 0",
            *rw_lines,
            "",
            "segment gnustack readable writeable",
        ]
        return "\n".join(lines) + "\n"

    def generate_macho64_exe(
        self,
        mod: ir.IRModule,
        python_lib: Optional[Path] = None,
        extra_sys_paths: Sequence[str] = (),
        runtime_rel_dir: str = "_runtime",
    ) -> str:
        """Emit standalone MachO64 (`fasmg`) executable for a single `IRModule` on macOS x86-64."""
        ir.verify_ir_module(mod)
        prog = ir.IRProgram(modules={mod.name: mod}, entry_module=mod.name, all_functions=dict(mod.functions))
        return self.generate_program_macho64_exe(
            prog,
            python_lib=python_lib,
            extra_sys_paths=extra_sys_paths,
            runtime_rel_dir=runtime_rel_dir,
        )

    def generate_program_macho64_exe(
        self,
        prog: ir.IRProgram,
        python_lib: Optional[Path] = None,
        extra_sys_paths: Sequence[str] = (),
        runtime_rel_dir: str = "_runtime",
    ) -> str:
        """Emit standalone MachO64 (`fasmg`) executable for Apple macOS x86-64 (16KB page aligned)."""
        self._set_target("macos")
        py_lib = python_lib if python_lib is not None else detect_python_lib_path(target="macos")
        info = self._prepare_program_tables(prog, extra_sys_paths=extra_sys_paths, path_sep="/")
        info["pybase_c"] = self._cstr(str(py_lib.parent))
        lib_full_c = self._cstr(str(py_lib))
        lib_name_c = self._cstr(py_lib.name)
        env_lib_c = self._cstr("PYFASM_PYTHON_LIB")
        env_dll_c = self._cstr("PYFASM_PYTHON_DLL")
        rt_rel_clean = runtime_rel_dir.strip("\\/").replace("\\", "/")
        rt_prefix_c = self._cstr((rt_rel_clean + "/") if rt_rel_clean else "")

        dl_resolve, sys_argv = self._emit_posix_dl_and_argv(
            info,
            dlopen_slot="dlopen.ptr",
            dlsym_slot="dlsym.ptr",
            getenv_slot="getenv.ptr",
            dlopen_flags=0x9,  # macOS Darwin: RTLD_LAZY | RTLD_GLOBAL (0x8)
            lib_full_c=lib_full_c,
            lib_name_c=lib_name_c,
            env_lib_c=env_lib_c,
            env_dll_c=env_dll_c,
            rt_prefix_c=rt_prefix_c,
        )
        posix_pre = self._emit_posix_pythonhome_setup(
            py_lib, getenv_slot="getenv.ptr", setenv_slot="setenv.ptr", access_slot="access.ptr"
        )
        boot_lines = self._emit_python_boot_and_run(
            info,
            emit_sys_exe_and_argv=sys_argv,
            rt_dir_label="pyfasm_rt_dir_u8",
            rt_dir_is_wide=False,
            posix_pre_init=posix_pre,
        )
        ro_lines, rw_lines = self._emit_program_tables_and_bss(info)

        lines: List[str] = [
            "; ============================================================================",
            "; PyFASM2 Dual-ABI Native MachO64 Executable (`fasmg` / Apple macOS x86-64)",
            f"; Entry module: {prog.entry_module} ({len(prog.modules)} compiled modules)",
            "; ============================================================================",
            "include 'fasm2.inc'",
            "MachO.Settings.SegmentAlignment = 4000h",
            "MachO.Settings.FileAlignment = 4000h",
            "MachO.Settings.HeaderPad = 1024",
            "format MachO64 executable",
            "entry _pyfasm_entry",
            "interpreter '/usr/lib/dyld'",
            "uses '/usr/lib/libSystem.B.dylib'",
            "import dlopen, '_dlopen', \\",
            "       dlsym, '_dlsym', \\",
            "       getenv, '_getenv', \\",
            "       setenv, '_setenv', \\",
            "       access, '_access', \\",
            "       ns_exec_path, '__NSGetExecutablePath', \\",
            "       realpath, '_realpath', \\",
            "       exit, '_exit'",
            "MachO.command 32h ; LC_BUILD_VERSION (macOS 11.0+ / Rosetta 2 compatible)",
            "dd 1, 0B0000h, 0B0000h, 0",
            "",
            "segment '__TEXT' readable executable",
            "section '__text' align 16",
            "_pyfasm_entry:",
            "    mov r15, rsp",
            "    push rbp",
            "    mov rbp, rsp",
            "    and rsp, -16",
            "    sub rsp, 2240",
            "    mov qword [rbp - 2200], r15",
            "    mov dword [rbp - 2088], 2048",
            "    lea rdi, [rbp - 2080]",
            "    lea rsi, [rbp - 2088]",
            "    call qword [ns_exec_path.ptr]",
            "    test eax, eax",
            "    jnz .mac_fallback_argv0",
            "    lea rdi, [rbp - 2080]",
            "    lea rsi, [pyfasm_exe_path_u8]",
            "    call qword [realpath.ptr]",
            "    test rax, rax",
            "    jnz .mac_exe_ready",
            "    lea rsi, [rbp - 2080]",
            "    jmp .mac_cpy_src",
            ".mac_fallback_argv0:",
            "    mov r14, qword [rbp - 2200]",
            "    cmp qword [r14], 0",
            "    jle .mac_exe_empty",
            "    mov rsi, qword [r14 + 8]",
            "    test rsi, rsi",
            "    jz .mac_exe_empty",
            ".mac_cpy_src:",
            "    lea rdi, [pyfasm_exe_path_u8]",
            "    xor ecx, ecx",
            ".mac_cpy_loop:",
            "    mov al, byte [rsi + rcx]",
            "    mov byte [rdi + rcx], al",
            "    test al, al",
            "    jz .mac_exe_ready",
            "    inc ecx",
            "    cmp ecx, 2040",
            "    jl .mac_cpy_loop",
            ".mac_exe_empty:",
            "    mov byte [pyfasm_exe_path_u8], 0",
            ".mac_exe_ready:",
            *dl_resolve,
            *boot_lines,
            "    mov edi, dword [rbp - 8]",
            "    call qword [exit.ptr]",
            ".fatal_exit:",
            "    mov edi, 255",
            "    call qword [exit.ptr]",
            "",
            *info["helper_lines"],
            "",
            *info["mp_lines"],
            "",
            *info["func_lines"],
            "",
            "segment '__DATA' readable writable",
            "section '__data' align 16",
            *ro_lines,
            *rw_lines,
        ]
        return "\n".join(lines) + "\n"

    def generate_program_exe(
        self,
        prog: ir.IRProgram,
        python_lib: Optional[Path] = None,
        target: str = "win64",
        extra_sys_paths: Sequence[str] = (),
        gui: bool = False,
        runtime_rel_dir: str = "_runtime",
    ) -> str:
        """Dispatch multi-module executable assembly generation across Win64, Linux ELF64, and macOS MachO64."""
        norm = normalize_backend_target(target)
        lib_path = python_lib if python_lib is not None else detect_python_lib_path(target=norm)
        if norm == "win64":
            return self.generate_program_pe64_exe(
                prog,
                python_dll=lib_path,
                extra_sys_paths=extra_sys_paths,
                gui=gui,
                runtime_rel_dir=runtime_rel_dir,
            )
        if norm == "linux":
            return self.generate_program_elf64_exe(
                prog,
                python_lib=lib_path,
                extra_sys_paths=extra_sys_paths,
                runtime_rel_dir=runtime_rel_dir,
            )
        return self.generate_program_macho64_exe(
            prog,
            python_lib=lib_path,
            extra_sys_paths=extra_sys_paths,
            runtime_rel_dir=runtime_rel_dir,
        )

    def _prepare_obj_sections(self, mod: ir.IRModule, target: str) -> Tuple[List[ir.IRFunction], List[str], List[str], List[str], str]:
        self._set_target(target)
        ir.verify_ir_module(mod)
        self._reset_pools()
        self._use_const_obj_cache = False

        funcs = list(mod.functions.values())
        max_bind_params = max((len(_abi_params(fn)) for fn in funcs if fn.export_to_python), default=8)
        func_lines: List[str] = []
        prev_tb = self._emit_tb_hooks
        prev_dl = self._emit_debug_lines
        self._emit_tb_hooks = False
        self._emit_debug_lines = target in ("linux", "macos")
        try:
            for fn in funcs:
                func_lines.extend(self._emit_function(fn))
                func_lines.append("")
        finally:
            self._emit_tb_hooks = prev_tb
            self._emit_debug_lines = prev_dl
        helper_lines = self._emit_runtime_helpers(max_bind_params=max_bind_params, obj_mode=True)
        pool_lines = self._emit_pools_and_method_defs(funcs, include_mp_mdefs=False)
        mod_slot = _mod_slot_label(mod.name)
        return funcs, func_lines, helper_lines, pool_lines, mod_slot

    def _emit_dwarf_sections(self, mod: ir.IRModule, style: str) -> List[str]:
        """Emit DWARF-4 ``.debug_abbrev``, ``.debug_info``, and ``.debug_line`` sections."""
        recs = [r for r in self._func_debug_records if r.get("start_label") and r.get("end_label")]
        if not recs:
            return []

        default_src = recs[0].get("source_file") or f"{mod.name}.py"
        files: List[str] = []
        file_idx: Dict[str, int] = {}

        def _reg_file(path: str) -> int:
            norm = str(path or default_src)
            if norm not in file_idx:
                file_idx[norm] = len(files) + 1
                files.append(norm)
            return file_idx[norm]

        _reg_file(default_src)
        for rec in recs:
            _reg_file(rec.get("source_file") or default_src)
            for _, _, pt_src in rec.get("line_points", ()):
                _reg_file(pt_src)

        first_fn_start = recs[0]["start_label"]
        last_fn_end = recs[-1]["end_label"]
        if style == "elf":
            hdr_abbrev = ["section '.debug_abbrev' align 1", "ELF.SECTION_FLAGS = 0"]
            hdr_info = ["section '.debug_info' align 1", "ELF.SECTION_FLAGS = 0"]
            hdr_line = ["section '.debug_line' align 1", "ELF.SECTION_FLAGS = 0"]
        else:
            hdr_abbrev = ["section '__DWARF':'__debug_abbrev' flags(S_ATTR_DEBUG) align 1"]
            hdr_info = ["section '__DWARF':'__debug_info' flags(S_ATTR_DEBUG) align 1"]
            hdr_line = ["section '__DWARF':'__debug_line' flags(S_ATTR_DEBUG) align 1"]

        out: List[str] = ["", "; --- DWARF-4 Debug Sections ---"]
        out.extend(hdr_abbrev)
        abbrev_bytes = bytes([
            1, 0x11, 1,
            0x25, 0x08,
            0x13, 0x05,
            0x03, 0x08,
            0x10, 0x17,
            0x11, 0x01,
            0x12, 0x06,
            0x00, 0x00,
            2, 0x2E, 0,
            0x03, 0x08,
            0x3A, 0x0F,
            0x3B, 0x06,
            0x11, 0x01,
            0x12, 0x06,
            0x00, 0x00,
            0x00,
        ])
        out.extend(_dwarf_bytes_lines(abbrev_bytes))

        out.append("")
        out.extend(hdr_info)
        out.extend([
            "    dd _pyfasm_dbg_cu_end - _pyfasm_dbg_cu_hdr",
            "_pyfasm_dbg_cu_hdr:",
            "    dw 4",
            "    dd 0",
            "    db 8",
            "    db 1",
            *_dwarf_bytes_lines(b"PyFASM2 Native Python Compiler\x00"),
            "    dw 0x0014",
            *_dwarf_bytes_lines(default_src.encode("utf-8", errors="replace") + b"\x00"),
            "    dd 0",
            f"    dq {first_fn_start}",
            f"    dd {last_fn_end} - {first_fn_start}",
        ])
        for rec in recs:
            fn_points = [pt for pt in rec.get("line_points", ()) if pt[1] > 0]
            decl_line = fn_points[0][1] if fn_points else 1
            f_id = _reg_file(rec.get("source_file") or default_src)
            py_name = str(rec.get("py_name") or rec.get("ir_name") or "<fn>")
            out.extend([
                "    db 2",
                *_dwarf_bytes_lines(py_name.encode("utf-8", errors="replace") + b"\x00"),
                "    db " + ", ".join(f"0x{b:02X}" for b in _uleb128(f_id)),
                f"    dd {int(decl_line)}",
                f"    dq {rec['start_label']}",
                f"    dd {rec['end_label']} - {rec['start_label']}",
            ])
        out.extend([
            "    db 0",
            "_pyfasm_dbg_cu_end:",
        ])

        out.append("")
        out.extend(hdr_line)
        out.extend([
            "    dd _pyfasm_dbg_dl_end - _pyfasm_dbg_dl_start",
            "_pyfasm_dbg_dl_start:",
            "    dw 4",
            "    dd _pyfasm_dbg_dl_hdr_end - _pyfasm_dbg_dl_hdr_start",
            "_pyfasm_dbg_dl_hdr_start:",
            "    db 1, 1, 1, 251, 14, 13",
            "    db 0, 1, 1, 1, 1, 0, 0, 0, 1, 0, 0, 1",
            "    db 0",
        ])
        for fp in files:
            out.extend(_dwarf_bytes_lines(fp.encode("utf-8", errors="replace") + b"\x00"))
            out.append("    db 0, 0, 0")
        out.extend([
            "    db 0",
            "_pyfasm_dbg_dl_hdr_end:",
        ])

        cur_file = 1
        cur_line = 1
        emitted_row = False
        for rec in recs:
            for dbg_lbl, ln, pt_src in rec.get("line_points", ()):
                if not dbg_lbl or ln <= 0:
                    continue
                f_id = _reg_file(pt_src)
                if f_id != cur_file:
                    out.append("    db 4, " + ", ".join(f"0x{b:02X}" for b in _uleb128(f_id)))
                    cur_file = f_id
                out.extend(["    db 0, 9, 2", f"    dq {dbg_lbl}"])
                delta = int(ln) - cur_line
                if delta != 0:
                    out.append("    db 3, " + ", ".join(f"0x{b:02X}" for b in _sleb128(delta)))
                    cur_line = int(ln)
                out.append("    db 1")
                emitted_row = True
        if not emitted_row:
            out.extend(["    db 0, 9, 2", f"    dq {first_fn_start}", "    db 1"])
        out.extend([
            "    db 0, 9, 2",
            f"    dq {last_fn_end}",
            "    db 0, 1, 1",
            "_pyfasm_dbg_dl_end:",
        ])
        return out

    def generate_coff64_obj(self, mod: ir.IRModule) -> str:
        """Emit relocatable MS64 COFF assembly (``.obj``) for modular linking via ``fasmg``."""
        funcs, func_lines, helper_lines, pool_lines, mod_slot = self._prepare_obj_sections(mod, "win64")
        lines: List[str] = [
            "; ============================================================================",
            f"; PyFASM2 Relocatable MS64 COFF Module (`fasmg`): {mod.name}",
            "; ============================================================================",
            "include 'fasm2.inc'",
            "format MS64 COFF",
            "",
        ]
        for fn in funcs:
            lines.append(f"public _pyfasm_fn_{fn.name}")
            if fn.export_to_python:
                lines.append(f"public _pyfasm_pywrap_{fn.name}")
        lines.append(f"extrn {mod_slot}")
        lines.append("extrn pyfasm_func_type_obj")
        lines.append("extrn pyfasm_wrap_builder_obj")
        lines.append("extrn pyfasm_gen_type_obj")
        lines.append("extrn pyfasm_coro_type_obj")
        for sym in _PYAPI_SYMBOLS:
            lines.append(f"extrn pyapi_{sym}")
        lines.extend([
            "",
            "section '.text' code readable executable align 16",
            *helper_lines,
            "",
            *func_lines,
            "",
            "section '.rdata' data readable align 16",
            *pool_lines,
        ])
        return "\n".join(lines) + "\n"

    def generate_elf64_obj(self, mod: ir.IRModule) -> str:
        """Emit relocatable ELF64 object assembly (``.o``) for Linux x86-64."""
        funcs, func_lines, helper_lines, pool_lines, mod_slot = self._prepare_obj_sections(mod, "linux")
        lines: List[str] = [
            "; ============================================================================",
            f"; PyFASM2 Relocatable ELF64 Module (`fasmg`): {mod.name}",
            "; ============================================================================",
            "include 'fasm2.inc'",
            "format ELF64",
            "",
        ]
        for fn in funcs:
            lines.append(f"public _pyfasm_fn_{fn.name}")
            if fn.export_to_python:
                lines.append(f"public _pyfasm_pywrap_{fn.name}")
        lines.append(f"extrn {mod_slot}")
        lines.append("extrn pyfasm_func_type_obj")
        lines.append("extrn pyfasm_wrap_builder_obj")
        lines.append("extrn pyfasm_gen_type_obj")
        lines.append("extrn pyfasm_coro_type_obj")
        for sym in _PYAPI_SYMBOLS:
            lines.append(f"extrn pyapi_{sym}")
        lines.extend([
            "",
            "section '.text' executable align 16",
            *helper_lines,
            "",
            *func_lines,
            "",
            "section '.data' writeable align 16",
            *pool_lines,
            *self._emit_dwarf_sections(mod, "elf"),
        ])
        return "\n".join(lines) + "\n"

    def generate_macho64_obj(self, mod: ir.IRModule) -> str:
        """Emit relocatable MachO64 object assembly (``.o``) for Apple macOS x86-64."""
        funcs, func_lines, helper_lines, pool_lines, mod_slot = self._prepare_obj_sections(mod, "macos")
        extrn_syms = [
            mod_slot,
            "pyfasm_func_type_obj",
            "pyfasm_wrap_builder_obj",
            "pyfasm_gen_type_obj",
            "pyfasm_coro_type_obj",
            *(f"pyapi_{sym}" for sym in _PYAPI_SYMBOLS),
        ]
        public_lines: List[str] = []
        for fn in funcs:
            public_lines.append(f"public _pyfasm_fn_{fn.name} as '_pyfasm_fn_{fn.name}'")
            if fn.export_to_python:
                public_lines.append(f"public _pyfasm_pywrap_{fn.name} as '_pyfasm_pywrap_{fn.name}'")
        extrn_lines = [f"extrn '_{sym}' as {sym}" for sym in extrn_syms]
        lines: List[str] = [
            "; ============================================================================",
            f"; PyFASM2 Relocatable MachO64 Module (`fasmg`): {mod.name}",
            "; ============================================================================",
            "include 'fasm2.inc'",
            "format MachO64",
            "",
            "; Extend MachO64 MH_OBJECT with 64-bit direct pointer relocations (r_length=3)",
            "calminstruction qword? v*",
            "\tcompute v, v",
            "\tcheck ~ v relativeto 0 & v relativeto 1 elementof v & (1 elementof (1 metadataof v) eq MachO.section | 1 elementof (1 metadataof v) eq MachO.symbol)",
            "\tjyes ptr64",
            "\temit 8, v",
            "\texit",
            "\tlocal r, o",
            "    ptr64:",
            "\tcompute r, $% - MachO.SECTION_OFFSET + (1 scaleof (1 metadataof v)) shl 32 + 3 shl 57",
            "\tcheck 1 elementof (1 metadataof v) eq MachO.symbol",
            "\tjno ptr64_emit",
            "\tcompute r, r + 1 shl 59",
            "    ptr64_emit:",
            "\tcompute o, $%",
            "\temit 8, 0 scaleof (1 metadataof v) + 0 scaleof v",
            "\tcheck $% > o",
            "\tjyes ptr64_rec",
            "\texit",
            "    ptr64_rec:",
            "\tpublish :MachO.reloc.stack, r",
            "\tcompute MachO.NRELOC, MachO.NRELOC + 1",
            "end calminstruction",
            "",
            *extrn_lines,
            "",
            "section '__TEXT':'__text' align 16",
            *helper_lines,
            "",
            *func_lines,
            "",
            "section '__DATA':'__data' align 16",
            *pool_lines,
            *self._emit_dwarf_sections(mod, "macho"),
            "",
            *public_lines,
        ]
        return "\n".join(lines) + "\n"

    def generate_obj(self, mod: ir.IRModule, target: str = "win64") -> str:
        """Dispatch relocatable object generation across Win64 COFF, Linux ELF64, and macOS MachO64."""
        norm = normalize_backend_target(target)
        if norm == "win64":
            return self.generate_coff64_obj(mod)
        if norm == "linux":
            return self.generate_elf64_obj(mod)
        return self.generate_macho64_obj(mod)
