# PyFASM64 Documentation Hub

Welcome to the official documentation for **PyFASM64** (`pyfasm` / `pyfasm64`) —
an Ahead-of-Time (AOT) compiler across three profiles (`--profile compiled-python`
via Dual-ABI IR + `fasmg`/AArch64 + CPython/PyPy C-ABI, `--profile pure-fasmg`
zero-runtime checked native codegen, and legacy `--profile pure` FASM 1.73).
Supported targets span Windows x64 (PE64), Linux (ELF64 x64 & ARM64), and macOS
(Mach-O Intel x64, Apple Silicon ARM64 + `.app`, and Universal Fat binaries).

---

## Documentation Guides

| Guide | Audience | Contents |
| :--- | :--- | :--- |
| [**Getting Started**](GETTING_STARTED.md) | New & existing users | Installation, single-file & multi-package project structure, DLL creation, cross-compilation, and bundling |
| [**Language & Compatibility Reference**](LANGUAGE_REFERENCE.md) | Developers writing native PyFASM64 code | Supported types, OOP, inheritance, `@property`, magic methods (dunders), imports, stdlib, and limits |
| [**Compatibility Matrix & Backend Audit**](COMPATIBILITY_MATRIX.md) | QA, release & systems engineers | Full `G0.1`/`G0.5` semantics table across profiles, OS/arch matrix, Python `3.8–3.16`/`No-GIL`/`PyPy`, `--callback-policy`, `N01–N04` audit |
| [**CLI & Python API Reference**](CLI_AND_API.md) | Automation, CI & library users | All CLI commands (`compile`, `check`, `emit-asm`, `bundle`, `clean`, `docs`), `--strict`, and Python API |
| [**Compiler Diagnostics & Error Codes**](ERRORS.md) | Troubleshooting & strict builds | Compiler errors and warnings, with examples and fixes |
| [**Architecture & ABI Internals**](ARCHITECTURE.md) | Contributors & low-level engineers | Pipeline, memory layouts, Win64 / System V ABI, callee-saved preservation, PE64 `.rsrc` & `.reloc` |
| [**План нативного компилятора после 2.6.0 (RU)**](ROADMAP_NATIVE_RU.md) | Разработка и планирование | Изменения 2.5.0 → 2.6.0, ограничения, этапы Windows/Linux/macOS, критерии выпуска |
| [**Полное руководство на русском языке (RU)**](GUIDE_RU.md) | Русскоязычные пользователи | Полный гайд: установка, структура проекта, классы и импорты, `check --strict` и диагностика ошибок |

---

## Quick Verification Workflow

```bash
# 1. Validate source or multi-file project before building
pyfasm64 check my_project/

# 2. Fail on warnings (external C-extension imports, unsupported dunders, unresolved symbols)
pyfasm64 check my_project/ --strict

# 3. Compile natively (Windows PE64 .exe by default)
pyfasm64 compile my_project/ --strict --run

# 4. Or bundle a full Python app with C-extension dependencies (pandas/torch/playwright/etc.)
pyfasm64 bundle my_project/ -e my_project/main.py --include-venv -o dist/app.exe
```

## Existing RFCs

* [Compiler Verification RFC (v0.2.0)](RFC_v020_COMPILER_VERIFICATION.md)
