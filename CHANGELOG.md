# Changelog

All notable changes to the **PyFASM64** project will be documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

Entries before `2.6.0` are historical notes and may use broader terminology
than the current compatibility contract. The current README, language
reference, metadata and release workflow are authoritative for supported
behavior.

## [Unreleased]

## [2.7.1] - 2026-12-14

### Added
- **`pyfasm verify` Diagnostics Engine** (`src/pyfasm/verifier.py`): built-in `--self-check` (ABI volatile-register audit, IR optimizer equivalence, pure-fasmg edges) and isolated differential project/package auditing (`-p PKG`, `--expr`, `--no-run`, `--json`).
- **Compiler, Library, and Python Version Banners** (`src/pyfasm/diagnostics.py`, `cli.py`): error diagnostics, `pyfasm verify` failures, and unhandled compiler crashes include exact `Compiler=pyfasm64 ... | Library=... | Python=...` version metadata (`[PyFASM Env]`, `[Bug Info]`, `[PyFASM COMPILER BUG]`).
- **Native macOS `fasmg.darwin`** (`src/pyfasm/bin/fasmg.darwin`) + `LC_BUILD_VERSION` and `HeaderPad` Mach-O64 adjustments for `--profile pure-fasmg` and `--profile compiled-python` on Intel macOS.
- **IR & Runtime Optimizations**: scalar box/unbox fast caching, `PyDict_GetItem` cached global lookup, Conda environment collector + BOM source support, and atomic Windows `--onefile` cache extraction.

### Changed
- **Default CLI Profile (`cli.py`)**: `pyfasm compile`, `check`, and `emit-asm` now default to `--profile compiled-python` (automatically selecting `--profile pure` for legacy-only flags `--target dll`/`myos`, `--export-fasm`, `--callback-policy=report`, or `-O/--optimize`), while `PyFasmCompiler` Python API defaults remain unchanged for compatibility.
- **Updated legacy `pure` hints** (`ast_parser.py`, `codegen_x64.py`) to point to `--profile compiled-python` alongside `--include-runtime`.

### Fixed
- **Verifier & Package Discovery**: exclude PyFASM's `__compiled__` module attribute in `pyfasm verify -p` comparisons, discover `PYTHONPATH` and Debian/Ubuntu `dist-packages` in `ProjectDependencyAnalyzer`, resolve project entries cleanly, and turn interactive GUI/event-loop timeouts during `verify` into clean skips.
- **Cross-OS & Multi-Runtime Fixes**: fix PyPy 3.8 closure `defaults`/`kwdefaults` (`_pyfasm_wrap_func_obj` 10-tuple `env`), AArch64 `KeyError: 31` / `.bic_scalars` crash, ASLR x64 `rbx` preservation in `_pyfasm_init_func_type`, Windows CPython 3.8–3.10 `Py_SetPythonHome` + `PYTHONUTF8=1` handling, POSIX Free-Threaded `lib/pythonX.Yt/os.py` stdlib lookup (`3.13t`), and `PyPy` CI parity.

## [2.7.0] - 2026-12-14

### Added
- **Dual-ABI SSA/CFG IR + `fasmg` / `AArch64Backend` Compiler (`--profile compiled-python` & `--profile pure-fasmg`)**:
  - Full Python compiler (`ir.py`, `ir_opt.py`, `fasmg_backend.py`, `native_linker.py`, `package_engine.py`, `project_compiler.py`) compiling application + pure-Python `site-packages` into native machine code with an in-binary `sys.meta_path` Finder/Loader (`_runtime` zero `.py` package sources) and full C-extension/DLL/asset collection (`customtkinter 6.0.0`, `numpy 2.5.5`, `pygame 2.6.1`).
  - Dynamic C-ABI symbol resolver supporting **18 Python runtimes**: CPython `3.8–3.16`, Free-Threaded `No-GIL 3.13t–3.16t`, and `PyPy 3.8–3.12` (`PyPy*` fallback, `PyRun_StringFlags` / `PyPyRun_StringFlags`).
  - `PureFasmgBackend` (`--profile pure-fasmg`) generating minimal standalone Win64 PE64 / Linux ELF64 / macOS Mach-O64 binaries (`3 KB`–`4 KB`, up to ~26x speedup over CPython 3.15.2) with explicit traps (`exit 2` overflow, `exit 3` div0, `exit 4` OOM/arena).
  - `AArch64Backend` (`linux-arm64` ELF64 `EM_AARCH64`, 16 KB-aligned `macos-arm64` Mach-O with SHA-256 `LC_CODE_SIGNATURE`, `macos-universal` `0xCAFEBABE`, `.app` bundles, `sys.meta_path`, and `Py_FinalizeEx`).
