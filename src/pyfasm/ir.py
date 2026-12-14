"""Dual-ABI SSA/CFG Intermediate Representation (IR) for PyFASM.

Defines the typed basic-block CFG IR uniting:
- Unboxed native compute values (`INT64`, `FLOAT64`, `BOOL`) for zero-overhead
  x86-64 / SIMD loops and pure native paths.
- Dynamic CPython `PyObject *` values (`PYOBJ`) with explicit reference-count
  ownership (`NEW_REF` vs `BORROWED`), exception unwind targets, closures,
  `*args`/`**kwargs` bindings, classes (`PyInstanceMethod_New` + metaclasses),
  generators, and multi-module programs (`IRProgram` + `sys.meta_path`).
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
import sys
from typing import Dict, List, Optional, Sequence, Set, Tuple, Union


_DC_SLOTS: Dict[str, bool] = {"slots": True} if sys.version_info >= (3, 10) else {}


class IRVerificationError(ValueError):
    """Raised when an IR module or program violates CFG, type, or ownership invariants."""


class IRType(str, Enum):
    INT64 = "int64"
    FLOAT64 = "float64"
    BOOL = "bool"
    PYOBJ = "pyobj"
    VOID = "void"

    @property
    def is_unboxed(self) -> bool:
        return self in (IRType.INT64, IRType.FLOAT64, IRType.BOOL)


class Ownership(str, Enum):
    NONE = "none"
    NEW_REF = "new_ref"
    BORROWED = "borrowed"


@dataclass(frozen=True, **_DC_SLOTS)
class SourceSpan:
    file_path: str = "<source>"
    lineno: int = 0
    col_offset: int = 0


@dataclass(frozen=True, **_DC_SLOTS)
class IRValue:
    slot_id: int
    name: str
    ir_type: IRType
    ownership: Ownership = Ownership.NONE


def _ir_inst(cls):
    """Apply `@dataclass` while supporting optional `span=` across Python 3.8+."""
    dc_cls = dataclass(**_DC_SLOTS)(cls)
    orig_init = dc_cls.__init__

    def __init__(self, *args, span: Optional[SourceSpan] = None, **kwargs) -> None:
        orig_init(self, *args, **kwargs)
        self.span = span

    dc_cls.__init__ = __init__
    return dc_cls


class IRInst:
    __slots__ = ("span",)
    span: Optional[SourceSpan]

    @property
    def is_terminator(self) -> bool:
        return False


_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1

_AST_INDEX = getattr(ast, "Index", None)
_AST_MATCH = getattr(ast, "Match", None)
_AST_MATCH_AS = getattr(ast, "MatchAs", None)
_AST_MATCH_OR = getattr(ast, "MatchOr", None)
_AST_MATCH_VALUE = getattr(ast, "MatchValue", None)
_AST_MATCH_SINGLETON = getattr(ast, "MatchSingleton", None)
_AST_MATCH_SEQUENCE = getattr(ast, "MatchSequence", None)
_AST_MATCH_STAR = getattr(ast, "MatchStar", None)
_AST_MATCH_MAPPING = getattr(ast, "MatchMapping", None)
_AST_MATCH_CLASS = getattr(ast, "MatchClass", None)
_AST_TRY_STAR = getattr(ast, "TryStar", None)
_AST_TYPE_ALIAS = getattr(ast, "TypeAlias", None)
_AST_TEMPLATE_STR = getattr(ast, "TemplateStr", None)
_AST_INTERPOLATION = getattr(ast, "Interpolation", None)


def _unwrap_slice(node: ast.AST) -> ast.AST:
    """Unwrap legacy `ast.Index` wrapper produced by Python 3.8's AST parser."""
    if _AST_INDEX is not None and isinstance(node, _AST_INDEX):
        return node.value
    return node


def _safe_ast_unparse(node: ast.AST) -> str:
    """Unparse annotation AST cleanly on Python 3.8..3.16."""
    if hasattr(ast, "unparse"):
        return ast.unparse(node)
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Constant):
        return repr(node.value)
    if isinstance(node, ast.Attribute):
        return f"{_safe_ast_unparse(node.value)}.{node.attr}"
    if isinstance(node, ast.Subscript):
        return f"{_safe_ast_unparse(node.value)}[{_safe_ast_unparse(_unwrap_slice(node.slice))}]"
    if isinstance(node, ast.Tuple):
        return ", ".join(_safe_ast_unparse(e) for e in node.elts)
    return "Any"


# --- Constants & Value Movement ---


@_ir_inst
class ConstInt(IRInst):
    dst: IRValue
    value: int


@_ir_inst
class ConstFloat(IRInst):
    dst: IRValue
    value: float


@_ir_inst
class ConstBool(IRInst):
    dst: IRValue
    value: bool


@_ir_inst
class ConstStr(IRInst):
    dst: IRValue
    value: str


@_ir_inst
class ConstBytes(IRInst):
    dst: IRValue
    value: bytes


@_ir_inst
class ConstNone(IRInst):
    dst: IRValue


@_ir_inst
class CopyVal(IRInst):
    dst: IRValue
    src: IRValue


# --- Dual-ABI Coercions ---


@_ir_inst
class Box(IRInst):
    dst: IRValue  # PYOBJ
    src: IRValue  # INT64 / FLOAT64 / BOOL


@_ir_inst
class Unbox(IRInst):
    dst: IRValue  # INT64 / FLOAT64 / BOOL
    src: IRValue  # PYOBJ


@_ir_inst
class IntToFloat(IRInst):
    dst: IRValue  # FLOAT64
    src: IRValue  # INT64 / BOOL


@_ir_inst
class BoolToInt(IRInst):
    dst: IRValue  # INT64
    src: IRValue  # BOOL


# --- Unboxed Scalar Operations ---


@_ir_inst
class ScalarBinOp(IRInst):
    dst: IRValue
    op: str
    lhs: IRValue
    rhs: IRValue


@_ir_inst
class ScalarUnaryOp(IRInst):
    dst: IRValue
    op: str
    operand: IRValue


@_ir_inst
class ScalarCmp(IRInst):
    dst: IRValue  # BOOL
    op: str
    lhs: IRValue
    rhs: IRValue


# --- CPython Object / Module / Class / Closure C-ABI Operations ---


@_ir_inst
class ImportModule(IRInst):
    dst: IRValue  # PYOBJ
    module_name: str
    level: int = 0
    from_list: Tuple[str, ...] = ()


@_ir_inst
class ImportStar(IRInst):
    """Copy public attributes (respecting __all__) from `mod_obj` into `target_ns` or current module."""

    mod_obj: IRValue  # PYOBJ
    target_ns: Optional[IRValue] = None  # PYOBJ dict/module, None => enclosing module


_INHERIT_UNWIND = "__inherit__"


@_ir_inst
class GetGlobal(IRInst):
    """Look up module global first, falling back to Python builtins."""

    dst: IRValue  # PYOBJ
    name: str


@_ir_inst
class GetModuleObj(IRInst):
    dst: IRValue  # PYOBJ (ref to enclosing IRFunction's PyModule object)


@_ir_inst
class GetAttr(IRInst):
    dst: IRValue  # PYOBJ
    obj: IRValue  # PYOBJ
    attr: str
    allow_submodule_fallback: bool = False


@_ir_inst
class SetAttr(IRInst):
    obj: IRValue  # PYOBJ
    attr: str
    value: IRValue  # PYOBJ


@_ir_inst
class DelAttr(IRInst):
    obj: IRValue  # PYOBJ
    attr: str


@_ir_inst
class GetItem(IRInst):
    dst: IRValue  # PYOBJ
    obj: IRValue  # PYOBJ
    key: IRValue  # PYOBJ


@_ir_inst
class SetItem(IRInst):
    obj: IRValue  # PYOBJ
    key: IRValue  # PYOBJ
    value: IRValue  # PYOBJ


@_ir_inst
class DelItem(IRInst):
    obj: IRValue  # PYOBJ
    key: IRValue  # PYOBJ


@_ir_inst
class MakeTuple(IRInst):
    dst: IRValue  # PYOBJ
    items: Tuple[IRValue, ...]


@_ir_inst
class MakeList(IRInst):
    dst: IRValue  # PYOBJ
    items: Tuple[IRValue, ...]


@_ir_inst
class MakeSet(IRInst):
    dst: IRValue  # PYOBJ
    items: Tuple[IRValue, ...]


@_ir_inst
class MakeDict(IRInst):
    dst: IRValue  # PYOBJ
    pairs: Tuple[Tuple[Optional[IRValue], IRValue], ...]  # key=None means **unpack


@_ir_inst
class MakeFuncRef(IRInst):
    """Create a Python callable (`PyCFunction`) wrapping a compiled FASM function."""

    dst: IRValue  # PYOBJ
    func_name: str
    cells: Tuple[IRValue, ...] = ()
    pos_defaults: Tuple[IRValue, ...] = ()
    kw_defaults: Tuple[Tuple[str, IRValue], ...] = ()


@_ir_inst
class GetClosureCell(IRInst):
    """Extract cell object `idx` from closure environment (`__pyfasm_env__`)."""

    dst: IRValue  # PYOBJ
    env: IRValue  # PYOBJ
    cell_index: int


@_ir_inst
class MakeInstanceMethod(IRInst):
    """Wrap a callable as a method descriptor (`PyInstanceMethod_New`)."""

    dst: IRValue  # PYOBJ
    func: IRValue  # PYOBJ


@_ir_inst
class BuildClass(IRInst):
    """Build a real Python class via metaclass/__prepare__/body_fn/bases/kwargs."""

    dst: IRValue  # PYOBJ
    name: str
    body_func: IRValue  # PYOBJ
    bases: Tuple[IRValue, ...] = ()
    kwargs: Tuple[Tuple[Optional[str], IRValue], ...] = ()


@_ir_inst
class MakeGenerator(IRInst):
    """Wrap a compiled step function and state dict into a Python generator or coroutine."""

    dst: IRValue  # PYOBJ
    step_func: IRValue  # PYOBJ
    state: IRValue  # PYOBJ
    is_coroutine: bool = False


@_ir_inst
class CallPy(IRInst):
    """General Python call supporting positional, *args, keyword, and **kwargs."""

    dst: IRValue  # PYOBJ
    callee: IRValue  # PYOBJ
    args: Tuple[IRValue, ...] = ()
    kwargs: Tuple[Tuple[str, IRValue], ...] = ()
    star_args: Tuple[Tuple[bool, IRValue], ...] = ()  # if non-empty overrides plain `args`
    kw_parts: Tuple[Tuple[Optional[str], IRValue], ...] = ()  # if non-empty overrides plain `kwargs`


@_ir_inst
class PyBinOp(IRInst):
    dst: IRValue  # PYOBJ
    op: str
    lhs: IRValue  # PYOBJ
    rhs: IRValue  # PYOBJ


@_ir_inst
class PyUnaryOp(IRInst):
    dst: IRValue  # PYOBJ
    op: str
    operand: IRValue  # PYOBJ


@_ir_inst
class PyCompare(IRInst):
    dst: IRValue  # BOOL
    op: str
    lhs: IRValue  # PYOBJ
    rhs: IRValue  # PYOBJ


@_ir_inst
class PyContains(IRInst):
    dst: IRValue  # BOOL
    item: IRValue  # PYOBJ
    container: IRValue  # PYOBJ
    negate: bool = False


@_ir_inst
class PyIs(IRInst):
    dst: IRValue  # BOOL
    lhs: IRValue  # PYOBJ
    rhs: IRValue  # PYOBJ
    negate: bool = False


@_ir_inst
class GetIter(IRInst):
    dst: IRValue  # PYOBJ
    iterable: IRValue  # PYOBJ


@_ir_inst
class CallNative(IRInst):
    dst: Optional[IRValue]
    func_name: str
    args: Tuple[IRValue, ...] = ()


# --- Exception Instructions ---


@_ir_inst
class FetchException(IRInst):
    """Fetch and normalize active Python exception into `(exc_type, exc_val, exc_tb)`."""

    exc_type: IRValue
    exc_val: IRValue
    exc_tb: IRValue


@_ir_inst
class RestoreException(IRInst):
    """Restore `(exc_type, exc_val, exc_tb)` into thread error state (steals refs)."""

    exc_type: IRValue
    exc_val: IRValue
    exc_tb: IRValue


@_ir_inst
class MatchException(IRInst):
    dst: IRValue  # BOOL
    exc_type: IRValue  # PYOBJ
    handler_type: IRValue  # PYOBJ


@_ir_inst
class ClearException(IRInst):
    pass


# --- Control Flow Terminators ---


@_ir_inst
class Jump(IRInst):
    target: str

    @property
    def is_terminator(self) -> bool:
        return True


@_ir_inst
class Branch(IRInst):
    cond: IRValue  # BOOL
    true_target: str
    false_target: str

    @property
    def is_terminator(self) -> bool:
        return True


@_ir_inst
class IterNext(IRInst):
    dst: IRValue  # PYOBJ
    iterator: IRValue  # PYOBJ
    body_target: str
    exit_target: str

    @property
    def is_terminator(self) -> bool:
        return True


@_ir_inst
class Raise(IRInst):
    """Set active Python exception (or use already restored exception if exc=None) and unwind."""

    exc: Optional[IRValue] = None
    cause: Optional[IRValue] = None

    @property
    def is_terminator(self) -> bool:
        return True


@_ir_inst
class Return(IRInst):
    value: Optional[IRValue] = None

    @property
    def is_terminator(self) -> bool:
        return True


# --- Containers ---


@dataclass(**_DC_SLOTS)
class BasicBlock:
    label: str
    instructions: List[IRInst] = field(default_factory=list)
    unwind_target: Optional[str] = None


@dataclass(**_DC_SLOTS)
class IRFunction:
    name: str
    py_name: str
    params: List[IRValue]
    return_type: IRType
    blocks: Dict[str, BasicBlock] = field(default_factory=dict)
    entry_label: str = "entry"
    slots: List[IRValue] = field(default_factory=list)
    export_to_python: bool = True
    module_name: str = "__main__"
    has_env_param: bool = False  # If True, params[0] is the closure cells tuple passed in self
    pos_only_count: int = 0
    kw_only_count: int = 0
    vararg_slot: Optional[IRValue] = None
    kwarg_slot: Optional[IRValue] = None
    doc: Optional[str] = None

    @property
    def user_params(self) -> List[IRValue]:
        return self.params[1:] if self.has_env_param else self.params

    def new_slot(self, name: str, ir_type: IRType) -> IRValue:
        ownership = Ownership.NEW_REF if ir_type == IRType.PYOBJ else Ownership.NONE
        val = IRValue(slot_id=len(self.slots), name=name, ir_type=ir_type, ownership=ownership)
        self.slots.append(val)
        return val

    def add_block(self, label: str, unwind_target: Optional[str] = None) -> BasicBlock:
        if label in self.blocks:
            raise ValueError(f"Duplicate basic block label {label!r} in {self.name}")
        blk = BasicBlock(label=label, unwind_target=unwind_target)
        self.blocks[label] = blk
        return blk


@dataclass
class IRModule:
    name: str
    functions: Dict[str, IRFunction] = field(default_factory=dict)
    init_func_name: str = "__init_module__"
    auto_call_main: bool = False
    is_package: bool = False
    imported_modules: Set[str] = field(default_factory=set)
    source_path: Optional[str] = None


@dataclass
class IRProgram:
    """Complete multi-module compiled IR program."""

    modules: Dict[str, IRModule] = field(default_factory=dict)
    entry_module: str = "__main__"
    all_functions: Dict[str, IRFunction] = field(default_factory=dict)


# --- Verification ---


_SCALAR_INT_OPS = {"+", "-", "*", "//", "%", "&", "|", "^", "<<", ">>"}
_SCALAR_FLOAT_OPS = {"+", "-", "*", "/"}
_CMP_OPS = {"==", "!=", "<", "<=", ">", ">="}
_PY_BIN_OPS = _SCALAR_INT_OPS | {"/", "**", "@"}


def verify_ir_module(module: IRModule, program: Optional[IRProgram] = None) -> None:
    """Validate CFG integrity, exception unwind edges, slot declarations, and Dual-ABI types."""
    if module.init_func_name not in module.functions:
        raise IRVerificationError(f"Missing module init function {module.init_func_name!r}")

    known_funcs = program.all_functions if program is not None else module.functions
    for fn in module.functions.values():
        if fn.entry_label not in fn.blocks:
            raise IRVerificationError(f"{fn.name}: missing entry block {fn.entry_label!r}")
        slot_by_id = {s.slot_id: s for s in fn.slots}

        def _check_val(val: IRValue, ctx: str, expect: Optional[IRType] = None) -> None:
            decl = slot_by_id.get(val.slot_id)
            if decl is None or decl != val:
                raise IRVerificationError(f"{fn.name} ({ctx}): undeclared or mismatched slot {val}")
            if expect is not None and val.ir_type != expect:
                raise IRVerificationError(
                    f"{fn.name} ({ctx}): expected {expect.value}, got {val.ir_type.value} for {val.name}"
                )

        if fn.vararg_slot is not None:
            _check_val(fn.vararg_slot, "signature", IRType.PYOBJ)
        if fn.kwarg_slot is not None:
            _check_val(fn.kwarg_slot, "signature", IRType.PYOBJ)

        for blk in fn.blocks.values():
            if blk.unwind_target is not None and blk.unwind_target not in fn.blocks:
                raise IRVerificationError(
                    f"{fn.name}:{blk.label}: invalid unwind_target {blk.unwind_target!r}"
                )
            if not blk.instructions:
                raise IRVerificationError(f"{fn.name}:{blk.label}: empty basic block")
            for idx, inst in enumerate(blk.instructions):
                is_last = idx == len(blk.instructions) - 1
                if inst.is_terminator and not is_last:
                    raise IRVerificationError(
                        f"{fn.name}:{blk.label}: terminator {type(inst).__name__} before block end"
                    )
                if not inst.is_terminator and is_last:
                    raise IRVerificationError(
                        f"{fn.name}:{blk.label}: block missing terminator (ends with {type(inst).__name__})"
                    )
                _verify_inst(fn, blk.label, inst, known_funcs, _check_val)


def verify_ir_program(program: IRProgram) -> None:
    if program.entry_module not in program.modules:
        raise IRVerificationError(f"Missing entry module {program.entry_module!r}")
    for mod in program.modules.values():
        verify_ir_module(mod, program=program)


def _verify_inst(
    fn: IRFunction,
    label: str,
    inst: IRInst,
    known_funcs: Dict[str, IRFunction],
    check_val,
) -> None:
    ctx = f"{label}:{type(inst).__name__}"
    if isinstance(inst, ConstInt):
        check_val(inst.dst, ctx, IRType.INT64)
    elif isinstance(inst, ConstFloat):
        check_val(inst.dst, ctx, IRType.FLOAT64)
    elif isinstance(inst, ConstBool):
        check_val(inst.dst, ctx, IRType.BOOL)
    elif isinstance(inst, (ConstStr, ConstBytes, ConstNone, GetModuleObj)):
        check_val(inst.dst, ctx, IRType.PYOBJ)
    elif isinstance(inst, CopyVal):
        check_val(inst.src, ctx)
        check_val(inst.dst, ctx, inst.src.ir_type)
    elif isinstance(inst, Box):
        check_val(inst.src, ctx)
        if not inst.src.ir_type.is_unboxed:
            raise IRVerificationError(f"{fn.name} ({ctx}): Box source must be unboxed, got {inst.src.ir_type}")
        check_val(inst.dst, ctx, IRType.PYOBJ)
    elif isinstance(inst, Unbox):
        check_val(inst.src, ctx, IRType.PYOBJ)
        check_val(inst.dst, ctx)
        if not inst.dst.ir_type.is_unboxed:
            raise IRVerificationError(f"{fn.name} ({ctx}): Unbox dst must be unboxed, got {inst.dst.ir_type}")
    elif isinstance(inst, IntToFloat):
        check_val(inst.src, ctx)
        if inst.src.ir_type not in (IRType.INT64, IRType.BOOL):
            raise IRVerificationError(f"{fn.name} ({ctx}): IntToFloat src must be INT64/BOOL, got {inst.src.ir_type}")
        check_val(inst.dst, ctx, IRType.FLOAT64)
    elif isinstance(inst, BoolToInt):
        check_val(inst.src, ctx, IRType.BOOL)
        check_val(inst.dst, ctx, IRType.INT64)
    elif isinstance(inst, ScalarBinOp):
        check_val(inst.lhs, ctx)
        check_val(inst.rhs, ctx, inst.lhs.ir_type)
        check_val(inst.dst, ctx, inst.lhs.ir_type)
        allowed = _SCALAR_FLOAT_OPS if inst.lhs.ir_type == IRType.FLOAT64 else _SCALAR_INT_OPS
        if inst.lhs.ir_type not in (IRType.INT64, IRType.FLOAT64) or inst.op not in allowed:
            raise IRVerificationError(f"{fn.name} ({ctx}): invalid scalar op {inst.op!r} for {inst.lhs.ir_type}")
    elif isinstance(inst, ScalarUnaryOp):
        check_val(inst.operand, ctx)
        check_val(inst.dst, ctx, inst.operand.ir_type)
    elif isinstance(inst, ScalarCmp):
        check_val(inst.lhs, ctx)
        check_val(inst.rhs, ctx, inst.lhs.ir_type)
        check_val(inst.dst, ctx, IRType.BOOL)
        if inst.op not in _CMP_OPS:
            raise IRVerificationError(f"{fn.name} ({ctx}): invalid comparison {inst.op!r}")
    elif isinstance(inst, (ImportModule, GetGlobal)):
        check_val(inst.dst, ctx, IRType.PYOBJ)
    elif isinstance(inst, ImportStar):
        check_val(inst.mod_obj, ctx, IRType.PYOBJ)
        if inst.target_ns is not None:
            check_val(inst.target_ns, ctx, IRType.PYOBJ)
    elif isinstance(inst, GetAttr):
        check_val(inst.obj, ctx, IRType.PYOBJ)
        check_val(inst.dst, ctx, IRType.PYOBJ)
    elif isinstance(inst, SetAttr):
        check_val(inst.obj, ctx, IRType.PYOBJ)
        check_val(inst.value, ctx, IRType.PYOBJ)
    elif isinstance(inst, DelAttr):
        check_val(inst.obj, ctx, IRType.PYOBJ)
    elif isinstance(inst, GetItem):
        check_val(inst.obj, ctx, IRType.PYOBJ)
        check_val(inst.key, ctx, IRType.PYOBJ)
        check_val(inst.dst, ctx, IRType.PYOBJ)
    elif isinstance(inst, SetItem):
        check_val(inst.obj, ctx, IRType.PYOBJ)
        check_val(inst.key, ctx, IRType.PYOBJ)
        check_val(inst.value, ctx, IRType.PYOBJ)
    elif isinstance(inst, DelItem):
        check_val(inst.obj, ctx, IRType.PYOBJ)
        check_val(inst.key, ctx, IRType.PYOBJ)
    elif isinstance(inst, (MakeTuple, MakeList, MakeSet)):
        check_val(inst.dst, ctx, IRType.PYOBJ)
        for it in inst.items:
            check_val(it, ctx, IRType.PYOBJ)
    elif isinstance(inst, MakeDict):
        check_val(inst.dst, ctx, IRType.PYOBJ)
        for k, v in inst.pairs:
            if k is not None:
                check_val(k, ctx, IRType.PYOBJ)
            check_val(v, ctx, IRType.PYOBJ)
    elif isinstance(inst, MakeFuncRef):
        check_val(inst.dst, ctx, IRType.PYOBJ)
        if inst.func_name not in known_funcs:
            raise IRVerificationError(f"{fn.name} ({ctx}): unknown native function {inst.func_name!r}")
        for c in inst.cells:
            check_val(c, ctx, IRType.PYOBJ)
        for d in inst.pos_defaults:
            check_val(d, ctx, IRType.PYOBJ)
        for _, kd in inst.kw_defaults:
            check_val(kd, ctx, IRType.PYOBJ)
    elif isinstance(inst, GetClosureCell):
        check_val(inst.dst, ctx, IRType.PYOBJ)
        check_val(inst.env, ctx, IRType.PYOBJ)
    elif isinstance(inst, MakeInstanceMethod):
        check_val(inst.dst, ctx, IRType.PYOBJ)
        check_val(inst.func, ctx, IRType.PYOBJ)
    elif isinstance(inst, BuildClass):
        check_val(inst.dst, ctx, IRType.PYOBJ)
        check_val(inst.body_func, ctx, IRType.PYOBJ)
        for b in inst.bases:
            check_val(b, ctx, IRType.PYOBJ)
        for _, v in inst.kwargs:
            check_val(v, ctx, IRType.PYOBJ)
    elif isinstance(inst, MakeGenerator):
        check_val(inst.dst, ctx, IRType.PYOBJ)
        check_val(inst.step_func, ctx, IRType.PYOBJ)
        check_val(inst.state, ctx, IRType.PYOBJ)
    elif isinstance(inst, CallPy):
        check_val(inst.dst, ctx, IRType.PYOBJ)
        check_val(inst.callee, ctx, IRType.PYOBJ)
        for a in inst.args:
            check_val(a, ctx, IRType.PYOBJ)
        for _, v in inst.kwargs:
            check_val(v, ctx, IRType.PYOBJ)
        for _, a in inst.star_args:
            check_val(a, ctx, IRType.PYOBJ)
        for _, v in inst.kw_parts:
            check_val(v, ctx, IRType.PYOBJ)
    elif isinstance(inst, PyBinOp):
        check_val(inst.lhs, ctx, IRType.PYOBJ)
        check_val(inst.rhs, ctx, IRType.PYOBJ)
        check_val(inst.dst, ctx, IRType.PYOBJ)
        if inst.op not in _PY_BIN_OPS:
            raise IRVerificationError(f"{fn.name} ({ctx}): unsupported PyBinOp {inst.op!r}")
    elif isinstance(inst, PyUnaryOp):
        check_val(inst.operand, ctx, IRType.PYOBJ)
        check_val(inst.dst, ctx, IRType.PYOBJ)
    elif isinstance(inst, PyCompare):
        check_val(inst.lhs, ctx, IRType.PYOBJ)
        check_val(inst.rhs, ctx, IRType.PYOBJ)
        check_val(inst.dst, ctx, IRType.BOOL)
    elif isinstance(inst, (PyContains,)):
        check_val(inst.item, ctx, IRType.PYOBJ)
        check_val(inst.container, ctx, IRType.PYOBJ)
        check_val(inst.dst, ctx, IRType.BOOL)
    elif isinstance(inst, PyIs):
        check_val(inst.lhs, ctx, IRType.PYOBJ)
        check_val(inst.rhs, ctx, IRType.PYOBJ)
        check_val(inst.dst, ctx, IRType.BOOL)
    elif isinstance(inst, GetIter):
        check_val(inst.iterable, ctx, IRType.PYOBJ)
        check_val(inst.dst, ctx, IRType.PYOBJ)
    elif isinstance(inst, FetchException):
        check_val(inst.exc_type, ctx, IRType.PYOBJ)
        check_val(inst.exc_val, ctx, IRType.PYOBJ)
        check_val(inst.exc_tb, ctx, IRType.PYOBJ)
    elif isinstance(inst, RestoreException):
        check_val(inst.exc_type, ctx, IRType.PYOBJ)
        check_val(inst.exc_val, ctx, IRType.PYOBJ)
        check_val(inst.exc_tb, ctx, IRType.PYOBJ)
    elif isinstance(inst, MatchException):
        check_val(inst.dst, ctx, IRType.BOOL)
        check_val(inst.exc_type, ctx, IRType.PYOBJ)
        check_val(inst.handler_type, ctx, IRType.PYOBJ)
    elif isinstance(inst, ClearException):
        pass
    elif isinstance(inst, CallNative):
        callee = known_funcs.get(inst.func_name)
        if callee is None:
            raise IRVerificationError(f"{fn.name} ({ctx}): unknown CallNative target {inst.func_name!r}")
        if len(inst.args) != len(callee.params):
            raise IRVerificationError(
                f"{fn.name} ({ctx}): {inst.func_name} expects {len(callee.params)} args, got {len(inst.args)}"
            )
        for a, p in zip(inst.args, callee.params):
            check_val(a, ctx, p.ir_type)
        if callee.return_type == IRType.VOID:
            if inst.dst is not None:
                raise IRVerificationError(f"{fn.name} ({ctx}): VOID CallNative must have dst=None")
        else:
            if inst.dst is None:
                raise IRVerificationError(f"{fn.name} ({ctx}): non-VOID CallNative missing dst")
            check_val(inst.dst, ctx, callee.return_type)
    elif isinstance(inst, Jump):
        if inst.target not in fn.blocks:
            raise IRVerificationError(f"{fn.name} ({ctx}): missing jump target {inst.target!r}")
    elif isinstance(inst, Branch):
        check_val(inst.cond, ctx, IRType.BOOL)
        for t in (inst.true_target, inst.false_target):
            if t not in fn.blocks:
                raise IRVerificationError(f"{fn.name} ({ctx}): missing branch target {t!r}")
    elif isinstance(inst, IterNext):
        check_val(inst.iterator, ctx, IRType.PYOBJ)
        check_val(inst.dst, ctx, IRType.PYOBJ)
        for t in (inst.body_target, inst.exit_target):
            if t not in fn.blocks:
                raise IRVerificationError(f"{fn.name} ({ctx}): missing IterNext target {t!r}")
    elif isinstance(inst, Raise):
        if inst.exc is not None:
            check_val(inst.exc, ctx, IRType.PYOBJ)
        if inst.cause is not None:
            check_val(inst.cause, ctx, IRType.PYOBJ)
    elif isinstance(inst, Return):
        if fn.return_type == IRType.VOID:
            if inst.value is not None:
                raise IRVerificationError(f"{fn.name} ({ctx}): VOID return must have value=None")
        else:
            if inst.value is None:
                raise IRVerificationError(f"{fn.name} ({ctx}): missing return value of type {fn.return_type}")
            check_val(inst.value, ctx, fn.return_type)


