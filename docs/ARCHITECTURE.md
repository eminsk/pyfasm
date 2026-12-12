# Compiler Architecture & Native ABI Internals

---

## 1. Compilation Pipeline

```text
  Python Source / Project Dir
              │
              ▼
  ┌───────────────────────┐
  │ AstAnalyzer           │  Recursive project & .venv/site-packages discovery
  │ (ast_parser.py)       │  Topological module init order + AST validation (E1xxx/E2xxx/W2xxx)
  │                       │  Preprocessing: ConstantFolder, GeneratorExpLifter, LambdaLifter, ...
  └───────────┬───────────┘
              │ ParsedModule (functions, classes, globals, literals, diagnostics)
              ▼
  ┌───────────────────────┐
  │ X64CodeGen            │  Win64 & System V x86-64 lowering
  │ (codegen_x64.py)      │  Automatic callee-saved register scanning & frame preservation
  │                       │  Inline PE64 .rsrc icons (icon_resource.py) + DLL .reloc section
  │                       │  Modular output: main.asm, constants.inc, runtime.inc, functions.inc, imports.inc
  └───────────┬───────────┘
              │ FASM Assembly + E3001/E3003 diagnostics
              ▼
  ┌───────────────────────┐
  │ PeepholeOptimizer     │  Safe push/pop collapse, redundant reload & dead-store elimination
  │ (optimizer.py)        │
  └───────────┬───────────┘
              │
              ▼
  ┌───────────────────────┐
  │ FasmRunner / Exporter │  Host FASM execution (win64, dll, linux, macos, myos)
  │ (fasm_runner.py)      │  Or standalone FASM project export (build.bat / build.sh)
  └───────────────────────┘
```

---

## 2. Runtime Object Layouts (64-bit)

* **`int` / `bool`**: raw signed 64-bit value in a register or `[rbp - offset]`.
* **`float`**: 64-bit IEEE-754 double stored either in SSE `xmm*` registers or as bit patterns in `.data` / 8-byte stack slots.
* **`str`**: pointer to null-terminated UTF-8/ASCII C-string in `.data` or heap (`_pyfasm_alloc`). Operations check for `NULL` pointers before dereferencing.
* **`list` / `tuple`**: heap block `[qword length, qword item0, qword item1, ...]`. All elements live at `[ptr + 8 + idx*8]`.
* **`dict` / `set`**: open-addressing hash table with power-of-two capacity (`cap >= 256`):
  * Header: `[qword capacity, qword count]` (16 bytes)
  * Each slot (24 bytes): `[qword hash, qword key, qword value]`
  * Hash markers: `0` = empty slot, `-1` = tombstone (safely skipped during probes, reused on insert); real hashes are shifted away from `0` and `-1`.
  * Integer keys (including negative keys like `-1`) are distinguished from C-string pointers before calling `_pyfasm_str_cmp`.

---

## 3. x86-64 Calling Convention & ABI Safety

Generated native calls use RAX for the result and EDX for status (zero on success,
a supported builtin exception tag on failure). On failure, R8 additionally carries
an optional pointer to a null-terminated UTF-8 message; zero means no explicit
message. R9 carries a stable exception-object pointer when one is available, or
zero for implicit runtime errors whose complete object semantics are not yet
implemented. R8/R9 have no exception contract on success. Runtime/foreign calls keep their
own ABI; only generator stepping/materialization explicitly adopt this status ABI.
Try frames reserve 32 bytes for stack snapshot, tag, message and object pointer;
context frames reserve 48 bytes including original resource and exit result.
Cleanup and local reraises restore all three error fields after intervening calls.
An explicit builtin exception occupies `24 + 24 * argc` bytes:
`[qword tag, qword message, qword args_length, argc * qword box_pointer,
argc * (qword scalar_tag, qword scalar_value)]`. Args start at offset 16 and
retain the ordinary tuple layout, but each element points to an explicit box.
Scalar tags are None=0, signed int64=1, bool=2 and UTF-8 string=3. The implicit
empty/single-string allocator reserves 48 bytes using the same layout.
`ExceptionArgsType` and `ExceptionArgType` preserve this representation through
local aliases, indexing and iteration. Args are evaluated once in source order
before allocation; copying a boxed scalar into another exception preserves its
type. Runtime helpers in `runtime_exception_x64.py` implement text, truth,
equality and singleton identity without guessing types from pointer values.
Objects and strings use the existing
process-lifetime heap model; this does not add reference counting or collection.
Except targets have deletion cleanup frames on normal/error/control-transfer
paths, while retained aliases remain valid. Traceback, cause/context, non-scalar
argument payloads and arbitrary exception attributes remain separate work.
Known implicit errors can use the same object allocator when their complete
empty/single-string args are available: division-by-zero, deleted exception
locals, inactive bare raise, generator exhaustion and checked next/list.pop
failures. Supported Windows open errors use the scalar constructor with a retained
filename. OSError-family objects append 88 bytes after the scalar boxes: five
boxed fields (errno, strerror, filename, winerror, filename2), then a flag selecting
OSError str formatting. A non-None filename is omitted from args, matching Python;
repr uses args while str includes the filename. Unset fields are boxed None.
The filename is saved in a per-call frame before opening and survives allocation;
GetLastError is read before any intervening runtime call. Windows errors 2/3 map
to errno 2 and errors 5/32 to errno 13; other codes fail explicitly as unsupported.
Terminal unsupported paths clear R8; only terminal handlers dispatched from the
generated error ABI preserve it as a message pointer. Foreign-call volatile
register contents must never be interpreted as exception messages.
`runtime_file_x64.py` allocates a private UTF-16 path using MultiByteToWideChar,
and both Windows runtime variants open it with CreateFileW. Custom iterator
steps inspect EDX before normal propagation: for and next with a default consume
StopIteration, while direct __next__/next without a default preserve its object.
List.pop checks type and bounds in generated code before calling the existing
unchecked mutation helper; the runtime/foreign ABI is unchanged.
Custom context exit calls pass RCX=self, EDX=exception tag (zero for None),
R8=original exception object (zero for None). The unobserved traceback argument
is zero and any attempt to read it is rejected. OptionalExceptionType distinguishes
the nullable exit value from a deleted ordinary exception local. Text conversion,
isinstance, args access and explicit raise handle the nullable case before any
object dereference. The type argument is restricted to direct comparisons, so
the internal tag cannot escape as a Python class object. Methods requiring an
object reject incomplete runtime errors before entry. Protocol representations
are established before function emission to keep binding independent of order.
Protocol type/value parameters use these representations regardless of their
Python annotations; annotations do not convert an exception object into a float.
Protocol resolution happens after imports; the parser no longer guesses context
support from the classes present in a single file (historical W2004/E2004).
Currently validated execution is Windows x64.