- Slotted SSA/CFG IR nodes (`slots=True`), algebraic strength reductions, and local SSA CSE (`-0.0`/`NaN` bit-exact) in `src/pyfasm/ir_opt.py`.
- Win64 `.pdata`/`.xdata` `UNWIND_INFO` (`DataDirectory[3]` `EXCEPTION_TABLE`) emission in `src/pyfasm/native_linker.py` and `public _pyfasm_fn_end_*` exports in `src/pyfasm/fasmg_backend.py`.
- Library-first COFF64 shard partitioning and content-addressed incremental `.obj` shard caching (`PYFASM_OBJ_CACHE`) in `src/pyfasm/project_compiler.py` (~3.56x faster warm rebuilds on `numpy`).
- Foreign callback recovery policy `--callback-policy=terminal|report` (`src/pyfasm/runtime_callback_checks.py`) across GUI, worker threads, and HTTP (`HTTP 500`) boundaries, plus unified `--profile` across `check`, `compile`, and `emit-asm`.
- Cross-OS CI workflow [`.github/workflows/ci-cross-os.yml`](.github/workflows/ci-cross-os.yml), compatibility matrix [`docs/COMPATIBILITY_MATRIX.md`](docs/COMPATIBILITY_MATRIX.md), and differential corpus suite [`tests/test_differential_corpus.py`](tests/test_differential_corpus.py).

### Fixed
- Replace `PyObject_RichCompareBool` with `PyObject_RichCompare` + `PyObject_IsTrue` in `fasmg_backend.py` and `aarch64_backend.py` (plus 32-bit sign checks `cmp32_imm`) so `nan == nan` evaluates to `False` identically to CPython.
- Fix `--profile pure-fasmg` Python floor division (`//` & `%`), `INT64_MIN` literal lowering, `INT64_MIN // -1` `OverflowError` trap, `NaN`/`inf`/`-inf`/`-0.0` comparisons and formatting, `abs`/`min`/`max`/`int`/`float`/`bool`/`**`, cross-scalar `Unbox`, and function-scoped arena watermark reset.
- Route `--profile compiled-python` `SyntaxError` failures cleanly through `E1001` diagnostics instead of raw tracebacks.

## [2.6.0] - 2026-12-13

### Added
- Add source-order, alias, package, relative-import and cycle regression
  coverage that compares generated native project output with CPython.
- Add required Conda package smoke jobs for Linux x86_64 ELF execution and
  Intel macOS x86_64 Mach-O execution. Keep CPython 3.8/3.12,
  free-threaded and PyPy hosts in a separately dispatched experimental
  workflow.

### Fixed
- Resolve imported modules, classes, functions, globals and class/static
  methods by their defining module instead of a colliding short name.
- Diagnose conflicting conditional import aliases with `E3003`.
- Preserve inherited command-line arguments in POSIX launchers with bounded
  argv storage.
- Remove raw user argv from the Windows onefile `cmd.exe` command source.
  The payload bootstrap now decodes `_PYFASM_COMMAND_LINE` with
  `CommandLineToArgvW`, so shell metacharacters remain argument data.
- Fix classmethod return-type inference so annotated scalar results are not
  formatted as instances of the receiver class.

### Scope
- Release documentation and package metadata describe a checked native
  subset, not universal Python, No-GIL, PyPy or Apple ARM64 support.
- Linux/macOS target execution and wheel/Conda artifact qualification remain
  release gates until the corresponding CI runs are green.

## [2.5.0] - 2026-12-12

