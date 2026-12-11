# Compiler Diagnostics & Error Code Catalog

PyFASM64 formats all compile-time diagnostics in **rustc/clang style**, showing the diagnostic code, exact `file:line:col` location, source snippet with caret underline (`^`), and an actionable hint.

Warnings (`Wxxxx`) still allow compilation to succeed in default mode (emitting safe compatibility behavior such as fallback stubs), whereas **`--strict`** (or `strict=True` in the Python API) promotes all `Wxxxx` warnings into hard `Exxxx` errors and fails the build cleanly.

---

## Diagnostic Index

| Code | Severity | Phase | Summary |
| :--- | :--- | :--- | :--- |
| **`E1001`** | `error` | Parsing | Python syntax error (`SyntaxError`) in entry or imported file |
| **`E1002`** | `error` | Input Resolution | Missing source file, unreadable file, or directory contains no `.py` files |
| **`E1003`** | `error` | Configuration | Invalid target platform (not one of `win64`, `dll`, `linux`, `macos`, `apple`, `myos`) |
| **`E2000`** | `error` | AST Lowering | AST preprocessing failure |
| **`E2001`** | `error` | Semantic Check | Asyncio construct (`async def`, `await`, `async for`, `async with`) in AOT compile mode |
| **`E2002`** | `error` | Semantic Check | Metaclass (`class X(metaclass=...)`) in AOT compile mode |
| **`E2003`** | `error` | Semantic Check | Invalid `nonlocal <name>` with no enclosing function binding |
| **`W2004`** / **`E2004`** | `warning` (strict -> `error`) | Semantic Check | `with <expr>:` where `<expr>` is not `open(...)` or a class defining `__enter__`/`__exit__` |
| **`W2005`** / **`E2005`** | `warning` (strict -> `error`) | Import Check | Unsupported external or binary C-extension module import (`pandas`, `asyncio`, `torch`, etc.) |
| **`W2006`** / **`E2006`** | `warning` (strict -> `error`) | Import Check | Import cannot be resolved in the selected project environment |
| **`W2006`** / **`E2006`** | `warning` (strict -> `error`) | OOP Check | Class defines a magic method not wired for automatic dispatch (`__getattr__`, `__hash__`, `__del__`, etc.) |
| **`E3001`** | `error` | Codegen | Unresolved external symbol without a native implementation; rejected in every mode |
| **`E3002`** | `error` | Codegen | Native `min/max` keyword arguments are unsupported; use runtime bundling |
| **`E3003`** | `error` | Codegen | Module or class attribute has no native implementation |
| **`E3004`** | `error` | Codegen | Invalid or unsupported binding of a known native function/method call |
| **`E3005`** | `error` | Codegen | Unsupported native exception semantics |
| **`E4001`** | `error` | Assembler | FASM assembly error (includes `.asm` file, line number, instruction, and hint) |
| **`E4002`** | `error` | Assembler | FASM assembler binary missing or failed to execute |

---

## Examples & How to Fix Each Diagnostic

### `E1001` — Python syntax error

```text
error[E1001]: Python syntax error: expected ':'
 --> app.py:2:12
  |
2 | def calc(x)
  |            ^
  = hint: Fix the Python syntax error before compiling with PyFASM64.
```

Reported for **both** the entry script and any imported module in the project. Fix the Python syntax error and re-run `pyfasm64 check`.

---

### `E1002` — Source path not found / empty directory

Ensure the passed path exists and, if pointing to a directory, contains at least one `.py` file.

---

### `E1003` — Unsupported target platform

Valid `--target` values are: `win64`, `dll`, `linux`, `macos`, `apple`, `myos`.

---

### `E2001` — `async` / `await` not supported in AOT compile

```text
error[E2001]: Asyncio construct 'async FunctionDef' is not supported in AOT native compilation
 --> worker.py:4:1
  |
4 | async def fetch():
  | ^
  = hint: Use OS threads (`spawn_thread()` / `wait_thread()`) for native concurrency, or package async code with `pyfasm64 bundle`.
```

**Fix:** For CPU-parallel native code without GIL, use `spawn_thread()` / `wait_thread()`. For `asyncio` I/O apps, use `pyfasm64 bundle`.

---

### `E2002` — Metaclasses not supported

**Fix:** Replace metaclasses with standard single inheritance, class helpers, `@property`, or factory functions.