Windows generated frames capture an inherited active-exception pointer in a
dedicated local slot. Before calls they publish their lexical active error record
(tag at the pointed slot, message at -8, object at -16), or the inherited pointer.
Every normal/error return restores the inherited pointer. The context is stored
in a lazily allocated Windows TLS slot; interlocked initialization releases a
losing thread's unused slot. It is separate from EDX/R8/R9 pending error returns.
`runtime_context_x64.py` preserves argument/result registers, volatile XMM0-5,
flags and GetLastError around TLS access; publication also preserves caller R11.
Generator steps capture the current resumer's context on every invocation and
restore it on yield, exhaustion or error; they do not retain creation-time pointers.
This does not enable try/with frames across suspension, chaining or tracebacks.
The TLS slot and native allocation records follow process-lifetime ownership.

Windows reduce callbacks also return checked EDX/R8/R9 status to generated callers
before using the accumulator. Both console and GUI runtimes dispatch plain native
functions and PYFCLOSU closures (hidden environment, accumulator, item). Successful
empty/singleton paths explicitly clear EDX. Codegen evaluates callable, list and
optional initial value left to right and constructs TypeError for an empty list
without an initial value. This implementation accepts resolved lists and two or
three positional arguments; arbitrary iterables and keyword calls remain unsupported.

Windows map/filter runtime callbacks inspect generated status before using the
result and return the original error to the generated caller. GUI dispatch,
native thread entry and HTTP handlers check status at their foreign boundary;
uncaught errors terminate with the native diagnostic. This is an explicit current
policy, not Python's GUI reporting, thread excepthook or HTTP recovery semantics.
Other foreign callbacks and arbitrary C/DLL entry contracts require separate work.
For a list whose element type is statically known and defines `__repr__`, native
`print` builds the complete representation through a checked x64 runtime adapter
before writing it. The adapter checks generated callback status before consuming
the returned string, then lets the caller propagate the original exception.
The shared portable GUI/TUI callback dispatcher now checks generated status after
both plain and closure calls and transfers uncaught errors to the generated
terminal handler. Invalid/no-op callback slots clear EDX so an earlier status
cannot leak through a normal event-loop path. This is a terminal policy; portable
GUI exception recovery and reporting hooks remain unsupported.

* **Windows PE64 / DLL**: Microsoft x64 calling convention (`RCX, RDX, R8, R9` + stack arguments from `[rbp + 48]`), mandatory 32-byte shadow space, 16-byte stack alignment before every `call`.
* **Automatic Callee-Saved Preservation**: `_generate_function()` scans generated function assembly lines for any writes/uses of `rbx, rsi, rdi, r12, r13, r14, r15` and allocates preservation slots *above* locals/shadow space and *below* `[rbp]` so stack-passed parameters `[rbp + 48 + ...]` never shift.
* **Dynamic Stack-Aligning Runtime Routines**: runtime functions that perform `and rsp, -16` allocate `rbp`-relative restore epilogues (`lea rsp, [rbp - N*8]`) before popping callee-saved registers, guaranteeing `rsp` and `rbx..r15` are never corrupted across calls.

---

## 4. Portable PE64 Resources & DLL Relocations

* **Inline Icon Embedding (`src/pyfasm/icon_resource.py`)**: parses multi-resolution `.ico` containers in Python and emits `RT_ICON` and `RT_GROUP_ICON` bytes directly via FASM `db`/`dw`/`dd`, avoiding FASM assembly-time `file icon_file:offset,size` reads that fail on cross-platform macOS FASM builds.
* **PE64 DLL `.reloc`**: emits a non-empty fixup section (`if $=$$ / dd 0, 8 / end if`) in both `generate()` and `generate_modular()` so Windows `LoadLibrary` / Python `ctypes` can relocate and load multiple PyFASM64 DLLs simultaneously in one process.