### Fixed
- Validate native `sorted`/`list.sort` argument forms and preserve receiver/reverse evaluation order, copy semantics and callback failures. Sort supported signed integers and floats with typed comparisons; diagnose unsupported keys, mixed values and argument forms explicitly.
- Propagate failures from a user-defined `__repr__` while printing lists of a statically known native class. Build the full list representation through a checked runtime adapter before writing output, preserving catchable error identity and avoiding partial list output.
- Check plain-function and closure callback status in the shared Linux/macOS/MyOS GUI runtime. Uncaught callback errors now reach the generated terminal diagnostic instead of returning as a successful event-loop result; no-op callback paths explicitly clear stale EDX.
- Check Windows reduce callback status before consuming its result, preserving exception identity/payload and stopping further callbacks. Invoke closures with their hidden environment, evaluate arguments left to right, return the initial value for an empty list, and raise TypeError for an empty list without an initial value. Diagnose unsupported iterable and argument forms.
- Inherit the active Windows exception across generated calls and generator resumes using per-thread context, preserving identity/payload for helper and __exit__ bare raises. Restore caller context on every return/yield/error and preserve volatile ABI state around TLS access. Propagate map/filter callback failures before using results; report uncaught GUI/thread/HTTP callback errors at their foreign boundary.
- Clear volatile message registers on terminal unsupported paths; preserve R8 only when explicitly dispatching the generated exception ABI, preventing an access violation while reporting unknown Windows file errors.
- Construct stable Windows open error objects for missing paths and access/sharing denial, retaining Python-compatible args/errno/strerror/filename through handlers and cleanup. Support constrained OSError-family constructors and read-only scalar fields with matching str/repr. Open Unicode paths via CreateFileW in console/GUI runtimes; diagnose unsupported file modes, arguments and error mappings explicitly. Infer direct file read results as strings.
- Preserve mixed signed-int64/bool/str/None exception args with explicit scalar tags, checked indexing, local aliases and iteration. Match scalar str/repr, equality, truth and supported isinstance checks; retain payloads through imported calls, cleanup and reraises. Evaluate scalar assert messages lazily and reject unsupported payload operations or escapes, including keyword calls and shadowed builtins.
- Pass supported native exception values to custom __exit__ methods, preserving identity and payload for inspection, suppression and explicit reraising. Pass None on normal/control-transfer exits; support direct comparisons of exception type with builtin classes/None, including imported/inherited/polymorphic managers. Guard nullable operations and diagnose unsupported traceback/type/active-context operations.
- Resolve context protocols after imports instead of issuing per-file W2004/E2004 false positives. Unsupported protocols now consistently produce E3005 in every mode.
- Construct native objects for supported implicit division, deleted exception-local, inactive-reraise and iterator errors. Use selected-version division messages; consume custom StopIteration only at for/next-default boundaries so direct calls preserve payloads and other errors propagate.
- Check native list.pop argument binding, index types and bounds before mutation. Preserve receiver/index evaluation order, use the current length after index side effects, and raise checked IndexError/TypeError objects instead of returning zero. Diagnose unsupported custom __index__ explicitly.
- Preserve stable explicit builtin exception objects across native calls/reraises/cleanup in R9. Bind ordinary local except-as targets with deletion on every implemented exit, retain aliases, expose empty/single-string args with checked indexing, and support str/repr/print/isinstance/identity plus declared Exception/BaseException parameters and returns. Diagnose unsupported object operations and binding implicit runtime errors without complete objects explicitly.
- Escape ASCII controls, quotes and backslashes in both Windows string repr implementations and route repr printing through the same conversion, including exception args and KeyError text.
- Carry optional string exception messages in R8 alongside EDX native error tags. Preserve messages across generated calls, local reraises and finally/with cleanup; report explicit raise/assert string messages in terminal diagnostics, clear stale messages and replace generator StopIteration messages for PEP 479. General exception objects/args and traceback remain unsupported.
- Propagate native generator-step and materialization errors through checked EDX status, close failed generators, raise StopIteration from exhausted next(g), and translate escaped generator-body StopIteration to RuntimeError (PEP 479). Keep next(g, default) from masking other errors.
- Apply ordinary descriptor/subscript assignment semantics to native with/for targets; run context cleanup if an as-target property setter raises.
- Release native with resources on return/break/continue and error propagation; preserve original resource ownership across as-target rebinding, unwind managers in reverse order and activate each manager only after successful entry.
- Support error suppression by exception-independent native __exit__ methods and replacement errors from exit. Reject unresolved/incomplete context protocols, exception-parameter inspection and yield across context frames with E3005.
- Report Windows builtin open failures as FileNotFoundError, PermissionError or OSError before entering the body. Return the native None representation on ordinary function fallthrough so an implicit __exit__ cannot suppress errors accidentally.
- Run crossed native finally regions on return/break/continue, preserving the evaluated return value and lexical handler/loop context. Allow cleanup to replace a pending transfer with another transfer or error; keep contained loop jumps inside their protected region.
- Match supported builtin native exception tags by the first applicable typed/tuple handler and basic exception hierarchy. Support payload-free builtin raises and preserve local reraises through intervening calls.
- Execute native finally cleanup on normal/error paths, unmatched handlers and failures in except/else; a cleanup error replaces the pending tag. Exception objects, payloads and protected return/break/continue remain unsupported.
- Propagate implemented native errors through generated direct/indirect calls, recursion, methods, constructors and closures using RAX result / EDX status, with checks before consuming results. Preserve the foreign/runtime ABI and turn uncaught executable-boundary status into an explicit error; callback and generator boundaries remain separate work.
- Stop native assertion failures, unhandled bare raises/StopIteration and zero divisors with an error instead of successful zero-valued fallbacks; write terminal error kinds to stderr. Guard floating `/`, `//`, `%` against both signed zeros.
- Evaluate assert truth values through the common Python truthiness path and evaluate messages only on failure. Correct dictionary/set length offsets and negative floating zero in that path.
- Restore per-invocation stack snapshots for local bare exception handlers after interrupted expressions/call staging. Reject unimplemented exception forms with E3005 instead of emitting misleading control flow; full cross-function unwinding remains unimplemented.
- Bind required/optional keyword-only parameters in known native calls, including methods and inherited constructors; capture nonconstant keyword defaults at definition time and reject positional/unknown/missing constructor arguments with E3004.
- Validate Python scope/control-flow constraints beyond AST parsing without executing project code; reject invalid return/break/continue/yield placement, duplicate parameters/keywords and invalid global declarations with E1001, including imported modules.
- Evaluate nonconstant defaults of ordinary module functions and methods at their definition position, retaining shared mutable values and captured references across calls and inherited constructors. Lifted closures retain their separate existing mechanism.
- Route list-valued field/expression `append` calls to the list runtime, evaluate receiver before item, and return None.
- Preserve Python evaluation order in native user-function/method calls, including keyword expressions, nested calls, literal argument unpacking and captured indirect callables. Stage evaluated values separately from ABI parameter order.
- Validate known native call binding with E3004: missing/excess/duplicate/unknown keyword and positional-only violations. Reject unsupported variadic signatures and dynamic unpacking explicitly; retain literal tuple/list unpacking.
- Reject unresolved native symbols with E3001 in default and strict modes; reject unimplemented module/class attributes with E3003 instead of emitting zero-returning placeholders.
- Synchronize packaged README copies with the repository documentation.
- Convert integer and boolean arguments to the native float parameter representation after binding positional, keyword and default arguments, including method and stack arguments.
- Identify CPython runtime bundles explicitly in CLI success output.
- Preserve defining-module source paths for native `__file__` loads and string type propagation, while retaining explicit local/global bindings.
- Escape Python function names that collide with FASM procedure macros (`local`, `proc`, `endp`, `endproc`).
- Identify unsupported binary standard-library modules without importing them; classify them as unsupported dependencies rather than missing imports.