# --- AST -> Dual-ABI IR Lowering ---


_AST_BINOP_MAP = {
    ast.Add: "+",
    ast.Sub: "-",
    ast.Mult: "*",
    ast.Div: "/",
    ast.FloorDiv: "//",
    ast.Mod: "%",
    ast.Pow: "**",
    ast.BitAnd: "&",
    ast.BitOr: "|",
    ast.BitXor: "^",
    ast.LShift: "<<",
    ast.RShift: ">>",
    ast.MatMult: "@",
}

_AST_CMP_MAP = {
    ast.Eq: "==",
    ast.NotEq: "!=",
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
}

_AST_UNARY_MAP = {
    ast.USub: "-",
    ast.UAdd: "+",
    ast.Invert: "~",
    ast.Not: "not",
}


def _safe_ident(text: str) -> str:
    return "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in text)


def _annotation_to_ir_type(ann: Optional[ast.AST]) -> Optional[IRType]:
    if isinstance(ann, ast.Name):
        return {
            "int": IRType.INT64,
            "float": IRType.FLOAT64,
            "bool": IRType.BOOL,
            "None": IRType.VOID,
        }.get(ann.id, IRType.PYOBJ)
    if isinstance(ann, ast.Constant) and ann.value is None:
        return IRType.VOID
    return None


@dataclass
class _FinallyFrame:
    entry_label: str
    reason_slot: IRValue  # INT64: 0=normal, 1=exc, 2=return, 3=break, 4=continue
    ret_slot: Optional[IRValue]  # holds return val when reason==2
    loop_depth_at_entry: int
    state_prefix: Optional[str] = None
    fin_t_slot: Optional[IRValue] = None
    fin_v_slot: Optional[IRValue] = None
    fin_tb_slot: Optional[IRValue] = None


class _ScopeAnalysis:
    """Lexical variable classification for one Python scope (module, class, function, lambda)."""

    def __init__(self) -> None:
        self.locals: Set[str] = set()
        self.globals: Set[str] = set()
        self.nonlocals: Set[str] = set()
        self.free_vars: List[str] = []  # ordered names captured from enclosing scopes
        self.cell_vars: Set[str] = set()  # local/param names captured by nested scopes
        self.referenced_names: Set[str] = set()


def _analyze_scope_bindings(
    stmts: Sequence[ast.AST],
    param_names: Sequence[str] = (),
    is_module: bool = False,
    is_class: bool = False,
) -> Dict[int, _ScopeAnalysis]:
    """Compute exact lexical bindings (locals, globals, nonlocals, cell/free vars) via AST walk."""
    scopes: Dict[int, _ScopeAnalysis] = {}

    def _collect_locals_and_refs(
        nodes: Sequence[ast.AST],
        params: Sequence[str],
        scope: _ScopeAnalysis,
        nested_children: List[Tuple[ast.AST, Sequence[str], bool]],
    ) -> None:
        scope.locals.update(params)
        stack = list(nodes)
        while stack:
            n = stack.pop()
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope.locals.add(n.name)
                pnames = (
                    [a.arg for a in n.args.posonlyargs]
                    + [a.arg for a in n.args.args]
                    + ([n.args.vararg.arg] if n.args.vararg else [])
                    + [a.arg for a in n.args.kwonlyargs]
                    + ([n.args.kwarg.arg] if n.args.kwarg else [])
                )
                # Default expressions and decorators execute in the enclosing scope
                for d in n.decorator_list:
                    stack.append(d)
                for d in n.args.defaults:
                    stack.append(d)
                for d in n.args.kw_defaults:
                    if d is not None:
                        stack.append(d)
                nested_children.append((n, pnames, False))
                continue
            if isinstance(n, ast.Lambda):
                pnames = (
                    [a.arg for a in n.args.posonlyargs]
                    + [a.arg for a in n.args.args]
                    + ([n.args.vararg.arg] if n.args.vararg else [])
                    + [a.arg for a in n.args.kwonlyargs]
                    + ([n.args.kwarg.arg] if n.args.kwarg else [])
                )
                for d in n.args.defaults:
                    stack.append(d)
                for d in n.args.kw_defaults:
                    if d is not None:
                        stack.append(d)
                nested_children.append((n, pnames, False))
                continue
            if isinstance(n, ast.ClassDef):
                scope.locals.add(n.name)
                for d in n.decorator_list:
                    stack.append(d)
                for b in n.bases:
                    stack.append(b)
                for kw in n.keywords:
                    stack.append(kw.value)
                nested_children.append((n, [], True))
                continue
            if isinstance(n, ast.Global):
                scope.globals.update(n.names)
                continue
            if isinstance(n, ast.Nonlocal):
                scope.nonlocals.update(n.names)
                continue
            if isinstance(n, ast.Name):
                if isinstance(n.ctx, ast.Store):
                    scope.locals.add(n.id)
                elif isinstance(n.ctx, ast.Del):
                    scope.locals.add(n.id)
                elif isinstance(n.ctx, ast.Load):
                    scope.referenced_names.add(n.id)
            elif isinstance(n, ast.ExceptHandler) and n.name:
                scope.locals.add(n.name)
            elif _AST_MATCH_AS is not None and isinstance(n, _AST_MATCH_AS) and n.name:
                scope.locals.add(n.name)
            elif _AST_MATCH_STAR is not None and isinstance(n, _AST_MATCH_STAR) and n.name:
                scope.locals.add(n.name)
            elif _AST_MATCH_MAPPING is not None and isinstance(n, _AST_MATCH_MAPPING) and n.rest:
                scope.locals.add(n.rest)
            elif _AST_TYPE_ALIAS is not None and isinstance(n, _AST_TYPE_ALIAS):
                scope.locals.add(n.name.id)
                stack.append(n.value)
                continue
            elif isinstance(n, ast.Import):
                for alias in n.names:
                    scope.locals.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(n, ast.ImportFrom):
                for alias in n.names:
                    scope.locals.add(alias.asname or alias.name)
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "super" and not n.args:
                scope.referenced_names.add("__class__")
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("type",) and is_class:
                pass
            stack.extend(ast.iter_child_nodes(n))

    def _visit(
        key_id: int,
        nodes: Sequence[ast.AST],
        params: Sequence[str],
        enclosing_fn_scopes: List[_ScopeAnalysis],
        mod_level: bool,
        cls_level: bool,
    ) -> _ScopeAnalysis:
        sc = _ScopeAnalysis()
        scopes[key_id] = sc
        if cls_level:
            # Class bodies create __class__ cell when super() or nested methods use it
            sc.locals.add("__class__")
        nested: List[Tuple[ast.AST, Sequence[str], bool]] = []
        _collect_locals_and_refs(nodes, params, sc, nested)
        sc.locals -= sc.globals
        sc.locals -= sc.nonlocals

        # Free vars needed by this scope directly (excluding module globals / builtins)
        needed: Set[str] = set()
        if not mod_level:
            for name in sc.referenced_names | sc.nonlocals:
                if name in sc.globals or name in sc.locals:
                    continue
                for enc in reversed(enclosing_fn_scopes):
                    if name in enc.locals:
                        needed.add(name)
                        enc.cell_vars.add(name)
                        break

        cls_cell_bridge: Optional[_ScopeAnalysis] = None
        if cls_level:
            cls_cell_bridge = _ScopeAnalysis()
            cls_cell_bridge.locals.add("__class__")
            child_chain = [*enclosing_fn_scopes, cls_cell_bridge]
        elif mod_level:
            child_chain = enclosing_fn_scopes
        else:
            child_chain = [*enclosing_fn_scopes, sc]
        for child_node, child_params, child_is_cls in nested:
            if isinstance(child_node, ast.Lambda):
                child_body: Sequence[ast.AST] = [child_node.body]
            elif isinstance(child_node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                child_body = child_node.body
            else:
                child_body = ()
            child_sc = _visit(
                id(child_node),
                child_body,
                child_params,
                child_chain,
                False,
                child_is_cls,
            )
            # Propagate free vars needed by children up through enclosing function scopes
            for fv in child_sc.free_vars:
                if fv == "__class__" and cls_level:
                    sc.cell_vars.add("__class__")
                    continue
                if fv in sc.globals or fv in sc.locals or mod_level:
                    if mod_level and fv in sc.locals and not cls_level:
                        pass
                    elif fv in sc.locals:
                        sc.cell_vars.add(fv)
                elif any(fv in enc.locals for enc in enclosing_fn_scopes):
                    needed.add(fv)

        # Preserve deterministic ordering for free_vars tuple indexing
        sc.free_vars = sorted(needed)
        if cls_cell_bridge is not None:
            sc.cell_vars.update(cls_cell_bridge.cell_vars)
        return sc

    root_key = 0
    _visit(root_key, stmts, param_names, [], is_module, is_class)
    return scopes


def _scope_contains_yield(nodes: Sequence[ast.AST]) -> bool:
    """Return True if `nodes` yield at this function scope (excluding inner defs/lambdas/classes)."""
    stack: List[ast.AST] = list(reversed(nodes))
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.Yield, ast.YieldFrom)):
            return True
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        children = list(ast.iter_child_nodes(n))
        if children:
            stack.extend(reversed(children))
    return False


def _module_uses_async_generator(tree: ast.Module) -> bool:
    """Return True if any async function in `tree` is a PEP 525 async generator."""
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and _scope_contains_yield(node.body):
            return True
    return False


_ASYNC_GEN_SHIM_SRC = """
class __pyfasm_AsyncGen__:
    def __init__(self, gen, state):
        self._gen = gen
        self._state = state
        self._closed = False
    def __aiter__(self):
        return self
    def __anext__(self):
        return self.asend(None)
    async def asend(self, value=None):
        if self._closed:
            raise StopAsyncIteration
        try:
            res = self._gen.send(value)
        except StopIteration:
            self._closed = True
            raise StopAsyncIteration from None
        while not self._state.get("__ag_kind__", 1):
            try:
                awaited = await res
            except BaseException as exc:
                try:
                    res = self._gen.throw(type(exc), exc, exc.__traceback__)
                except StopIteration:
                    self._closed = True
                    raise StopAsyncIteration from None
            else:
                try:
                    res = self._gen.send(awaited)
                except StopIteration:
                    self._closed = True
                    raise StopAsyncIteration from None
        return res
    async def athrow(self, typ, val=None, tb=None):
        if self._closed:
            raise StopAsyncIteration
        try:
            res = self._gen.throw(typ, val, tb)
        except StopIteration:
            self._closed = True
            raise StopAsyncIteration from None
        while not self._state.get("__ag_kind__", 1):
            try:
                awaited = await res
            except BaseException as exc:
                try:
                    res = self._gen.throw(type(exc), exc, exc.__traceback__)
                except StopIteration:
                    self._closed = True
                    raise StopAsyncIteration from None
            else:
                try:
                    res = self._gen.send(awaited)
                except StopIteration:
                    self._closed = True
                    raise StopAsyncIteration from None
        return res
    async def aclose(self):
        if self._closed:
            return
        try:
            await self.athrow(GeneratorExit)
        except (StopAsyncIteration, GeneratorExit):
            self._closed = True
            return
        self._closed = True
try:
    from collections.abc import AsyncGenerator as _pyfasm_AG_ABC
    _pyfasm_AG_ABC.register(__pyfasm_AsyncGen__)
except Exception:
    pass
"""


