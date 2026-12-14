# PyFASM64: Dual-ABI Python-to-FASM Native AOT Compiler & Project Bundler

**PyFASM64** (`pyfasm64`, alias: `pyfasm`) compiles Python scripts, multi-package projects, and third-party libraries (`customtkinter`, `numpy`, `pygame`, FastAPI, PyQt/Tkinter) into native executables across **three explicit profiles**: **`--profile compiled-python`** (Dual-ABI SSA/CFG IR + `fasmg` / `AArch64Backend` + CPython/PyPy/No-GIL C-ABI with an in-binary `sys.meta_path` loader), **`--profile pure-fasmg`** (zero-runtime 3 KB standalone PE64/ELF64/Mach-O64 binaries), and **`--profile pure`** (legacy FASM 1.73 backend + `--callback-policy`).

> 🌐 **Language / Язык:** **English** | [🇷🇺 Русский (Russian Documentation)](https://github.com/eminsk/pyfasm/blob/main/README_RU.md) | [📘 Web Portal (EN / RU)](https://eminsk.github.io/pyfasm64.html)

[![PyPI - Version](https://img.shields.io/pypi/v/pyfasm64?style=flat&logo=pypi&logoColor=white)](https://pypi.org/project/pyfasm64/)
[![GitHub Release](https://img.shields.io/github/v/release/eminsk/pyfasm?style=flat&logo=github&logoColor=white&color=blue)](https://github.com/eminsk/pyfasm/releases)
[![PyPI - Downloads](https://img.shields.io/pypi/dm/pyfasm64?style=flat&logo=pypi&logoColor=white)](https://pypi.org/project/pyfasm64/)
[![Python: 3.8-3.16 | No-GIL 3.13t-3.16t | PyPy 3.8-3.12](https://img.shields.io/badge/python-3.8--3.16%20%7C%20No--GIL%203.13t--3.16t%20%7C%20PyPy%203.8--3.12-blue?style=flat&logo=python&logoColor=white)](https://pypi.org/project/pyfasm64/)
[![CI](https://github.com/eminsk/pyfasm/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/eminsk/pyfasm/actions/workflows/ci.yml)
[![Cross-OS CI](https://github.com/eminsk/pyfasm/actions/workflows/ci-cross-os.yml/badge.svg?branch=main)](https://github.com/eminsk/pyfasm/actions/workflows/ci-cross-os.yml)
[![Conda package](https://img.shields.io/conda/vn/m_n_nik/pyfasm64.svg?style=flat&logo=condaforge)](https://anaconda.org/m_n_nik/pyfasm64)
[![Debian Package](https://img.shields.io/github/v/release/eminsk/pyfasm?include_prereleases&label=Debian%20.deb&logo=debian)](https://github.com/eminsk/pyfasm/releases)
[![Targets: Win64 | Linux x64/ARM64 | macOS x64/ARM64/Universal](https://img.shields.io/badge/Targets-Win64%20%7C%20Linux%20x64%2FARM64%20%7C%20macOS%20x64%2FARM64%2FUniversal-purple.svg?style=flat)](https://github.com/eminsk/pyfasm/blob/main/docs/COMPATIBILITY_MATRIX.md)
[![Backend: fasmg + FASM 1.73.36 + AArch64](https://img.shields.io/badge/Backend-fasmg%20%2B%20FASM%201.73.36%20%2B%20AArch64-red.svg?style=flat)](https://github.com/eminsk/pyfasm/blob/main/docs/ARCHITECTURE.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=flat)](https://github.com/eminsk/pyfasm/blob/main/LICENSE)

---

## Architecture Overview (Dual-ABI IR + `fasmg` + `AArch64Backend`)

```text
Python Source / Multi-Package Project (AST + package_engine.py discovery)
        │
        ▼  Slotted SSA/CFG IR (ir.py) + Verifier + Optimizer (ir_opt.py: CSE, folding, scalarization)
   ┌────┴────────────────────────────────────────────────────────────────────┐
   │ --profile pure-fasmg                      --profile compiled-python     │
   ▼  (Zero external runtime)                  ▼  (Full CPython/PyPy C-ABI)  │
PureFasmgBackend                            FasmgPythonBackend / AArch64Backend
 • Win64 PE64 (kernel32 only)                • sys.meta_path native loader (zero .py site-packages in _runtime)
 • Linux ELF64 (raw syscalls)                • Dynamic C-ABI resolver (CPython 3.8–3.16, No-GIL 3.13t–3.16t, PyPy 3.8–3.12)
 • macOS Mach-O64                            • Sharded COFF64 -> PE64 + SEH .pdata/.xdata + persistent .obj cache
 • Strict overflow (rc=2) / div0 (rc=3)      • ELF64 / ARM64 / Mach-O64 / Apple Silicon .app / Universal 0xCAFEBABE
 • Function-scoped arena watermark reset     • Binary extensions (.pyd/.so), DLLs, assets, DWARF-4 & source maps
```

For legacy FASM 1.73 single-subset workflows, **`--profile pure`** and **`pyfasm64 bundle`** remain supported with configurable **`--callback-policy=terminal|report`** across GUI, worker threads, and HTTP handlers.

---

## Quickstart

### 1. Installation

```bash
uv add pyfasm64
# or globally:
uv tool install pyfasm64
# or with pip:
pip install pyfasm64
```

Wheels bundle all FASM 1.73 / FASM 2 (`fasmg`) compilers and includes (`FASM.EXE`, `fasmg.exe`, `fasm.x64`, `fasmg.x64`, `fasm.darwin`, `include/fasmg/`).

### 2. Compile Full Python Projects & Libraries (Default `--profile compiled-python`)

```bash
# Validate syntax, target, and IR lowering strictly without assembling
pyfasm64 check ./my_app --strict

# Compile project + pure-Python packages + .pyd/.so extensions into native binary + _runtime
pyfasm64 compile ./my_app -o dist/my_app.exe

# Package into a single self-extracting executable or macOS Apple Silicon .app bundle
pyfasm64 compile ./my_app --onefile -o dist/my_app.exe
pyfasm64 compile ./my_app --target macos-arm64 --app-bundle --gui -o dist/MyApp
```

### 3. Zero-Runtime Standalone Executables (`--profile pure-fasmg`)

```python
# fast_math.py
def floor_mix(n: int) -> int:
    return (-n) // 3 + abs(-19)

def main() -> int:
    acc = 0
    for i in range(1, 100):
        acc += floor_mix(i)
    print(acc)
    return 0

if __name__ == "__main__":
    main()
```

```bash
# Produces a ~3 KB standalone executable requiring no Python runtime (Win64 / Linux / macOS)
pyfasm64 compile fast_math.py --profile pure-fasmg --run
pyfasm64 compile fast_math.py --profile pure-fasmg --target linux -o fast_math.elf
```

---

## Command-Line Interface (`pyfasm64` / `pyfasm`)

### `pyfasm64 compile <source> [OPTIONS]`

| Option | Default | Description |
| :--- | :--- | :--- |
| `<source>` | *required* | Path to `.py` entry file or project directory |
| `--profile` | `compiled-python` | `compiled-python` (Full Python Dual-ABI IR), `pure-fasmg` (zero-runtime checked IR), or `pure` (legacy FASM 1.73; auto-selected for `--target dll`/`myos`, `--export-fasm`, `--callback-policy=report`, `-O`) |
| `-o`, `--output` | `<stem>.<ext>` | Output binary path (`.exe`, `.dll`, `.elf`, `.macho`, `.bin`) |
| `--target` | `win64` | `win64`, `dll`, `linux`, `linux-arm64`, `macos`, `macos-arm64`, `macos-universal`, `apple`, `myos` |
| `--onefile` | `False` | Single self-extracting executable in `--profile compiled-python` |
| `--app-bundle` | `False` | Package `macos` / `macos-arm64` / `macos-universal` output as a `.app` bundle |
| `--python` | *host* | Explicit target Python / No-GIL / PyPy interpreter for `--profile compiled-python` |
| `--no-stdlib` | `False` | Skip staging CPython `Lib`/`DLLs` when a host runtime is present |
| `--no-compile-packages` | `False` | Skip AOT compiling pure-Python `site-packages` dependencies |
| `--callback-policy` | `terminal` | `terminal` (abort on unhandled GUI/thread/HTTP exception) or `report` (stderr report + safe return / HTTP 500) |
| `--gui` / `--console` | *auto* | Select Win32 GUI (`-w`) or console (`-c`) subsystem |
| `-O`, `--optimize` | `False` | Enable assembly peephole optimizations (`--profile pure`) |
| `--icon` | `None` | Path to `.ico` icon file |
| `--strict` | `False` | Promote warnings to errors |
| `--run` | `False` | Run the compiled binary immediately |

### Auxiliary Commands

* **`pyfasm64 verify [source] [-p PKG] [--self-check] [--python PY] [--profile ...] [--target ...] [--no-run] [--json]`**: Audit compiler ABI invariants (volatile register safety, binary W^X/signatures, optimizer equivalence) and differentially verify projects or installed third-party packages against host Python.
* **`pyfasm64 check <source> [--profile ...] [--target ...] [--strict]`**: Validate syntax (`E1001`), targets (`E1003`), and backend IR lowering (`E2001`–`E3001`) without assembling.
* **`pyfasm64 emit-asm <source> [--profile ...] [--target ...] [--callback-policy ...] [-o out.asm]`**: Emit `fasmg` / FASM assembly or AArch64 `.s` listing for all profiles.
* **`pyfasm64 bundle <project_dir> -o App.exe [--include-runtime] [--include-venv] [--dir-mode]`**: Package existing CPython/Conda environments behind a native FASM bootstrapper with atomic locked onefile extraction.
* **`pyfasm64 clean [path] [--all | --apps | --dry-run]`**: Purge local `asm/` artifacts and `%LOCALAPPDATA%\pyfasm` / `obj_cache`.
* **`pyfasm64 docs [--ru] [--open]`**: Open built-in documentation in terminal or browser.

---

## Verified Compatibility, Ecosystems & Benchmarks (Windows x64)

### 1. Python Runtime Matrix (`--profile compiled-python`, `18/18 passed`)

| Runtime Family | Verified Versions (Windows x64 Native Execution) | Resolution & ABI Details |
| :--- | :--- | :--- |
| **CPython** | `3.8`, `3.9`, `3.10`, `3.11`, `3.12`, `3.13`, `3.14`, `3.15`, `3.16` | Dynamic symbol table, `PyObject_Vectorcall` / fallback, `PyObject_RichCompare` `NaN` parity |
| **Free-Threaded (`No-GIL`)** | `3.13t`, `3.14t`, `3.15t`, `3.16t` | `python3XXt` DLL/SO detection, `pyfasm_py_gil_disabled` flag, atomic/C-ABI refcounting |
| **PyPy** | `3.8`, `3.9`, `3.10`, `3.11`, `3.12` | `PyPy*` symbol fallback, `PyPyRun_StringFlags`, `lib_pypy` staging |

### 2. Unchanged Third-Party Ecosystems (`Python 3.12.16`, `src/` deleted, zero `site-packages` `.py` in `_runtime`)

| Library | Build Composition | Incremental Cache & Execution Result |
| :--- | :--- | :--- |
| **`customtkinter 6.0.0`** | `72` modules, `13` assets, `5` DLLs (`4` COFF64 shards) | Native widget creation + theme check passed (`rc=0`) |
| **`numpy 2.5.5`** | `427` modules, `19` `.pyd`, `241` assets, `5` DLLs (`30` shards) | Cold `392.77s` -> warm entry-edit rebuild **`110.41s`** (**~3.56x faster**, `31/31` shards cached); SVD/matmul verified (`rc=0`) |
| **`pygame 2.6.1`** | `600` modules, `60` `.pyd`, `584` assets, `16` DLLs (`38` shards) | Immediate reuse of `28` cached stdlib/shared shards; Surface draw + Font render verified (`rc=0`) |

### 3. Benchmarks (`Windows x64`, `CPython 3.15.2`, median of 5 runs after warmup)

| Benchmark | CPython `3.15.2` | `--profile compiled-python` | `--profile pure-fasmg` | Binary Size (`pure-fasmg`) |
| :--- | :---: | :---: | :---: | :---: |
| **`startup_noop`** | `38.54 ms` | `28.75 ms` | **`4.00 ms`** (~9.6x) | `3 072 B` |
| **`sum_int_loop`** (5M) | `331.25 ms` | `35.41 ms` (~9.4x) | **`12.70 ms`** (~26.1x) | `3 072 B` |
| **`sum_float_loop`** (5M) | `250.27 ms` | `42.87 ms` (~5.8x) | **`19.29 ms`** (~13.0x) | `3 072 B` |
| **`call_loop`** (3M) | `452.98 ms` | `42.93 ms` (~10.6x) | **`18.63 ms`** (~24.3x) | `3 584 B` |

---

## Verification & Platform Matrix

* **Windows x64 Host Verification:** **`1021 passed, 5 skipped`** via `uv run pytest` (1 macOS Mach-O skip on Windows host + 4 local missing demo fixture files in `test_ui_analyzer.py`), covering all IR optimizer passes, PE64 `.pdata`/`.xdata` unwind tables, incremental shard cache, 50k iteration refcount/RSS checks, 8-thread concurrency, callback policies, compiler ABI self-checks, and differential CPython/PyPy/No-GIL parity.
* **Linux, Intel macOS & Apple Silicon:** Structural binary generation (`ELF64 x64/ARM64`, `Mach-O64`, 16 KB-aligned `macos-arm64` + SHA-256 `LC_CODE_SIGNATURE`, `macos-universal`, `.app`, `DWARF-4`) and native runner execution on `ubuntu-latest` (`Python 3.12`, `No-GIL 3.13t`, `PyPy 3.10`), `macos-15-intel` (`fasmg.darwin` + `Python 3.12`), and `macos-15` Apple Silicon (`Python 3.12`, `No-GIL 3.13t`, `.app`, `codesign --verify --strict`) are verified in [`.github/workflows/ci-cross-os.yml`](https://github.com/eminsk/pyfasm/blob/main/.github/workflows/ci-cross-os.yml). See [Compatibility Matrix](https://github.com/eminsk/pyfasm/blob/main/docs/COMPATIBILITY_MATRIX.md) for remaining boundaries (`linux-arm64` physical runner, macOS notarization, Universal FAT host-slice execution).

---

## Documentation

Full guides are available online at [**eminsk.github.io/pyfasm64.html**](https://eminsk.github.io/pyfasm64.html) and in [`docs/`](https://github.com/eminsk/pyfasm/blob/main/docs/INDEX.md):

* 📘 [Documentation Hub](https://github.com/eminsk/pyfasm/blob/main/docs/INDEX.md) — Main documentation index.
* 🚀 [Getting Started Guide](https://github.com/eminsk/pyfasm/blob/main/docs/GETTING_STARTED.md) — Installation, profiles, single-file, multi-package projects, and `.dll` builds.
* ✅ [Compatibility Matrix & Audit](https://github.com/eminsk/pyfasm/blob/main/docs/COMPATIBILITY_MATRIX.md) — Operations, targets, Python `3.8–3.16`/`No-GIL`/`PyPy`, `--callback-policy`, and `N01–N04` audit.
* 📖 [Language Reference](https://github.com/eminsk/pyfasm/blob/main/docs/LANGUAGE_REFERENCE.md) — Supported syntax, OOP, dunders, and stdlib.
* ⚙️ [CLI & Python API](https://github.com/eminsk/pyfasm/blob/main/docs/CLI_AND_API.md) — Complete CLI flags and `PyFasmCompiler` API.
* 🔍 [Diagnostics & Error Catalog](https://github.com/eminsk/pyfasm/blob/main/docs/ERRORS.md) — Diagnostic codes (`E1001`–`E4002`).
* 🏗️ [Architecture & ABI Internals](https://github.com/eminsk/pyfasm/blob/main/docs/ARCHITECTURE.md) — Dual-ABI SSA IR, `fasmg`, COFF64 `.pdata`/`.xdata` linker, and `AArch64Backend`.
* 🗺️ [Native Roadmap (RU)](https://github.com/eminsk/pyfasm/blob/main/docs/ROADMAP_NATIVE_RU.md) — Detailed engineering roadmap (`G0–G6`) and release quality gates.
* 🇷🇺 [Руководство пользователя (Russian Guide)](https://github.com/eminsk/pyfasm/blob/main/docs/GUIDE_RU.md) — Подробное руководство на русском языке.

---

## Community & Support

* 🐛 **Bug Reports & Issues:** [GitHub Issues](https://github.com/eminsk/pyfasm/issues)
* 💬 **Community Discussions:** [GitHub Discussions](https://github.com/eminsk/pyfasm/discussions)
* 🏛️ **FASM Community Forum:** [Flat Assembler Board](https://board.flatassembler.net/topic.php?t=24431)
* ☕ **Donations (USDT TRC-20):** `TDVbEdnpgNgoAhNcn1EwXxWHiR3RKLit5P` ([Verify on TronScan](https://tronscan.org/#/address/TDVbEdnpgNgoAhNcn1EwXxWHiR3RKLit5P))

---

## License

This project is licensed under the [MIT License](https://github.com/eminsk/pyfasm/blob/main/LICENSE).