### Validation
- Audit unchanged 2048 and Tetris sources: 17 and 18 headless scenarios respectively, repeated inside isolated runtime EXEs. Compare original color/math functions with native FASM output; see `docs/VALIDATION_2048_RU.md` and `docs/VALIDATION_TETRIS_RU.md`.
- Add a repeatable Neon Snake audit against unchanged game source, covering ten state/render scenarios, sound generation, score persistence and CPython/native interpolation comparisons. Runtime EXE checks verify bundled Python/Pygame provenance and source integrity. Full native game compilation remains unsupported; see `docs/VALIDATION_SNAKE_RU.md`.

## [2.4.0] - 2026-12-11

### Added
- Explicit Windows x64 CPython compatibility backend: `bundle --include-runtime --python PATH` packages the interpreter, standard library, Tcl/Tk and all installed packages with native extensions, DLLs, resources and metadata. This backend retains CPython semantics behind a FASM launcher.
- Validate runtime platform/options, missing entry dependencies and conflicting collected files before assembly. Include a distribution manifest and path-only editable sources.
- Runtime integration checks for Unicode paths, quoted/empty/Unicode arguments, clean PATH, invalid external Python environment variables, SQLite, TLS and Tcl.

### Fixed
- Use wide WinAPI for Windows single-file launchers and preserve original runtime command-line arguments.
- Honor `list.pop(index)` for valid positive and negative indices while retaining list order.
- Support dynamic Pygame Rect geometry access and anchor assignment via `getattr/setattr`.
- Reject unsupported native `min/max` keyword arguments with `E3002` instead of silently ignoring them.
- Stream large payloads into EXEs and remove partial outputs when appending fails, including disk exhaustion.

### Validation and scope
- Real application checks: PyQt6 calculator, Pygame domino screens, NumPy calculations and CustomTkinter resources. The original Main229.py UI passed five solver scenarios with an actual TkAgg canvas in a runtime bundle while build sources/environment were unavailable.
- Native compilation still supports a subset of Python/library APIs; the native domino application remains unsupported. Runtime collection currently requires Windows x64 CPython and excludes Conda/PyPy layouts. See `docs/RUNTIME.md`.

## [2.3.8] - 2026-12-11

### Fixed
- Select the nearest project virtual environment; discover editable path-only `.pth` installs and `src/` modules without executing package code.
- Resolve parent-relative imports and `from package import submodule`; validate imported third-party Python sources and respect PEP 263 source encodings.
- Detect nested and ABI-tagged native extensions. Report unresolved imports as `W2006` (`E2006` with `--strict`).
- Preserve Windows launcher stdout/stderr and child exit status, quote directory launch commands, and isolate extraction caches per build.
- Preserve media, archive, JSON and EXE resources; copy the selected environment consistently to `.venv` and avoid overwriting existing ZIP files.

