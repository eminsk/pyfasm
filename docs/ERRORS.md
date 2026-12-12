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
| **`W2004`** / **`E2004`** | historical | Semantic Check | Superseded by E3005 after resolving the complete native context protocol |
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

### Historical `W2004` / `E2004` — Context protocol validation

`with open(...) as f:` and supported classes defining both `__enter__` / `__exit__`
compile natively. Context protocols are resolved after imported/inherited classes
are available. Unsupported or incomplete protocols receive E3005 in every mode;
the former per-file W2004 heuristic is no longer emitted. Supported exit value
and type operations are described under E3005 below; traceback inspection remains
unsupported.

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

Native compilation rejects unsupported/dynamic/shadowed exception classes, `except*`, exception chaining,
unsupported exception constructor payloads and try frames across generator suspension. These constructs previously
could silently execute the wrong handler, skip cleanup, swallow an error or lose
exception state. Use `bundle --include-runtime` when these semantics are needed.

Known unshadowed builtin exception classes in the native tag table can be raised
as a class, an empty constructor or a constructor with one string message, and
matched by name or tuple. Dispatch selects
the first matching handler, including the supported BaseException/Exception,
ArithmeticError, LookupError and RuntimeError hierarchy. The table currently covers
AssertionError, ZeroDivisionError, RuntimeError, StopIteration, TypeError, ValueError,
LookupError, IndexError, KeyError, ArithmeticError, OverflowError, Exception,
BaseException, NotImplementedError, OSError/FileNotFoundError/PermissionError and
NameError/UnboundLocalError and AttributeError. Non-scalar exception `args` payloads, user-defined
exception subclasses and alias resolution remain separate work.

Explicit supported builtin exceptions with zero or more supported scalar arguments have
stable native objects. Ordinary local `except ... as error` targets support `args`,
`str`/`repr`/print, `isinstance`, equality/identity, aliases and raising an existing
object. The target is deleted on normal completion, error, return, break and
continue; an alias retained elsewhere stays valid. Reading a deleted exception
local raises UnboundLocalError. Args support tuple printing, length and checked
integer indexing, including negative indices and IndexError on invalid indices.
Arguments may be signed int64, bool, str, literal None or an existing tagged args
element. Mixed args retain their types; local aliases and iteration support text
conversion, truth, equality (including bool/int equality), singleton identity
against None/bool, and isinstance with supported builtin scalar classes. Args
evaluate once in source order; failure while evaluating an argument propagates
instead of constructing the requested exception. str/repr and terminal diagnostics
use BaseException/KeyError scalar formatting. Scalar assert messages use the same
representation and are evaluated only on failure.
Floating-point/container payloads, unsupported OSError constructor forms, args
comparison/slicing, arithmetic or arbitrary calls on tagged elements receive
E3005. Tagged values cannot escape through user calls, keyword arguments,
containers, fields, closures or returns; shadowing a supported builtin does not
permit passing a tagged value to that user function.
Across known function calls, parameters and returns carrying these references
require `Exception` or `BaseException` annotations to declare their representation.
This is a restriction of the current native backend, not a Python conversion rule.

Captured/global/nonlocal/parameter handler targets, exception references stored
in containers or object fields, mixed-representation rebinding, attribute mutation,
args slicing, exception methods and type()/arithmetic operations receive E3005.
An implicit runtime error without a complete native object still matches ordinary
unbound typed handlers; binding it with `as` fails explicitly at runtime with an
unsupported-object diagnostic before entering the handler body. Explicit raises,
payload-free/scalar assertions, division-by-zero, deleted exception locals,
inactive bare raise, generator exhaustion, invalid builtin next operands,
checked list.pop failures, supported Windows open errors and PEP 479 RuntimeError
have objects. Division messages
follow the selected Python version (3.15 uses the unified 'division by zero').
Custom iterator __next__ calls propagate StopIteration objects normally; for and
next(iterator, default) consume only StopIteration at their iterator boundary,
after iterator cleanup, and propagate other errors.