class _FuncLowering:
    """Lowers one function, class body, or module init into verified CFG basic blocks."""

    def __init__(
        self,
        lowerer: "ASTToIRLowerer",
        fn: IRFunction,
        scope_info: _ScopeAnalysis,
        is_module_init: bool = False,
        class_ns_slot: Optional[IRValue] = None,
        is_expression_fn: bool = False,
        gen_state_slot: Optional[IRValue] = None,
        is_coroutine: bool = False,
        is_async_gen: bool = False,
    ) -> None:
        self.lowerer = lowerer
        self.fn = fn
        self.scope_info = scope_info
        self.is_module_init = is_module_init
        self.class_ns_slot = class_ns_slot
        self.is_expression_fn = is_expression_fn
        self.gen_state_slot = gen_state_slot
        self.is_coroutine = is_coroutine
        self.is_async_gen = is_async_gen
        self.gen_resume_points: List[Tuple[int, str]] = []
        self._gen_uid = 0
        self.vars: Dict[str, IRValue] = {
            p.name: p
            for p in fn.user_params
            if p.name not in scope_info.cell_vars and gen_state_slot is None
        }
        self.cell_slots: Dict[str, IRValue] = {}
        self.free_cell_slots: Dict[str, IRValue] = {}
        self._tmp_counter = 0
        self._blk_counter = 0
        self.cur_block: BasicBlock = fn.add_block(fn.entry_label)
        self.loop_stack: List[Tuple[str, str, int]] = []  # (continue_lbl, break_lbl, fin_depth)
        self.unwind_stack: List[Optional[str]] = [None]
        self.finally_stack: List[_FinallyFrame] = []
        self.active_exc_stack: List[Tuple[IRValue, IRValue, IRValue]] = []
        self._type_param_stack: List[Dict[str, IRValue]] = []
        self.var_kinds: Dict[str, IRType] = {
            p.name: (IRType.PYOBJ if gen_state_slot is not None else p.ir_type) for p in fn.user_params
        }

        # Unpack closure environment cells in entry block
        env_idx_offset = 1 if (gen_state_slot is not None and fn.has_env_param) else 0
        if fn.has_env_param and scope_info.free_vars:
            env_slot = fn.params[0]
            for idx, fv_name in enumerate(scope_info.free_vars):
                cell = self.fn.new_slot(f"_free_{fv_name}", IRType.PYOBJ)
                self._emit(GetClosureCell(dst=cell, env=env_slot, cell_index=idx + env_idx_offset))
                self.free_cell_slots[fv_name] = cell

        if gen_state_slot is None:
            # Promote captured local params/locals into mutable 1-elem list cells
            for cell_name in sorted(scope_info.cell_vars):
                if cell_name == "__class__" and class_ns_slot is not None:
                    continue
                cell = self.fn.new_slot(f"_cell_{cell_name}", IRType.PYOBJ)
                init_item: IRValue
                param_match = next((p for p in fn.user_params if p.name == cell_name), None)
                if param_match is not None:
                    init_item = self._to_pyobj(param_match, SourceSpan(lowerer.source_path))
                else:
                    init_item = self._new_tmp(IRType.PYOBJ, "cellunset")
                    self._emit(ConstNone(dst=init_item))
                self._emit(MakeList(dst=cell, items=(init_item,)))
                self.cell_slots[cell_name] = cell

        if gen_state_slot is None:
            if fn.vararg_slot is not None:
                if fn.vararg_slot.name in scope_info.cell_vars:
                    cell = self.cell_slots[fn.vararg_slot.name]
                    z = self._new_int(0, SourceSpan(lowerer.source_path))
                    self._emit(SetItem(obj=cell, key=self._box(z), value=fn.vararg_slot))
                else:
                    self.vars[fn.vararg_slot.name] = fn.vararg_slot
            if fn.kwarg_slot is not None:
                if fn.kwarg_slot.name in scope_info.cell_vars:
                    cell = self.cell_slots[fn.kwarg_slot.name]
                    z = self._new_int(0, SourceSpan(lowerer.source_path))
                    self._emit(SetItem(obj=cell, key=self._box(z), value=fn.kwarg_slot))
                else:
                    self.vars[fn.kwarg_slot.name] = fn.kwarg_slot
        else:
            for cell_name in sorted(scope_info.cell_vars):
                k = self._new_tmp(IRType.PYOBJ, f"gck_{cell_name}")
                self._emit(ConstStr(dst=k, value=f"__cell_{cell_name}"))
                cell = self.fn.new_slot(f"_cell_{cell_name}", IRType.PYOBJ)
                self._emit(GetItem(dst=cell, obj=gen_state_slot, key=k))
                self.cell_slots[cell_name] = cell

    def _span(self, node: ast.AST) -> SourceSpan:
        return SourceSpan(
            file_path=self.lowerer.source_path,
            lineno=getattr(node, "lineno", 0) or 0,
            col_offset=getattr(node, "col_offset", 0) or 0,
        )

    def _cur_unwind(self) -> Optional[str]:
        return self.unwind_stack[-1]

    def _new_tmp(self, ir_type: IRType, hint: str = "t") -> IRValue:
        self._tmp_counter += 1
        return self.fn.new_slot(f"_{hint}_{self._tmp_counter}", ir_type)

    def _new_int(self, val: int, sp: SourceSpan) -> IRValue:
        v = self._new_tmp(IRType.INT64, "c")
        self._emit(ConstInt(dst=v, value=val, span=sp))
        return v

    def _box(self, val: IRValue, sp: Optional[SourceSpan] = None) -> IRValue:
        if val.ir_type == IRType.PYOBJ:
            return val
        dst = self._new_tmp(IRType.PYOBJ, "box")
        self._emit(Box(dst=dst, src=val, span=sp))
        return dst

    def _new_label(self, prefix: str = "bb") -> str:
        self._blk_counter += 1
        return f"{prefix}_{self._blk_counter}"

    def _new_block(self, prefix: str = "bb", unwind_target: Optional[str] = _INHERIT_UNWIND) -> BasicBlock:
        lbl = self._new_label(prefix)
        uw = self._cur_unwind() if unwind_target in (_INHERIT_UNWIND, "__cur__") else unwind_target
        return self.fn.add_block(lbl, unwind_target=uw)

    def _add_block_exact(self, label: str, unwind_target: Optional[str] = None) -> BasicBlock:
        return self.fn.add_block(label, unwind_target=unwind_target)

    def _emit(self, inst: IRInst) -> None:
        if self.cur_block.instructions and self.cur_block.instructions[-1].is_terminator:
            return
        self.cur_block.instructions.append(inst)

    def _terminated(self) -> bool:
        return bool(self.cur_block.instructions and self.cur_block.instructions[-1].is_terminator)

    def _switch_block(self, blk: BasicBlock) -> None:
        self.cur_block = blk

    def _get_or_alloc_var(self, name: str, default_type: IRType) -> IRValue:
        if name not in self.vars:
            kind = self.var_kinds.get(name, default_type)
            self.vars[name] = self.fn.new_slot(name, kind)
        return self.vars[name]

    def _coerce(self, val: IRValue, target: IRType, span: SourceSpan) -> IRValue:
        if val.ir_type == target:
            return val
        if target == IRType.FLOAT64 and val.ir_type in (IRType.INT64, IRType.BOOL):
            dst = self._new_tmp(IRType.FLOAT64, "itof")
            self._emit(IntToFloat(dst=dst, src=val, span=span))
            return dst
        if target == IRType.INT64 and val.ir_type == IRType.BOOL:
            dst = self._new_tmp(IRType.INT64, "btoi")
            self._emit(BoolToInt(dst=dst, src=val, span=span))
            return dst
        if val.ir_type == IRType.PYOBJ and target.is_unboxed:
            dst = self._new_tmp(target, "unbox")
            self._emit(Unbox(dst=dst, src=val, span=span))
            return dst
        if target == IRType.BOOL:
            return self._to_bool(val, span)
        if target == IRType.PYOBJ:
            dst = self._new_tmp(IRType.PYOBJ, "box")
            self._emit(Box(dst=dst, src=val, span=span))
            return dst
        boxed = self._coerce(val, IRType.PYOBJ, span)
        return self._coerce(boxed, target, span)

    def _to_pyobj(self, val: IRValue, span: SourceSpan) -> IRValue:
        return self._coerce(val, IRType.PYOBJ, span)

    def _to_bool(self, val: IRValue, span: SourceSpan) -> IRValue:
        if val.ir_type == IRType.BOOL:
            return val
        if val.ir_type == IRType.INT64:
            zero = self._new_tmp(IRType.INT64, "zero")
            self._emit(ConstInt(dst=zero, value=0, span=span))
            res = self._new_tmp(IRType.BOOL, "nz")
            self._emit(ScalarCmp(dst=res, op="!=", lhs=val, rhs=zero, span=span))
            return res
        if val.ir_type == IRType.FLOAT64:
            zero = self._new_tmp(IRType.FLOAT64, "fzero")
            self._emit(ConstFloat(dst=zero, value=0.0, span=span))
            res = self._new_tmp(IRType.BOOL, "fnz")
            self._emit(ScalarCmp(dst=res, op="!=", lhs=val, rhs=zero, span=span))
            return res
        dst = self._new_tmp(IRType.BOOL, "unbox")
        self._emit(Unbox(dst=dst, src=val, span=span))
        return dst

    def predeclare_var_kinds(self, stmts: Sequence[ast.stmt]) -> None:
        """Keep pure numeric locals/loop vars unboxed when safe; promote dynamic/try/cell vars to PYOBJ."""
        observed: Dict[str, Optional[IRType]] = dict(self.var_kinds)
        for name in self.scope_info.cell_vars | self.scope_info.globals | self.scope_info.nonlocals:
            observed[name] = IRType.PYOBJ
            self.var_kinds[name] = IRType.PYOBJ
        if self.class_ns_slot is not None:
            return

        def record(name: str, kind: IRType) -> bool:
            if name in self.scope_info.globals or name in self.scope_info.nonlocals or name in self.scope_info.cell_vars:
                kind = IRType.PYOBJ
            prev = observed.get(name)
            if prev is None:
                observed[name] = kind
                self.var_kinds[name] = kind
                return True
            if prev != kind and prev != IRType.PYOBJ:
                observed[name] = IRType.PYOBJ
                self.var_kinds[name] = IRType.PYOBJ
                return True
            return False

        def _walk_scope(body: Sequence[ast.stmt]):
            stack: List[ast.AST] = list(reversed(body))
            while stack:
                node = stack.pop()
                yield node
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    continue
                children = list(ast.iter_child_nodes(node))
                if children:
                    stack.extend(reversed(children))

        nodes = list(_walk_scope(stmts))
        for _ in range(4):
            changed = False
            for node in nodes:
                if isinstance(node, ast.Assign):
                    val_kind = self._guess_expr_kind(node.value)
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            changed |= record(tgt.id, val_kind)
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    ann_kind = _annotation_to_ir_type(node.annotation) or IRType.PYOBJ
                    if node.value is not None:
                        vk = self._guess_expr_kind(node.value)
                        changed |= record(node.target.id, ann_kind if ann_kind == vk else IRType.PYOBJ)
                    else:
                        changed |= record(node.target.id, ann_kind)
                elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
                    vk = self._guess_expr_kind(node.value)
                    cur = observed.get(node.target.id)
                    if isinstance(node.op, ast.Div) and (cur is None or cur.is_unboxed) and vk.is_unboxed:
                        changed |= record(node.target.id, IRType.FLOAT64)
                    elif cur == IRType.FLOAT64 and vk in (IRType.INT64, IRType.FLOAT64, IRType.BOOL) and not isinstance(node.op, ast.Pow):
                        changed |= record(node.target.id, IRType.FLOAT64)
                    elif cur == IRType.INT64 and vk in (IRType.INT64, IRType.BOOL) and not isinstance(node.op, ast.Pow):
                        changed |= record(node.target.id, IRType.INT64)
                    elif cur in (IRType.INT64, IRType.FLOAT64) and cur == vk:
                        changed |= record(node.target.id, cur)
                    elif cur is not None:
                        changed |= record(node.target.id, IRType.PYOBJ)
                elif isinstance(node, ast.For) and isinstance(node.target, ast.Name):
                    if self._is_unboxed_range(node.iter):
                        changed |= record(node.target.id, IRType.INT64)
                    else:
                        changed |= record(node.target.id, IRType.PYOBJ)
                elif isinstance(node, ast.ExceptHandler) and node.name:
                    changed |= record(node.name, IRType.PYOBJ)
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    pass
                elif isinstance(node, ast.Delete):
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            changed |= record(t.id, IRType.PYOBJ)
            if not changed:
                break

    def _is_unboxed_range(self, expr: ast.AST) -> bool:
        return (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "range"
            and not expr.keywords
            and 1 <= len(expr.args) <= 3
            and all(self._guess_expr_kind(a) == IRType.INT64 for a in expr.args)
        )

    def _guess_expr_kind(self, expr: Optional[ast.AST]) -> IRType:
        if expr is None:
            return IRType.PYOBJ
        if isinstance(expr, ast.Constant):
            if isinstance(expr.value, bool):
                return IRType.BOOL
            if isinstance(expr.value, int):
                return IRType.INT64 if (_INT64_MIN <= expr.value <= _INT64_MAX) else IRType.PYOBJ
            if isinstance(expr.value, float):
                return IRType.FLOAT64
            return IRType.PYOBJ
        if isinstance(expr, ast.Name):
            if expr.id in self.scope_info.globals or expr.id in self.scope_info.nonlocals or expr.id in self.scope_info.cell_vars:
                return IRType.PYOBJ
            return self.var_kinds.get(expr.id, IRType.PYOBJ)
        if isinstance(expr, ast.UnaryOp):
            if (
                isinstance(expr.op, ast.USub)
                and isinstance(expr.operand, ast.Constant)
                and isinstance(expr.operand.value, int)
                and not isinstance(expr.operand.value, bool)
                and _INT64_MIN <= -expr.operand.value <= _INT64_MAX
            ):
                return IRType.INT64
            if isinstance(expr.op, ast.Not):
                return IRType.BOOL
            inner = self._guess_expr_kind(expr.operand)
            if inner == IRType.BOOL and isinstance(expr.op, (ast.UAdd, ast.USub, ast.Invert)):
                return IRType.INT64
            return inner if inner in (IRType.INT64, IRType.FLOAT64) else IRType.PYOBJ
        if isinstance(expr, ast.BinOp):
            lk = self._guess_expr_kind(expr.left)
            rk = self._guess_expr_kind(expr.right)
            if lk.is_unboxed and rk.is_unboxed:
                if isinstance(expr.op, ast.Div):
                    return IRType.FLOAT64
                if not isinstance(expr.op, ast.Pow):
                    if (lk == IRType.FLOAT64 or rk == IRType.FLOAT64) and isinstance(
                        expr.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)
                    ):
                        return IRType.FLOAT64
                    if lk in (IRType.INT64, IRType.BOOL) and rk in (IRType.INT64, IRType.BOOL):
                        return IRType.INT64
            return IRType.PYOBJ
        if isinstance(expr, ast.Compare):
            return IRType.BOOL
        if isinstance(expr, ast.IfExp):
            bk = self._guess_expr_kind(expr.body)
            ok = self._guess_expr_kind(expr.orelse)
            if bk == ok and bk.is_unboxed:
                return bk
            if bk in (IRType.INT64, IRType.FLOAT64) and ok in (IRType.INT64, IRType.FLOAT64):
                return IRType.FLOAT64
            return IRType.PYOBJ
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
            fn_name = expr.func.id
            if (
                fn_name not in self.scope_info.locals
                and fn_name not in self.scope_info.globals
                and fn_name not in self.scope_info.nonlocals
                and not expr.keywords
            ):
                if fn_name == "len" and len(expr.args) == 1:
                    return IRType.INT64
                if fn_name == "bool" and len(expr.args) <= 1:
                    return IRType.BOOL
                if fn_name == "float" and len(expr.args) == 1 and self._guess_expr_kind(expr.args[0]).is_unboxed:
                    return IRType.FLOAT64
                if fn_name == "int" and len(expr.args) == 1 and self._guess_expr_kind(expr.args[0]) in (IRType.INT64, IRType.BOOL):
                    return IRType.INT64
                if fn_name == "abs" and len(expr.args) == 1:
                    ak = self._guess_expr_kind(expr.args[0])
                    return IRType.INT64 if ak == IRType.BOOL else (ak if ak in (IRType.INT64, IRType.FLOAT64) else IRType.PYOBJ)
                if fn_name in ("min", "max") and len(expr.args) == 2:
                    a0k = self._guess_expr_kind(expr.args[0])
                    a1k = self._guess_expr_kind(expr.args[1])
                    if a0k == a1k and a0k in (IRType.INT64, IRType.FLOAT64):
                        return a0k
            fn_sig = self.lowerer.top_func_signatures.get(fn_name)
            if fn_sig is not None and not expr.keywords and fn_sig[1] != IRType.VOID:
                return fn_sig[1]
        return IRType.PYOBJ

    def lower_body(self, stmts: Sequence[ast.stmt]) -> None:
        for stmt in stmts:
            if self._terminated():
                break
            self.lower_stmt(stmt)

    def finish(self, default_ret_span: SourceSpan) -> None:
        if not self._terminated():
            if self.fn.return_type == IRType.VOID:
                self._emit(Return(value=None, span=default_ret_span))
            elif self.fn.return_type == IRType.INT64:
                z = self._new_tmp(IRType.INT64, "retz")
                self._emit(ConstInt(dst=z, value=0, span=default_ret_span))
                self._emit(Return(value=z, span=default_ret_span))
            elif self.fn.return_type == IRType.FLOAT64:
                z = self._new_tmp(IRType.FLOAT64, "retfz")
                self._emit(ConstFloat(dst=z, value=0.0, span=default_ret_span))
                self._emit(Return(value=z, span=default_ret_span))
            elif self.fn.return_type == IRType.BOOL:
                z = self._new_tmp(IRType.BOOL, "retbz")
                self._emit(ConstBool(dst=z, value=False, span=default_ret_span))
                self._emit(Return(value=z, span=default_ret_span))
            else:
                n = self._new_tmp(IRType.PYOBJ, "retnone")
                self._emit(ConstNone(dst=n, span=default_ret_span))
                self._emit(Return(value=n, span=default_ret_span))

    def _assign_name(self, name: str, val: IRValue, span: SourceSpan) -> None:
        # Inside a class body (`class Foo:`), stores bind into `ns_dict[name]`
        if self.class_ns_slot is not None and name not in self.scope_info.globals and name not in self.scope_info.nonlocals:
            k = self._new_tmp(IRType.PYOBJ, f"clsk_{name}")
            self._emit(ConstStr(dst=k, value=name, span=span))
            self._emit(SetItem(obj=self.class_ns_slot, key=k, value=self._to_pyobj(val, span), span=span))
            return

        if name in self.free_cell_slots:
            idx_py = self._box(self._new_int(0, span), span)
            self._emit(SetItem(obj=self.free_cell_slots[name], key=idx_py, value=self._to_pyobj(val, span), span=span))
            return

        if name in self.cell_slots:
            idx_py = self._box(self._new_int(0, span), span)
            self._emit(SetItem(obj=self.cell_slots[name], key=idx_py, value=self._to_pyobj(val, span), span=span))
            if self.is_module_init:
                mod_obj = self._new_tmp(IRType.PYOBJ, "mod")
                self._emit(GetModuleObj(dst=mod_obj, span=span))
                self._emit(SetAttr(obj=mod_obj, attr=name, value=self._to_pyobj(val, span), span=span))
            return

        if self.is_module_init or name in self.scope_info.globals:
            py_val = self._to_pyobj(val, span)
            if self.is_module_init:
                slot = self._get_or_alloc_var(name, val.ir_type)
                coerced = self._coerce(val, slot.ir_type, span)
                self._emit(CopyVal(dst=slot, src=coerced, span=span))
                py_val = self._to_pyobj(coerced, span)
            mod_obj = self._new_tmp(IRType.PYOBJ, "mod")
            self._emit(GetModuleObj(dst=mod_obj, span=span))
            self._emit(SetAttr(obj=mod_obj, attr=name, value=py_val, span=span))
            return

        if self.gen_state_slot is not None:
            k = self._new_tmp(IRType.PYOBJ, f"gvk_{name}")
            self._emit(ConstStr(dst=k, value=f"__v_{name}", span=span))
            self._emit(SetItem(obj=self.gen_state_slot, key=k, value=self._to_pyobj(val, span), span=span))
            return

        slot = self._get_or_alloc_var(name, val.ir_type)
        coerced = self._coerce(val, slot.ir_type, span)
        self._emit(CopyVal(dst=slot, src=coerced, span=span))

    def _assign_target(self, target: ast.AST, val: IRValue, span: SourceSpan) -> None:
        if isinstance(target, ast.Name):
            self._assign_name(target.id, val, span)
        elif isinstance(target, ast.Attribute):
            recv = self._to_pyobj(self.lower_expr(target.value), span)
            self._emit(SetAttr(obj=recv, attr=target.attr, value=self._to_pyobj(val, span), span=span))
        elif isinstance(target, ast.Subscript):
            recv = self._to_pyobj(self.lower_expr(target.value), span)
            key = self._to_pyobj(self.lower_expr(_unwrap_slice(target.slice)), span)
            self._emit(SetItem(obj=recv, key=key, value=self._to_pyobj(val, span), span=span))
        elif isinstance(target, (ast.Tuple, ast.List)):
            py_seq = self._to_pyobj(val, span)
            # Support single starred unpacking target: a, *b, c = seq
            has_starred = any(isinstance(e, ast.Starred) for e in target.elts)
            if has_starred:
                lst_bi = self._new_tmp(IRType.PYOBJ, "unp_list")
                self._emit(GetGlobal(dst=lst_bi, name="list", span=span))
                seq_list = self._new_tmp(IRType.PYOBJ, "unp_seq")
                self._emit(CallPy(dst=seq_list, callee=lst_bi, args=(py_seq,), span=span))
                len_bi = self._new_tmp(IRType.PYOBJ, "unp_lenbi")
                self._emit(GetGlobal(dst=len_bi, name="len", span=span))
                n_py = self._new_tmp(IRType.PYOBJ, "unp_lenpy")
                self._emit(CallPy(dst=n_py, callee=len_bi, args=(seq_list,), span=span))
                n_i = self._coerce(n_py, IRType.INT64, span)
                star_idx = next(i for i, e in enumerate(target.elts) if isinstance(e, ast.Starred))
                tail_cnt = len(target.elts) - star_idx - 1
                for i in range(star_idx):
                    k = self._box(self._new_int(i, span), span)
                    it = self._new_tmp(IRType.PYOBJ, "unp_h")
                    self._emit(GetItem(dst=it, obj=seq_list, key=k, span=span))
                    self._assign_target(target.elts[i], it, span)
                # middle slice [star_idx : n - tail_cnt]
                slice_bi = self._new_tmp(IRType.PYOBJ, "sl_bi")
                self._emit(GetGlobal(dst=slice_bi, name="slice", span=span))
                stop_i = self._new_tmp(IRType.INT64, "unp_stop")
                tc = self._new_int(tail_cnt, span)
                self._emit(ScalarBinOp(dst=stop_i, op="-", lhs=n_i, rhs=tc, span=span))
                sl_obj = self._new_tmp(IRType.PYOBJ, "unp_sl")
                none_v = self._new_tmp(IRType.PYOBJ, "unp_n")
                self._emit(ConstNone(dst=none_v, span=span))
                self._emit(
                    CallPy(
                        dst=sl_obj,
                        callee=slice_bi,
                        args=(self._box(self._new_int(star_idx, span), span), self._box(stop_i, span), none_v),
                        span=span,
                    )
                )
                mid = self._new_tmp(IRType.PYOBJ, "unp_mid")
                self._emit(GetItem(dst=mid, obj=seq_list, key=sl_obj, span=span))
                star_node = target.elts[star_idx]
                assert isinstance(star_node, ast.Starred)
                self._assign_target(star_node.value, mid, span)
                for j in range(tail_cnt):
                    idx_j = self._new_tmp(IRType.INT64, "unp_tidx")
                    self._emit(ScalarBinOp(dst=idx_j, op="+", lhs=stop_i, rhs=self._new_int(j, span), span=span))
                    it = self._new_tmp(IRType.PYOBJ, "unp_t")
                    self._emit(GetItem(dst=it, obj=seq_list, key=self._box(idx_j, span), span=span))
                    self._assign_target(target.elts[star_idx + 1 + j], it, span)
                return

            for idx, elt in enumerate(target.elts):
                k = self._box(self._new_int(idx, span), span)
                item = self._new_tmp(IRType.PYOBJ, "unpack")
                self._emit(GetItem(dst=item, obj=py_seq, key=k, span=span))
                self._assign_target(elt, item, span)
        else:
            raise IRVerificationError(f"Unsupported assignment target {type(target).__name__} at line {span.lineno}")

    def _emit_gen_stop(self, ret_val: Optional[IRValue], sp: SourceSpan) -> None:
        assert self.gen_state_slot is not None
        pc_k = self._new_tmp(IRType.PYOBJ, "gpc_k")
        self._emit(ConstStr(dst=pc_k, value="__pc__", span=sp))
        neg1 = self._box(self._new_int(-1, sp), sp)
        self._emit(SetItem(obj=self.gen_state_slot, key=pc_k, value=neg1, span=sp))
        si_cls = self._new_tmp(IRType.PYOBJ, "si_cls")
        self._emit(GetGlobal(dst=si_cls, name="StopIteration", span=sp))
        si_obj = self._new_tmp(IRType.PYOBJ, "si_obj")
        args = (self._to_pyobj(ret_val, sp),) if ret_val is not None else ()
        self._emit(CallPy(dst=si_obj, callee=si_cls, args=args, span=sp))
        self._emit(Raise(exc=si_obj, span=sp))

    def _gen_save(self, key: str, val: IRValue, sp: SourceSpan) -> None:
        if self.gen_state_slot is None:
            return
        k = self._new_tmp(IRType.PYOBJ, "gsk")
        self._emit(ConstStr(dst=k, value=key, span=sp))
        self._emit(SetItem(obj=self.gen_state_slot, key=k, value=self._to_pyobj(val, sp), span=sp))

    def _gen_load(self, key: str, dst: IRValue, sp: SourceSpan) -> None:
        if self.gen_state_slot is None:
            return
        k = self._new_tmp(IRType.PYOBJ, "glk")
        self._emit(ConstStr(dst=k, value=key, span=sp))
        raw = self._new_tmp(IRType.PYOBJ, "glv")
        self._emit(GetItem(dst=raw, obj=self.gen_state_slot, key=k, span=sp))
        coerced = self._coerce(raw, dst.ir_type, sp)
        self._emit(CopyVal(dst=dst, src=coerced, span=sp))

    def _emit_check_gen_throw(self, sp: SourceSpan) -> None:
        """If generator/coroutine resumed via `.throw(...)`, restore/raise that exception."""
        assert self.gen_state_slot is not None
        thr_k = self._new_tmp(IRType.PYOBJ, "gthrk")
        self._emit(ConstStr(dst=thr_k, value="__throw__", span=sp))
        thr_v = self._new_tmp(IRType.PYOBJ, "gthrv")
        self._emit(GetItem(dst=thr_v, obj=self.gen_state_slot, key=thr_k, span=sp))
        none_v = self._new_tmp(IRType.PYOBJ, "gthrn")
        self._emit(ConstNone(dst=none_v, span=sp))
        has_thr = self._new_tmp(IRType.BOOL, "ghas_thr")
        self._emit(PyIs(dst=has_thr, lhs=thr_v, rhs=none_v, negate=True, span=sp))
        do_thr = self._new_block("gen_do_thr")
        cont_res = self._new_block("gen_cont_res")
        self._emit(Branch(cond=has_thr, true_target=do_thr.label, false_target=cont_res.label, span=sp))

        self._switch_block(do_thr)
        thr_k2 = self._new_tmp(IRType.PYOBJ, "gthrk2")
        self._emit(ConstStr(dst=thr_k2, value="__throw__", span=sp))
        none_v2 = self._new_tmp(IRType.PYOBJ, "gthrn2")
        self._emit(ConstNone(dst=none_v2, span=sp))
        self._emit(SetItem(obj=self.gen_state_slot, key=thr_k2, value=none_v2, span=sp))
        et = self._new_tmp(IRType.PYOBJ, "gt_et")
        ev = self._new_tmp(IRType.PYOBJ, "gt_ev")
        etb = self._new_tmp(IRType.PYOBJ, "gt_etb")
        self._emit(GetItem(dst=et, obj=thr_v, key=self._box(self._new_int(0, sp), sp), span=sp))
        self._emit(GetItem(dst=ev, obj=thr_v, key=self._box(self._new_int(1, sp), sp), span=sp))
        self._emit(GetItem(dst=etb, obj=thr_v, key=self._box(self._new_int(2, sp), sp), span=sp))
        ev_is_none = self._new_tmp(IRType.BOOL, "gtevn")
        self._emit(PyIs(dst=ev_is_none, lhs=ev, rhs=none_v2, negate=False, span=sp))
        etb_is_none = self._new_tmp(IRType.BOOL, "gtetbn")
        self._emit(PyIs(dst=etb_is_none, lhs=etb, rhs=none_v2, negate=False, span=sp))
        single_blk = self._new_block("gt_single")
        chk_etb_blk = self._new_block("gt_chktb")
        triple_blk = self._new_block("gt_triple")
        self._emit(Branch(cond=ev_is_none, true_target=chk_etb_blk.label, false_target=triple_blk.label, span=sp))
        self._switch_block(chk_etb_blk)
        self._emit(Branch(cond=etb_is_none, true_target=single_blk.label, false_target=triple_blk.label, span=sp))
        self._switch_block(single_blk)
        self._emit(Raise(exc=et, span=sp))
        self._switch_block(triple_blk)
        self._emit(RestoreException(exc_type=et, exc_val=ev, exc_tb=etb, span=sp))
        self._emit(Raise(exc=None, span=sp))

        self._switch_block(cont_res)

    def _emit_return_through_finally(self, ret_val: Optional[IRValue], sp: SourceSpan) -> None:
        if not self.finally_stack:
            if self.gen_state_slot is not None:
                self._emit_gen_stop(ret_val, sp)
            else:
                self._emit(Return(value=ret_val, span=sp))
            return
        frame = self.finally_stack[-1]
        if ret_val is not None and frame.ret_slot is not None:
            self._emit(CopyVal(dst=frame.ret_slot, src=ret_val, span=sp))
            if frame.state_prefix:
                self._gen_save(f"{frame.state_prefix}_ret", frame.ret_slot, sp)
        two = self._new_int(2, sp)
        self._emit(CopyVal(dst=frame.reason_slot, src=two, span=sp))
        if frame.state_prefix:
            self._gen_save(f"{frame.state_prefix}_rsn", frame.reason_slot, sp)
        self._emit(Jump(target=frame.entry_label, span=sp))

    def _lower_type_params(
        self,
        type_params: Sequence[ast.AST],
        sp: SourceSpan,
    ) -> Tuple[Dict[str, IRValue], Optional[IRValue]]:
        """Create PEP 695 TypeVar/TypeVarTuple/ParamSpec objects and return `(name_map, tuple_pyobj)`."""
        if not type_params:
            return {}, None
        t_mod = self._new_tmp(IRType.PYOBJ, "tp_typing")
        self._emit(ImportModule(dst=t_mod, module_name="typing", level=0, span=sp))
        tp_map: Dict[str, IRValue] = {}
        tp_items: List[IRValue] = []
        self._type_param_stack.append(tp_map)
        try:
            for tp in type_params:
                kind_name = type(tp).__name__  # "TypeVar", "TypeVarTuple", "ParamSpec"
                cls_slot = self._new_tmp(IRType.PYOBJ, f"tpcls_{kind_name}")
                self._emit(GetAttr(dst=cls_slot, obj=t_mod, attr=kind_name, span=sp))
                nm_slot = self._new_tmp(IRType.PYOBJ, f"tpnm_{tp.name}")
                self._emit(ConstStr(dst=nm_slot, value=tp.name, span=sp))
                kw_pairs: List[Tuple[str, IRValue]] = []
                bound_node = getattr(tp, "bound", None)
                if bound_node is not None and kind_name == "TypeVar":
                    kw_pairs.append(("bound", self._to_pyobj(self.lower_expr(bound_node), sp)))
                def_node = getattr(tp, "default_value", None)
                if def_node is not None:
                    kw_pairs.append(("default", self._to_pyobj(self.lower_expr(def_node), sp)))
                tp_obj = self._new_tmp(IRType.PYOBJ, f"tp_{tp.name}")
                self._emit(
                    CallPy(dst=tp_obj, callee=cls_slot, args=(nm_slot,), kwargs=tuple(kw_pairs), span=sp)
                )
                tp_map[tp.name] = tp_obj
                tp_items.append(tp_obj)
        finally:
            self._type_param_stack.pop()
        tp_tuple = self._new_tmp(IRType.PYOBJ, "tp_tuple")
        self._emit(MakeTuple(dst=tp_tuple, items=tuple(tp_items), span=sp))
        return tp_map, tp_tuple

    def _lower_callable_def(
        self,
        func_name: str,
        py_name: str,
        args_spec: ast.arguments,
        body: Sequence[ast.stmt],
        returns: Optional[ast.AST],
        decorators: Sequence[ast.expr],
        scope_key_id: int,
        is_lambda: bool,
        sp: SourceSpan,
        is_async: bool = False,
        type_params: Sequence[ast.AST] = (),
    ) -> IRValue:
        child_scope = self.lowerer.all_scopes[scope_key_id]
        ir_fn_name = self.lowerer.unique_ir_func_name(func_name)
        all_pos_args = list(args_spec.posonlyargs) + list(args_spec.args)
        kw_only_args = list(args_spec.kwonlyargs)
        is_gen = (not is_lambda) and _scope_contains_yield(body)
        is_coro = (not is_lambda) and is_async
        is_async_gen = is_gen and is_coro
        is_resumable = is_gen or is_coro
        has_env = bool(child_scope.free_vars)

        tp_map, tp_tuple = self._lower_type_params(type_params, sp)
        if tp_map:
            self._type_param_stack.append(tp_map)
        try:
            # Evaluate defaults in ENCLOSING scope at `def` / `lambda` time
            pos_defaults = tuple(self._to_pyobj(self.lower_expr(d), sp) for d in args_spec.defaults)
            kw_defaults: List[Tuple[str, IRValue]] = []
            for karg, kd in zip(kw_only_args, args_spec.kw_defaults):
                if kd is not None:
                    kw_defaults.append((karg.arg, self._to_pyobj(self.lower_expr(kd), sp)))
        finally:
            if tp_map:
                self._type_param_stack.pop()

        all_user_args = all_pos_args + kw_only_args
        use_typed_unboxed = (
            not is_lambda
            and not is_resumable
            and not has_env
            and not pos_defaults
            and not kw_defaults
            and not args_spec.vararg
            and not args_spec.kwarg
            and not args_spec.posonlyargs
            and not kw_only_args
        )

        fn_doc: Optional[str] = None
        if (
            not is_lambda
            and body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            fn_doc = body[0].value.value

        params: List[IRValue] = []
        ret_type = IRType.PYOBJ
        ir_fn = IRFunction(
            name=ir_fn_name,
            py_name=py_name,
            params=[],
            return_type=IRType.PYOBJ,
            export_to_python=True,
            module_name=self.lowerer.module_name,
            has_env_param=has_env,
            pos_only_count=len(args_spec.posonlyargs),
            kw_only_count=len(kw_only_args),
            doc=fn_doc,
        )
        if has_env:
            env_slot = ir_fn.new_slot("__pyfasm_env__", IRType.PYOBJ)
            params.append(env_slot)

        for arg in all_user_args:
            pt = (_annotation_to_ir_type(arg.annotation) or IRType.PYOBJ) if use_typed_unboxed else IRType.PYOBJ
            if arg.arg in child_scope.cell_vars or is_resumable:
                pt = IRType.PYOBJ
            params.append(ir_fn.new_slot(arg.arg, pt))
        if use_typed_unboxed:
            ret_type = _annotation_to_ir_type(returns) or IRType.PYOBJ

        ir_fn.params = params
        ir_fn.return_type = ret_type
        if args_spec.vararg is not None:
            ir_fn.vararg_slot = ir_fn.new_slot(args_spec.vararg.arg, IRType.PYOBJ)
        if args_spec.kwarg is not None:
            ir_fn.kwarg_slot = ir_fn.new_slot(args_spec.kwarg.arg, IRType.PYOBJ)

        self.lowerer.register_function(ir_fn)

        if (
            self.is_module_init
            and use_typed_unboxed
            and not decorators
            and py_name in self.lowerer.immutable_top_func_ids
            and scope_key_id == self.lowerer.immutable_top_func_ids[py_name]
        ):
            self.lowerer.top_ast_func_map[py_name] = ir_fn_name
            self.lowerer.top_func_signatures[py_name] = ([p.ir_type for p in params], ret_type)

        if is_resumable:
            # Build generator/coroutine factory (`ir_fn`) + resumable state-machine (`step_fn`)
            gen_factory = _FuncLowering(
                self.lowerer,
                ir_fn,
                scope_info=child_scope,
                is_module_init=False,
            )
            st_dict = gen_factory._new_tmp(IRType.PYOBJ, "gstate")
            pc_k = gen_factory._new_tmp(IRType.PYOBJ, "gpc_k")
            gen_factory._emit(ConstStr(dst=pc_k, value="__pc__", span=sp))
            send_k = gen_factory._new_tmp(IRType.PYOBJ, "gsnd_k")
            gen_factory._emit(ConstStr(dst=send_k, value="__send__", span=sp))
            thr_k = gen_factory._new_tmp(IRType.PYOBJ, "gthr_k")
            gen_factory._emit(ConstStr(dst=thr_k, value="__throw__", span=sp))
            g_none = gen_factory._new_tmp(IRType.PYOBJ, "gs_none")
            gen_factory._emit(ConstNone(dst=g_none, span=sp))
            gen_factory._emit(
                MakeDict(
                    dst=st_dict,
                    pairs=(
                        (pc_k, gen_factory._box(gen_factory._new_int(0, sp), sp)),
                        (send_k, g_none),
                        (thr_k, g_none),
                    ),
                    span=sp,
                )
            )

            for p in ir_fn.user_params:
                pk = gen_factory._new_tmp(IRType.PYOBJ, f"gpk_{p.name}")
                gen_factory._emit(ConstStr(dst=pk, value=f"__v_{p.name}", span=sp))
                pv = gen_factory.free_cell_slots.get(p.name) or p
                gen_factory._emit(SetItem(obj=st_dict, key=pk, value=gen_factory._to_pyobj(pv, sp), span=sp))
            if ir_fn.vararg_slot is not None:
                vk = gen_factory._new_tmp(IRType.PYOBJ, "gvk")
                gen_factory._emit(ConstStr(dst=vk, value=f"__v_{ir_fn.vararg_slot.name}", span=sp))
                gen_factory._emit(SetItem(obj=st_dict, key=vk, value=ir_fn.vararg_slot, span=sp))
            if ir_fn.kwarg_slot is not None:
                kwk = gen_factory._new_tmp(IRType.PYOBJ, "gkwk")
                gen_factory._emit(ConstStr(dst=kwk, value=f"__v_{ir_fn.kwarg_slot.name}", span=sp))
                gen_factory._emit(SetItem(obj=st_dict, key=kwk, value=ir_fn.kwarg_slot, span=sp))
            for cname, cslot in gen_factory.cell_slots.items():
                ck = gen_factory._new_tmp(IRType.PYOBJ, f"gck_{cname}")
                gen_factory._emit(ConstStr(dst=ck, value=f"__cell_{cname}", span=sp))
                gen_factory._emit(SetItem(obj=st_dict, key=ck, value=cslot, span=sp))

            step_name = self.lowerer.unique_ir_func_name(f"{func_name}_step")
            step_fn = IRFunction(
                name=step_name,
                py_name=f"{py_name}.<{'coro' if is_coro else 'gen'}>",
                params=[],
                return_type=IRType.PYOBJ,
                export_to_python=True,
                module_name=self.lowerer.module_name,
                has_env_param=True,
            )
            step_env = step_fn.new_slot("__pyfasm_env__", IRType.PYOBJ)
            step_fn.params = [step_env]
            self.lowerer.register_function(step_fn)

            step_state = step_fn.new_slot("_gen_state", IRType.PYOBJ)
            step_lower = _FuncLowering(
                self.lowerer,
                step_fn,
                scope_info=child_scope,
                is_module_init=False,
                gen_state_slot=step_state,
                is_coroutine=is_coro,
                is_async_gen=is_async_gen,
            )
            step_lower._emit(GetClosureCell(dst=step_state, env=step_env, cell_index=0, span=sp))
            disp_blk = step_lower._new_block("gen_dispatch")
            start_blk = step_lower._new_block("gen_start")
            step_lower._emit(Jump(target=disp_blk.label, span=sp))

            step_lower._switch_block(start_blk)
            step_lower._emit_check_gen_throw(sp)
            step_lower.lower_body(list(body))
            if not step_lower._terminated():
                step_lower._emit_gen_stop(None, sp)

            # Build resume state dispatcher
            step_lower._switch_block(disp_blk)
            pc_key = step_lower._new_tmp(IRType.PYOBJ, "d_pck")
            step_lower._emit(ConstStr(dst=pc_key, value="__pc__", span=sp))
            pc_obj = step_lower._new_tmp(IRType.PYOBJ, "d_pco")
            step_lower._emit(GetItem(dst=pc_obj, obj=step_state, key=pc_key, span=sp))
            pc_val = step_lower._coerce(pc_obj, IRType.INT64, sp)

            targets = [(0, start_blk.label)] + step_lower.gen_resume_points
            for yid, target_lbl in targets:
                next_chk = step_lower._new_block(f"gen_chk_{yid}")
                matched = step_lower._new_tmp(IRType.BOOL, f"pc_eq_{yid}")
                step_lower._emit(ScalarCmp(dst=matched, op="==", lhs=pc_val, rhs=step_lower._new_int(yid, sp), span=sp))
                step_lower._emit(Branch(cond=matched, true_target=target_lbl, false_target=next_chk.label, span=sp))
                step_lower._switch_block(next_chk)
            step_lower._emit_gen_stop(None, sp)

            outer_free_slots = tuple(gen_factory.free_cell_slots[fv] for fv in child_scope.free_vars)
            step_fref = gen_factory._new_tmp(IRType.PYOBJ, "g_step")
            gen_factory._emit(MakeFuncRef(dst=step_fref, func_name=step_name, cells=(st_dict, *outer_free_slots), span=sp))
            gen_obj = gen_factory._new_tmp(IRType.PYOBJ, "gen_it")
            if is_async_gen:
                ag_raw = gen_factory._new_tmp(IRType.PYOBJ, "ag_raw")
                gen_factory._emit(
                    MakeGenerator(dst=ag_raw, step_func=step_fref, state=st_dict, is_coroutine=False, span=sp)
                )
                ag_cls = gen_factory._new_tmp(IRType.PYOBJ, "ag_cls")
                gen_factory._emit(GetGlobal(dst=ag_cls, name="__pyfasm_AsyncGen__", span=sp))
                gen_factory._emit(CallPy(dst=gen_obj, callee=ag_cls, args=(ag_raw, st_dict), span=sp))
            else:
                gen_factory._emit(
                    MakeGenerator(dst=gen_obj, step_func=step_fref, state=st_dict, is_coroutine=is_coro, span=sp)
                )
            gen_factory._emit(Return(value=gen_obj, span=sp))
        else:
            child_lower = _FuncLowering(
                self.lowerer,
                ir_fn,
                scope_info=child_scope,
                is_module_init=False,
                is_expression_fn=is_lambda,
            )
            if is_lambda:
                assert len(body) == 1 and isinstance(body[0], ast.Return) and body[0].value is not None
                val = child_lower.lower_expr(body[0].value)
                child_lower._emit(Return(value=child_lower._to_pyobj(val, sp), span=sp))
            else:
                child_lower.predeclare_var_kinds(list(body))
                child_lower.lower_body(list(body))
                child_lower.finish(sp)

        # Capture free variable cells from current scope
        captured_cells = tuple(self._resolve_cell_ref(fv, sp) for fv in child_scope.free_vars)
        fref = self._new_tmp(IRType.PYOBJ, f"fn_{_safe_ident(py_name)}")
        self._emit(
            MakeFuncRef(
                dst=fref,
                func_name=ir_fn_name,
                cells=captured_cells,
                pos_defaults=pos_defaults,
                kw_defaults=tuple(kw_defaults),
                span=sp,
            )
        )

        if self.class_ns_slot is not None:
            # Determine if decorated with @staticmethod or @classmethod before wrapping as method
            if tp_tuple is not None:
                self._emit(SetAttr(obj=fref, attr="__type_params__", value=tp_tuple, span=sp))
            dec_names = [d.id if isinstance(d, ast.Name) else "" for d in decorators]
            wrapped = fref
            if "staticmethod" not in dec_names and "classmethod" not in dec_names:
                mwrap = self._new_tmp(IRType.PYOBJ, f"im_{_safe_ident(py_name)}")
                self._emit(MakeInstanceMethod(dst=mwrap, func=fref, span=sp))
                wrapped = mwrap
            for dec_expr in reversed(decorators):
                dec_fn = self._to_pyobj(self.lower_expr(dec_expr), sp)
                next_w = self._new_tmp(IRType.PYOBJ, "dec_res")
                self._emit(CallPy(dst=next_w, callee=dec_fn, args=(wrapped,), span=sp))
                wrapped = next_w
            return wrapped

        if tp_tuple is not None:
            self._emit(SetAttr(obj=fref, attr="__type_params__", value=tp_tuple, span=sp))
        res = fref
        for dec_expr in reversed(decorators):
            dec_fn = self._to_pyobj(self.lower_expr(dec_expr), sp)
            next_w = self._new_tmp(IRType.PYOBJ, "dec_res")
            self._emit(CallPy(dst=next_w, callee=dec_fn, args=(res,), span=sp))
            res = next_w
        return res

    def _resolve_cell_ref(self, name: str, sp: SourceSpan) -> IRValue:
        if name in self.cell_slots:
            return self.cell_slots[name]
        if name in self.free_cell_slots:
            return self.free_cell_slots[name]
        # Class body `__class__` cell fallback created dynamically
        if name == "__class__" and self.class_ns_slot is not None:
            if "__class__" not in self.cell_slots:
                cell = self.fn.new_slot("_cell___class__", IRType.PYOBJ)
                n = self._new_tmp(IRType.PYOBJ, "clscell_none")
                self._emit(ConstNone(dst=n, span=sp))
                self._emit(MakeList(dst=cell, items=(n,), span=sp))
                self.cell_slots["__class__"] = cell
            return self.cell_slots["__class__"]
        raise IRVerificationError(f"Unresolved closure cell variable {name!r} in {self.fn.name}")

    def lower_stmt(self, stmt: ast.stmt) -> None:
        sp = self._span(stmt)
        if isinstance(stmt, (ast.Global, ast.Nonlocal)):
            return
        if isinstance(stmt, ast.Pass):
            return
        if isinstance(stmt, ast.Expr):
            self.lower_expr(stmt.value)
            return
        if isinstance(stmt, ast.FunctionDef):
            fn_obj = self._lower_callable_def(
                func_name=stmt.name,
                py_name=stmt.name,
                args_spec=stmt.args,
                body=stmt.body,
                returns=stmt.returns,
                decorators=stmt.decorator_list,
                scope_key_id=id(stmt),
                is_lambda=False,
                sp=sp,
                is_async=False,
                type_params=getattr(stmt, "type_params", ()),
            )
            self._assign_name(stmt.name, fn_obj, sp)
            return

        if isinstance(stmt, ast.AsyncFunctionDef):
            fn_obj = self._lower_callable_def(
                func_name=stmt.name,
                py_name=stmt.name,
                args_spec=stmt.args,
                body=stmt.body,
                returns=stmt.returns,
                decorators=stmt.decorator_list,
                scope_key_id=id(stmt),
                is_lambda=False,
                sp=sp,
                is_async=True,
                type_params=getattr(stmt, "type_params", ()),
            )
            self._assign_name(stmt.name, fn_obj, sp)
            return

        if isinstance(stmt, ast.ClassDef):
            cls_scope = self.lowerer.all_scopes[id(stmt)]
            body_ir_name = self.lowerer.unique_ir_func_name(f"cls_{stmt.name}")
            cls_body_fn = IRFunction(
                name=body_ir_name,
                py_name=f"__cls_body_{stmt.name}",
                params=[],
                return_type=IRType.VOID,
                export_to_python=True,
                module_name=self.lowerer.module_name,
                has_env_param=bool(cls_scope.free_vars),
            )
            if cls_scope.free_vars:
                cls_body_fn.params.append(cls_body_fn.new_slot("__pyfasm_env__", IRType.PYOBJ))
            ns_param = cls_body_fn.new_slot("__pyfasm_ns__", IRType.PYOBJ)
            cls_body_fn.params.append(ns_param)
            self.lowerer.register_function(cls_body_fn)

            cls_lower = _FuncLowering(
                self.lowerer,
                cls_body_fn,
                scope_info=cls_scope,
                is_module_init=False,
                class_ns_slot=ns_param,
            )
            # Track whether `super()` needs `__class__` cell created ahead of methods
            if "__class__" in cls_scope.cell_vars or any(
                isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                and "__class__" in self.lowerer.all_scopes.get(id(child), _ScopeAnalysis()).free_vars
                for child in stmt.body
            ):
                cls_lower._resolve_cell_ref("__class__", sp)
            ann_k = cls_lower._new_tmp(IRType.PYOBJ, "cls_annk")
            cls_lower._emit(ConstStr(dst=ann_k, value="__annotations__", span=sp))
            ann_d = cls_lower._new_tmp(IRType.PYOBJ, "cls_annd")
            cls_lower._emit(MakeDict(dst=ann_d, pairs=(), span=sp))
            cls_lower._emit(SetItem(obj=ns_param, key=ann_k, value=ann_d, span=sp))
            cls_lower.lower_body(stmt.body)
            # Pass `__class__` cell into ns["__pyfasm_classcell__"] if needed by super()
            if "__class__" in cls_lower.cell_slots:
                k = cls_lower._new_tmp(IRType.PYOBJ, "cck")
                cls_lower._emit(ConstStr(dst=k, value="__pyfasm_classcell__", span=sp))
                cls_lower._emit(SetItem(obj=ns_param, key=k, value=cls_lower.cell_slots["__class__"], span=sp))
            cls_lower.finish(sp)

            captured = tuple(self._resolve_cell_ref(fv, sp) for fv in cls_scope.free_vars)
            body_pyfn = self._new_tmp(IRType.PYOBJ, f"clsbody_{stmt.name}")
            self._emit(MakeFuncRef(dst=body_pyfn, func_name=body_ir_name, cells=captured, span=sp))
            cls_tp_map, cls_tp_tuple = self._lower_type_params(getattr(stmt, "type_params", ()), sp)
            if cls_tp_map:
                self._type_param_stack.append(cls_tp_map)
            try:
                bases = tuple(self._to_pyobj(self.lower_expr(b), sp) for b in stmt.bases)
                kw_list: List[Tuple[Optional[str], IRValue]] = [
                    (kw.arg, self._to_pyobj(self.lower_expr(kw.value), sp)) for kw in stmt.keywords
                ]
            finally:
                if cls_tp_map:
                    self._type_param_stack.pop()
            if cls_tp_tuple is not None:
                t_mod = self._new_tmp(IRType.PYOBJ, "cls_tp_mod")
                self._emit(ImportModule(dst=t_mod, module_name="typing", level=0, span=sp))
                gen_cls = self._new_tmp(IRType.PYOBJ, "cls_generic")
                self._emit(GetAttr(dst=gen_cls, obj=t_mod, attr="Generic", span=sp))
                gen_base = self._new_tmp(IRType.PYOBJ, "cls_gen_base")
                self._emit(GetItem(dst=gen_base, obj=gen_cls, key=cls_tp_tuple, span=sp))
                bases = bases + (gen_base,)
            cls_obj = self._new_tmp(IRType.PYOBJ, f"cls_{stmt.name}")
            self._emit(
                BuildClass(
                    dst=cls_obj,
                    name=stmt.name,
                    body_func=body_pyfn,
                    bases=bases,
                    kwargs=tuple(kw_list),
                    span=sp,
                )
            )
            if cls_tp_tuple is not None:
                self._emit(SetAttr(obj=cls_obj, attr="__type_params__", value=cls_tp_tuple, span=sp))
            for dec_expr in reversed(stmt.decorator_list):
                dec_fn = self._to_pyobj(self.lower_expr(dec_expr), sp)
                next_cls = self._new_tmp(IRType.PYOBJ, "cdec_res")
                self._emit(CallPy(dst=next_cls, callee=dec_fn, args=(cls_obj,), span=sp))
                cls_obj = next_cls
            self._assign_name(stmt.name, cls_obj, sp)
            return

        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                mod_val = self._new_tmp(IRType.PYOBJ, "imp")
                self._emit(ImportModule(dst=mod_val, module_name=alias.name, level=0, span=sp))
                self.lowerer.module.imported_modules.add(alias.name)
                bind_name = alias.asname or alias.name.split(".")[0]
                if not alias.asname and "." in alias.name:
                    top_mod = self._new_tmp(IRType.PYOBJ, "imptop")
                    self._emit(ImportModule(dst=top_mod, module_name=bind_name, level=0, span=sp))
                    self._assign_name(bind_name, top_mod, sp)
                else:
                    self._assign_name(bind_name, mod_val, sp)
            return

        if isinstance(stmt, ast.ImportFrom):
            if stmt.module == "__future__":
                for alias in stmt.names:
                    if alias.name == "annotations":
                        self.lowerer.future_annotations = True
                return
            abs_mod = self.lowerer.resolve_import_from(stmt.module, stmt.level)
            from_names = tuple(alias.name for alias in stmt.names)
            mod_val = self._new_tmp(IRType.PYOBJ, "impf")
            self._emit(
                ImportModule(
                    dst=mod_val,
                    module_name=abs_mod,
                    level=0,
                    from_list=from_names,
                    span=sp,
                )
            )
            self.lowerer.module.imported_modules.add(abs_mod)
            for alias in stmt.names:
                if alias.name == "*":
                    self._emit(ImportStar(mod_obj=mod_val, target_ns=self.class_ns_slot, span=sp))
                    continue
                attr_val = self._new_tmp(IRType.PYOBJ, "iattr")
                self._emit(GetAttr(dst=attr_val, obj=mod_val, attr=alias.name, allow_submodule_fallback=True, span=sp))
                self._assign_name(alias.asname or alias.name, attr_val, sp)
            return

        if isinstance(stmt, ast.Assign):
            val = self.lower_expr(stmt.value)
            for tgt in stmt.targets:
                self._assign_target(tgt, val, sp)
            return

        if isinstance(stmt, ast.AnnAssign):
            if stmt.simple and isinstance(stmt.target, ast.Name) and (self.class_ns_slot is not None or self.is_module_init):
                ann_val: IRValue
                if self.lowerer.future_annotations:
                    ann_val = self._new_tmp(IRType.PYOBJ, "ann_str")
                    self._emit(ConstStr(dst=ann_val, value=_safe_ast_unparse(stmt.annotation), span=sp))
                else:
                    ann_val = self._to_pyobj(self.lower_expr(stmt.annotation), sp)
                ann_name = self._new_tmp(IRType.PYOBJ, "ann_k")
                self._emit(ConstStr(dst=ann_name, value=stmt.target.id, span=sp))
                if self.class_ns_slot is not None:
                    ann_dict_k = self._new_tmp(IRType.PYOBJ, "anndk")
                    self._emit(ConstStr(dst=ann_dict_k, value="__annotations__", span=sp))
                    ann_dict = self._new_tmp(IRType.PYOBJ, "annd")
                    self._emit(GetItem(dst=ann_dict, obj=self.class_ns_slot, key=ann_dict_k, span=sp))
                    self._emit(SetItem(obj=ann_dict, key=ann_name, value=ann_val, span=sp))
                else:
                    mod_obj = self._new_tmp(IRType.PYOBJ, "ann_mod")
                    self._emit(GetModuleObj(dst=mod_obj, span=sp))
                    if not self.lowerer._mod_annotations_init:
                        self.lowerer._mod_annotations_init = True
                        md = self._new_tmp(IRType.PYOBJ, "mod_annd")
                        self._emit(MakeDict(dst=md, pairs=(), span=sp))
                        self._emit(SetAttr(obj=mod_obj, attr="__annotations__", value=md, span=sp))
                    mod_annd = self._new_tmp(IRType.PYOBJ, "mod_annd_r")
                    self._emit(GetAttr(dst=mod_annd, obj=mod_obj, attr="__annotations__", span=sp))
                    self._emit(SetItem(obj=mod_annd, key=ann_name, value=ann_val, span=sp))
            if stmt.value is not None:
                val = self.lower_expr(stmt.value)
                self._assign_target(stmt.target, val, sp)
            return

        if isinstance(stmt, ast.AugAssign):
            op_str = _AST_BINOP_MAP[type(stmt.op)]
            rhs = self.lower_expr(stmt.value)
            lhs = self.lower_expr(stmt.target)
            res = self._lower_binop_values(op_str, lhs, rhs, sp)
            self._assign_target(stmt.target, res, sp)
            return

        if isinstance(stmt, ast.Delete):
            def _del_target(tgt: ast.AST) -> None:
                if isinstance(tgt, ast.Name):
                    mod_obj = self._new_tmp(IRType.PYOBJ, "delmod")
                    self._emit(GetModuleObj(dst=mod_obj, span=sp))
                    if self.is_module_init or tgt.id in self.scope_info.globals:
                        self._emit(DelAttr(obj=mod_obj, attr=tgt.id, span=sp))
                    elif tgt.id in self.vars and self.vars[tgt.id].ir_type == IRType.PYOBJ:
                        n = self._new_tmp(IRType.PYOBJ, "deln")
                        self._emit(ConstNone(dst=n, span=sp))
                        self._emit(CopyVal(dst=self.vars[tgt.id], src=n, span=sp))
                elif isinstance(tgt, ast.Attribute):
                    recv = self._to_pyobj(self.lower_expr(tgt.value), sp)
                    self._emit(DelAttr(obj=recv, attr=tgt.attr, span=sp))
                elif isinstance(tgt, ast.Subscript):
                    recv = self._to_pyobj(self.lower_expr(tgt.value), sp)
                    key = self._to_pyobj(self.lower_expr(_unwrap_slice(tgt.slice)), sp)
                    self._emit(DelItem(obj=recv, key=key, span=sp))
                elif isinstance(tgt, (ast.Tuple, ast.List)):
                    for sub_t in tgt.elts:
                        _del_target(sub_t)

            for tgt in stmt.targets:
                _del_target(tgt)
            return

        if isinstance(stmt, ast.Assert):
            cond = self._to_bool(self.lower_expr(stmt.test), sp)
            ok_blk = self._new_block("assert_ok")
            fail_blk = self._new_block("assert_fail")
            self._emit(Branch(cond=cond, true_target=ok_blk.label, false_target=fail_blk.label, span=sp))
            self._switch_block(fail_blk)
            ae_bi = self._new_tmp(IRType.PYOBJ, "as_exc")
            self._emit(GetGlobal(dst=ae_bi, name="AssertionError", span=sp))
            args = (self._to_pyobj(self.lower_expr(stmt.msg), sp),) if stmt.msg is not None else ()
            exc_obj = self._new_tmp(IRType.PYOBJ, "as_obj")
            self._emit(CallPy(dst=exc_obj, callee=ae_bi, args=args, span=sp))
            self._emit(Raise(exc=exc_obj, span=sp))
            self._switch_block(ok_blk)
            return

        if isinstance(stmt, ast.Raise):
            if stmt.exc is None:
                if not self.active_exc_stack:
                    re_bi = self._new_tmp(IRType.PYOBJ, "reraise_err")
                    self._emit(GetGlobal(dst=re_bi, name="RuntimeError", span=sp))
                    msg = self._new_tmp(IRType.PYOBJ, "rr_msg")
                    self._emit(ConstStr(dst=msg, value="No active exception to reraise", span=sp))
                    obj = self._new_tmp(IRType.PYOBJ, "rr_obj")
                    self._emit(CallPy(dst=obj, callee=re_bi, args=(msg,), span=sp))
                    self._emit(Raise(exc=obj, span=sp))
                else:
                    et, ev, etb = self.active_exc_stack[-1]
                    if self.gen_state_slot is not None:
                        idx = len(self.active_exc_stack)
                        self._gen_load(f"__aex_et_{idx}", et, sp)
                        self._gen_load(f"__aex_ev_{idx}", ev, sp)
                        self._gen_load(f"__aex_etb_{idx}", etb, sp)
                    self._emit(RestoreException(exc_type=et, exc_val=ev, exc_tb=etb, span=sp))
                    self._emit(Raise(exc=None, span=sp))
            else:
                exc_v = self._to_pyobj(self.lower_expr(stmt.exc), sp)
                cause_v = self._to_pyobj(self.lower_expr(stmt.cause), sp) if stmt.cause is not None else None
                self._emit(Raise(exc=exc_v, cause=cause_v, span=sp))
            return

        if isinstance(stmt, ast.Return):
            if stmt.value is None:
                if self.fn.return_type == IRType.VOID:
                    self._emit_return_through_finally(None, sp)
                else:
                    n = self._new_tmp(IRType.PYOBJ, "none")
                    self._emit(ConstNone(dst=n, span=sp))
                    self._emit_return_through_finally(self._coerce(n, self.fn.return_type, sp), sp)
            else:
                val = self.lower_expr(stmt.value)
                ret_v = None if self.fn.return_type == IRType.VOID else self._coerce(val, self.fn.return_type, sp)
                self._emit_return_through_finally(ret_v, sp)
            return

        if isinstance(stmt, ast.If):
            if (
                self.is_module_init
                and isinstance(stmt.test, ast.Compare)
                and isinstance(stmt.test.left, ast.Name)
                and stmt.test.left.id == "__name__"
                and len(stmt.test.ops) == 1
                and isinstance(stmt.test.ops[0], ast.Eq)
                and len(stmt.test.comparators) == 1
                and isinstance(stmt.test.comparators[0], ast.Constant)
                and stmt.test.comparators[0].value == "__main__"
            ):
                if self.lowerer.module_name == "__main__":
                    self.lower_body(stmt.body)
                else:
                    self.lower_body(stmt.orelse)
                return

            cond = self._to_bool(self.lower_expr(stmt.test), sp)
            then_blk = self._new_block("if_then")
            else_blk = self._new_block("if_else")
            merge_blk = self._new_block("if_end")
            self._emit(Branch(cond=cond, true_target=then_blk.label, false_target=else_blk.label, span=sp))

            self._switch_block(then_blk)
            self.lower_body(stmt.body)
            if not self._terminated():
                self._emit(Jump(target=merge_blk.label, span=sp))

            self._switch_block(else_blk)
            self.lower_body(stmt.orelse)
            if not self._terminated():
                self._emit(Jump(target=merge_blk.label, span=sp))

            self._switch_block(merge_blk)
            return

        if isinstance(stmt, ast.While):
            hdr_blk = self._new_block("while_hdr")
            body_blk = self._new_block("while_body")
            else_blk = self._new_block("while_else")
            exit_blk = self._new_block("while_end")
            self._emit(Jump(target=hdr_blk.label, span=sp))

            self._switch_block(hdr_blk)
            cond = self._to_bool(self.lower_expr(stmt.test), sp)
            self._emit(Branch(cond=cond, true_target=body_blk.label, false_target=else_blk.label, span=sp))

            self.loop_stack.append((hdr_blk.label, exit_blk.label, len(self.finally_stack)))
            self._switch_block(body_blk)
            self.lower_body(stmt.body)
            if not self._terminated():
                self._emit(Jump(target=hdr_blk.label, span=sp))
            self.loop_stack.pop()

            self._switch_block(else_blk)
            self.lower_body(stmt.orelse)
            if not self._terminated():
                self._emit(Jump(target=exit_blk.label, span=sp))

            self._switch_block(exit_blk)
            return

        if isinstance(stmt, ast.For):
            if (
                self.gen_state_slot is None
                and isinstance(stmt.target, ast.Name)
                and self._is_unboxed_range(stmt.iter)
                and not stmt.orelse
                and stmt.target.id not in self.cell_slots
                and stmt.target.id not in self.scope_info.globals
                and not self.is_module_init
                and self.class_ns_slot is None
            ):
                self._lower_unboxed_range_for(stmt, sp)
                return
            iter_src = self._to_pyobj(self.lower_expr(stmt.iter), sp)
            it_var = self._new_tmp(IRType.PYOBJ, "iter")
            item_var = self._new_tmp(IRType.PYOBJ, "item")
            self._emit(GetIter(dst=it_var, iterable=iter_src, span=sp))
            gen_it_key: Optional[str] = None
            if self.gen_state_slot is not None:
                self._gen_uid += 1
                gen_it_key = f"__it_{self._gen_uid}"
                gk = self._new_tmp(IRType.PYOBJ, "gitk")
                self._emit(ConstStr(dst=gk, value=gen_it_key, span=sp))
                self._emit(SetItem(obj=self.gen_state_slot, key=gk, value=it_var, span=sp))

            hdr_blk = self._new_block("for_hdr")
            body_blk = self._new_block("for_body")
            else_blk = self._new_block("for_else")
            exit_blk = self._new_block("for_end")
            self._emit(Jump(target=hdr_blk.label, span=sp))

            self._switch_block(hdr_blk)
            if self.gen_state_slot is not None and gen_it_key is not None:
                gk_r = self._new_tmp(IRType.PYOBJ, "gitkr")
                self._emit(ConstStr(dst=gk_r, value=gen_it_key, span=sp))
                self._emit(GetItem(dst=it_var, obj=self.gen_state_slot, key=gk_r, span=sp))
            self._emit(IterNext(dst=item_var, iterator=it_var, body_target=body_blk.label, exit_target=else_blk.label, span=sp))

            self.loop_stack.append((hdr_blk.label, exit_blk.label, len(self.finally_stack)))
            self._switch_block(body_blk)
            self._assign_target(stmt.target, item_var, sp)
            self.lower_body(stmt.body)
            if not self._terminated():
                self._emit(Jump(target=hdr_blk.label, span=sp))
            self.loop_stack.pop()

            self._switch_block(else_blk)
            self.lower_body(stmt.orelse)
            if not self._terminated():
                self._emit(Jump(target=exit_blk.label, span=sp))

            self._switch_block(exit_blk)
            return

        if isinstance(stmt, ast.Break):
            if not self.loop_stack:
                raise IRVerificationError(f"'break' outside loop at line {sp.lineno}")
            _, brk_lbl, target_fin_depth = self.loop_stack[-1]
            if len(self.finally_stack) > target_fin_depth:
                frame = self.finally_stack[-1]
                self._emit(CopyVal(dst=frame.reason_slot, src=self._new_int(3, sp), span=sp))
                if frame.state_prefix:
                    self._gen_save(f"{frame.state_prefix}_rsn", frame.reason_slot, sp)
                self._emit(Jump(target=frame.entry_label, span=sp))
            else:
                self._emit(Jump(target=brk_lbl, span=sp))
            return

        if isinstance(stmt, ast.Continue):
            if not self.loop_stack:
                raise IRVerificationError(f"'continue' outside loop at line {sp.lineno}")
            cont_lbl, _, target_fin_depth = self.loop_stack[-1]
            if len(self.finally_stack) > target_fin_depth:
                frame = self.finally_stack[-1]
                self._emit(CopyVal(dst=frame.reason_slot, src=self._new_int(4, sp), span=sp))
                if frame.state_prefix:
                    self._gen_save(f"{frame.state_prefix}_rsn", frame.reason_slot, sp)
                self._emit(Jump(target=frame.entry_label, span=sp))
            else:
                self._emit(Jump(target=cont_lbl, span=sp))
            return

        if isinstance(stmt, ast.AsyncFor):
            self._lower_async_for(stmt, sp)
            return

        if isinstance(stmt, ast.Try):
            self._lower_try(stmt, sp)
            return

        if _AST_TRY_STAR is not None and isinstance(stmt, _AST_TRY_STAR):
            self._lower_try_star(stmt, sp)
            return

        if isinstance(stmt, ast.With):
            self._lower_with(stmt, sp, is_async=False)
            return

        if isinstance(stmt, ast.AsyncWith):
            self._lower_with(stmt, sp, is_async=True)
            return

        if _AST_MATCH is not None and isinstance(stmt, _AST_MATCH):
            self._lower_match(stmt, sp)
            return

        if _AST_TYPE_ALIAS is not None and isinstance(stmt, _AST_TYPE_ALIAS):
            t_mod = self._new_tmp(IRType.PYOBJ, "ta_typmod")
            self._emit(ImportModule(dst=t_mod, module_name="typing", level=0, span=sp))
            ta_cls = self._new_tmp(IRType.PYOBJ, "ta_cls")
            self._emit(GetAttr(dst=ta_cls, obj=t_mod, attr="TypeAliasType", span=sp))
            ta_nm = self._new_tmp(IRType.PYOBJ, "ta_nm")
            self._emit(ConstStr(dst=ta_nm, value=stmt.name.id, span=sp))
            tp_map, tp_tuple = self._lower_type_params(getattr(stmt, "type_params", ()), sp)
            if tp_map:
                self._type_param_stack.append(tp_map)
            try:
                ta_val = self._to_pyobj(self.lower_expr(stmt.value), sp)
            finally:
                if tp_map:
                    self._type_param_stack.pop()
            ta_obj = self._new_tmp(IRType.PYOBJ, "ta_obj")
            ta_kwargs = (("type_params", tp_tuple),) if tp_tuple is not None else ()
            self._emit(CallPy(dst=ta_obj, callee=ta_cls, args=(ta_nm, ta_val), kwargs=ta_kwargs, span=sp))
            self._assign_name(stmt.name.id, ta_obj, sp)
            return

        raise IRVerificationError(f"Unsupported statement {type(stmt).__name__} at line {sp.lineno}")

    def _lower_match(self, stmt: ast.Match, sp: SourceSpan) -> None:
        subj = self._to_pyobj(self.lower_expr(stmt.subject), sp)
        end_blk = self._new_block("match_end")
        for idx, case in enumerate(stmt.cases):
            next_blk = self._new_block(f"match_next_{idx}")
            body_blk = self._new_block(f"match_body_{idx}")
            self._lower_match_pattern(case.pattern, subj, next_blk.label, sp)
            if case.guard is not None:
                gcond = self._to_bool(self.lower_expr(case.guard), self._span(case.guard))
                self._emit(Branch(cond=gcond, true_target=body_blk.label, false_target=next_blk.label, span=sp))
            else:
                self._emit(Jump(target=body_blk.label, span=sp))
            self._switch_block(body_blk)
            self.lower_body(case.body)
            if not self._terminated():
                self._emit(Jump(target=end_blk.label, span=sp))
            self._switch_block(next_blk)
        self._emit(Jump(target=end_blk.label, span=sp))
        self._switch_block(end_blk)

    def _lower_match_pattern(self, pat: ast.AST, val: IRValue, fail_lbl: str, sp: SourceSpan) -> None:
        if _AST_MATCH_AS is not None and isinstance(pat, _AST_MATCH_AS):
            if pat.pattern is not None:
                self._lower_match_pattern(pat.pattern, val, fail_lbl, sp)
            if pat.name is not None:
                self._assign_name(pat.name, val, sp)
            return

        if _AST_MATCH_OR is not None and isinstance(pat, _AST_MATCH_OR):
            ok_blk = self._new_block("mor_ok")
            for sub_p in pat.patterns:
                try_nxt = self._new_block("mor_try")
                self._lower_match_pattern(sub_p, val, try_nxt.label, sp)
                self._emit(Jump(target=ok_blk.label, span=sp))
                self._switch_block(try_nxt)
            self._emit(Jump(target=fail_lbl, span=sp))
            self._switch_block(ok_blk)
            return

        if _AST_MATCH_VALUE is not None and isinstance(pat, _AST_MATCH_VALUE):
            rhs = self._to_pyobj(self.lower_expr(pat.value), sp)
            eq = self._new_tmp(IRType.BOOL, "mval_eq")
            self._emit(PyCompare(dst=eq, op="==", lhs=val, rhs=rhs, span=sp))
            ok_blk = self._new_block("mval_ok")
            self._emit(Branch(cond=eq, true_target=ok_blk.label, false_target=fail_lbl, span=sp))
            self._switch_block(ok_blk)
            return

        if _AST_MATCH_SINGLETON is not None and isinstance(pat, _AST_MATCH_SINGLETON):
            if pat.value is None:
                tgt = self._new_tmp(IRType.PYOBJ, "ms_none")
                self._emit(ConstNone(dst=tgt, span=sp))
            else:
                b = self._new_tmp(IRType.BOOL, "ms_b")
                self._emit(ConstBool(dst=b, value=bool(pat.value), span=sp))
                tgt = self._box(b, sp)
            eq = self._new_tmp(IRType.BOOL, "ms_is")
            self._emit(PyIs(dst=eq, lhs=val, rhs=tgt, negate=False, span=sp))
            ok_blk = self._new_block("ms_ok")
            self._emit(Branch(cond=eq, true_target=ok_blk.label, false_target=fail_lbl, span=sp))
            self._switch_block(ok_blk)
            return

        if _AST_MATCH_SEQUENCE is not None and isinstance(pat, _AST_MATCH_SEQUENCE):
            isinst_bi = self._new_tmp(IRType.PYOBJ, "msq_ii")
            self._emit(GetGlobal(dst=isinst_bi, name="isinstance", span=sp))
            lst_bi = self._new_tmp(IRType.PYOBJ, "msq_lst")
            self._emit(GetGlobal(dst=lst_bi, name="list", span=sp))
            tup_bi = self._new_tmp(IRType.PYOBJ, "msq_tup")
            self._emit(GetGlobal(dst=tup_bi, name="tuple", span=sp))
            tl_tup = self._new_tmp(IRType.PYOBJ, "msq_types")
            self._emit(MakeTuple(dst=tl_tup, items=(lst_bi, tup_bi), span=sp))
            is_seq = self._new_tmp(IRType.PYOBJ, "msq_chk")
            self._emit(CallPy(dst=is_seq, callee=isinst_bi, args=(val, tl_tup), span=sp))
            chk_len_blk = self._new_block("msq_len")
            self._emit(Branch(cond=self._to_bool(is_seq, sp), true_target=chk_len_blk.label, false_target=fail_lbl, span=sp))
            self._switch_block(chk_len_blk)

            len_bi = self._new_tmp(IRType.PYOBJ, "msq_lenbi")
            self._emit(GetGlobal(dst=len_bi, name="len", span=sp))
            n_py = self._new_tmp(IRType.PYOBJ, "msq_npy")
            self._emit(CallPy(dst=n_py, callee=len_bi, args=(val,), span=sp))
            n_i = self._coerce(n_py, IRType.INT64, sp)

            star_idx = next(
                (i for i, p in enumerate(pat.patterns) if _AST_MATCH_STAR is not None and isinstance(p, _AST_MATCH_STAR)),
                None,
            )
            if star_idx is None:
                c_ok = self._new_tmp(IRType.BOOL, "msq_cok")
                self._emit(ScalarCmp(dst=c_ok, op="==", lhs=n_i, rhs=self._new_int(len(pat.patterns), sp), span=sp))
                elem_blk = self._new_block("msq_elems")
                self._emit(Branch(cond=c_ok, true_target=elem_blk.label, false_target=fail_lbl, span=sp))
                self._switch_block(elem_blk)
                for idx, sub_p in enumerate(pat.patterns):
                    elem = self._new_tmp(IRType.PYOBJ, "msq_e")
                    self._emit(GetItem(dst=elem, obj=val, key=self._box(self._new_int(idx, sp), sp), span=sp))
                    self._lower_match_pattern(sub_p, elem, fail_lbl, sp)
            else:
                tail_cnt = len(pat.patterns) - star_idx - 1
                min_cnt = star_idx + tail_cnt
                c_ok = self._new_tmp(IRType.BOOL, "msq_min")
                self._emit(ScalarCmp(dst=c_ok, op=">=", lhs=n_i, rhs=self._new_int(min_cnt, sp), span=sp))
                elem_blk = self._new_block("msq_sems")
                self._emit(Branch(cond=c_ok, true_target=elem_blk.label, false_target=fail_lbl, span=sp))
                self._switch_block(elem_blk)
                for idx in range(star_idx):
                    elem = self._new_tmp(IRType.PYOBJ, "msq_eh")
                    self._emit(GetItem(dst=elem, obj=val, key=self._box(self._new_int(idx, sp), sp), span=sp))
                    self._lower_match_pattern(pat.patterns[idx], elem, fail_lbl, sp)
                star_pat = pat.patterns[star_idx]
                stop_i = self._new_tmp(IRType.INT64, "msq_stop")
                self._emit(ScalarBinOp(dst=stop_i, op="-", lhs=n_i, rhs=self._new_int(tail_cnt, sp), span=sp))
                if getattr(star_pat, "name", None):
                    sl_bi = self._new_tmp(IRType.PYOBJ, "msq_slbi")
                    self._emit(GetGlobal(dst=sl_bi, name="slice", span=sp))
                    n_none = self._new_tmp(IRType.PYOBJ, "msq_sln")
                    self._emit(ConstNone(dst=n_none, span=sp))
                    sl_o = self._new_tmp(IRType.PYOBJ, "msq_slo")
                    self._emit(CallPy(dst=sl_o, callee=sl_bi, args=(self._box(self._new_int(star_idx, sp), sp), self._box(stop_i, sp), n_none), span=sp))
                    mid = self._new_tmp(IRType.PYOBJ, "msq_mid")
                    self._emit(GetItem(dst=mid, obj=val, key=sl_o, span=sp))
                    lst_cast = self._new_tmp(IRType.PYOBJ, "msq_midl")
                    self._emit(CallPy(dst=lst_cast, callee=lst_bi, args=(mid,), span=sp))
                    self._assign_name(star_pat.name, lst_cast, sp)
                for j in range(tail_cnt):
                    idx_j = self._new_tmp(IRType.INT64, "msq_tj")
                    self._emit(ScalarBinOp(dst=idx_j, op="+", lhs=stop_i, rhs=self._new_int(j, sp), span=sp))
                    elem = self._new_tmp(IRType.PYOBJ, "msq_et")
                    self._emit(GetItem(dst=elem, obj=val, key=self._box(idx_j, sp), span=sp))
                    self._lower_match_pattern(pat.patterns[star_idx + 1 + j], elem, fail_lbl, sp)
            return

        if _AST_MATCH_MAPPING is not None and isinstance(pat, _AST_MATCH_MAPPING):
            isinst_bi = self._new_tmp(IRType.PYOBJ, "mm_ii")
            self._emit(GetGlobal(dst=isinst_bi, name="isinstance", span=sp))
            dct_bi = self._new_tmp(IRType.PYOBJ, "mm_dct")
            self._emit(GetGlobal(dst=dct_bi, name="dict", span=sp))
            is_d = self._new_tmp(IRType.PYOBJ, "mm_chk")
            self._emit(CallPy(dst=is_d, callee=isinst_bi, args=(val, dct_bi), span=sp))
            ok_d = self._new_block("mm_keys")
            self._emit(Branch(cond=self._to_bool(is_d, sp), true_target=ok_d.label, false_target=fail_lbl, span=sp))
            self._switch_block(ok_d)
            key_vals: List[IRValue] = []
            for k_expr, sub_p in zip(pat.keys, pat.patterns):
                kv = self._to_pyobj(self.lower_expr(k_expr), sp)
                key_vals.append(kv)
                has_k = self._new_tmp(IRType.BOOL, "mm_hask")
                self._emit(PyContains(dst=has_k, item=kv, container=val, negate=False, span=sp))
                hit_b = self._new_block("mm_khit")
                self._emit(Branch(cond=has_k, true_target=hit_b.label, false_target=fail_lbl, span=sp))
                self._switch_block(hit_b)
                got = self._new_tmp(IRType.PYOBJ, "mm_got")
                self._emit(GetItem(dst=got, obj=val, key=kv, span=sp))
                self._lower_match_pattern(sub_p, got, fail_lbl, sp)
            if pat.rest:
                rest_d = self._new_tmp(IRType.PYOBJ, "mm_rest")
                self._emit(MakeDict(dst=rest_d, pairs=((None, val),), span=sp))
                for kv in key_vals:
                    self._emit(DelItem(obj=rest_d, key=kv, span=sp))
                self._assign_name(pat.rest, rest_d, sp)
            return

        if _AST_MATCH_CLASS is not None and isinstance(pat, _AST_MATCH_CLASS):
            cls_v = self._to_pyobj(self.lower_expr(pat.cls), sp)
            isinst_bi = self._new_tmp(IRType.PYOBJ, "mc_ii")
            self._emit(GetGlobal(dst=isinst_bi, name="isinstance", span=sp))
            is_c = self._new_tmp(IRType.PYOBJ, "mc_chk")
            self._emit(CallPy(dst=is_c, callee=isinst_bi, args=(val, cls_v), span=sp))
            ok_c = self._new_block("mc_attrs")
            self._emit(Branch(cond=self._to_bool(is_c, sp), true_target=ok_c.label, false_target=fail_lbl, span=sp))
            self._switch_block(ok_c)
            if pat.patterns:
                margs = self._new_tmp(IRType.PYOBJ, "mc_ma")
                self._emit(GetAttr(dst=margs, obj=cls_v, attr="__match_args__", span=sp))
                for idx, sub_p in enumerate(pat.patterns):
                    aname = self._new_tmp(IRType.PYOBJ, "mc_an")
                    self._emit(GetItem(dst=aname, obj=margs, key=self._box(self._new_int(idx, sp), sp), span=sp))
                    ga_bi = self._new_tmp(IRType.PYOBJ, "mc_gabi")
                    self._emit(GetGlobal(dst=ga_bi, name="getattr", span=sp))
                    av = self._new_tmp(IRType.PYOBJ, "mc_av")
                    self._emit(CallPy(dst=av, callee=ga_bi, args=(val, aname), span=sp))
                    self._lower_match_pattern(sub_p, av, fail_lbl, sp)
            for kattr, kpat in zip(pat.kwd_attrs, pat.kwd_patterns):
                ha_bi = self._new_tmp(IRType.PYOBJ, "mc_habi")
                self._emit(GetGlobal(dst=ha_bi, name="hasattr", span=sp))
                kstr = self._new_tmp(IRType.PYOBJ, "mc_ks")
                self._emit(ConstStr(dst=kstr, value=kattr, span=sp))
                has_a = self._new_tmp(IRType.PYOBJ, "mc_ha")
                self._emit(CallPy(dst=has_a, callee=ha_bi, args=(val, kstr), span=sp))
                nxt_a = self._new_block("mc_kaok")
                self._emit(Branch(cond=self._to_bool(has_a, sp), true_target=nxt_a.label, false_target=fail_lbl, span=sp))
                self._switch_block(nxt_a)
                kav = self._new_tmp(IRType.PYOBJ, "mc_kav")
                self._emit(GetAttr(dst=kav, obj=val, attr=kattr, span=sp))
                self._lower_match_pattern(kpat, kav, fail_lbl, sp)
            return

        raise IRVerificationError(f"Unsupported match pattern {type(pat).__name__} at line {sp.lineno}")

    def _lower_unboxed_range_for(self, stmt: ast.For, sp: SourceSpan) -> None:
        assert isinstance(stmt.iter, ast.Call) and isinstance(stmt.target, ast.Name)
        r_args = stmt.iter.args
        const_step: Optional[int] = None
        if len(r_args) == 1:
            start_v = self._new_int(0, sp)
            stop_v = self._coerce(self.lower_expr(r_args[0]), IRType.INT64, sp)
            step_v = self._new_int(1, sp)
            const_step = 1
        elif len(r_args) == 2:
            start_v = self._coerce(self.lower_expr(r_args[0]), IRType.INT64, sp)
            stop_v = self._coerce(self.lower_expr(r_args[1]), IRType.INT64, sp)
            step_v = self._new_int(1, sp)
            const_step = 1
        else:
            start_v = self._coerce(self.lower_expr(r_args[0]), IRType.INT64, sp)
            stop_v = self._coerce(self.lower_expr(r_args[1]), IRType.INT64, sp)
            step_v = self._coerce(self.lower_expr(r_args[2]), IRType.INT64, sp)
            if isinstance(r_args[2], ast.Constant) and isinstance(r_args[2].value, int) and not isinstance(r_args[2].value, bool):
                const_step = r_args[2].value
            elif (
                isinstance(r_args[2], ast.UnaryOp)
                and isinstance(r_args[2].op, ast.USub)
                and isinstance(r_args[2].operand, ast.Constant)
                and isinstance(r_args[2].operand.value, int)
            ):
                const_step = -r_args[2].operand.value

        if const_step is None:
            is_zero = self._new_tmp(IRType.BOOL, "rstep0")
            self._emit(ScalarCmp(dst=is_zero, op="==", lhs=step_v, rhs=self._new_int(0, sp), span=sp))
            zero_err = self._new_block("range_step0")
            ok_step = self._new_block("range_ok")
            self._emit(Branch(cond=is_zero, true_target=zero_err.label, false_target=ok_step.label, span=sp))
            self._switch_block(zero_err)
            ve = self._new_tmp(IRType.PYOBJ, "ve_cls")
            self._emit(GetGlobal(dst=ve, name="ValueError", span=sp))
            msg = self._new_tmp(IRType.PYOBJ, "ve_msg")
            self._emit(ConstStr(dst=msg, value="range() arg 3 must not be zero", span=sp))
            exc_obj = self._new_tmp(IRType.PYOBJ, "ve_obj")
            self._emit(CallPy(dst=exc_obj, callee=ve, args=(msg,), span=sp))
            self._emit(Raise(exc=exc_obj, span=sp))
            self._switch_block(ok_step)
        elif const_step == 0:
            ve = self._new_tmp(IRType.PYOBJ, "ve_cls")
            self._emit(GetGlobal(dst=ve, name="ValueError", span=sp))
            msg = self._new_tmp(IRType.PYOBJ, "ve_msg")
            self._emit(ConstStr(dst=msg, value="range() arg 3 must not be zero", span=sp))
            exc_obj = self._new_tmp(IRType.PYOBJ, "ve_obj")
            self._emit(CallPy(dst=exc_obj, callee=ve, args=(msg,), span=sp))
            self._emit(Raise(exc=exc_obj, span=sp))
            return

        ivar = self._get_or_alloc_var(stmt.target.id, IRType.INT64)
        cnt = ivar if ivar.ir_type == IRType.INT64 else self._new_tmp(IRType.INT64, "rcnt")
        self._emit(CopyVal(dst=cnt, src=start_v, span=sp))

        hdr_blk = self._new_block("range_hdr")
        body_blk = self._new_block("range_body")
        latch_blk = self._new_block("range_latch")
        exit_blk = self._new_block("range_end")
        self._emit(Jump(target=hdr_blk.label, span=sp))

        self._switch_block(hdr_blk)
        if const_step is not None:
            cond = self._new_tmp(IRType.BOOL, "rcond")
            self._emit(ScalarCmp(dst=cond, op="<" if const_step > 0 else ">", lhs=cnt, rhs=stop_v, span=sp))
            self._emit(Branch(cond=cond, true_target=body_blk.label, false_target=exit_blk.label, span=sp))
        else:
            pos_blk = self._new_block("range_pos")
            neg_blk = self._new_block("range_neg")
            step_pos = self._new_tmp(IRType.BOOL, "rpos")
            self._emit(ScalarCmp(dst=step_pos, op=">", lhs=step_v, rhs=self._new_int(0, sp), span=sp))
            self._emit(Branch(cond=step_pos, true_target=pos_blk.label, false_target=neg_blk.label, span=sp))
            self._switch_block(pos_blk)
            c_lt = self._new_tmp(IRType.BOOL, "rclt")
            self._emit(ScalarCmp(dst=c_lt, op="<", lhs=cnt, rhs=stop_v, span=sp))
            self._emit(Branch(cond=c_lt, true_target=body_blk.label, false_target=exit_blk.label, span=sp))
            self._switch_block(neg_blk)
            c_gt = self._new_tmp(IRType.BOOL, "rcgt")
            self._emit(ScalarCmp(dst=c_gt, op=">", lhs=cnt, rhs=stop_v, span=sp))
            self._emit(Branch(cond=c_gt, true_target=body_blk.label, false_target=exit_blk.label, span=sp))

        self.loop_stack.append((latch_blk.label, exit_blk.label, len(self.finally_stack)))
        self._switch_block(body_blk)
        if ivar.ir_type != IRType.INT64:
            self._assign_name(stmt.target.id, cnt, sp)
        self.lower_body(stmt.body)
        if not self._terminated():
            self._emit(Jump(target=latch_blk.label, span=sp))
        self.loop_stack.pop()

        self._switch_block(latch_blk)
        next_cnt = self._new_tmp(IRType.INT64, "rnext")
        self._emit(ScalarBinOp(dst=next_cnt, op="+", lhs=cnt, rhs=step_v, span=sp))
        self._emit(CopyVal(dst=cnt, src=next_cnt, span=sp))
        self._emit(Jump(target=hdr_blk.label, span=sp))

        self._switch_block(exit_blk)

    def _lower_try(self, stmt: ast.Try, sp: SourceSpan) -> None:
        outer_unwind = self._cur_unwind()
        has_fin = bool(stmt.finalbody)
        has_handlers = bool(stmt.handlers)

        fin_entry_blk: Optional[BasicBlock] = None
        fin_exc_blk: Optional[BasicBlock] = None
        fin_done_blk: Optional[BasicBlock] = None
        fin_reason: Optional[IRValue] = None
        fin_ret: Optional[IRValue] = None
        fin_t: Optional[IRValue] = None
        fin_v: Optional[IRValue] = None
        fin_tb: Optional[IRValue] = None
        fin_pfx: Optional[str] = None

        if has_fin:
            fin_pfx = f"__fin_{self._blk_counter}" if self.gen_state_slot is not None else None
            fin_reason = self._new_tmp(IRType.INT64, "fin_rsn")
            fin_ret = self._new_tmp(self.fn.return_type, "fin_ret") if self.fn.return_type != IRType.VOID else None
            fin_t = self._new_tmp(IRType.PYOBJ, "fin_et")
            fin_v = self._new_tmp(IRType.PYOBJ, "fin_ev")
            fin_tb = self._new_tmp(IRType.PYOBJ, "fin_etb")
            fin_entry_blk = self._new_block("fin_body", unwind_target=outer_unwind)
            fin_exc_blk = self._new_block("fin_exc_catch", unwind_target=outer_unwind)
            fin_done_blk = self._new_block("fin_done", unwind_target=outer_unwind)

            # Exception landing inside try/handlers -> save exception and enter finally
            cur_saved = self.cur_block
            self._switch_block(fin_exc_blk)
            self._emit(FetchException(exc_type=fin_t, exc_val=fin_v, exc_tb=fin_tb, span=sp))
            self._emit(CopyVal(dst=fin_reason, src=self._new_int(1, sp), span=sp))
            if fin_pfx:
                self._gen_save(f"{fin_pfx}_rsn", fin_reason, sp)
                self._gen_save(f"{fin_pfx}_et", fin_t, sp)
                self._gen_save(f"{fin_pfx}_ev", fin_v, sp)
                self._gen_save(f"{fin_pfx}_etb", fin_tb, sp)
            self._emit(Jump(target=fin_entry_blk.label, span=sp))
            self._switch_block(cur_saved)

            self.finally_stack.append(
                _FinallyFrame(
                    entry_label=fin_entry_blk.label,
                    reason_slot=fin_reason,
                    ret_slot=fin_ret,
                    loop_depth_at_entry=len(self.loop_stack),
                    state_prefix=fin_pfx,
                    fin_t_slot=fin_t,
                    fin_v_slot=fin_v,
                    fin_tb_slot=fin_tb,
                )
            )
            inner_after_try_unwind = fin_exc_blk.label
        else:
            inner_after_try_unwind = outer_unwind

        post_try_blk = self._new_block("try_post", unwind_target=inner_after_try_unwind)

        if has_handlers:
            exc_dispatch_blk = self._new_block("exc_disp", unwind_target=inner_after_try_unwind)
            orelse_blk = self._new_block("try_else", unwind_target=inner_after_try_unwind)
            try_body_blk = self._new_block("try_body", unwind_target=exc_dispatch_blk.label)

            self._emit(Jump(target=try_body_blk.label, span=sp))
            self._switch_block(try_body_blk)
            self.unwind_stack.append(exc_dispatch_blk.label)
            self.lower_body(stmt.body)
            self.unwind_stack.pop()
            if not self._terminated():
                self._emit(Jump(target=orelse_blk.label, span=sp))

            # Handler dispatch runs under inner_after_try_unwind (outer or finally)
            self.unwind_stack.append(inner_after_try_unwind)
            self._switch_block(exc_dispatch_blk)
            et = self._new_tmp(IRType.PYOBJ, "ex_t")
            ev = self._new_tmp(IRType.PYOBJ, "ex_v")
            etb = self._new_tmp(IRType.PYOBJ, "ex_tb")
            self._emit(FetchException(exc_type=et, exc_val=ev, exc_tb=etb, span=sp))

            for idx, handler in enumerate(stmt.handlers):
                h_body = self._new_block(f"except_body_{idx}", unwind_target=inner_after_try_unwind)
                if handler.type is not None:
                    h_next = self._new_block(f"except_next_{idx}", unwind_target=inner_after_try_unwind)
                    htype = self._to_pyobj(self.lower_expr(handler.type), self._span(handler))
                    matched = self._new_tmp(IRType.BOOL, "ex_match")
                    self._emit(MatchException(dst=matched, exc_type=et, handler_type=htype, span=sp))
                    self._emit(Branch(cond=matched, true_target=h_body.label, false_target=h_next.label, span=sp))
                else:
                    h_next = None
                    self._emit(Jump(target=h_body.label, span=sp))

                self._switch_block(h_body)
                self.active_exc_stack.append((et, ev, etb))
                if self.gen_state_slot is not None:
                    ex_idx = len(self.active_exc_stack)
                    self._gen_save(f"__aex_et_{ex_idx}", et, sp)
                    self._gen_save(f"__aex_ev_{ex_idx}", ev, sp)
                    self._gen_save(f"__aex_etb_{ex_idx}", etb, sp)
                if handler.name:
                    self._assign_name(handler.name, ev, self._span(handler))
                self.lower_body(handler.body)
                self.active_exc_stack.pop()
                if not self._terminated():
                    self._emit(Jump(target=post_try_blk.label, span=sp))

                if h_next is not None:
                    self._switch_block(h_next)
                else:
                    break
            else:
                # Re-raise unmatched exception
                if not self._terminated():
                    self._emit(RestoreException(exc_type=et, exc_val=ev, exc_tb=etb, span=sp))
                    self._emit(Raise(exc=None, span=sp))

            # Else branch if body did not raise
            self._switch_block(orelse_blk)
            self.lower_body(stmt.orelse)
            if not self._terminated():
                self._emit(Jump(target=post_try_blk.label, span=sp))
            self.unwind_stack.pop()
        else:
            try_body_blk = self._new_block("try_fin_body", unwind_target=inner_after_try_unwind)
            self._emit(Jump(target=try_body_blk.label, span=sp))
            self._switch_block(try_body_blk)
            self.unwind_stack.append(inner_after_try_unwind)
            self.lower_body(stmt.body)
            self.unwind_stack.pop()
            if not self._terminated():
                self._emit(Jump(target=post_try_blk.label, span=sp))

        if has_fin:
            assert fin_entry_blk is not None and fin_done_blk is not None and fin_reason is not None
            self.finally_stack.pop()
            self._switch_block(post_try_blk)
            self._emit(CopyVal(dst=fin_reason, src=self._new_int(0, sp), span=sp))
            if fin_pfx:
                self._gen_save(f"{fin_pfx}_rsn", fin_reason, sp)
            self._emit(Jump(target=fin_entry_blk.label, span=sp))

            self._switch_block(fin_entry_blk)
            self.lower_body(stmt.finalbody)
            if not self._terminated():
                if fin_pfx:
                    self._gen_load(f"{fin_pfx}_rsn", fin_reason, sp)
                # Dispatch based on fin_reason: 0=normal, 1=exc, 2=ret, 3=break, 4=continue
                is_exc = self._new_tmp(IRType.BOOL, "f_is_exc")
                self._emit(ScalarCmp(dst=is_exc, op="==", lhs=fin_reason, rhs=self._new_int(1, sp), span=sp))
                reexc_blk = self._new_block("fin_reexc", unwind_target=outer_unwind)
                chk_ret_blk = self._new_block("fin_chk_ret", unwind_target=outer_unwind)
                self._emit(Branch(cond=is_exc, true_target=reexc_blk.label, false_target=chk_ret_blk.label, span=sp))

                self._switch_block(reexc_blk)
                assert fin_t is not None and fin_v is not None and fin_tb is not None
                if fin_pfx:
                    self._gen_load(f"{fin_pfx}_et", fin_t, sp)
                    self._gen_load(f"{fin_pfx}_ev", fin_v, sp)
                    self._gen_load(f"{fin_pfx}_etb", fin_tb, sp)
                self._emit(RestoreException(exc_type=fin_t, exc_val=fin_v, exc_tb=fin_tb, span=sp))
                self._emit(Raise(exc=None, span=sp))

                self._switch_block(chk_ret_blk)
                is_ret = self._new_tmp(IRType.BOOL, "f_is_ret")
                self._emit(ScalarCmp(dst=is_ret, op="==", lhs=fin_reason, rhs=self._new_int(2, sp), span=sp))
                ret_blk = self._new_block("fin_doret", unwind_target=outer_unwind)
                chk_loop_blk = self._new_block("fin_chk_loop", unwind_target=outer_unwind)
                self._emit(Branch(cond=is_ret, true_target=ret_blk.label, false_target=chk_loop_blk.label, span=sp))

                self._switch_block(ret_blk)
                if fin_pfx and fin_ret is not None:
                    self._gen_load(f"{fin_pfx}_ret", fin_ret, sp)
                self._emit_return_through_finally(fin_ret, sp)

                self._switch_block(chk_loop_blk)
                if self.loop_stack:
                    cont_lbl, brk_lbl, target_fin_depth = self.loop_stack[-1]
                    is_brk = self._new_tmp(IRType.BOOL, "f_is_brk")
                    self._emit(ScalarCmp(dst=is_brk, op="==", lhs=fin_reason, rhs=self._new_int(3, sp), span=sp))
                    brk_blk = self._new_block("fin_dobrk", unwind_target=outer_unwind)
                    chk_cont_blk = self._new_block("fin_chk_cont", unwind_target=outer_unwind)
                    self._emit(Branch(cond=is_brk, true_target=brk_blk.label, false_target=chk_cont_blk.label, span=sp))

                    self._switch_block(brk_blk)
                    if len(self.finally_stack) > target_fin_depth:
                        outer_f = self.finally_stack[-1]
                        self._emit(CopyVal(dst=outer_f.reason_slot, src=self._new_int(3, sp), span=sp))
                        if outer_f.state_prefix:
                            self._gen_save(f"{outer_f.state_prefix}_rsn", outer_f.reason_slot, sp)
                        self._emit(Jump(target=outer_f.entry_label, span=sp))
                    else:
                        self._emit(Jump(target=brk_lbl, span=sp))

                    self._switch_block(chk_cont_blk)
                    is_cont = self._new_tmp(IRType.BOOL, "f_is_cont")
                    self._emit(ScalarCmp(dst=is_cont, op="==", lhs=fin_reason, rhs=self._new_int(4, sp), span=sp))
                    cont_blk = self._new_block("fin_docont", unwind_target=outer_unwind)
                    self._emit(Branch(cond=is_cont, true_target=cont_blk.label, false_target=fin_done_blk.label, span=sp))

                    self._switch_block(cont_blk)
                    if len(self.finally_stack) > target_fin_depth:
                        outer_f = self.finally_stack[-1]
                        self._emit(CopyVal(dst=outer_f.reason_slot, src=self._new_int(4, sp), span=sp))
                        if outer_f.state_prefix:
                            self._gen_save(f"{outer_f.state_prefix}_rsn", outer_f.reason_slot, sp)
                        self._emit(Jump(target=outer_f.entry_label, span=sp))
                    else:
                        self._emit(Jump(target=cont_lbl, span=sp))
                else:
                    self._emit(Jump(target=fin_done_blk.label, span=sp))

            self._switch_block(fin_done_blk)
        else:
            self._switch_block(post_try_blk)

    def _lower_try_star(self, stmt: ast.AST, sp: SourceSpan) -> None:
        """Lower Python 3.11+ `try ... except* ...` (`ast.TryStar`) cleanly using ExceptionGroup.split."""
        outer_unwind = self._cur_unwind()
        handlers = getattr(stmt, "handlers", ())
        orelse = getattr(stmt, "orelse", ())
        finalbody = getattr(stmt, "finalbody", ())
        if finalbody:
            # Wrap TryStar cleanly inside outer Try(finalbody=...) so break/return/continue/finally all align!
            inner_try = ast.TryStar(body=stmt.body, handlers=handlers, orelse=orelse, finalbody=[], lineno=stmt.lineno, col_offset=stmt.col_offset)
            outer_try = ast.Try(body=[inner_try], handlers=[], orelse=[], finalbody=finalbody, lineno=stmt.lineno, col_offset=stmt.col_offset)
            self._lower_try(outer_try, sp)
            return

        exc_disp = self._new_block("ts_disp", unwind_target=outer_unwind)
        orelse_blk = self._new_block("ts_else", unwind_target=outer_unwind)
        post_blk = self._new_block("ts_post", unwind_target=outer_unwind)
        try_body = self._new_block("ts_body", unwind_target=exc_disp.label)
        self._emit(Jump(target=try_body.label, span=sp))

        self._switch_block(try_body)
        self.unwind_stack.append(exc_disp.label)
        self.lower_body(stmt.body)
        self.unwind_stack.pop()
        if not self._terminated():
            self._emit(Jump(target=orelse_blk.label, span=sp))

        self._switch_block(exc_disp)
        et = self._new_tmp(IRType.PYOBJ, "ts_et")
        ev = self._new_tmp(IRType.PYOBJ, "ts_ev")
        etb = self._new_tmp(IRType.PYOBJ, "ts_etb")
        self._emit(FetchException(exc_type=et, exc_val=ev, exc_tb=etb, span=sp))
        beg_cls = self._new_tmp(IRType.PYOBJ, "ts_beg")
        self._emit(GetGlobal(dst=beg_cls, name="BaseExceptionGroup", span=sp))
        is_eg = self._new_tmp(IRType.BOOL, "ts_iseg")
        isinst_bi = self._new_tmp(IRType.PYOBJ, "ts_ii")
        self._emit(GetGlobal(dst=isinst_bi, name="isinstance", span=sp))
        chk_eg = self._new_tmp(IRType.PYOBJ, "ts_chk")
        self._emit(CallPy(dst=chk_eg, callee=isinst_bi, args=(ev, beg_cls), span=sp))
        self._emit(CopyVal(dst=is_eg, src=self._to_bool(chk_eg, sp), span=sp))
        wrap_blk = self._new_block("ts_wrap", unwind_target=outer_unwind)
        use_eg_blk = self._new_block("ts_use", unwind_target=outer_unwind)
        dispatch_blk = self._new_block("ts_loops", unwind_target=outer_unwind)
        self._emit(Branch(cond=is_eg, true_target=use_eg_blk.label, false_target=wrap_blk.label, span=sp))

        cur_eg = self._new_tmp(IRType.PYOBJ, "ts_cur")
        self._switch_block(use_eg_blk)
        self._emit(CopyVal(dst=cur_eg, src=ev, span=sp))
        self._emit(Jump(target=dispatch_blk.label, span=sp))

        self._switch_block(wrap_blk)
        empty_s = self._new_tmp(IRType.PYOBJ, "ts_es")
        self._emit(ConstStr(dst=empty_s, value="", span=sp))
        one_lst = self._new_tmp(IRType.PYOBJ, "ts_ol")
        self._emit(MakeList(dst=one_lst, items=(ev,), span=sp))
        wrapped_eg = self._new_tmp(IRType.PYOBJ, "ts_w")
        self._emit(CallPy(dst=wrapped_eg, callee=beg_cls, args=(empty_s, one_lst), span=sp))
        self._emit(CopyVal(dst=cur_eg, src=wrapped_eg, span=sp))
        self._emit(Jump(target=dispatch_blk.label, span=sp))

        self._switch_block(dispatch_blk)
        none_v = self._new_tmp(IRType.PYOBJ, "ts_none")
        self._emit(ConstNone(dst=none_v, span=sp))
        split_fn = self._new_tmp(IRType.PYOBJ, "ts_split")
        for idx, handler in enumerate(handlers):
            skip_h = self._new_block(f"ts_skip_{idx}", unwind_target=outer_unwind)
            is_done = self._new_tmp(IRType.BOOL, "ts_isnone")
            self._emit(PyIs(dst=is_done, lhs=cur_eg, rhs=none_v, negate=False, span=sp))
            run_h = self._new_block(f"ts_chk_{idx}", unwind_target=outer_unwind)
            self._emit(Branch(cond=is_done, true_target=skip_h.label, false_target=run_h.label, span=sp))
            self._switch_block(run_h)
            htype = self._to_pyobj(self.lower_expr(handler.type), self._span(handler)) if handler.type is not None else beg_cls
            self._emit(GetAttr(dst=split_fn, obj=cur_eg, attr="split", span=sp))
            pair = self._new_tmp(IRType.PYOBJ, "ts_pair")
            self._emit(CallPy(dst=pair, callee=split_fn, args=(htype,), span=sp))
            matched = self._new_tmp(IRType.PYOBJ, "ts_m")
            rest = self._new_tmp(IRType.PYOBJ, "ts_r")
            self._emit(GetItem(dst=matched, obj=pair, key=self._box(self._new_int(0, sp), sp), span=sp))
            self._emit(GetItem(dst=rest, obj=pair, key=self._box(self._new_int(1, sp), sp), span=sp))
            self._emit(CopyVal(dst=cur_eg, src=rest, span=sp))
            has_m = self._new_tmp(IRType.BOOL, "ts_hm")
            self._emit(PyIs(dst=has_m, lhs=matched, rhs=none_v, negate=True, span=sp))
            h_body = self._new_block(f"ts_body_{idx}", unwind_target=outer_unwind)
            self._emit(Branch(cond=has_m, true_target=h_body.label, false_target=skip_h.label, span=sp))
            self._switch_block(h_body)
            if handler.name:
                self._assign_name(handler.name, matched, self._span(handler))
            self.lower_body(handler.body)
            if not self._terminated():
                self._emit(Jump(target=skip_h.label, span=sp))
            self._switch_block(skip_h)

        rem_is_none = self._new_tmp(IRType.BOOL, "ts_rem")
        self._emit(PyIs(dst=rem_is_none, lhs=cur_eg, rhs=none_v, negate=False, span=sp))
        rem_raise = self._new_block("ts_reraise", unwind_target=outer_unwind)
        self._emit(Branch(cond=rem_is_none, true_target=post_blk.label, false_target=rem_raise.label, span=sp))
        self._switch_block(rem_raise)
        self._emit(Raise(exc=cur_eg, span=sp))

        self._switch_block(orelse_blk)
        self.lower_body(orelse)
        if not self._terminated():
            self._emit(Jump(target=post_blk.label, span=sp))
        self._switch_block(post_blk)

    def _lower_async_for(self, stmt: ast.AsyncFor, sp: SourceSpan) -> None:
        if not self.is_coroutine or self.gen_state_slot is None:
            raise IRVerificationError(f"'async for' outside async function at line {sp.lineno}")
        aiter_src = self._to_pyobj(self.lower_expr(stmt.iter), sp)
        aiter_m = self._new_tmp(IRType.PYOBJ, "af_aiterm")
        self._emit(GetAttr(dst=aiter_m, obj=aiter_src, attr="__aiter__", span=sp))
        ait_var = self._new_tmp(IRType.PYOBJ, "af_ait")
        self._emit(CallPy(dst=ait_var, callee=aiter_m, args=(), span=sp))
        self._gen_uid += 1
        ait_key = f"__ait_{self._gen_uid}"
        self._gen_save(ait_key, ait_var, sp)

        hdr_blk = self._new_block("afor_hdr")
        body_blk = self._new_block("afor_body")
        else_blk = self._new_block("afor_else")
        exit_blk = self._new_block("afor_end")
        next_catch = self._new_block("afor_catch")
        next_try = self._new_block("afor_try", unwind_target=next_catch.label)
        self._emit(Jump(target=hdr_blk.label, span=sp))

        self._switch_block(hdr_blk)
        self._emit(Jump(target=next_try.label, span=sp))

        self._switch_block(next_try)
        self.unwind_stack.append(next_catch.label)
        self._gen_load(ait_key, ait_var, sp)
        anext_m = self._new_tmp(IRType.PYOBJ, "af_anextm")
        self._emit(GetAttr(dst=anext_m, obj=ait_var, attr="__anext__", span=sp))
        awaitable_next = self._new_tmp(IRType.PYOBJ, "af_aw")
        self._emit(CallPy(dst=awaitable_next, callee=anext_m, args=(), span=sp))
        item_v = self._lower_awaitable(awaitable_next, is_await=True, sp=sp)
        self.unwind_stack.pop()
        self._emit(Jump(target=body_blk.label, span=sp))

        self._switch_block(next_catch)
        et = self._new_tmp(IRType.PYOBJ, "af_et")
        ev = self._new_tmp(IRType.PYOBJ, "af_ev")
        etb = self._new_tmp(IRType.PYOBJ, "af_etb")
        self._emit(FetchException(exc_type=et, exc_val=ev, exc_tb=etb, span=sp))
        sai_t = self._new_tmp(IRType.PYOBJ, "af_sai")
        self._emit(GetGlobal(dst=sai_t, name="StopAsyncIteration", span=sp))
        is_sai = self._new_tmp(IRType.BOOL, "af_issai")
        self._emit(MatchException(dst=is_sai, exc_type=et, handler_type=sai_t, span=sp))
        af_rer = self._new_block("afor_rer")
        self._emit(Branch(cond=is_sai, true_target=else_blk.label, false_target=af_rer.label, span=sp))
        self._switch_block(af_rer)
        self._emit(RestoreException(exc_type=et, exc_val=ev, exc_tb=etb, span=sp))
        self._emit(Raise(exc=None, span=sp))

        self.loop_stack.append((hdr_blk.label, exit_blk.label, len(self.finally_stack)))
        self._switch_block(body_blk)
        self._assign_target(stmt.target, item_v, sp)
        self.lower_body(stmt.body)
        if not self._terminated():
            self._emit(Jump(target=hdr_blk.label, span=sp))
        self.loop_stack.pop()

        self._switch_block(else_blk)
        self.lower_body(stmt.orelse)
        if not self._terminated():
            self._emit(Jump(target=exit_blk.label, span=sp))

        self._switch_block(exit_blk)

    def _lower_with(self, stmt: Union[ast.With, ast.AsyncWith], sp: SourceSpan, is_async: bool = False) -> None:
        if is_async and (not self.is_coroutine or self.gen_state_slot is None):
            raise IRVerificationError(f"'async with' outside async function at line {sp.lineno}")
        if not stmt.items:
            self.lower_body(stmt.body)
            return
        # Lower multi-item `with a as x, b as y:` / `async with a as x, b as y:` recursively cleanly
        item = stmt.items[0]
        rest_cls = ast.AsyncWith if is_async else ast.With
        rest_body: List[ast.stmt] = (
            [rest_cls(items=stmt.items[1:], body=stmt.body, lineno=stmt.lineno, col_offset=stmt.col_offset)]
            if len(stmt.items) > 1
            else list(stmt.body)
        )
        mgr = self._to_pyobj(self.lower_expr(item.context_expr), sp)
        enter_fn = self._new_tmp(IRType.PYOBJ, "w_enter")
        exit_fn = self._new_tmp(IRType.PYOBJ, "w_exit")
        entered = self._new_tmp(IRType.PYOBJ, "w_val")
        self._emit(GetAttr(dst=enter_fn, obj=mgr, attr="__aenter__" if is_async else "__enter__", span=sp))
        self._emit(GetAttr(dst=exit_fn, obj=mgr, attr="__aexit__" if is_async else "__exit__", span=sp))
        w_pfx = f"__with_{self._blk_counter}" if self.gen_state_slot is not None else None
        if w_pfx:
            self._gen_save(f"{w_pfx}_exit", exit_fn, sp)
        if is_async:
            enter_aw = self._new_tmp(IRType.PYOBJ, "aw_enter_coro")
            self._emit(CallPy(dst=enter_aw, callee=enter_fn, args=(), span=sp))
            entered = self._lower_awaitable(enter_aw, is_await=True, sp=sp)
        else:
            self._emit(CallPy(dst=entered, callee=enter_fn, args=(), span=sp))
        if item.optional_vars is not None:
            self._assign_target(item.optional_vars, entered, sp)

        # Build equivalent guarded `try: ... except: if not __exit__(*exc): raise` + normal exit
        outer_uw = self._cur_unwind()
        fin_rsn = self._new_tmp(IRType.INT64, "w_rsn")
        fin_ret = self._new_tmp(self.fn.return_type, "w_ret") if self.fn.return_type != IRType.VOID else None
        w_catch = self._new_block("with_exc", unwind_target=outer_uw)
        w_fin_exit = self._new_block("with_fin", unwind_target=outer_uw)
        w_done = self._new_block("with_done", unwind_target=outer_uw)
        w_body = self._new_block("with_body", unwind_target=w_catch.label)

        self.finally_stack.append(
            _FinallyFrame(
                entry_label=w_fin_exit.label,
                reason_slot=fin_rsn,
                ret_slot=fin_ret,
                loop_depth_at_entry=len(self.loop_stack),
                state_prefix=w_pfx,
            )
        )
        self._emit(Jump(target=w_body.label, span=sp))
        self._switch_block(w_body)
        self.unwind_stack.append(w_catch.label)
        self.lower_body(rest_body)
        self.unwind_stack.pop()
        self.finally_stack.pop()

        if not self._terminated():
            self._emit(CopyVal(dst=fin_rsn, src=self._new_int(0, sp), span=sp))
            if w_pfx:
                self._gen_save(f"{w_pfx}_rsn", fin_rsn, sp)
            self._emit(Jump(target=w_fin_exit.label, span=sp))

        # Normal/return/break/continue exit calls __[a]exit__(None, None, None)
        self._switch_block(w_fin_exit)
        if w_pfx:
            self._gen_load(f"{w_pfx}_exit", exit_fn, sp)
            self._gen_load(f"{w_pfx}_rsn", fin_rsn, sp)
        n1 = self._new_tmp(IRType.PYOBJ, "wn1")
        self._emit(ConstNone(dst=n1, span=sp))
        res_ok = self._new_tmp(IRType.PYOBJ, "wex_res")
        self._emit(CallPy(dst=res_ok, callee=exit_fn, args=(n1, n1, n1), span=sp))
        if is_async:
            self._lower_awaitable(res_ok, is_await=True, sp=sp)
            if w_pfx:
                self._gen_load(f"{w_pfx}_rsn", fin_rsn, sp)
        is_ret = self._new_tmp(IRType.BOOL, "w_isret")
        self._emit(ScalarCmp(dst=is_ret, op="==", lhs=fin_rsn, rhs=self._new_int(2, sp), span=sp))
        w_doret = self._new_block("w_doret", unwind_target=outer_uw)
        w_chkloop = self._new_block("w_chkloop", unwind_target=outer_uw)
        self._emit(Branch(cond=is_ret, true_target=w_doret.label, false_target=w_chkloop.label, span=sp))
        self._switch_block(w_doret)
        if w_pfx and fin_ret is not None:
            self._gen_load(f"{w_pfx}_ret", fin_ret, sp)
        self._emit_return_through_finally(fin_ret, sp)

        self._switch_block(w_chkloop)
        if self.loop_stack:
            cont_lbl, brk_lbl, target_fin_depth = self.loop_stack[-1]
            is_brk = self._new_tmp(IRType.BOOL, "w_isbrk")
            self._emit(ScalarCmp(dst=is_brk, op="==", lhs=fin_rsn, rhs=self._new_int(3, sp), span=sp))
            w_dobrk = self._new_block("w_dobrk", unwind_target=outer_uw)
            w_chkcont = self._new_block("w_chkcont", unwind_target=outer_uw)
            self._emit(Branch(cond=is_brk, true_target=w_dobrk.label, false_target=w_chkcont.label, span=sp))
            self._switch_block(w_dobrk)
            if len(self.finally_stack) > target_fin_depth:
                outer_f = self.finally_stack[-1]
                self._emit(CopyVal(dst=outer_f.reason_slot, src=self._new_int(3, sp), span=sp))
                if outer_f.state_prefix:
                    self._gen_save(f"{outer_f.state_prefix}_rsn", outer_f.reason_slot, sp)
                self._emit(Jump(target=outer_f.entry_label, span=sp))
            else:
                self._emit(Jump(target=brk_lbl, span=sp))

            self._switch_block(w_chkcont)
            is_cont = self._new_tmp(IRType.BOOL, "w_iscont")
            self._emit(ScalarCmp(dst=is_cont, op="==", lhs=fin_rsn, rhs=self._new_int(4, sp), span=sp))
            w_docont = self._new_block("w_docont", unwind_target=outer_uw)
            self._emit(Branch(cond=is_cont, true_target=w_docont.label, false_target=w_done.label, span=sp))
            self._switch_block(w_docont)
            if len(self.finally_stack) > target_fin_depth:
                outer_f = self.finally_stack[-1]
                self._emit(CopyVal(dst=outer_f.reason_slot, src=self._new_int(4, sp), span=sp))
                if outer_f.state_prefix:
                    self._gen_save(f"{outer_f.state_prefix}_rsn", outer_f.reason_slot, sp)
                self._emit(Jump(target=outer_f.entry_label, span=sp))
            else:
                self._emit(Jump(target=cont_lbl, span=sp))
        else:
            self._emit(Jump(target=w_done.label, span=sp))

        # Exception exit calls __[a]exit__(et, ev, etb)
        self._switch_block(w_catch)
        et = self._new_tmp(IRType.PYOBJ, "wet")
        ev = self._new_tmp(IRType.PYOBJ, "wev")
        etb = self._new_tmp(IRType.PYOBJ, "wetb")
        self._emit(FetchException(exc_type=et, exc_val=ev, exc_tb=etb, span=sp))
        if w_pfx:
            self._gen_load(f"{w_pfx}_exit", exit_fn, sp)
            self._gen_save(f"{w_pfx}_et", et, sp)
            self._gen_save(f"{w_pfx}_ev", ev, sp)
            self._gen_save(f"{w_pfx}_etb", etb, sp)
        sup_res = self._new_tmp(IRType.PYOBJ, "wsup")
        self._emit(CallPy(dst=sup_res, callee=exit_fn, args=(et, ev, etb), span=sp))
        if is_async:
            sup_res = self._lower_awaitable(sup_res, is_await=True, sp=sp)
            if w_pfx:
                self._gen_load(f"{w_pfx}_et", et, sp)
                self._gen_load(f"{w_pfx}_ev", ev, sp)
                self._gen_load(f"{w_pfx}_etb", etb, sp)
        sup_b = self._to_bool(sup_res, sp)
        w_reraise = self._new_block("with_reraise", unwind_target=outer_uw)
        self._emit(Branch(cond=sup_b, true_target=w_done.label, false_target=w_reraise.label, span=sp))
        self._switch_block(w_reraise)
        self._emit(RestoreException(exc_type=et, exc_val=ev, exc_tb=etb, span=sp))
        self._emit(Raise(exc=None, span=sp))

        self._switch_block(w_done)

    def _lower_binop_values(self, op_str: str, lhs: IRValue, rhs: IRValue, sp: SourceSpan) -> IRValue:
        if lhs.ir_type in (IRType.INT64, IRType.BOOL) and rhs.ir_type in (IRType.INT64, IRType.BOOL):
            if op_str in _SCALAR_INT_OPS:
                il = lhs if lhs.ir_type == IRType.INT64 else self._coerce(lhs, IRType.INT64, sp)
                ir_v = rhs if rhs.ir_type == IRType.INT64 else self._coerce(rhs, IRType.INT64, sp)
                dst = self._new_tmp(IRType.INT64, "iadd")
                self._emit(ScalarBinOp(dst=dst, op=op_str, lhs=il, rhs=ir_v, span=sp))
                return dst
        if op_str == "/" and lhs.ir_type.is_unboxed and rhs.ir_type.is_unboxed:
            fl = lhs if lhs.ir_type == IRType.FLOAT64 else self._coerce(lhs, IRType.FLOAT64, sp)
            fr = rhs if rhs.ir_type == IRType.FLOAT64 else self._coerce(rhs, IRType.FLOAT64, sp)
            dst = self._new_tmp(IRType.FLOAT64, "fdiv")
            self._emit(ScalarBinOp(dst=dst, op="/", lhs=fl, rhs=fr, span=sp))
            return dst
        if (lhs.ir_type == IRType.FLOAT64 or rhs.ir_type == IRType.FLOAT64) and lhs.ir_type.is_unboxed and rhs.ir_type.is_unboxed and op_str in _SCALAR_FLOAT_OPS:
            fl = lhs if lhs.ir_type == IRType.FLOAT64 else self._coerce(lhs, IRType.FLOAT64, sp)
            fr = rhs if rhs.ir_type == IRType.FLOAT64 else self._coerce(rhs, IRType.FLOAT64, sp)
            dst = self._new_tmp(IRType.FLOAT64, "fop")
            self._emit(ScalarBinOp(dst=dst, op=op_str, lhs=fl, rhs=fr, span=sp))
            return dst
        dst = self._new_tmp(IRType.PYOBJ, "pybin")
        self._emit(PyBinOp(dst=dst, op=op_str, lhs=self._to_pyobj(lhs, sp), rhs=self._to_pyobj(rhs, sp), span=sp))
        return dst

    def _lower_comprehension(self, expr: Union[ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp], sp: SourceSpan) -> IRValue:
        is_dict = isinstance(expr, ast.DictComp)
        is_set = isinstance(expr, ast.SetComp)
        if is_dict:
            acc = self._new_tmp(IRType.PYOBJ, "comp_d")
            self._emit(MakeDict(dst=acc, pairs=(), span=sp))
        elif is_set:
            acc = self._new_tmp(IRType.PYOBJ, "comp_s")
            self._emit(MakeSet(dst=acc, items=(), span=sp))
        else:
            acc = self._new_tmp(IRType.PYOBJ, "comp_l")
            self._emit(MakeList(dst=acc, items=(), span=sp))

        add_fn = self._new_tmp(IRType.PYOBJ, "comp_addfn")
        if is_set:
            self._emit(GetAttr(dst=add_fn, obj=acc, attr="add", span=sp))
        elif not is_dict:
            self._emit(GetAttr(dst=add_fn, obj=acc, attr="append", span=sp))

        # Preserve outer shadowed loop vars cleanly via tmp save/restore or isolated comp vars
        saved_vars: List[Tuple[str, Optional[IRValue]]] = []

        def _lower_gen_chain(gens: List[ast.comprehension]) -> None:
            if not gens:
                if is_dict:
                    assert isinstance(expr, ast.DictComp)
                    kv = self._to_pyobj(self.lower_expr(expr.key), sp)
                    vv = self._to_pyobj(self.lower_expr(expr.value), sp)
                    self._emit(SetItem(obj=acc, key=kv, value=vv, span=sp))
                else:
                    assert not isinstance(expr, ast.DictComp)
                    ev = self._to_pyobj(self.lower_expr(expr.elt), sp)
                    dummy = self._new_tmp(IRType.PYOBJ, "comp_ret")
                    self._emit(CallPy(dst=dummy, callee=add_fn, args=(ev,), span=sp))
                return

            g = gens[0]
            iter_src = self._to_pyobj(self.lower_expr(g.iter), sp)
            it_v = self._new_tmp(IRType.PYOBJ, "comp_it")
            item_v = self._new_tmp(IRType.PYOBJ, "comp_item")
            self._emit(GetIter(dst=it_v, iterable=iter_src, span=sp))

            hdr = self._new_block("comp_hdr")
            body = self._new_block("comp_body")
            end = self._new_block("comp_end")
            self._emit(Jump(target=hdr.label, span=sp))
            self._switch_block(hdr)
            self._emit(IterNext(dst=item_v, iterator=it_v, body_target=body.label, exit_target=end.label, span=sp))
            self._switch_block(body)
            # Assign loop target in local comp binding without clobbering module globals
            if isinstance(g.target, ast.Name):
                tname = g.target.id
                saved_vars.append((tname, self.vars.get(tname)))
                comp_slot = self.fn.new_slot(f"_comp_{tname}_{self._blk_counter}", IRType.PYOBJ)
                self.vars[tname] = comp_slot
                self._emit(CopyVal(dst=comp_slot, src=item_v, span=sp))
            else:
                self._assign_target(g.target, item_v, sp)

            for if_cond in g.ifs:
                c = self._to_bool(self.lower_expr(if_cond), sp)
                ok_if = self._new_block("comp_if_ok")
                self._emit(Branch(cond=c, true_target=ok_if.label, false_target=hdr.label, span=sp))
                self._switch_block(ok_if)

            _lower_gen_chain(gens[1:])
            if not self._terminated():
                self._emit(Jump(target=hdr.label, span=sp))
            self._switch_block(end)

        _lower_gen_chain(expr.generators)
        for name, prev in reversed(saved_vars):
            if prev is None:
                self.vars.pop(name, None)
            else:
                self.vars[name] = prev
        return acc

    def lower_expr(self, expr: ast.expr) -> IRValue:
        sp = self._span(expr)
        if isinstance(expr, ast.Constant):
            if expr.value is None:
                v = self._new_tmp(IRType.PYOBJ, "none")
                self._emit(ConstNone(dst=v, span=sp))
                return v
            if isinstance(expr.value, bool):
                v = self._new_tmp(IRType.BOOL, "b")
                self._emit(ConstBool(dst=v, value=expr.value, span=sp))
                return v
            if isinstance(expr.value, int):
                if _INT64_MIN <= expr.value <= _INT64_MAX:
                    v = self._new_tmp(IRType.INT64, "i")
                    self._emit(ConstInt(dst=v, value=expr.value, span=sp))
                    return v
                int_bi = self._new_tmp(IRType.PYOBJ, "bigi_bi")
                self._emit(GetGlobal(dst=int_bi, name="int", span=sp))
                s_v = self._new_tmp(IRType.PYOBJ, "bigi_s")
                self._emit(ConstStr(dst=s_v, value=str(expr.value), span=sp))
                dst = self._new_tmp(IRType.PYOBJ, "bigi")
                self._emit(CallPy(dst=dst, callee=int_bi, args=(s_v,), span=sp))
                return dst
            if isinstance(expr.value, float):
                v = self._new_tmp(IRType.FLOAT64, "f")
                self._emit(ConstFloat(dst=v, value=expr.value, span=sp))
                return v
            if isinstance(expr.value, str):
                needs_decode = "\x00" in expr.value
                if not needs_decode:
                    try:
                        expr.value.encode("utf-8")
                    except UnicodeEncodeError:
                        needs_decode = True
                if needs_decode:
                    wtf = expr.value.encode("utf-8", errors="surrogatepass")
                    by = self._new_tmp(IRType.PYOBJ, "sb")
                    self._emit(ConstBytes(dst=by, value=wtf, span=sp))
                    dec = self._new_tmp(IRType.PYOBJ, "dec")
                    self._emit(GetAttr(dst=dec, obj=by, attr="decode", span=sp))
                    u8 = self._new_tmp(IRType.PYOBJ, "u8")
                    self._emit(ConstStr(dst=u8, value="utf-8", span=sp))
                    spass = self._new_tmp(IRType.PYOBJ, "spass")
                    self._emit(ConstStr(dst=spass, value="surrogatepass", span=sp))
                    v = self._new_tmp(IRType.PYOBJ, "s_sur")
                    self._emit(CallPy(dst=v, callee=dec, args=(u8, spass), span=sp))
                    return v
                v = self._new_tmp(IRType.PYOBJ, "s")
                self._emit(ConstStr(dst=v, value=expr.value, span=sp))
                return v
            if isinstance(expr.value, bytes):
                v = self._new_tmp(IRType.PYOBJ, "by")
                self._emit(ConstBytes(dst=v, value=expr.value, span=sp))
                return v
            if isinstance(expr.value, complex):
                v = self._new_tmp(IRType.PYOBJ, "cplx")
                cfn = self._new_tmp(IRType.PYOBJ, "cplx_fn")
                self._emit(GetGlobal(dst=cfn, name="complex", span=sp))
                re_f = self._new_tmp(IRType.FLOAT64, "cre")
                self._emit(ConstFloat(dst=re_f, value=float(expr.value.real), span=sp))
                im_f = self._new_tmp(IRType.FLOAT64, "cim")
                self._emit(ConstFloat(dst=im_f, value=float(expr.value.imag), span=sp))
                self._emit(CallPy(dst=v, callee=cfn, args=(self._box(re_f, sp), self._box(im_f, sp)), span=sp))
                return v
            if expr.value is Ellipsis:
                v = self._new_tmp(IRType.PYOBJ, "ell")
                self._emit(GetGlobal(dst=v, name="Ellipsis", span=sp))
                return v
            raise IRVerificationError(f"Unsupported constant {type(expr.value).__name__} at line {sp.lineno}")

        if isinstance(expr, ast.Name):
            for tp_map in reversed(self._type_param_stack):
                if expr.id in tp_map:
                    return tp_map[expr.id]
            if (
                self.class_ns_slot is not None
                and expr.id in self.scope_info.locals
                and expr.id not in self.scope_info.globals
                and expr.id not in self.scope_info.nonlocals
            ):
                k = self._new_tmp(IRType.PYOBJ, f"cnk_{expr.id}")
                self._emit(ConstStr(dst=k, value=expr.id, span=sp))
                in_ns = self._new_tmp(IRType.BOOL, "cn_hit")
                self._emit(PyContains(dst=in_ns, item=k, container=self.class_ns_slot, negate=False, span=sp))
                hit_b = self._new_block("cn_take")
                miss_b = self._new_block("cn_miss")
                end_b = self._new_block("cn_done")
                res = self._new_tmp(IRType.PYOBJ, f"cn_{expr.id}")
                self._emit(Branch(cond=in_ns, true_target=hit_b.label, false_target=miss_b.label, span=sp))
                self._switch_block(hit_b)
                got_ns = self._new_tmp(IRType.PYOBJ, "cn_val")
                self._emit(GetItem(dst=got_ns, obj=self.class_ns_slot, key=k, span=sp))
                self._emit(CopyVal(dst=res, src=got_ns, span=sp))
                self._emit(Jump(target=end_b.label, span=sp))
                self._switch_block(miss_b)
                if expr.id in self.free_cell_slots:
                    fb = self._new_tmp(IRType.PYOBJ, f"cf_{expr.id}")
                    self._emit(GetItem(dst=fb, obj=self.free_cell_slots[expr.id], key=self._box(self._new_int(0, sp), sp), span=sp))
                else:
                    fb = self._new_tmp(IRType.PYOBJ, f"gl_{expr.id}")
                    self._emit(GetGlobal(dst=fb, name=expr.id, span=sp))
                self._emit(CopyVal(dst=res, src=fb, span=sp))
                self._emit(Jump(target=end_b.label, span=sp))
                self._switch_block(end_b)
                return res
            if expr.id in self.free_cell_slots:
                res = self._new_tmp(IRType.PYOBJ, f"cf_{expr.id}")
                self._emit(GetItem(dst=res, obj=self.free_cell_slots[expr.id], key=self._box(self._new_int(0, sp), sp), span=sp))
                return res
            if expr.id in self.cell_slots:
                res = self._new_tmp(IRType.PYOBJ, f"cl_{expr.id}")
                self._emit(GetItem(dst=res, obj=self.cell_slots[expr.id], key=self._box(self._new_int(0, sp), sp), span=sp))
                return res
            if self.gen_state_slot is not None and expr.id in self.scope_info.locals and expr.id not in self.scope_info.globals and expr.id not in self.scope_info.nonlocals:
                k = self._new_tmp(IRType.PYOBJ, f"gvk_l_{expr.id}")
                self._emit(ConstStr(dst=k, value=f"__v_{expr.id}", span=sp))
                res = self._new_tmp(IRType.PYOBJ, f"gv_{expr.id}")
                self._emit(GetItem(dst=res, obj=self.gen_state_slot, key=k, span=sp))
                return res
            if expr.id in self.vars and expr.id not in self.scope_info.globals and expr.id not in self.scope_info.nonlocals:
                return self.vars[expr.id]
            if expr.id in self.lowerer.top_ast_func_map and self.is_module_init:
                v = self._new_tmp(IRType.PYOBJ, f"fref_{expr.id}")
                self._emit(MakeFuncRef(dst=v, func_name=self.lowerer.top_ast_func_map[expr.id], span=sp))
                return v
            v = self._new_tmp(IRType.PYOBJ, f"gl_{expr.id}")
            self._emit(GetGlobal(dst=v, name=expr.id, span=sp))
            return v

        if isinstance(expr, ast.Lambda):
            return self._lower_callable_def(
                func_name=f"lambda_{sp.lineno}_{sp.col_offset}",
                py_name="<lambda>",
                args_spec=expr.args,
                body=[ast.Return(value=expr.body, lineno=expr.lineno, col_offset=expr.col_offset)],
                returns=None,
                decorators=(),
                scope_key_id=id(expr),
                is_lambda=True,
                sp=sp,
            )

        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            return self._lower_comprehension(expr, sp)

        if isinstance(expr, ast.UnaryOp):
            if (
                isinstance(expr.op, ast.USub)
                and isinstance(expr.operand, ast.Constant)
                and isinstance(expr.operand.value, int)
                and not isinstance(expr.operand.value, bool)
                and _INT64_MIN <= -expr.operand.value <= _INT64_MAX
            ):
                v = self._new_tmp(IRType.INT64, "i")
                self._emit(ConstInt(dst=v, value=-expr.operand.value, span=sp))
                return v
            op_str = _AST_UNARY_MAP[type(expr.op)]
            inner = self.lower_expr(expr.operand)
            if op_str == "not":
                b = self._to_bool(inner, sp)
                res = self._new_tmp(IRType.BOOL, "not")
                self._emit(ScalarUnaryOp(dst=res, op="not", operand=b, span=sp))
                return res
            if op_str in ("-", "~") and inner.ir_type == IRType.INT64:
                res = self._new_tmp(IRType.INT64, "un")
                self._emit(ScalarUnaryOp(dst=res, op=op_str, operand=inner, span=sp))
                return res
            if op_str == "-" and inner.ir_type == IRType.FLOAT64:
                res = self._new_tmp(IRType.FLOAT64, "fun")
                self._emit(ScalarUnaryOp(dst=res, op="-", operand=inner, span=sp))
                return res
            res = self._new_tmp(IRType.PYOBJ, "pyun")
            self._emit(PyUnaryOp(dst=res, op=op_str, operand=self._to_pyobj(inner, sp), span=sp))
            return res

        if isinstance(expr, ast.BinOp):
            lhs = self.lower_expr(expr.left)
            rhs = self.lower_expr(expr.right)
            return self._lower_binop_values(_AST_BINOP_MAP[type(expr.op)], lhs, rhs, sp)

        if isinstance(expr, ast.Compare):
            lhs = self.lower_expr(expr.left)
            if len(expr.ops) == 1:
                rhs = self.lower_expr(expr.comparators[0])
                op_node = expr.ops[0]
                if isinstance(op_node, (ast.Is, ast.IsNot)):
                    res = self._new_tmp(IRType.BOOL, "is")
                    self._emit(
                        PyIs(
                            dst=res,
                            lhs=self._to_pyobj(lhs, sp),
                            rhs=self._to_pyobj(rhs, sp),
                            negate=isinstance(op_node, ast.IsNot),
                            span=sp,
                        )
                    )
                    return res
                if isinstance(op_node, (ast.In, ast.NotIn)):
                    res = self._new_tmp(IRType.BOOL, "in")
                    self._emit(
                        PyContains(
                            dst=res,
                            item=self._to_pyobj(lhs, sp),
                            container=self._to_pyobj(rhs, sp),
                            negate=isinstance(op_node, ast.NotIn),
                            span=sp,
                        )
                    )
                    return res
                op_str = _AST_CMP_MAP.get(type(op_node))
                if op_str and lhs.ir_type == rhs.ir_type and lhs.ir_type in (IRType.INT64, IRType.FLOAT64, IRType.BOOL):
                    res = self._new_tmp(IRType.BOOL, "cmp")
                    self._emit(ScalarCmp(dst=res, op=op_str, lhs=lhs, rhs=rhs, span=sp))
                    return res
                if op_str:
                    res = self._new_tmp(IRType.BOOL, "pycmp")
                    self._emit(PyCompare(dst=res, op=op_str, lhs=self._to_pyobj(lhs, sp), rhs=self._to_pyobj(rhs, sp), span=sp))
                    return res

            cur_lhs = lhs
            res_bool = self._new_tmp(IRType.BOOL, "ccmp_acc")
            end_blk = self._new_block("cmp_end")
            for idx, (op_node, comp_node) in enumerate(zip(expr.ops, expr.comparators)):
                rhs = self.lower_expr(comp_node)
                if isinstance(op_node, (ast.Is, ast.IsNot)):
                    step_b = self._new_tmp(IRType.BOOL, "cis")
                    self._emit(PyIs(dst=step_b, lhs=self._to_pyobj(cur_lhs, sp), rhs=self._to_pyobj(rhs, sp), negate=isinstance(op_node, ast.IsNot), span=sp))
                elif isinstance(op_node, (ast.In, ast.NotIn)):
                    step_b = self._new_tmp(IRType.BOOL, "cin")
                    self._emit(PyContains(dst=step_b, item=self._to_pyobj(cur_lhs, sp), container=self._to_pyobj(rhs, sp), negate=isinstance(op_node, ast.NotIn), span=sp))
                else:
                    step_b = self._new_tmp(IRType.BOOL, "ccmp")
                    self._emit(PyCompare(dst=step_b, op=_AST_CMP_MAP[type(op_node)], lhs=self._to_pyobj(cur_lhs, sp), rhs=self._to_pyobj(rhs, sp), span=sp))
                self._emit(CopyVal(dst=res_bool, src=step_b, span=sp))
                if idx + 1 < len(expr.ops):
                    nxt_blk = self._new_block("cmp_nxt")
                    self._emit(Branch(cond=step_b, true_target=nxt_blk.label, false_target=end_blk.label, span=sp))
                    self._switch_block(nxt_blk)
                cur_lhs = rhs
            self._emit(Jump(target=end_blk.label, span=sp))
            self._switch_block(end_blk)
            return res_bool

        if isinstance(expr, ast.BoolOp):
            is_and = isinstance(expr.op, ast.And)
            res_slot = self._new_tmp(IRType.PYOBJ, "boolop")
            end_blk = self._new_block("bool_end")
            for idx, val_node in enumerate(expr.values):
                val = self._to_pyobj(self.lower_expr(val_node), sp)
                self._emit(CopyVal(dst=res_slot, src=val, span=sp))
                if idx + 1 < len(expr.values):
                    cond = self._to_bool(val, sp)
                    nxt_blk = self._new_block("bool_next")
                    if is_and:
                        self._emit(Branch(cond=cond, true_target=nxt_blk.label, false_target=end_blk.label, span=sp))
                    else:
                        self._emit(Branch(cond=cond, true_target=end_blk.label, false_target=nxt_blk.label, span=sp))
                    self._switch_block(nxt_blk)
            self._emit(Jump(target=end_blk.label, span=sp))
            self._switch_block(end_blk)
            return res_slot

        if isinstance(expr, ast.IfExp):
            cond = self._to_bool(self.lower_expr(expr.test), sp)
            res_slot = self._new_tmp(IRType.PYOBJ, "ifexp")
            t_blk = self._new_block("ifexp_t")
            f_blk = self._new_block("ifexp_f")
            m_blk = self._new_block("ifexp_m")
            self._emit(Branch(cond=cond, true_target=t_blk.label, false_target=f_blk.label, span=sp))
            self._switch_block(t_blk)
            tv = self._to_pyobj(self.lower_expr(expr.body), sp)
            self._emit(CopyVal(dst=res_slot, src=tv, span=sp))
            self._emit(Jump(target=m_blk.label, span=sp))
            self._switch_block(f_blk)
            fv = self._to_pyobj(self.lower_expr(expr.orelse), sp)
            self._emit(CopyVal(dst=res_slot, src=fv, span=sp))
            self._emit(Jump(target=m_blk.label, span=sp))
            self._switch_block(m_blk)
            return res_slot

        if isinstance(expr, ast.Attribute):
            obj = self._to_pyobj(self.lower_expr(expr.value), sp)
            dst = self._new_tmp(IRType.PYOBJ, f"attr_{expr.attr}")
            self._emit(GetAttr(dst=dst, obj=obj, attr=expr.attr, span=sp))
            return dst

        if isinstance(expr, ast.Subscript):
            obj = self._to_pyobj(self.lower_expr(expr.value), sp)
            key = self._to_pyobj(self.lower_expr(_unwrap_slice(expr.slice)), sp)
            dst = self._new_tmp(IRType.PYOBJ, "sub")
            self._emit(GetItem(dst=dst, obj=obj, key=key, span=sp))
            return dst

        if isinstance(expr, ast.Slice):
            def _opt_part(part: Optional[ast.expr]) -> IRValue:
                if part is None:
                    nv = self._new_tmp(IRType.PYOBJ, "slnone")
                    self._emit(ConstNone(dst=nv, span=sp))
                    return nv
                return self._to_pyobj(self.lower_expr(part), sp)

            slice_bi = self._new_tmp(IRType.PYOBJ, "slice_bi")
            self._emit(GetGlobal(dst=slice_bi, name="slice", span=sp))
            dst = self._new_tmp(IRType.PYOBJ, "slice")
            self._emit(
                CallPy(
                    dst=dst,
                    callee=slice_bi,
                    args=(_opt_part(expr.lower), _opt_part(expr.upper), _opt_part(expr.step)),
                    span=sp,
                )
            )
            return dst

        if isinstance(expr, ast.Tuple):
            if any(isinstance(e, ast.Starred) for e in expr.elts):
                tmp_lst = self._lower_starred_list(expr.elts, sp)
                tup_bi = self._new_tmp(IRType.PYOBJ, "tup_bi")
                self._emit(GetGlobal(dst=tup_bi, name="tuple", span=sp))
                dst = self._new_tmp(IRType.PYOBJ, "tup")
                self._emit(CallPy(dst=dst, callee=tup_bi, args=(tmp_lst,), span=sp))
                return dst
            items = tuple(self._to_pyobj(self.lower_expr(e), sp) for e in expr.elts)
            dst = self._new_tmp(IRType.PYOBJ, "tup")
            self._emit(MakeTuple(dst=dst, items=items, span=sp))
            return dst

        if isinstance(expr, ast.List):
            if any(isinstance(e, ast.Starred) for e in expr.elts):
                return self._lower_starred_list(expr.elts, sp)
            items = tuple(self._to_pyobj(self.lower_expr(e), sp) for e in expr.elts)
            dst = self._new_tmp(IRType.PYOBJ, "lst")
            self._emit(MakeList(dst=dst, items=items, span=sp))
            return dst

        if isinstance(expr, ast.Set):
            items = tuple(self._to_pyobj(self.lower_expr(e), sp) for e in expr.elts if not isinstance(e, ast.Starred))
            dst = self._new_tmp(IRType.PYOBJ, "set")
            self._emit(MakeSet(dst=dst, items=items, span=sp))
            if any(isinstance(e, ast.Starred) for e in expr.elts):
                upd_fn = self._new_tmp(IRType.PYOBJ, "stupd")
                self._emit(GetAttr(dst=upd_fn, obj=dst, attr="update", span=sp))
                for e in expr.elts:
                    if isinstance(e, ast.Starred):
                        dummy = self._new_tmp(IRType.PYOBJ, "sdum")
                        self._emit(CallPy(dst=dummy, callee=upd_fn, args=(self._to_pyobj(self.lower_expr(e.value), sp),), span=sp))
            return dst

        if isinstance(expr, ast.Dict):
            pairs: List[Tuple[Optional[IRValue], IRValue]] = []
            for k, v in zip(expr.keys, expr.values):
                kv = None if k is None else self._to_pyobj(self.lower_expr(k), sp)
                pairs.append((kv, self._to_pyobj(self.lower_expr(v), sp)))
            dst = self._new_tmp(IRType.PYOBJ, "dct")
            self._emit(MakeDict(dst=dst, pairs=tuple(pairs), span=sp))
            return dst

        if isinstance(expr, ast.Call):
            # Lower bare `globals()` directly to the compiled module's `__dict__`
            if (
                isinstance(expr.func, ast.Name)
                and expr.func.id == "globals"
                and not expr.args
                and not expr.keywords
                and "globals" not in self.vars
                and "globals" not in self.cell_slots
                and "globals" not in self.free_cell_slots
            ):
                mod_v = self._new_tmp(IRType.PYOBJ, "gmod")
                self._emit(GetModuleObj(dst=mod_v, span=sp))
                gdict = self._new_tmp(IRType.PYOBJ, "gdict")
                self._emit(GetAttr(dst=gdict, obj=mod_v, attr="__dict__", span=sp))
                return gdict

            # Rewrite bare Python 3 `super()` to explicit `super(__class__, self)`
            if (
                isinstance(expr.func, ast.Name)
                and expr.func.id == "super"
                and not expr.args
                and not expr.keywords
                and self.fn.user_params
            ):
                cls_cell_v = self.lower_expr(ast.Name(id="__class__", ctx=ast.Load(), lineno=expr.lineno, col_offset=expr.col_offset))
                self_arg = self._to_pyobj(self.fn.user_params[0], sp)
                super_bi = self._new_tmp(IRType.PYOBJ, "sup_bi")
                self._emit(GetGlobal(dst=super_bi, name="super", span=sp))
                dst = self._new_tmp(IRType.PYOBJ, "superobj")
                self._emit(CallPy(dst=dst, callee=super_bi, args=(cls_cell_v, self_arg), span=sp))
                return dst

            has_star = any(isinstance(a, ast.Starred) for a in expr.args) or any(k.arg is None for k in expr.keywords)
            if (
                isinstance(expr.func, ast.Name)
                and expr.func.id in ("float", "bool", "int", "abs", "min", "max")
                and expr.func.id not in self.vars
                and expr.func.id not in self.cell_slots
                and expr.func.id not in self.free_cell_slots
                and not self.is_module_init
                and self.class_ns_slot is None
                and expr.func.id not in self.lowerer.top_ast_func_map
                and not expr.keywords
                and not has_star
            ):
                bname = expr.func.id
                if bname == "float" and len(expr.args) == 1:
                    av = self.lower_expr(expr.args[0])
                    if av.ir_type.is_unboxed:
                        return self._coerce(av, IRType.FLOAT64, sp)
                elif bname == "bool" and len(expr.args) <= 1:
                    if not expr.args:
                        bv = self._new_tmp(IRType.BOOL, "bfalse")
                        self._emit(ConstBool(dst=bv, value=False, span=sp))
                        return bv
                    return self._to_bool(self.lower_expr(expr.args[0]), sp)
                elif bname == "int" and len(expr.args) == 1:
                    av = self.lower_expr(expr.args[0])
                    if av.ir_type in (IRType.INT64, IRType.BOOL):
                        return self._coerce(av, IRType.INT64, sp)
                elif bname == "abs" and len(expr.args) == 1:
                    av = self.lower_expr(expr.args[0])
                    if av.ir_type == IRType.BOOL:
                        return self._coerce(av, IRType.INT64, sp)
                    if av.ir_type in (IRType.INT64, IRType.FLOAT64):
                        zero = self._new_tmp(av.ir_type, "az")
                        self._emit(ConstInt(dst=zero, value=0, span=sp) if av.ir_type == IRType.INT64 else ConstFloat(dst=zero, value=0.0, span=sp))
                        is_neg = self._new_tmp(IRType.BOOL, "aneg")
                        self._emit(ScalarCmp(dst=is_neg, op="<", lhs=av, rhs=zero, span=sp))
                        out_v = self._new_tmp(av.ir_type, "abs")
                        t_b = self._new_block("abs_neg")
                        f_b = self._new_block("abs_pos")
                        e_b = self._new_block("abs_end")
                        self._emit(Branch(cond=is_neg, true_target=t_b.label, false_target=f_b.label, span=sp))
                        self._switch_block(t_b)
                        neg_v = self._new_tmp(av.ir_type, "anegv")
                        self._emit(ScalarUnaryOp(dst=neg_v, op="-", operand=av, span=sp))
                        self._emit(CopyVal(dst=out_v, src=neg_v, span=sp))
                        self._emit(Jump(target=e_b.label, span=sp))
                        self._switch_block(f_b)
                        self._emit(CopyVal(dst=out_v, src=av, span=sp))
                        self._emit(Jump(target=e_b.label, span=sp))
                        self._switch_block(e_b)
                        return out_v
                elif bname in ("min", "max") and len(expr.args) == 2:
                    av = self.lower_expr(expr.args[0])
                    bv = self.lower_expr(expr.args[1])
                    if av.ir_type == bv.ir_type and av.ir_type in (IRType.INT64, IRType.FLOAT64):
                        cmp_op = "<" if bname == "min" else ">"
                        cond = self._new_tmp(IRType.BOOL, "mm_c")
                        self._emit(ScalarCmp(dst=cond, op=cmp_op, lhs=av, rhs=bv, span=sp))
                        out_v = self._new_tmp(av.ir_type, "mm_r")
                        t_b = self._new_block("mm_t")
                        f_b = self._new_block("mm_f")
                        e_b = self._new_block("mm_e")
                        self._emit(Branch(cond=cond, true_target=t_b.label, false_target=f_b.label, span=sp))
                        self._switch_block(t_b)
                        self._emit(CopyVal(dst=out_v, src=av, span=sp))
                        self._emit(Jump(target=e_b.label, span=sp))
                        self._switch_block(f_b)
                        self._emit(CopyVal(dst=out_v, src=bv, span=sp))
                        self._emit(Jump(target=e_b.label, span=sp))
                        self._switch_block(e_b)
                        return out_v

            if (
                isinstance(expr.func, ast.Name)
                and expr.func.id in self.lowerer.top_ast_func_map
                and expr.func.id not in self.vars
                and expr.func.id not in self.cell_slots
                and expr.func.id not in self.free_cell_slots
                and not expr.keywords
                and not has_star
            ):
                ir_name = self.lowerer.top_ast_func_map[expr.func.id]
                param_types, ret_type = self.lowerer.top_func_signatures[expr.func.id]
                if len(expr.args) == len(param_types):
                    coerced_args = tuple(
                        self._coerce(self.lower_expr(a), pt, sp)
                        for a, pt in zip(expr.args, param_types)
                    )
                    if ret_type == IRType.VOID:
                        self._emit(CallNative(dst=None, func_name=ir_name, args=coerced_args, span=sp))
                        none_v = self._new_tmp(IRType.PYOBJ, "voidret")
                        self._emit(ConstNone(dst=none_v, span=sp))
                        return none_v
                    dst = self._new_tmp(ret_type, f"nret_{expr.func.id}")
                    self._emit(CallNative(dst=dst, func_name=ir_name, args=coerced_args, span=sp))
                    return dst

            callee = self._to_pyobj(self.lower_expr(expr.func), sp)
            dst = self._new_tmp(IRType.PYOBJ, "call")
            if has_star:
                star_args = tuple(
                    (True, self._to_pyobj(self.lower_expr(a.value), sp))
                    if isinstance(a, ast.Starred)
                    else (False, self._to_pyobj(self.lower_expr(a), sp))
                    for a in expr.args
                )
                kw_parts = tuple(
                    (kw.arg, self._to_pyobj(self.lower_expr(kw.value), sp)) for kw in expr.keywords
                )
                self._emit(
                    CallPy(dst=dst, callee=callee, star_args=star_args, kw_parts=kw_parts, span=sp)
                )
            else:
                pos_args = tuple(self._to_pyobj(self.lower_expr(a), sp) for a in expr.args)
                kw_pairs = tuple((kw.arg or "", self._to_pyobj(self.lower_expr(kw.value), sp)) for kw in expr.keywords)
                self._emit(CallPy(dst=dst, callee=callee, args=pos_args, kwargs=kw_pairs, span=sp))
            return dst

        if isinstance(expr, ast.JoinedStr):
            acc: Optional[IRValue] = None
            str_bi = self._new_tmp(IRType.PYOBJ, "fstr_str")
            for part in expr.values:
                if isinstance(part, ast.Constant):
                    piece = self._to_pyobj(self.lower_expr(part), sp)
                elif isinstance(part, ast.FormattedValue):
                    val = self._to_pyobj(self.lower_expr(part.value), sp)
                    if part.conversion == 114:  # !r
                        conv_fn = self._new_tmp(IRType.PYOBJ, "fconv_r")
                        self._emit(GetGlobal(dst=conv_fn, name="repr", span=sp))
                        c_val = self._new_tmp(IRType.PYOBJ, "fcv")
                        self._emit(CallPy(dst=c_val, callee=conv_fn, args=(val,), span=sp))
                        val = c_val
                    elif part.conversion == 115:  # !s
                        conv_fn = self._new_tmp(IRType.PYOBJ, "fconv_s")
                        self._emit(GetGlobal(dst=conv_fn, name="str", span=sp))
                        c_val = self._new_tmp(IRType.PYOBJ, "fcv")
                        self._emit(CallPy(dst=c_val, callee=conv_fn, args=(val,), span=sp))
                        val = c_val
                    elif part.conversion == 97:  # !a
                        conv_fn = self._new_tmp(IRType.PYOBJ, "fconv_a")
                        self._emit(GetGlobal(dst=conv_fn, name="ascii", span=sp))
                        c_val = self._new_tmp(IRType.PYOBJ, "fcv")
                        self._emit(CallPy(dst=c_val, callee=conv_fn, args=(val,), span=sp))
                        val = c_val
                    if part.format_spec is not None:
                        spec_val = self._to_pyobj(self.lower_expr(part.format_spec), sp)
                        fmt_bi = self._new_tmp(IRType.PYOBJ, "fstr_fmt")
                        self._emit(GetGlobal(dst=fmt_bi, name="format", span=sp))
                        piece = self._new_tmp(IRType.PYOBJ, "fpiece")
                        self._emit(CallPy(dst=piece, callee=fmt_bi, args=(val, spec_val), span=sp))
                    else:
                        self._emit(GetGlobal(dst=str_bi, name="str", span=sp))
                        piece = self._new_tmp(IRType.PYOBJ, "fpiece")
                        self._emit(CallPy(dst=piece, callee=str_bi, args=(val,), span=sp))
                else:
                    raise IRVerificationError(f"Unsupported f-string part at line {sp.lineno}")
                if acc is None:
                    acc = piece
                else:
                    joined = self._new_tmp(IRType.PYOBJ, "fjoin")
                    self._emit(PyBinOp(dst=joined, op="+", lhs=acc, rhs=piece, span=sp))
                    acc = joined
            if acc is None:
                acc = self._new_tmp(IRType.PYOBJ, "fempty")
                self._emit(ConstStr(dst=acc, value="", span=sp))
            return acc

        if _AST_TEMPLATE_STR is not None and isinstance(expr, _AST_TEMPLATE_STR):
            tl_mod = self._new_tmp(IRType.PYOBJ, "tstr_mod")
            self._emit(
                ImportModule(
                    dst=tl_mod,
                    module_name="string.templatelib",
                    from_list=("Template", "Interpolation"),
                    level=0,
                    span=sp,
                )
            )
            tpl_cls = self._new_tmp(IRType.PYOBJ, "tstr_cls")
            int_cls = self._new_tmp(IRType.PYOBJ, "tstr_icls")
            self._emit(GetAttr(dst=tpl_cls, obj=tl_mod, attr="Template", span=sp))
            self._emit(GetAttr(dst=int_cls, obj=tl_mod, attr="Interpolation", span=sp))
            tpl_args: List[IRValue] = []
            for part in expr.values:
                if isinstance(part, ast.Constant):
                    tpl_args.append(self._to_pyobj(self.lower_expr(part), sp))
                elif _AST_INTERPOLATION is not None and isinstance(part, _AST_INTERPOLATION):
                    iv = self._to_pyobj(self.lower_expr(part.value), sp)
                    i_expr = self._new_tmp(IRType.PYOBJ, "tstr_expr")
                    self._emit(ConstStr(dst=i_expr, value=part.str, span=sp))
                    conv_char = {114: "r", 115: "s", 97: "a"}.get(part.conversion)
                    i_conv = self._new_tmp(IRType.PYOBJ, "tstr_conv")
                    if conv_char is not None:
                        self._emit(ConstStr(dst=i_conv, value=conv_char, span=sp))
                    else:
                        self._emit(ConstNone(dst=i_conv, span=sp))
                    if part.format_spec is not None:
                        i_fmt = self._to_pyobj(self.lower_expr(part.format_spec), sp)
                    else:
                        i_fmt = self._new_tmp(IRType.PYOBJ, "tstr_fmt")
                        self._emit(ConstStr(dst=i_fmt, value="", span=sp))
                    interp_obj = self._new_tmp(IRType.PYOBJ, "tstr_interp")
                    self._emit(
                        CallPy(
                            dst=interp_obj,
                            callee=int_cls,
                            args=(iv, i_expr, i_conv, i_fmt),
                            span=sp,
                        )
                    )
                    tpl_args.append(interp_obj)
                else:
                    raise IRVerificationError(f"Unsupported t-string part at line {sp.lineno}")
            tpl_res = self._new_tmp(IRType.PYOBJ, "tstr_res")
            self._emit(CallPy(dst=tpl_res, callee=tpl_cls, args=tuple(tpl_args), span=sp))
            return tpl_res

        if isinstance(expr, ast.NamedExpr):
            val = self.lower_expr(expr.value)
            self._assign_name(expr.target.id, val, sp)
            return val

        if isinstance(expr, ast.Yield):
            if self.gen_state_slot is None:
                raise IRVerificationError(f"'yield' outside generator function at line {sp.lineno}")
            if expr.value is not None:
                yv = self._to_pyobj(self.lower_expr(expr.value), sp)
            else:
                yv = self._new_tmp(IRType.PYOBJ, "ynone")
                self._emit(ConstNone(dst=yv, span=sp))
            if self.is_async_gen:
                agk = self._new_tmp(IRType.PYOBJ, "agk_y")
                self._emit(ConstStr(dst=agk, value="__ag_kind__", span=sp))
                self._emit(SetItem(obj=self.gen_state_slot, key=agk, value=self._box(self._new_int(1, sp), sp), span=sp))
            self._gen_uid += 1
            yid = self._gen_uid
            pc_k = self._new_tmp(IRType.PYOBJ, "ypc_k")
            self._emit(ConstStr(dst=pc_k, value="__pc__", span=sp))
            self._emit(SetItem(obj=self.gen_state_slot, key=pc_k, value=self._box(self._new_int(yid, sp), sp), span=sp))
            self._emit(Return(value=yv, span=sp))
            res_blk = self._new_block(f"gen_res_{yid}")
            self.gen_resume_points.append((yid, res_blk.label))
            self._switch_block(res_blk)
            self._emit_check_gen_throw(sp)
            snd_k = self._new_tmp(IRType.PYOBJ, "ysndk")
            self._emit(ConstStr(dst=snd_k, value="__send__", span=sp))
            got = self._new_tmp(IRType.PYOBJ, "ysent")
            self._emit(GetItem(dst=got, obj=self.gen_state_slot, key=snd_k, span=sp))
            none_clr = self._new_tmp(IRType.PYOBJ, "ysclr")
            self._emit(ConstNone(dst=none_clr, span=sp))
            self._emit(SetItem(obj=self.gen_state_slot, key=snd_k, value=none_clr, span=sp))
            return got

        if isinstance(expr, ast.YieldFrom):
            if self.gen_state_slot is None:
                raise IRVerificationError(f"'yield from' outside generator function at line {sp.lineno}")
            sub_it_src = self._to_pyobj(self.lower_expr(expr.value), sp)
            return self._lower_awaitable(sub_it_src, is_await=False, sp=sp)

        if isinstance(expr, ast.Await):
            if not self.is_coroutine or self.gen_state_slot is None:
                raise IRVerificationError(f"'await' outside async function at line {sp.lineno}")
            aw_src = self._to_pyobj(self.lower_expr(expr.value), sp)
            return self._lower_awaitable(aw_src, is_await=True, sp=sp)

        raise IRVerificationError(f"Unsupported expression {type(expr).__name__} at line {sp.lineno}")

    def _lower_awaitable(self, src_obj: IRValue, is_await: bool, sp: SourceSpan) -> IRValue:
        """Delegate `yield from src_obj` or `await src_obj` forwarding `.send`, `.throw`, and `StopIteration.value`."""
        assert self.gen_state_slot is not None
        if is_await and self.is_async_gen:
            agk = self._new_tmp(IRType.PYOBJ, "agk_a")
            self._emit(ConstStr(dst=agk, value="__ag_kind__", span=sp))
            self._emit(SetItem(obj=self.gen_state_slot, key=agk, value=self._box(self._new_int(0, sp), sp), span=sp))
            self._gen_uid += 1
            yid = self._gen_uid
            pck = self._new_tmp(IRType.PYOBJ, "awpck")
            self._emit(ConstStr(dst=pck, value="__pc__", span=sp))
            self._emit(SetItem(obj=self.gen_state_slot, key=pck, value=self._box(self._new_int(yid, sp), sp), span=sp))
            self._emit(Return(value=src_obj, span=sp))
            res_blk = self._new_block(f"gen_res_{yid}")
            self.gen_resume_points.append((yid, res_blk.label))
            self._switch_block(res_blk)
            self._emit_check_gen_throw(sp)
            snd_k = self._new_tmp(IRType.PYOBJ, "awsndk")
            self._emit(ConstStr(dst=snd_k, value="__send__", span=sp))
            got = self._new_tmp(IRType.PYOBJ, "awsent")
            self._emit(GetItem(dst=got, obj=self.gen_state_slot, key=snd_k, span=sp))
            none_clr = self._new_tmp(IRType.PYOBJ, "awclr")
            self._emit(ConstNone(dst=none_clr, span=sp))
            self._emit(SetItem(obj=self.gen_state_slot, key=snd_k, value=none_clr, span=sp))
            return got
        self._gen_uid += 1
        yfid = self._gen_uid
        if is_await:
            aw_meth = self._new_tmp(IRType.PYOBJ, "aw_m")
            self._emit(GetAttr(dst=aw_meth, obj=src_obj, attr="__await__", span=sp))
            aw_raw = self._new_tmp(IRType.PYOBJ, "aw_it0")
            self._emit(CallPy(dst=aw_raw, callee=aw_meth, args=(), span=sp))
            sub_it = self._new_tmp(IRType.PYOBJ, "aw_it")
            self._emit(GetIter(dst=sub_it, iterable=aw_raw, span=sp))
        else:
            sub_it = self._new_tmp(IRType.PYOBJ, "yfit")
            self._emit(GetIter(dst=sub_it, iterable=src_obj, span=sp))

        it_key = f"__yfit_{yfid}"
        st_key = f"__yfst_{yfid}"
        res_key = f"__yfres_{yfid}"
        self._gen_save(it_key, sub_it, sp)
        st_false = self._new_tmp(IRType.BOOL, "yfst0")
        self._emit(ConstBool(dst=st_false, value=False, span=sp))
        self._gen_save(st_key, st_false, sp)
        res_none = self._new_tmp(IRType.PYOBJ, "yfr_n")
        self._emit(ConstNone(dst=res_none, span=sp))
        self._gen_save(res_key, res_none, sp)

        yf_loop = self._new_block(f"yf_loop_{yfid}")
        yf_catch = self._new_block(f"yf_catch_{yfid}")
        yf_done = self._new_block(f"yf_done_{yfid}")
        yf_try = self._new_block(f"yf_try_{yfid}", unwind_target=yf_catch.label)
        self._emit(Jump(target=yf_loop.label, span=sp))

        self._switch_block(yf_loop)
        self._emit(Jump(target=yf_try.label, span=sp))

        self._switch_block(yf_try)
        self.unwind_stack.append(yf_catch.label)
        cur_it = self._new_tmp(IRType.PYOBJ, "yfcur")
        self._gen_load(it_key, cur_it, sp)
        started_b = self._new_tmp(IRType.BOOL, "yfstarted")
        self._gen_load(st_key, started_b, sp)

        thr_k = self._new_tmp(IRType.PYOBJ, "yfthrk")
        self._emit(ConstStr(dst=thr_k, value="__throw__", span=sp))
        thr_v = self._new_tmp(IRType.PYOBJ, "yfthrv")
        self._emit(GetItem(dst=thr_v, obj=self.gen_state_slot, key=thr_k, span=sp))
        snd_k = self._new_tmp(IRType.PYOBJ, "yfsndk")
        self._emit(ConstStr(dst=snd_k, value="__send__", span=sp))
        snd_v = self._new_tmp(IRType.PYOBJ, "yfsndv")
        self._emit(GetItem(dst=snd_v, obj=self.gen_state_slot, key=snd_k, span=sp))
        clr_n = self._new_tmp(IRType.PYOBJ, "yfclrn")
        self._emit(ConstNone(dst=clr_n, span=sp))
        self._emit(SetItem(obj=self.gen_state_slot, key=thr_k, value=clr_n, span=sp))
        self._emit(SetItem(obj=self.gen_state_slot, key=snd_k, value=clr_n, span=sp))

        item = self._new_tmp(IRType.PYOBJ, "yfitem")
        has_thr = self._new_tmp(IRType.BOOL, "yfhthr")
        self._emit(PyIs(dst=has_thr, lhs=thr_v, rhs=clr_n, negate=True, span=sp))
        yf_do_thr = self._new_block(f"yf_dothr_{yfid}", unwind_target=yf_catch.label)
        yf_do_step = self._new_block(f"yf_dostep_{yfid}", unwind_target=yf_catch.label)
        yf_yield_blk = self._new_block(f"yf_yield_{yfid}", unwind_target=yf_catch.label)
        self._emit(Branch(cond=has_thr, true_target=yf_do_thr.label, false_target=yf_do_step.label, span=sp))

        # Forward `.throw(...)` to `sub_it.throw` if available, else raise directly into enclosing handler
        self._switch_block(yf_do_thr)
        ha_bi = self._new_tmp(IRType.PYOBJ, "yfha")
        self._emit(GetGlobal(dst=ha_bi, name="hasattr", span=sp))
        thr_nm = self._new_tmp(IRType.PYOBJ, "yfthrnm")
        self._emit(ConstStr(dst=thr_nm, value="throw", span=sp))
        has_throw_attr = self._new_tmp(IRType.PYOBJ, "yfhta")
        self._emit(CallPy(dst=has_throw_attr, callee=ha_bi, args=(cur_it, thr_nm), span=sp))
        yf_fwd_thr = self._new_block(f"yf_fwdthr_{yfid}", unwind_target=yf_catch.label)
        yf_loc_thr = self._new_block(f"yf_locthr_{yfid}", unwind_target=yf_catch.label)
        self._emit(Branch(cond=self._to_bool(has_throw_attr, sp), true_target=yf_fwd_thr.label, false_target=yf_loc_thr.label, span=sp))

        self._switch_block(yf_loc_thr)
        let = self._new_tmp(IRType.PYOBJ, "yfl_et")
        self._emit(GetItem(dst=let, obj=thr_v, key=self._box(self._new_int(0, sp), sp), span=sp))
        self._emit(Raise(exc=let, span=sp))

        self._switch_block(yf_fwd_thr)
        thr_fn = self._new_tmp(IRType.PYOBJ, "yfthrfn")
        self._emit(GetAttr(dst=thr_fn, obj=cur_it, attr="throw", span=sp))
        tet = self._new_tmp(IRType.PYOBJ, "yftet")
        tev = self._new_tmp(IRType.PYOBJ, "yftev")
        self._emit(GetItem(dst=tet, obj=thr_v, key=self._box(self._new_int(0, sp), sp), span=sp))
        self._emit(GetItem(dst=tev, obj=thr_v, key=self._box(self._new_int(1, sp), sp), span=sp))
        tev_none = self._new_tmp(IRType.BOOL, "yftevn")
        self._emit(PyIs(dst=tev_none, lhs=tev, rhs=clr_n, negate=False, span=sp))
        yf_t1 = self._new_block(f"yf_t1_{yfid}", unwind_target=yf_catch.label)
        yf_t2 = self._new_block(f"yf_t2_{yfid}", unwind_target=yf_catch.label)
        self._emit(Branch(cond=tev_none, true_target=yf_t1.label, false_target=yf_t2.label, span=sp))
        self._switch_block(yf_t1)
        t1_res = self._new_tmp(IRType.PYOBJ, "yft1r")
        self._emit(CallPy(dst=t1_res, callee=thr_fn, args=(tet,), span=sp))
        self._emit(CopyVal(dst=item, src=t1_res, span=sp))
        self._emit(Jump(target=yf_yield_blk.label, span=sp))
        self._switch_block(yf_t2)
        t2_res = self._new_tmp(IRType.PYOBJ, "yft2r")
        self._emit(CallPy(dst=t2_res, callee=thr_fn, args=(tet, tev), span=sp))
        self._emit(CopyVal(dst=item, src=t2_res, span=sp))
        self._emit(Jump(target=yf_yield_blk.label, span=sp))

        # Normal step: first step calls next(cur_it), resumed step forwards send(snd_v) if snd_v is not None
        self._switch_block(yf_do_step)
        st_true = self._new_tmp(IRType.BOOL, "yfst1")
        self._emit(ConstBool(dst=st_true, value=True, span=sp))
        self._gen_save(st_key, st_true, sp)
        yf_send_chk = self._new_block(f"yf_sndchk_{yfid}", unwind_target=yf_catch.label)
        yf_next_blk = self._new_block(f"yf_next_{yfid}", unwind_target=yf_catch.label)
        yf_send_blk = self._new_block(f"yf_send_{yfid}", unwind_target=yf_catch.label)
        self._emit(Branch(cond=started_b, true_target=yf_send_chk.label, false_target=yf_next_blk.label, span=sp))

        self._switch_block(yf_send_chk)
        has_snd = self._new_tmp(IRType.BOOL, "yfhsnd")
        self._emit(PyIs(dst=has_snd, lhs=snd_v, rhs=clr_n, negate=True, span=sp))
        self._emit(Branch(cond=has_snd, true_target=yf_send_blk.label, false_target=yf_next_blk.label, span=sp))

        self._switch_block(yf_send_blk)
        snd_fn = self._new_tmp(IRType.PYOBJ, "yfsndfn")
        self._emit(GetAttr(dst=snd_fn, obj=cur_it, attr="send", span=sp))
        s_res = self._new_tmp(IRType.PYOBJ, "yfsr")
        self._emit(CallPy(dst=s_res, callee=snd_fn, args=(snd_v,), span=sp))
        self._emit(CopyVal(dst=item, src=s_res, span=sp))
        self._emit(Jump(target=yf_yield_blk.label, span=sp))

        self._switch_block(yf_next_blk)
        nxt_bi = self._new_tmp(IRType.PYOBJ, "yfnxtbi")
        self._emit(GetGlobal(dst=nxt_bi, name="next", span=sp))
        n_res = self._new_tmp(IRType.PYOBJ, "yfnr")
        self._emit(CallPy(dst=n_res, callee=nxt_bi, args=(cur_it,), span=sp))
        self._emit(CopyVal(dst=item, src=n_res, span=sp))
        self._emit(Jump(target=yf_yield_blk.label, span=sp))

        self._switch_block(yf_yield_blk)
        self.unwind_stack.pop()
        self._gen_uid += 1
        yid = self._gen_uid
        pck = self._new_tmp(IRType.PYOBJ, "yfpck")
        self._emit(ConstStr(dst=pck, value="__pc__", span=sp))
        self._emit(SetItem(obj=self.gen_state_slot, key=pck, value=self._box(self._new_int(yid, sp), sp), span=sp))
        self._emit(Return(value=item, span=sp))
        yf_res_blk = self._new_block(f"gen_res_{yid}")
        self.gen_resume_points.append((yid, yf_res_blk.label))
        self._switch_block(yf_res_blk)
        self._emit(Jump(target=yf_loop.label, span=sp))

        self._switch_block(yf_catch)
        et = self._new_tmp(IRType.PYOBJ, "yfet")
        ev = self._new_tmp(IRType.PYOBJ, "yfev")
        etb = self._new_tmp(IRType.PYOBJ, "yfetb")
        self._emit(FetchException(exc_type=et, exc_val=ev, exc_tb=etb, span=sp))
        si_t = self._new_tmp(IRType.PYOBJ, "yfsi")
        self._emit(GetGlobal(dst=si_t, name="StopIteration", span=sp))
        is_si = self._new_tmp(IRType.BOOL, "yfisi")
        self._emit(MatchException(dst=is_si, exc_type=et, handler_type=si_t, span=sp))
        yf_getv = self._new_block(f"yf_getv_{yfid}")
        yf_rer = self._new_block(f"yf_rer_{yfid}")
        self._emit(Branch(cond=is_si, true_target=yf_getv.label, false_target=yf_rer.label, span=sp))
        self._switch_block(yf_rer)
        self._emit(RestoreException(exc_type=et, exc_val=ev, exc_tb=etb, span=sp))
        self._emit(Raise(exc=None, span=sp))
        self._switch_block(yf_getv)
        ga_bi = self._new_tmp(IRType.PYOBJ, "yfga")
        self._emit(GetGlobal(dst=ga_bi, name="getattr", span=sp))
        v_str = self._new_tmp(IRType.PYOBJ, "yfvs")
        self._emit(ConstStr(dst=v_str, value="value", span=sp))
        v_none = self._new_tmp(IRType.PYOBJ, "yfvn")
        self._emit(ConstNone(dst=v_none, span=sp))
        fin_val = self._new_tmp(IRType.PYOBJ, "yfvres")
        self._emit(CallPy(dst=fin_val, callee=ga_bi, args=(ev, v_str, v_none), span=sp))
        self._gen_save(res_key, fin_val, sp)
        self._emit(Jump(target=yf_done.label, span=sp))

        self._switch_block(yf_done)
        out_v = self._new_tmp(IRType.PYOBJ, "yfout")
        self._gen_load(res_key, out_v, sp)
        return out_v

    def _lower_starred_list(self, elts: Sequence[ast.expr], sp: SourceSpan) -> IRValue:
        lst = self._new_tmp(IRType.PYOBJ, "slst")
        self._emit(MakeList(dst=lst, items=(), span=sp))
        app_fn = self._new_tmp(IRType.PYOBJ, "sl_app")
        ext_fn = self._new_tmp(IRType.PYOBJ, "sl_ext")
        self._emit(GetAttr(dst=app_fn, obj=lst, attr="append", span=sp))
        self._emit(GetAttr(dst=ext_fn, obj=lst, attr="extend", span=sp))
        dum = self._new_tmp(IRType.PYOBJ, "sl_dum")
        for e in elts:
            if isinstance(e, ast.Starred):
                self._emit(CallPy(dst=dum, callee=ext_fn, args=(self._to_pyobj(self.lower_expr(e.value), sp),), span=sp))
            else:
                self._emit(CallPy(dst=dum, callee=app_fn, args=(self._to_pyobj(self.lower_expr(e), sp),), span=sp))
        return lst


class ASTToIRLowerer:
    """Lowers one Python module into a verified Dual-ABI `IRModule`."""

    def __init__(
        self,
        module_name: str = "__main__",
        source_path: str = "<source>",
        is_package: bool = False,
        program: Optional[IRProgram] = None,
    ) -> None:
        self.module_name = module_name
        self.source_path = source_path
        self.is_package = is_package
        self.program = program
        self.module = IRModule(name=module_name, is_package=is_package, source_path=source_path)
        self.all_scopes: Dict[int, _ScopeAnalysis] = {}
        self.top_ast_func_map: Dict[str, str] = {}
        self.top_func_signatures: Dict[str, Tuple[List[IRType], IRType]] = {}
        self.immutable_top_func_ids: Dict[str, int] = {}
        self._fn_uid = 0
        self.future_annotations = False
        self._mod_annotations_init = False

    def unique_ir_func_name(self, short_name: str) -> str:
        self._fn_uid += 1
        mod_pfx = _safe_ident(self.module_name)
        base = f"{mod_pfx}__{_safe_ident(short_name)}"
        if base in self.module.functions or (self.program and base in self.program.all_functions):
            return f"{base}_{self._fn_uid}"
        # Keep backwards-compatible clean `fn_<name>` naming for top-level `__main__` functions
        if self.module_name == "__main__" and f"fn_{_safe_ident(short_name)}" not in self.module.functions:
            cand = f"fn_{_safe_ident(short_name)}"
            if not self.program or cand not in self.program.all_functions:
                return cand
        return f"{base}_{self._fn_uid}"

    def register_function(self, fn: IRFunction) -> None:
        self.module.functions[fn.name] = fn
        if self.program is not None:
            self.program.all_functions[fn.name] = fn

    def resolve_import_from(self, module_rel: Optional[str], level: int) -> str:
        if level == 0:
            return module_rel or ""
        pkg = self.module_name if self.is_package else (self.module_name.rpartition(".")[0] if "." in self.module_name else "")
        parts = pkg.split(".") if pkg else []
        up = level - 1
        if up > len(parts):
            raise IRVerificationError(f"Attempted relative import beyond top-level package in {self.module_name}")
        base_parts = parts[: len(parts) - up]
        if module_rel:
            base_parts.extend(module_rel.split("."))
        return ".".join(base_parts)

    def lower(self, tree: ast.Module, auto_call_main: bool = False) -> IRModule:
        self.module.auto_call_main = auto_call_main
        if _module_uses_async_generator(tree):
            has_shim = any(
                isinstance(s, ast.ClassDef) and s.name == "__pyfasm_AsyncGen__" for s in tree.body
            )
            if not has_shim:
                shim_body = ast.parse(_ASYNC_GEN_SHIM_SRC).body
                insert_at = 0
                for idx_s, s in enumerate(tree.body):
                    if idx_s == 0 and isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str):
                        insert_at = idx_s + 1
                    elif isinstance(s, ast.ImportFrom) and s.module == "__future__":
                        insert_at = idx_s + 1
                    else:
                        break
                tree.body = [*tree.body[:insert_at], *shim_body, *tree.body[insert_at:]]
        self.all_scopes = _analyze_scope_bindings(tree.body, (), is_module=True, is_class=False)

        # Compute uniquely-bound unconditional top-level functions safe for direct CallNative dispatch
        mod_bind_counts: Dict[str, int] = {}
        direct_fn_ids: Dict[str, int] = {}
        for top_s in tree.body:
            if isinstance(top_s, ast.FunctionDef):
                direct_fn_ids[top_s.name] = id(top_s)
        mod_stack: List[ast.AST] = list(tree.body)
        global_mutated: Set[str] = set()
        while mod_stack:
            node = mod_stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if isinstance(node, ast.FunctionDef):
                    mod_bind_counts[node.name] = mod_bind_counts.get(node.name, 0) + 1
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Global):
                        global_mutated.update(sub.names)
                continue
            if isinstance(node, ast.ClassDef):
                mod_bind_counts[node.name] = mod_bind_counts.get(node.name, 0) + 1
                continue
            if isinstance(node, ast.Lambda):
                continue
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        mod_bind_counts[tgt.id] = mod_bind_counts.get(tgt.id, 0) + 1
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                mod_bind_counts[node.target.id] = mod_bind_counts.get(node.target.id, 0) + 1
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
                mod_bind_counts[node.target.id] = mod_bind_counts.get(node.target.id, 0) + 1
            elif isinstance(node, ast.Delete):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        mod_bind_counts[tgt.id] = mod_bind_counts.get(tgt.id, 0) + 1
            elif isinstance(node, ast.Import):
                for al in node.names:
                    nm = al.asname or al.name.split(".")[0]
                    mod_bind_counts[nm] = mod_bind_counts.get(nm, 0) + 1
            elif isinstance(node, ast.ImportFrom):
                for al in node.names:
                    nm = al.asname or al.name
                    mod_bind_counts[nm] = mod_bind_counts.get(nm, 0) + 1
            elif _AST_TYPE_ALIAS is not None and isinstance(node, _AST_TYPE_ALIAS):
                mod_bind_counts[node.name.id] = mod_bind_counts.get(node.name.id, 0) + 1
            else:
                mod_stack.extend(ast.iter_child_nodes(node))
        self.immutable_top_func_ids = {
            name: sid
            for name, sid in direct_fn_ids.items()
            if mod_bind_counts.get(name, 0) == 1 and name not in global_mutated
        }

        init_ir_name = "__init_module__" if self.module_name == "__main__" else f"init_{_safe_ident(self.module_name)}"
        self.module.init_func_name = init_ir_name
        init_fn = IRFunction(
            name=init_ir_name,
            py_name=init_ir_name,
            params=[],
            return_type=IRType.VOID,
            export_to_python=False,
            module_name=self.module_name,
        )
        self.register_function(init_fn)

        init_lower = _FuncLowering(self, init_fn, scope_info=self.all_scopes[0], is_module_init=True)
        init_lower.predeclare_var_kinds(tree.body)
        init_lower.lower_body(tree.body)

        if auto_call_main and "main" in self.top_ast_func_map:
            main_ir = self.top_ast_func_map["main"]
            main_params, main_ret = self.top_func_signatures["main"]
            if not main_params:
                sp = SourceSpan(self.source_path, 0, 0)
                if main_ret == IRType.VOID:
                    init_lower._emit(CallNative(dst=None, func_name=main_ir, args=(), span=sp))
                else:
                    ret_slot = init_lower._new_tmp(main_ret, "main_ret")
                    init_lower._emit(CallNative(dst=ret_slot, func_name=main_ir, args=(), span=sp))

        init_lower.finish(SourceSpan(self.source_path, 0, 0))
        if self.program is None:
            verify_ir_module(self.module)
        return self.module