### Documentation
- Document native adapter limitations and why copying a virtual environment does not provide a relocatable standalone Python runtime.
- Add dependency and launcher regression tests, including compilation and executable checks.

---

## [2.3.7] - 2026-11-29

### Fixed
- **Windows / NTFS API includes (`src/pyfasm/include/API/`)**: Removed POSIX case-colliding symlinks (`advapi32.inc`, `comctl32.inc`, `comdlg32.inc`) from git that overwrote `ADVAPI32.INC`, `COMCTL32.INC`, and `COMDLG32.INC` with 0-byte dangling symlinks on Windows checkout, causing `FasmExporter.export` (`shutil.copytree`) to fail with `[WinError 1921]`. Runtime dynamic case-folding on Linux/macOS remains active cleanly.
- **`fasm_exporter.py`**: Added `ignore_dangling_symlinks=True` when copying include trees.
- **`codegen_x64.py` (`pygame.Rect` tracking & property codegen)**: Added flow-sensitive `_pygame_rect_vars` / `_pygame_global_rect_vars` tracking across arbitrary variable names (`r1 = pygame.Rect(...)`, `box = Rect(...)`, `shifted = box.move(...)`, `surf.get_rect()`, `inflate`, `copy`, `clamp`). Fixed `rect.topleft`, `rect.topright`, `rect.bottomleft`, `rect.bottomright`, `rect.midtop`, `rect.midbottom`, `rect.midleft`, `rect.midright`, and `rect.size` getters and coordinate setters so non-`center` anchors position `x`/`y` accurately.

---

## [2.3.4] - 2026-11-23

### Fixed
- **codegen: dict-key augmented assignment**: `d[k] += v` (and `-=`, `*=` etc.) was compiled as raw pointer indexing with the key used as a numeric index, causing page faults (`0000000003EC3F80`) in real programs. It now compiles through `dict_get` → operation → `dict_set`.
- **codegen: string `+=` on dict keys** now routes through `_pyfasm_str_concat`, matching plain `+` concatenation.
- **pygame: `draw_polygon`** accepts float coordinates like pygame and keeps its point counter on an aligned stack frame (fixes a crash on polygons with 10+ points).

---

## [2.0.2] - 2026-11-21

### Fixed & Enhanced
- **Win64 Runtime & Stack Safety**:
  - **`DrawTextW` Buffer Overrun**: Replaced `mov r8d, -1` with `mov r8, -1` across all Win32 GDI text rendering routines, preventing zero-extension to 4.2GB length and resolving Access Violation (`0xC0000005`).
  - **Registry Stack Parameter Overlap**: Expanded `_pyfasm_is_dark_theme` stack frame to 80 bytes, eliminating an overlap where 6th argument `lpcbData` (`[rsp + 40]`) to `RegQueryValueExA` directly overwrote local `hKey` (`[rbp - 8]`), resolving `STATUS_INVALID_HANDLE (0xC0000008)` on `RegCloseKey`.
  - **Win64 16-Byte Stack Alignment**: Added shadow space reservation and alignment around `_pyfasm_darkdetect_theme`, `_pyfasm_stringvar_create`, `_pyfasm_list_create`, and `_pyfasm_dict_set`.
  - **Static ABI Cleanliness**: Removed duplicate `ret` epilogue instructions in `_pyfasm_enumerate`.
  - **Control HWND Safety**: Added null handle guards in `_pyfasm_set_text` and `_pyfasm_get_edit_text` to protect against early UI property initialization.
- **Type-Safe Sequence & Collection Operations**:
  - **List Concatenation Integrity**: Restricted `ast.Add` list concatenation to `(is_left_list and is_right_list)`, preventing invalid dereferencing of numeric/float operands as list pointers.
  - **List Repetition Type Safety**: Restricted `ast.Mult` sequence repetition to integer multipliers, directing float operations to native `mulsd` floating-point arithmetic.
  - **`list.extend(...)`**: Added native `list.extend` support for lists, tuples, and automatic desugaring of `ast.GeneratorExp` to list comprehensions.
  - **Array `tolist()`**: Added native passthrough for `tolist()` and `to_list()` array methods.
- **NumPy & Math Built-in Parity**:
  - Added native code generation for `np.arange`, `np.linspace`, `np.empty`, `np.sqrt`, `np.abs`, `np.min`, `np.max`, and `np.ptp`.
  - Wired hardware `sqrtsd` and IEEE-754 bitwise absolute value for `np.sqrt` and `np.abs`.

---

## [2.0.1] - 2026-11-21

### Fixed & Enhanced
- **Matplotlib Native Strict Parity**:
  - Registered `matplotlib.backends.backend_tkagg` and `matplotlib.figure` in `NATIVELY_SUPPORTED_OR_ADAPTED_MODULES`, eliminating `error[E2005]` diagnostics when compiling Matplotlib figures and canvases with `--strict`.