Native list.pop validates zero/one positional arguments (E3004 otherwise),
evaluates the receiver before the index exactly once, and checks the current
length after index side effects. Empty lists and invalid positive/negative int
indices raise IndexError with string args before mutation; builtin non-integer
indices raise TypeError even on an empty list. Bool indices are accepted. Custom
__index__ and unresolved dynamic index representations receive E3005.
String repr now escapes ASCII controls, quotes and backslashes and selects quotes
as CPython does; full Unicode non-printable character classification remains open.

A supported explicit scalar message is evaluated once before the raise, retained
through generated calls, local reraises and finally/with cleanup, and included in
the native terminal diagnostic. A replacement error replaces the message as well;
payload-free errors clear it. The internal error return is EDX tag plus R8 optional
UTF-8 string pointer. Strings follow the existing null-terminated representation
(embedded NUL is not supported). Explicit constructors retain the supported
scalar str formatting in this pointer, including KeyError's single-argument repr.
This does not dispatch arbitrary Python exception `__str__` methods.
Implicit runtime errors still report their kind without CPython's full message.

`finally` runs on normal completion and propagated errors from the body, handler
or else block, including try/finally without except. An error in finally replaces
the pending error. A bare raise in a local handler or during exceptional cleanup
preserves its saved tag across intervening calls. On Windows x64, a called helper
inherits the caller's active exception, including its identity and payload. Nested
handlers temporarily replace that context; normal/error/control-transfer exits
restore it. Without an active exception, bare raise creates RuntimeError with
'No active exception to reraise'. Context is private to each native thread.
Generator stepping inherits the resumer's current context rather than the context
at creation; yielding and error/exhaustion restore the consumer's context.

Return/break/continue execute the finally regions they leave, from innermost to
outermost. A return value is evaluated once and saved in its own frame slot before
cleanup, including mutable references and floating-point bits. Cleanup runs with
the handlers, active exception context and loop targets of the try's lexical scope.
An overriding transfer or error cancels the pending transfer. A break/continue
inside a loop contained by the protected region does not leave that region.
Return/break/continue from finally can suppress a pending error. This covers native
try/finally cleanup; context-manager exit and generator suspension are separate
mechanisms and do not gain complete cleanup semantics from this change.

Native `with` now participates in the cleanup stack for normal completion,
return/break/continue and implemented error propagation. Multiple managers enter
left-to-right and exit right-to-left. Only a successfully entered manager becomes
active; errors in the context expression or __enter__ unwind earlier managers.
The original resource is stored separately from the `as` target, so rebinding that
target cannot change which resource is released. Custom __exit__ can suppress an
error by returning a truthy value; a new error from exit replaces the pending one.
Custom exits receive the original stable exception value, or None on normal
completion and return/break/continue. They can read supported args, print/convert
the value, test isinstance/identity and raise the received value explicitly.
Exception type parameters support direct is/is-not/equality comparisons with
None or a supported unshadowed builtin exception class. These comparisons use
internal tags; they do not expose general Python class objects. Direct exit calls
accept these builtin class names or None as the type argument.
Traceback inspection, other operations on the type parameter and deletion/return
of nullable exception references receive E3005. Bare raise in exit or a helper
called by exit inherits the active error. On normal exit inside an outer handler,
the value parameter is None while bare raise still sees that outer active error.
Args access on a None value raises checked AttributeError; raising None raises
TypeError. An exit reading a value whose runtime error has no complete object
fails explicitly before entry, instead of receiving a misleading None. Passing
a nullable None into an ordinary non-null Exception parameter fails explicitly
at that representation boundary. Context frames spanning yield are rejected.
Conditionals/boolean selections of exception references and None retain the
nullable representation. Mixed exception/string/numeric selections, subscripting
the exception itself, invoking it as a callable, and comprehensions of exception
references are diagnosed with E3005 instead of interpreting the pointer as
another native value type.
Windows builtin open failures produce FileNotFoundError (OS errors 2/3, errno 2)
or PermissionError (5/32, errno 13) before activating the context. They retain
args, errno, strerror and the original filename, with stable identity through
handlers, calls, generators and context cleanup. winerror and filename2 are None,
matching builtin open for these errors. Unknown Windows error mappings terminate
with an explicit unsupported diagnostic instead of inventing Python fields.
Both console and GUI runtime variants use CreateFileW with private UTF-16 paths.
Native open accepts a resolved str path and optional literal r/rt/w/wt/a/at mode;
keyword arguments, binary/update modes and unresolved/custom path types give E3005.
Complete Python file mode/encoding/newline, descriptor and foreign-platform
semantics remain separate work.