---

### `E2003` — Unbound `nonlocal` target

**Note:** `nonlocal` statements referencing variables bound in an enclosing function scope compile natively via shared cell boxes. `E2003` is emitted only when `nonlocal` appears at module level or names a variable not bound in any enclosing function.

**Fix:** Bind the variable in an enclosing function scope before declaring `nonlocal`, or use `global` for module-level variables.

---

### `W2004` (`E2004` with `--strict`) — Unmanaged `with` context expression

`with open(...) as f:` and classes defining `__enter__` / `__exit__` compile natively. Any other `with <expr>:` expression emits `W2004`.

**Fix:** Implement `__enter__`/`__exit__` on the context class, use explicit cleanup in `try: ... finally:`, or package with `pyfasm64 bundle`.

---

### `W2005` (`E2005` with `--strict`) — Unsupported external / C-extension import

```text
warning[W2005]: External or C-extension module 'pandas' is not natively compiled by PyFASM64 in standalone compile mode
 --> pipeline.py:1:1
  |
1 | import pandas as pd
  | ^^^^^^^^^^^^^^^^^^^
  = hint: Use `pyfasm64 bundle` to package apps with external/C-extension dependencies, or compile pure compute hotspots as `--target dll`.
```

**Fix:** Either compile only pure compute kernels as `--target dll` and invoke them from your Python script via `ctypes`, or package the full project with `pyfasm64 bundle --include-venv`.

---

### `W2006` (`E2006` with `--strict`) — Unwired magic method

Dunders such as `__getattr__`, `__getattribute__`, `__setattr__`, `__delattr__`, `__del__`, `__hash__`, `__format__`, and reflected `__r*__` operators are flagged because native dispatch does not synthesize attribute traps or CPython destructors automatically.

**Fix:** Call named methods explicitly (e.g. `obj.apply(...)`, `obj.to_list()`) or use the wired operators, callables, iterators, and context managers (`__init__`, `__call__`, `__bool__`, `__enter__`/`__exit__`, `__iter__`/`__next__`, `__add__`..`__xor__`, `__iadd__`..`__ixor__`, `__neg__`/`__pos__`/`__invert__`, `__eq__`..`__ge__`, `__len__`, `__getitem__`, `__setitem__`, `__contains__`, `__str__`, `__repr__`).

---

### `E3001` — Unresolved external symbol

```text
error[E3001]: Unresolved external symbol 'missing_helper' has no native implementation
 --> app.py:6:12
  |
6 |     return missing_helper(x)
  |            ^^^^^^^^^^^^^^^^^
  = hint: Define 'missing_helper', import a supported implementation, or use `bundle --include-runtime` for the original Python libraries.
```

Both default and strict modes reject this operation before assembly. Earlier
versions emitted a zero-returning stub and W3001 in default mode. This could
silently change application results. Merely importing a symbol or recognizing
its module name does not provide a native implementation.

### `E3003` — Unsupported module or class attribute

An attribute such as `math.missing_value` or `Example.missing` reached codegen
without a supported implementation. It is rejected with its source location;
no zero-valued placeholder is produced. Use a supported API or runtime bundling.
This diagnostic does not yet establish full validation of dynamic object attributes.

### `E3004` — Invalid or unsupported argument binding

Known native function and method calls reject missing, excess, duplicate,
unknown keyword and positional-only-by-keyword arguments. Required and optional
keyword-only parameters are supported for known calls, including constructors.
Variadic signatures, dynamic `*iterable` and `**mapping` forwarding are
explicitly rejected until their native binding is implemented. Literal tuple/list
unpacking without nested stars is supported. This validation does not implement
runtime TypeError propagation for arbitrary indirect calls or correct all
default-lifetime semantics. Ordinary module functions and methods now retain
nonconstant defaults initialized at their definition position; nested definitions,
class-scope name resolution, complex decorators and introspection still require
separate validation. Native user calls stage explicit arguments in Python
evaluation order before placing them in ABI parameter order. Builtin/library
adapters use separate code paths and require their own semantic validation.

### `E3005` — Unsupported native exception semantics

Native compilation rejects exception objects bound with `except ... as name`,
unsupported/dynamic/shadowed exception classes, `except*`, exception chaining,
exception constructor payloads and try frames across generator suspension. These constructs previously
could silently execute the wrong handler, skip cleanup, swallow an error or lose
exception state. Use `bundle --include-runtime` when these semantics are needed.

