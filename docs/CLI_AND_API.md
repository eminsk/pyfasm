# CLI & Python API Reference

---

## 1. Command-Line Interface (`pyfasm64` / `pyfasm`)

Both `pyfasm64` and `pyfasm` (or `python -m pyfasm64` / `python -m pyfasm`) invoke the same CLI entrypoint.

### Global Flags

* `-V`, `--version`: Prints compiler and host Python version (e.g. `pyfasm64 2.7.1 (CPython 3.15.2 (Windows AMD64))`).

### `compile` — Compile Python file or project directory to a native binary

```bash
pyfasm64 compile <source> [OPTIONS]
```

| Option | Default | Description |
| :--- | :--- | :--- |
| `source` | required | Path to a `.py` file or project directory |
| `--profile` | `compiled-python` | `compiled-python` (Dual-ABI IR + CPython/PyPy C-ABI), `pure-fasmg` (zero-runtime IR + traps), or `pure` (legacy FASM 1.73 subset; auto-selected for `--target dll`/`myos`, `--export-fasm`, `--callback-policy report`, `-O`) |
| `-o`, `--output` | `<stem>.<ext>` | Output binary path (`.exe`, `.dll`, `.elf`, `.macho`, `.bin`) |
| `--target` | `win64` | Target platform: `win64`, `dll`, `linux`, `linux-arm64`, `macos`, `macos-arm64`, `macos-universal`, `apple`, `myos` |
| `--onefile` | `False` | Package `--profile compiled-python` output as a single self-extracting executable |
| `--app-bundle` | `False` | Package `macos` / `macos-arm64` / `macos-universal` output as a `.app` bundle with `Info.plist` |
| `--python` | host Python | Target Python / No-GIL / PyPy interpreter path for `--profile compiled-python` |
| `--no-stdlib` | `False` | Skip staging CPython `Lib`/`DLLs` into `_runtime` |
| `--no-compile-packages` | `False` | Skip AOT compiling pure-Python `site-packages` modules |
| `--callback-policy` | `terminal` | Foreign callback error policy (`terminal` abort vs `report` stderr + safe return / HTTP 500) |
| `--gui`, `-w`, `--windowed` | auto-detected | Compile as a Win32 GUI windowed subsystem executable |
| `--console`, `-c` | auto-detected | Compile with console subsystem (standard I/O enabled) |
| `--python-version`, `--py-ver` | host version | Target Python version (e.g. `3.14`, `3.15`, `3.16`) |
| `--optimize`, `-O` | `False` | Enable assembly peephole optimizations (`--profile pure`) |
| `--verbose`, `-v` | `False` | Enable verbose compilation diagnostics |
| `--run` | `False` | Execute the compiled binary immediately after compilation |
| `--no-asm` | `False` | Do not keep intermediate `asm/` or `.asm` outputs |
| `--export-fasm`, `-f` | `None` | Export self-contained compilable FASM folder with build scripts (`--profile pure`) |
| `--icon` | `None` | Path to `.ico` file for Win64/DLL `.rsrc` icon embedding |
| `--strict` | `False` | Promote warnings (`W2004`, `W2005`, `W2006`) to hard errors |

### `check` — Validate compatibility and diagnostics without assembling

```bash
pyfasm64 check <source> [--profile compiled-python|pure-fasmg|pure] [--target win64] [--gui] [--strict]
```

Validates syntax (`E1001`), target support (`E1003`), and frontend/IR lowering (`E2001`–`E3001`) consistently across all three compilation profiles without assembling.

### `emit-asm` — Emit assembly or AArch64 listing to stdout or file

```bash
pyfasm64 emit-asm <source> [-o out.asm] [--profile ...] [--target ...] [--callback-policy terminal|report] [--strict]
```

Emits FASM 1.73 assembly (`--profile pure`), standalone `fasmg` assembly (`--profile pure-fasmg`), or `fasmg` / AArch64 `.s` listings (`--profile compiled-python`).

### `verify` — Audit compiler ABI invariants and differentially verify projects or installed packages

```bash
pyfasm64 verify [source] [-p PACKAGE] [--self-check] [--python PATH] [--profile compiled-python|pure-fasmg|pure] [--target ...] [--no-run] [--no-stdlib] [--expr EXPR] [--json]
```