def lower_python_to_ir(
    source_code: str,
    module_name: str = "__main__",
    source_path: Union[str, Path] = "<source>",
    auto_call_main: bool = False,
    optimize: bool = True,
) -> IRModule:
    """Parse Python source and lower it into a verified Dual-ABI `IRModule`."""
    tree = ast.parse(source_code.lstrip("\ufeff"), filename=str(source_path))
    mod = ASTToIRLowerer(module_name=module_name, source_path=str(source_path)).lower(
        tree, auto_call_main=auto_call_main
    )
    if optimize:
        from pyfasm.ir_opt import optimize_ir_module

        optimize_ir_module(mod)
    return mod


def lower_project_to_ir_program(
    module_sources: Sequence[Tuple[str, str, Union[str, Path], bool]],
    entry_module: str = "__main__",
    optimize: bool = True,
) -> IRProgram:
    """Lower multiple `(module_name, source_code, origin_path, is_package)` modules into an `IRProgram`."""
    program = IRProgram(entry_module=entry_module)
    for mod_name, code, origin, is_pkg in module_sources:
        tree = ast.parse(code.lstrip("\ufeff"), filename=str(origin))
        mod = ASTToIRLowerer(
            module_name=mod_name,
            source_path=str(origin),
            is_package=is_pkg,
            program=program,
        ).lower(tree)
        program.modules[mod_name] = mod
    verify_ir_program(program)
    if optimize:
        from pyfasm.ir_opt import optimize_ir_program

        optimize_ir_program(program)
    return program