- **Terminal Docs Formatting Overhaul**:
  - Enhanced `pyfasm docs` and `pyfasm docs --ru` with aligned Unicode box-drawing tables (`┌───┬───┐`, `│...│`, `└───┴───┘`), framed code blocks, and stripped web-specific badges.
- **Generator & Lambda Variable Scoping**:
  - Fixed free variable collection in `GeneratorExpLifter` to properly isolate parameter scopes of `ast.Lambda` and prevent false `W3001` external symbol warnings.

---

## [2.0.0] - 2026-11-21

### Added
- **Major Milestone: Next-Generation Native Python Architecture**:
  - Expanded AST compilation pipeline for the checked native subset, removing legacy template paths from the covered code paths.
  - Selected support for Python 3.12+ language/library features: PEP 695 `type` aliases, generic functions/classes (`def f[T]()`, `class Box[T]`), native `math.sumprod`, `itertools.batched`, and `os.cpu_count()`.
  - Dynamic host Python version auto-detection (`sys.version`, `sys.version_info`, `sys.platform`, `sys._is_gil_enabled`) and compile-time version branch folding.
  - Initial API-specific adapters for CustomTkinter, Tkinter, PyQt5/6, Flet, Pygame 2D, and FastAPI Winsock2 HTTP REST; these were not whole-framework compatibility claims.
  - Beautiful terminal documentation renderer (`pyfasm docs` / `pyfasm docs --ru`) with auto-aligned box-drawing tables and framed code blocks.
  - Enhanced CLI options: `--gui` / `-w`, `--console` / `-c`, `--python-version` / `--py-ver`, `--optimize` / `-O`, `--verbose` / `-v`.
  - Modernized showcase suite: 11 comprehensive standalone examples.
- **Fixed & Hardened Scoping**:
  - Fixed generator expression and lambda variable capture: isolated lambda parameters, built-in functions (`getattr`, `isinstance`), built-in exceptions (`ValueError`, `TypeError`), and imported module names (`ctk`, `np`, `math`).
  - Strict external package isolation: prevented recursive traversal into `.venv` for binary extension libraries (`numpy`, `matplotlib`, `scipy`, etc.).

---

## [1.2.0] - 2026-11-21

### Added
- **Python 3.14 and 3.15 Language Features**:
  - Support for PEP 695 `type` statement type aliases (`type Vector = list[int]`).
  - Generic type parameters in function definitions (`def f[T](x: T) -> T:`) and class definitions (`class Box[T]:`).
  - Native x86-64 SIMD/scalar implementation of the tested `math.sumprod(p, q)` forms.
  - Native x86-64 batch chunking with `itertools.batched(iterable, n)`.
  - Native `os.cpu_count()` path via direct Windows PEB `gs:[0x60] + 0xB8` query with scalar fallback.
  - Compile-time constant folding for `sys.version_info` comparison checks (e.g. `sys.version_info >= (3, 14)`), optimizing out unsupported version branches automatically at compile time.
- **Dynamic Python Version Detection**:
  - The compiler now automatically discovers the exact host Python version (major, minor, micro) and targets it dynamically (`sys.version`, `sys.version_info`, `sys.hexversion`, `sys.platform`, `sys.byteorder`, `sys.maxsize`, `sys.argv`).
  - Added support for `sys._is_gil_enabled()` returning `0` in native compiled binaries.
- **Enhanced CLI Options**:
  - `--gui`, `-w`, `--windowed`: Force compilation as a Win32 GUI windowed subsystem executable (suppress console window).
  - `--console`, `-c`: Force compilation with standard console subsystem (standard I/O enabled).
  - `--python-version`, `--py-ver`: Explicitly select target Python version (`3.14`, `3.15`, etc.).
  - `--optimize`, `-O`: Enable assembly peephole optimizations.
  - `--verbose`, `-v`: Enable verbose compilation diagnostics.
  - Enhanced `pyfasm64 -V` / `--version` to display compiler version along with host Python version (e.g., `pyfasm64 1.2.0 (Host Python: 3.15.2)`).
- **Modernized & Expanded Examples**:
  - `examples/01_hello.py` through `05_mandelbrot_ascii.py`: Modernized with idiomatic f-strings and type annotations.
  - Added modern showcase examples:
    - `06_classes_oop.py`: OOP, inheritance, polymorphic dispatch, and magic methods.
    - `07_tkinter_gui.py`: Native Win32 desktop application with buttons, labels, and event handlers.
    - `08_data_structures.py`: Hash dicts, lists, sets, string manipulation, and comprehensions.
    - `09_customtkinter_app.py`: Modern dark-theme desktop UI application.
    - `10_fastapi_server.py`: Standalone Winsock2 HTTP REST API server with JSON parsing.
    - `11_python314_315_features.py`: Demonstration of Python 3.14/3.15 dynamic version detection, `TypeAlias`, `sumprod`, `batched`, and `cpu_count`.