Runs compiler ABI checks (`x64`/`arm64` scratch invariants, optimizer equivalence, PE/ELF/Mach-O headers) or isolated differential comparisons for projects and installed packages, printing `[PyFASM Verify]` / `[Bug Info]` version metadata (`Compiler`, `Library`, `Python`). Use `--no-run` for interactive GUI event-loop apps.

### `bundle` — Bundle a full Python project with a native FASM launcher

```bash
pyfasm64 bundle <project_dir> [OPTIONS]
```

| Option | Default | Description |
| :--- | :--- | :--- |
| `project_dir` | required | Root directory of the Python project |
| `-e`, `--entry` | auto-detected | Path to entry script |
| `-o`, `--output` | `<project_name><ext>` | Output launcher executable |
| `--console` | `False` | Use console subsystem instead of Win32 GUI |
| `--target` | `win64` | `win64`, `linux`, `macos`, `apple` |
| `--include-bin` | `[]` | Repeatable path to extra binary tools (e.g. `ffmpeg.exe`) |
| `--include-venv` | `False` | Pack `.venv` into the self-extracting bundle |
| `--dir-mode` | `False` | Build a directory-wrapper launcher instead of single-file zip payload |
| `--export-fasm`, `-f` | `None` | Export standalone FASM launcher project |
| `--icon` | `None` | Path to `.ico` icon file |

### `clean` — Remove compiler & unpacked runtime caches

```bash
pyfasm64 clean [path] [--all | -a] [--apps] [--dry-run | -n]
```

### `docs` — Display or open built-in README documentation

```bash
pyfasm64 docs [--ru | --russian] [--open]
```

---

## 2. Python API (`import pyfasm64` or `import pyfasm`)

All public symbols are exported from both `pyfasm64` and `pyfasm`:

```python
from pyfasm64 import (
    __version__,
    PyFasmCompiler,
    ProjectBundler,
    CompilerDiagnostic,
    DiagnosticReport,
    PyFasmCompileError,
    FasmExporter,
    PeepholeOptimizer,
    optimize_fasm_code,
    main,
)
```

### `PyFasmCompiler`

```python
compiler = PyFasmCompiler(fasm_path=None, include_path=None)
```

* **`check_file(source_path, target="win64", strict=False, gui=None, py_version=None, profile="pure", callback_policy="terminal") -> Tuple[bool, DiagnosticReport]`**
  Validates a file or project directory without invoking `fasm` / `fasmg`. Updates `compiler.last_diagnostics`.
* **`compile_file(source_path, output_binary=None, target="win64", keep_asm=True, export_fasm_dir=None, icon_path=None, strict=False, ..., profile="pure", callback_policy="terminal") -> Tuple[bool, str, str]`**
  Compiles a file or project directory under `pure`, `pure-fasmg`, or `compiled-python`. When compilation fails, returns `(False, "", formatted_diagnostics)` and populates `compiler.last_diagnostics`.
* **`compile_source_to_asm(source_code, target="win64", project_dir=None, icon_path=None, strict=False, gui=None, py_version=None, profile="pure", callback_policy="terminal") -> str`**
  Compiles in-memory Python source to assembly (or AArch64 `.s` listing). Raises `PyFasmCompileError` on syntax errors, unsupported constructs, or strict-mode warnings.
* **`emit_asm_file(source_path, target="win64", ..., profile="pure", callback_policy="terminal") -> Tuple[bool, str, DiagnosticReport]`**
  Emits assembly from file/project inputs cleanly across all profiles.
* **`clean_cache(project_dir=None, clean_apps=False, clean_all=False, dry_run=False) -> Tuple[int, int, List[str]]`**
  Cleans generated caches and unpacked bundle directories.

### Diagnostics API (`pyfasm.diagnostics`)

* `CompilerDiagnostic(severity, code, message, file_path=None, lineno=None, col_offset=None, end_col_offset=None, source_line=None, hint=None)`
  Call `.format()` (or `str(diag)`) to render rustc/clang-style output with `--> file:line:col`, source excerpt, caret markers (`^` / `^^^`), and `= hint: ...`.
* `DiagnosticReport`: holds deduplicated diagnostics, with `.errors`, `.warnings`, `.has_errors`, `.has_warnings`, `.promote_warnings_to_errors()`, and `.format_all()`.
* `PyFasmCompileError`: exception carrying `.report` and `.diagnostics`.