Explicit OSError/FileNotFoundError/PermissionError accept zero/one scalar args,
or int64/bool errno, str strerror and an optional str/literal None filename.
OSError automatic subclass selection currently requires literal errno 1/2/13;
explicit subclasses accept dynamic resolved integer errno. winerror/filename2
constructor arguments and other signatures receive E3005. OSError fields are
read-only boxed scalar values; reading them on another supported builtin exception
raises AttributeError. A non-None filename is excluded from args/repr but included
in str and terminal text, matching CPython. Literal None remains in the original
three-element args tuple. Field mutation and arbitrary tagged operations remain
unsupported.

Implicit fallthrough of an ordinary native function now returns the native
None representation, preventing an implicit __exit__ from suppressing an error
using a stale register value.

Local bare `except:` handles the implemented same-function error paths. Stack
snapshots discard unfinished expression/call temporaries on entering that handler.
Generated native calls now return a separate exception status in EDX and test it
before using RAX as a result. This propagates implemented errors through direct
calls, recursion, constructors, methods, generated function pointers and closures
to a caller's bare handler. Each frame restores its own callee-saved registers;
the receiving handler restores its stack snapshot. Runtime/foreign calls retain
their original ABI and are not assumed to return this status. There is no global
pending-error variable. A separate thread-local active context supports bare raise;
it is restored on return and does not replace pending status. Complete exception
objects and finally semantics remain incomplete. Windows reduce callbacks propagate
the original exception before consuming the accumulator or invoking another item.
An empty list without an initial value raises a catchable TypeError with CPython's
message; an empty list with an initial value returns it unchanged. Resolved list
iterables and two or three positional arguments are supported; other iterable and
argument forms are diagnosed with E3005. Arbitrary callback signatures, callable
objects, mutation during iteration and other platforms need separate validation.
Windows map/filter callbacks now
check status before using a result and propagate errors to generated callers.
Uncaught GUI, native thread and HTTP callbacks terminate with a native diagnostic
at their boundary. Python GUI recovery, thread excepthook and HTTP error responses
are not implemented by this policy. Other foreign callbacks and arbitrary C/DLL
callers still require an explicit checked boundary.
When printing a list with a statically known native element class that implements
`__repr__`, callback exceptions now propagate to the enclosing native handler. The
list text is buffered until every repr succeeds, so a failed conversion writes no
partial list. This checked path covers the list formatting call; arbitrary dynamic
container element types and other formatting protocols still need validation.
The shared Linux/macOS/MyOS GUI/TUI dispatcher now checks plain and closure
callbacks and routes uncaught native status to the terminal diagnostic. No-op
callback slots clear stale status. Platform-specific GUI recovery/reporting remains
unsupported; callback failures terminate at this boundary.

Generated generator steps and the generator-to-list adapter now return checked
EDX status. `next`, generator `for`, `sum`/`any`/`all`, and consumers that first
materialize a generator propagate implemented errors to the caller before using
the value. An escaping error closes the generator; subsequent stepping exhausts
normally. `next(g)` raises StopIteration on exhaustion; `next(g, default)` uses
its default only on exhaustion, never on a different error. StopIteration escaping
a generator body becomes RuntimeError (PEP 479). Generator-local try regions that
do not span yield work, but suspended exception/context frames, complete exception objects,
send/throw/close and the complete delegation protocol remain separate work.

Uncaught native assertion failures and zero divisors now terminate with status 1
and a short diagnostic on stderr on Windows x64. `/`, `//`, and `%` guard integer
and floating positive/negative zero. Bare raise without a local handler also fails;
StopIteration is consumed only by implemented iteration consumers, rather than
inside the generated `__next__` method itself.
At the executable boundary uncaught status becomes a terminal error without a
Python traceback. Generated callers can catch implemented errors with supported
typed handlers or bare except.
Assertions use the shared truth-value path and evaluate their message expression
only on failure; supported scalar messages are included in the terminal diagnostic.
Non-scalar assertion payloads are still not represented. The Linux/macOS syscall
emission is not an execution validation on those OSes.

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