### Fixed
- Fixed critical register clobber bug in `_pyfasm_auto_to_str`: `call _pyfasm_is_utf8_str_ptr` had its return register `rax` immediately clobbered by `mov rax, rbx`, which caused non-zero integers to be misidentified as string pointers and threw 0xC0000005 in `_pyfasm_str_concat`.
- Fixed raw memory indexing for `alloc_memory`, `malloc`, and `VirtualAlloc` by correctly typing returns as `TYPE_PTR` (`mov [r8 + r11 * 8], rax` instead of Python list header offset `(r11 + 1) * 8`).
- Fixed `ParsedModule.is_modern_gui` missing setter when overriding subsystem in `compiler.py`.

---

## [1.1.0] - 2026-11-21

### Added
- **Native Algorithmic Built-ins**:
  - Added single-argument `min(sequence)` and `max(sequence)` x86-64 assembly loops with SIMD/scalar fallback.
  - Added native built-in stubs for `tuple()`, `complex()`, `math.isfinite()`, `math.isclose()`, and `getattr()`.

### Changed
- **Elimination of Legacy Template Overrides**:
  - Completely removed hardcoded canvas and quadratic equation template fallback routines. All GUI, graphics, plotting, and general algorithms now compile strictly and authentically from user AST directly into native x86-64 machine code.
- **CustomTkinter & Flet Deep Native Parity**:
  - Added support for `CTkFont` and `CTkImage` constructors.
  - Routed `entry.insert(0, val)` and `entry.delete(0, "end")` safely through Win32 Edit control messages (`EM_SETSEL`, `EM_REPLACESEL`), preventing memory access violations (0xC0000005) caused by list operations.
  - Added `widget.cget(...)` property inspection via unified Win32 runtime (`_pyfasm_unified_get`).
  - Added Flet lifecycle methods and window management: `page.clean()`, `page.add(...)`, `page.window_width`, `page.window_height` (routed to `_pyfasm_resize_window`), and safe no-ops for theme styling.
  - Event dispatch: added resolution for `e.control` and `control.value`.
  - Registered modern UI container components (`Container`, `Card`, `Row`, `Column`, `Stack`, `Divider`, `AppBar`, `Slider`, `ProgressBar`, `Tabs`, `Tab`, `ComboBox`, `OptionMenu`, `ScrollableFrame`).

---

## [1.0.0] - 2026-11-20

### Added
- **Native Python GUI Ecosystem Parity**:
  - Direct native Win64 compilation for `tkinter`, `customtkinter`, `PyQt5`, `PyQt6` / `PySide6`, and `flet`.
  - Native Windows GDI controls (labels, buttons, entry inputs, checkboxes, sliders, canvases), dark-mode styling, dynamic geometry / layout management, window resize/show/destroy lifecycle, and event callbacks.
  - Native `StringVar` data binding and Canvas vector drawing (`create_line`, `create_rectangle`, `create_oval`, `create_text`).
- **Native 2D Game Engine (`pygame`)**:
  - Full native x86-64 GDI double-buffered backbuffer rendering with zero external DLLs or heavyweight runtime engines.
  - `pygame.display` (`set_mode`, `set_caption`, `flip`, `update`), `pygame.event` (`get`, `poll`, `QUIT`, `KEYDOWN`, `KEYUP`, `MOUSEBUTTONDOWN`, `MOUSEBUTTONUP`), and `pygame.key` (`get_pressed`, arrow keys, space, escape, WASD).
  - High-performance `pygame.Rect` geometry and collision engine (`colliderect`, `collidepoint`, `contains`, `clamp`, `inflate`, `x`, `y`, `w`, `h`, `centerx`, `centery`, `right`, `bottom`).
  - Native `pygame.draw` (antialiased/solid `rect`, `circle`, `line`, `polygon`), `pygame.time.Clock` (`tick` with microsecond-accurate Win32 timer pacing), and `pygame.font` raster text blitting.
- **Native Async Web APIs (`FastAPI` & `uvicorn`)**:
  - Direct native compilation of FastAPI applications (`FastAPI()`, `@app.get(...)`, `@app.post(...)`, `@app.put(...)`, `@app.delete(...)`, `uvicorn.run(app, host=..., port=...)`).
  - High-throughput native Win64 Winsock2 non-blocking/threaded HTTP/1.1 server.
  - Native RFC-8259 JSON parser & serializer for complex request bodies and responses (dictionaries, lists, floats, ints, booleans, nulls, and nested structures) with automated memory inspection and Content-Length multi-chunk streaming.