Known unshadowed builtin exception classes in the native tag table can be raised
as a class or an empty constructor and matched by name or tuple. Dispatch selects
the first matching handler, including the supported BaseException/Exception,
ArithmeticError, LookupError and RuntimeError hierarchy. The table currently covers
AssertionError, ZeroDivisionError, RuntimeError, StopIteration, TypeError, ValueError,
LookupError, IndexError, KeyError, ArithmeticError, OverflowError, Exception,
BaseException and NotImplementedError. This does not implement Python exception
objects, payloads, user-defined exception subclasses or alias resolution.

`finally` runs on normal completion and propagated errors from the body, handler
or else block, including try/finally without except. An error in finally replaces
the pending error. A bare raise in a local handler or during exceptional cleanup
preserves its saved tag across intervening calls. Bare raise in a separate helper
does not inherit the caller's active exception context yet.

Return/break/continue execute the finally regions they leave, from innermost to
outermost. A return value is evaluated once and saved in its own frame slot before
cleanup, including mutable references and floating-point bits. Cleanup runs with
the handlers, active exception context and loop targets of the try's lexical scope.
An overriding transfer or error cancels the pending transfer. A break/continue
inside a loop contained by the protected region does not leave that region.
Return/break/continue from finally can suppress a pending error. This covers native
try/finally cleanup; context-manager exit and generator suspension are separate
mechanisms and do not gain complete cleanup semantics from this change.

Local bare `except:` handles the implemented same-function error paths. Stack
snapshots discard unfinished expression/call temporaries on entering that handler.
Generated native calls now return a separate exception status in EDX and test it
before using RAX as a result. This propagates implemented errors through direct
calls, recursion, constructors, methods, generated function pointers and closures
to a caller's bare handler. Each frame restores its own callee-saved registers;
the receiving handler restores its stack snapshot. Runtime/foreign calls retain
their original ABI and are not assumed to return this status. There is no global
pending-error variable. Exception objects, reraising identity and complete finally
semantics remain unimplemented. Runtime-mediated callbacks, generator stepping,
foreign C/DLL callers and asynchronous execution do not yet provide this checked
exception boundary.

Uncaught native assertion failures and zero divisors now terminate with status 1
and a short diagnostic on stderr on Windows x64. `/`, `//`, and `%` guard integer
and floating positive/negative zero. Bare raise without a local handler also fails;
StopIteration retains its existing exhaustion protocol only for `__next__`.
At the executable boundary uncaught status becomes a terminal error without a
Python traceback. Generated callers can catch implemented errors with supported
typed handlers or bare except.
Assertions use the shared truth-value path and evaluate their message expression
only on failure; the terminal diagnostic reports the error kind, not the message
value. The Linux/macOS syscall emission is not an execution validation on those OSes.

## Build-time and runtime errors

Syntax errors, unresolved native symbols, unsupported operations and statically
invalid known calls can be diagnosed during compilation. A clean check does not
prove that all execution paths are correct. File availability, input-dependent
indices, network failures and dynamic values may only fail during execution.
Native exception behavior is still incomplete; use the CPython runtime backend
when original Python exception semantics are required. Runtime packaging retains
CPython exceptions but does not statically validate every possible execution path.
Python scope/control-flow validation uses the build interpreter's compiler
without executing the compiled code. This catches cases accepted by AST parsing
alone, including misplaced return/break/continue/yield and duplicate parameters
or keywords. It validates the host Python grammar; a target-version flag does
not supply a different Python parser.

---

### `E4001` & `E4002` — FASM Assembler Diagnostics

When the backend assembler reports an error, PyFASM64 extracts the `.asm` file path, line number, offending instruction, and FASM error message (e.g., `undefined symbol`, `invalid operand`, `error reading file`), and provides a targeted hint. If FASM itself fails to launch (`E4002`), check executable permissions and `PYFASM_FASM_PATH` / `PYFASM_INCLUDE_PATH`.

### `W2006` — Unresolved Import

`W2006` means an import could not be resolved to a supported native/adapted module
or Python source in the selected project environment. Check the import name and
environment. `--strict` promotes this warning to `E2006`.

See [dependency support and limitations (Russian)](DEPENDENCIES_RU.md).