- **Recursive Nested Closures & Function Aliases**:
  - Support for recursive nested functions (`def _fib(n): ... _fib(n-1)`), mutually-recursive sibling functions (`is_even` / `is_odd`), and capturing closures without `W3001` / `E3001` unresolved symbol diagnostics.
  - Function-alias type propagation across variable assignments (`fn = my_func; res = fn(...)`).
- **Reflected Binary Magic Methods & Advanced F-String Format Specifiers**:
  - Full support for reflected dunders (`__radd__`, `__rsub__`, `__rmul__`, `__rtruediv__`, `__rfloordiv__`, `__rmod__`) and `__abs__`.
  - Comprehensive f-string format specifications (`:.Nf`, `:N.Mf`, `:x`, `:X`, `:b`, `:o`, `:0Nd`, `:Nd`) and `!r` `repr()` conversions.

---

## [0.4.0] - 2026-11-15

### Added
- **Full UTF-8/Cyrillic Identifiers & Strings**:
  - Collision-free Cyrillic/Unicode identifiers for classes, functions, and variables, plus UTF-8 codepoint `len()`, indexing `s[i]` (including negative indices), slicing `s[start:stop:step]`, and Cyrillic `.upper()`/`.lower()` (including `Ё`/`ё`).
  - Memory-address-free printing and formatting across typed/heterogeneous lists, 2D lists, tuples, dicts, sets, loops, f-strings, `str()`/`int()`/`float()` casts, and `.split()`.
- **Production OOP & Polymorphic Dispatch**:
  - Runtime class tags (`PYFCLSTG`), polymorphic virtual method dispatch (`_pyfasm_vcall_*`), `@staticmethod`, `@classmethod` (with dynamic `cls(...)`), `isinstance()`/`issubclass()`, and wired dunders (`__call__`, `__bool__`, `__neg__`/`__pos__`/`__invert__`, `__iadd__`..`__ixor__`, `__enter__`/`__exit__`, `__iter__`/`__next__` + `StopIteration`).
- **Lexical Closures**:
  - Dynamic closures (`PYFCLOSU`) for capturing `lambda` and nested `def` functions across direct calls, higher-order indirect calls, `map()`, and `filter()`.
- **NanoGEMM & SIMD Engine**:
  - Built-in AVX2/FMA native matrix multiplication (`@` / `matmul`) and NumPy-compatible helpers (`zeros`, `ones`, `asarray`, `flatnonzero`).

---

## [0.3.4] - 2026-11-10

### Added
- Automatic Windows console UTF-8 (`CP_UTF8` / `WriteConsoleW` / `ReadConsoleW`) with pipe-safe `WriteFile` / `ReadFile` fallback so Cyrillic and Unicode `input()` / `print()` render cleanly without mojibake.
- Proper `TYPE_STR` inference for `input()`, full `+` string concatenation for `ast.JoinedStr` f-strings, and native `float` (`_pyfasm_float_to_str`) / `__str__` formatting inside f-strings.

---

## [0.3.3] - 2026-11-05

### Added
- Full Microsoft x64 callee-saved register preservation in generated functions and Win64/Linux/macOS runtime routines.
- Dummy-safe PE64 `.reloc` sections for ASLR and simultaneous multi-DLL loading via `ctypes`.
- Exact Python floor division (`//`) and modulo (`%`) sign semantics, exact IEEE-754 float literal pooling, zero-padded `print_float`, thread-safe heap-allocated `str(int)`, and bounded dictionary/set probing with tombstone reuse.
- Structured compiler diagnostics (`error[E1001]`–`E4002`, `warning[W2004]`–`W3001`), pre-flight validation command `pyfasm64 check`, and `--strict` mode.
- PEP 561 `py.typed` markers, `python -m pyfasm64` / `python -m pyfasm` execution, and reliable `--no-asm` / `--dir-mode` builds.

---

## [0.1.14] - 2026-10-20

### Added
- Bundled and integrated FASM Modern SDK (`fasm-modern-sdk v1.73.36` and `fasmg v0.0.26`).
- Pre-packaged standalone compiler binaries (`FASM.EXE`, `fasmg.exe`, `fasm.x64`, `fasm.darwin`, `fasm`) and standard Win64/Win32 includes (`win64a.inc`, `win32a.inc`).
- Modern SDK include modules: `ui_fluent.inc`, `json_fast.inc`, `net_https.inc`, `data_structures.inc`, `syntax_color.inc`.
- Integrated native runtime conversion (`_pyfasm_utf8_to_wide`), eliminating Windows Mojibake.
- Built-in interactive documentation CLI: `pyfasm docs`, `pyfasm docs --ru`, `pyfasm docs --open`.
