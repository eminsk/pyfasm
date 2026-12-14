"""IR Optimization Pipeline for PyFASM Dual-ABI IR (`ir.py`).

Performs sound intraprocedural optimizations before `fasmg` code generation to
minimize memory footprint (stack frame slots, refcount traffic, PyObject boxes)
and maximize native x86-64 speed:

1. Constant propagation & folding (`INT64`, `FLOAT64`, `BOOL`) with strict
   single-definition SSA soundness checks and exact signed int64 bounds.
2. Box/Unbox peephole elimination (`Box(x) -> Unbox(y)`, `PyCompare` on boxed
   unboxed scalars -> `ScalarCmp`, safe `FLOAT64` scalarization, `Box is None`).
3. Copy propagation on immutable single-def temporaries.
4. Control-flow graph simplification (constant branch folding, jump threading,
   unreachable basic-block removal).
5. Dead pure-instruction elimination & dense local slot compaction (shrinking
   native stack frames and `_pyfasm_xdecref` slot teardown overhead).
"""
from __future__ import annotations

from collections import deque
import math
import struct
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from pyfasm import ir

_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1

_SAFE_UNBOX_PURE_TYPES = (
    ir.ConstInt,
    ir.ConstFloat,
    ir.ConstBool,
    ir.ConstNone,
    ir.ConstStr,
    ir.ConstBytes,
    ir.CopyVal,
    ir.IntToFloat,
    ir.BoolToInt,
    ir.Box,
    ir.ScalarCmp,
    ir.ScalarUnaryOp,
    ir.PyIs,
)


def _inst_dst(inst: ir.IRInst) -> Optional[ir.IRValue]:
    if isinstance(inst, ir.CallNative):
        return inst.dst
    return getattr(inst, "dst", None)


def _inst_extra_defs(inst: ir.IRInst) -> Tuple[ir.IRValue, ...]:
    if isinstance(inst, ir.FetchException):
        return (inst.exc_type, inst.exc_val, inst.exc_tb)
    d = _inst_dst(inst)
    return (d,) if d is not None else ()


def _inst_reads(inst: ir.IRInst) -> List[ir.IRValue]:
    reads: List[ir.IRValue] = []
    if isinstance(inst, (ir.CopyVal, ir.Box, ir.Unbox, ir.IntToFloat, ir.BoolToInt)):
        reads.append(inst.src)
    elif isinstance(inst, (ir.ScalarBinOp, ir.PyBinOp, ir.PyCompare)):
        reads.extend((inst.lhs, inst.rhs))
    elif isinstance(inst, (ir.ScalarUnaryOp, ir.PyUnaryOp)):
        reads.append(inst.operand)
    elif isinstance(inst, ir.ScalarCmp):
        reads.extend((inst.lhs, inst.rhs))
    elif isinstance(inst, ir.ImportStar):
        reads.append(inst.mod_obj)
        if inst.target_ns is not None:
            reads.append(inst.target_ns)
    elif isinstance(inst, (ir.GetAttr, ir.DelAttr)):
        reads.append(inst.obj)
    elif isinstance(inst, ir.SetAttr):
        reads.extend((inst.obj, inst.value))
    elif isinstance(inst, ir.GetItem):
        reads.extend((inst.obj, inst.key))
    elif isinstance(inst, ir.SetItem):
        reads.extend((inst.obj, inst.key, inst.value))
    elif isinstance(inst, ir.DelItem):
        reads.extend((inst.obj, inst.key))
    elif isinstance(inst, (ir.MakeTuple, ir.MakeList, ir.MakeSet)):
        reads.extend(inst.items)
    elif isinstance(inst, ir.MakeDict):
        for k, v in inst.pairs:
            if k is not None:
                reads.append(k)
            reads.append(v)
    elif isinstance(inst, ir.MakeFuncRef):
        reads.extend(inst.cells)
        reads.extend(inst.pos_defaults)
        for _, v in inst.kw_defaults:
            reads.append(v)
    elif isinstance(inst, ir.GetClosureCell):
        reads.append(inst.env)
    elif isinstance(inst, ir.MakeInstanceMethod):
        reads.append(inst.func)
    elif isinstance(inst, ir.BuildClass):
        reads.append(inst.body_func)
        reads.extend(inst.bases)
        for _, v in inst.kwargs:
            reads.append(v)
    elif isinstance(inst, ir.MakeGenerator):
        reads.extend((inst.step_func, inst.state))
    elif isinstance(inst, ir.CallPy):
        reads.append(inst.callee)
        reads.extend(inst.args)
        for _, v in inst.kwargs:
            reads.append(v)
        for _, v in inst.star_args:
            reads.append(v)
        for _, v in inst.kw_parts:
            reads.append(v)
    elif isinstance(inst, ir.PyContains):
        reads.extend((inst.item, inst.container))
    elif isinstance(inst, ir.PyIs):
        reads.extend((inst.lhs, inst.rhs))
    elif isinstance(inst, ir.GetIter):
        reads.append(inst.iterable)
    elif isinstance(inst, ir.CallNative):
        reads.extend(inst.args)
    elif isinstance(inst, ir.RestoreException):
        reads.extend((inst.exc_type, inst.exc_val, inst.exc_tb))
    elif isinstance(inst, ir.MatchException):
        reads.extend((inst.exc_type, inst.handler_type))
    elif isinstance(inst, ir.Branch):
        reads.append(inst.cond)
    elif isinstance(inst, ir.IterNext):
        reads.append(inst.iterator)
    elif isinstance(inst, ir.Raise):
        if inst.exc is not None:
            reads.append(inst.exc)
        if inst.cause is not None:
            reads.append(inst.cause)
    elif isinstance(inst, ir.Return):
        if inst.value is not None:
            reads.append(inst.value)
    return reads


def _remap_val(val: ir.IRValue, rmap: Dict[int, ir.IRValue]) -> ir.IRValue:
    return rmap.get(val.slot_id, val)


def _rewrite_inst_reads(inst: ir.IRInst, rmap: Dict[int, ir.IRValue]) -> ir.IRInst:
    """Return `inst` with read operands substituted through `rmap` when single-def copy/remapped."""
    if not rmap:
        return inst
    sp = inst.span
    if isinstance(inst, ir.CopyVal):
        ns = _remap_val(inst.src, rmap)
        if ns.ir_type == inst.dst.ir_type and ns != inst.src:
            return ir.CopyVal(dst=inst.dst, src=ns, span=sp)
    elif isinstance(inst, ir.Box):
        ns = _remap_val(inst.src, rmap)
        if ns.ir_type == inst.src.ir_type and ns != inst.src:
            return ir.Box(dst=inst.dst, src=ns, span=sp)
    elif isinstance(inst, ir.Unbox):
        ns = _remap_val(inst.src, rmap)
        if ns.ir_type == ir.IRType.PYOBJ and ns != inst.src:
            return ir.Unbox(dst=inst.dst, src=ns, span=sp)
    elif isinstance(inst, ir.IntToFloat):
        ns = _remap_val(inst.src, rmap)
        if ns.ir_type in (ir.IRType.INT64, ir.IRType.BOOL) and ns != inst.src:
            return ir.IntToFloat(dst=inst.dst, src=ns, span=sp)
    elif isinstance(inst, ir.BoolToInt):
        ns = _remap_val(inst.src, rmap)
        if ns.ir_type == ir.IRType.BOOL and ns != inst.src:
            return ir.BoolToInt(dst=inst.dst, src=ns, span=sp)
    elif isinstance(inst, ir.ScalarBinOp):
        nl, nr = _remap_val(inst.lhs, rmap), _remap_val(inst.rhs, rmap)
        if nl.ir_type == inst.lhs.ir_type and nr.ir_type == inst.rhs.ir_type and (nl != inst.lhs or nr != inst.rhs):
            return ir.ScalarBinOp(dst=inst.dst, op=inst.op, lhs=nl, rhs=nr, span=sp)
    elif isinstance(inst, ir.ScalarUnaryOp):
        no = _remap_val(inst.operand, rmap)
        if no.ir_type == inst.operand.ir_type and no != inst.operand:
            return ir.ScalarUnaryOp(dst=inst.dst, op=inst.op, operand=no, span=sp)
    elif isinstance(inst, ir.ScalarCmp):
        nl, nr = _remap_val(inst.lhs, rmap), _remap_val(inst.rhs, rmap)
        if nl.ir_type == inst.lhs.ir_type and nr.ir_type == inst.rhs.ir_type and (nl != inst.lhs or nr != inst.rhs):
            return ir.ScalarCmp(dst=inst.dst, op=inst.op, lhs=nl, rhs=nr, span=sp)
    elif isinstance(inst, ir.PyBinOp):
        nl, nr = _remap_val(inst.lhs, rmap), _remap_val(inst.rhs, rmap)
        if nl.ir_type == ir.IRType.PYOBJ and nr.ir_type == ir.IRType.PYOBJ and (nl != inst.lhs or nr != inst.rhs):
            return ir.PyBinOp(dst=inst.dst, op=inst.op, lhs=nl, rhs=nr, span=sp)
    elif isinstance(inst, ir.PyUnaryOp):
        no = _remap_val(inst.operand, rmap)
        if no.ir_type == ir.IRType.PYOBJ and no != inst.operand:
            return ir.PyUnaryOp(dst=inst.dst, op=inst.op, operand=no, span=sp)
    elif isinstance(inst, ir.PyCompare):
        nl, nr = _remap_val(inst.lhs, rmap), _remap_val(inst.rhs, rmap)
        if nl.ir_type == ir.IRType.PYOBJ and nr.ir_type == ir.IRType.PYOBJ and (nl != inst.lhs or nr != inst.rhs):
            return ir.PyCompare(dst=inst.dst, op=inst.op, lhs=nl, rhs=nr, span=sp)
    elif isinstance(inst, ir.PyContains):
        ni, nc = _remap_val(inst.item, rmap), _remap_val(inst.container, rmap)
        if ni.ir_type == ir.IRType.PYOBJ and nc.ir_type == ir.IRType.PYOBJ and (ni != inst.item or nc != inst.container):
            return ir.PyContains(dst=inst.dst, item=ni, container=nc, negate=inst.negate, span=sp)
    elif isinstance(inst, ir.PyIs):
        nl, nr = _remap_val(inst.lhs, rmap), _remap_val(inst.rhs, rmap)
        if nl.ir_type == ir.IRType.PYOBJ and nr.ir_type == ir.IRType.PYOBJ and (nl != inst.lhs or nr != inst.rhs):
            return ir.PyIs(dst=inst.dst, lhs=nl, rhs=nr, negate=inst.negate, span=sp)
    elif isinstance(inst, ir.GetIter):
        ni = _remap_val(inst.iterable, rmap)
        if ni.ir_type == ir.IRType.PYOBJ and ni != inst.iterable:
            return ir.GetIter(dst=inst.dst, iterable=ni, span=sp)
    elif isinstance(inst, ir.GetAttr):
        no = _remap_val(inst.obj, rmap)
        if no.ir_type == ir.IRType.PYOBJ and no != inst.obj:
            return ir.GetAttr(
            dst=inst.dst,
            obj=no,
            attr=inst.attr,
            allow_submodule_fallback=inst.allow_submodule_fallback,
            span=sp,
        )
    elif isinstance(inst, ir.SetAttr):
        no, nv = _remap_val(inst.obj, rmap), _remap_val(inst.value, rmap)
        if no.ir_type == ir.IRType.PYOBJ and nv.ir_type == ir.IRType.PYOBJ and (no != inst.obj or nv != inst.value):
            return ir.SetAttr(obj=no, attr=inst.attr, value=nv, span=sp)
    elif isinstance(inst, ir.DelAttr):
        no = _remap_val(inst.obj, rmap)
        if no.ir_type == ir.IRType.PYOBJ and no != inst.obj:
            return ir.DelAttr(obj=no, attr=inst.attr, span=sp)
    elif isinstance(inst, ir.GetItem):
        no, nk = _remap_val(inst.obj, rmap), _remap_val(inst.key, rmap)
        if no.ir_type == ir.IRType.PYOBJ and nk.ir_type == ir.IRType.PYOBJ and (no != inst.obj or nk != inst.key):
            return ir.GetItem(dst=inst.dst, obj=no, key=nk, span=sp)
    elif isinstance(inst, ir.SetItem):
        no, nk, nv = _remap_val(inst.obj, rmap), _remap_val(inst.key, rmap), _remap_val(inst.value, rmap)
        if no.ir_type == ir.IRType.PYOBJ and nk.ir_type == ir.IRType.PYOBJ and nv.ir_type == ir.IRType.PYOBJ and (no != inst.obj or nk != inst.key or nv != inst.value):
            return ir.SetItem(obj=no, key=nk, value=nv, span=sp)
    elif isinstance(inst, ir.DelItem):
        no, nk = _remap_val(inst.obj, rmap), _remap_val(inst.key, rmap)
        if no.ir_type == ir.IRType.PYOBJ and nk.ir_type == ir.IRType.PYOBJ and (no != inst.obj or nk != inst.key):
            return ir.DelItem(obj=no, key=nk, span=sp)
    elif isinstance(inst, ir.MakeTuple):
        its = tuple(_remap_val(x, rmap) for x in inst.items)
        if all(x.ir_type == ir.IRType.PYOBJ for x in its) and its != inst.items:
            return ir.MakeTuple(dst=inst.dst, items=its, span=sp)
    elif isinstance(inst, ir.MakeList):
        its = tuple(_remap_val(x, rmap) for x in inst.items)
        if all(x.ir_type == ir.IRType.PYOBJ for x in its) and its != inst.items:
            return ir.MakeList(dst=inst.dst, items=its, span=sp)
    elif isinstance(inst, ir.MakeSet):
        its = tuple(_remap_val(x, rmap) for x in inst.items)
        if all(x.ir_type == ir.IRType.PYOBJ for x in its) and its != inst.items:
            return ir.MakeSet(dst=inst.dst, items=its, span=sp)
    elif isinstance(inst, ir.MakeDict):
        ps = tuple((None if k is None else _remap_val(k, rmap), _remap_val(v, rmap)) for k, v in inst.pairs)
        if ps != inst.pairs:
            return ir.MakeDict(dst=inst.dst, pairs=ps, span=sp)
    elif isinstance(inst, ir.MakeFuncRef):
        cs = tuple(_remap_val(x, rmap) for x in inst.cells)
        pds = tuple(_remap_val(x, rmap) for x in inst.pos_defaults)
        kds = tuple((k, _remap_val(v, rmap)) for k, v in inst.kw_defaults)
        if cs != inst.cells or pds != inst.pos_defaults or kds != inst.kw_defaults:
            return ir.MakeFuncRef(dst=inst.dst, func_name=inst.func_name, cells=cs, pos_defaults=pds, kw_defaults=kds, span=sp)
    elif isinstance(inst, ir.GetClosureCell):
        ne = _remap_val(inst.env, rmap)
        if ne != inst.env:
            return ir.GetClosureCell(dst=inst.dst, env=ne, cell_index=inst.cell_index, span=sp)
    elif isinstance(inst, ir.MakeInstanceMethod):
        nf = _remap_val(inst.func, rmap)
        if nf != inst.func:
            return ir.MakeInstanceMethod(dst=inst.dst, func=nf, span=sp)
    elif isinstance(inst, ir.BuildClass):
        nb = _remap_val(inst.body_func, rmap)
        bs = tuple(_remap_val(b, rmap) for b in inst.bases)
        kws = tuple((k, _remap_val(v, rmap)) for k, v in inst.kwargs)
        if nb != inst.body_func or bs != inst.bases or kws != inst.kwargs:
            return ir.BuildClass(dst=inst.dst, name=inst.name, body_func=nb, bases=bs, kwargs=kws, span=sp)
    elif isinstance(inst, ir.MakeGenerator):
        nsf, nst = _remap_val(inst.step_func, rmap), _remap_val(inst.state, rmap)
        if nsf != inst.step_func or nst != inst.state:
            return ir.MakeGenerator(dst=inst.dst, step_func=nsf, state=nst, is_coroutine=inst.is_coroutine, span=sp)
    elif isinstance(inst, ir.CallPy):
        nc = _remap_val(inst.callee, rmap)
        na = tuple(_remap_val(a, rmap) for a in inst.args)
        nk = tuple((k, _remap_val(v, rmap)) for k, v in inst.kwargs)
        nsa = tuple((s, _remap_val(v, rmap)) for s, v in inst.star_args)
        nkp = tuple((k, _remap_val(v, rmap)) for k, v in inst.kw_parts)
        if nc != inst.callee or na != inst.args or nk != inst.kwargs or nsa != inst.star_args or nkp != inst.kw_parts:
            return ir.CallPy(dst=inst.dst, callee=nc, args=na, kwargs=nk, star_args=nsa, kw_parts=nkp, span=sp)
    elif isinstance(inst, ir.CallNative):
        na = tuple(_remap_val(a, rmap) for a in inst.args)
        if na != inst.args:
            return ir.CallNative(dst=inst.dst, func_name=inst.func_name, args=na, span=sp)
    elif isinstance(inst, ir.ImportStar):
        nm = _remap_val(inst.mod_obj, rmap)
        nt = None if inst.target_ns is None else _remap_val(inst.target_ns, rmap)
        if nm != inst.mod_obj or nt != inst.target_ns:
            return ir.ImportStar(mod_obj=nm, target_ns=nt, span=sp)
    elif isinstance(inst, ir.RestoreException):
        nt, nv, ntb = _remap_val(inst.exc_type, rmap), _remap_val(inst.exc_val, rmap), _remap_val(inst.exc_tb, rmap)
        if nt != inst.exc_type or nv != inst.exc_val or ntb != inst.exc_tb:
            return ir.RestoreException(exc_type=nt, exc_val=nv, exc_tb=ntb, span=sp)
    elif isinstance(inst, ir.MatchException):
        ne, nh = _remap_val(inst.exc_type, rmap), _remap_val(inst.handler_type, rmap)
        if ne != inst.exc_type or nh != inst.handler_type:
            return ir.MatchException(dst=inst.dst, exc_type=ne, handler_type=nh, span=sp)
    elif isinstance(inst, ir.Branch):
        nc = _remap_val(inst.cond, rmap)
        if nc.ir_type == ir.IRType.BOOL and nc != inst.cond:
            return ir.Branch(cond=nc, true_target=inst.true_target, false_target=inst.false_target, span=sp)
    elif isinstance(inst, ir.IterNext):
        ni = _remap_val(inst.iterator, rmap)
        if ni != inst.iterator:
            return ir.IterNext(dst=inst.dst, iterator=ni, body_target=inst.body_target, exit_target=inst.exit_target, span=sp)
    elif isinstance(inst, ir.Raise):
        ne = None if inst.exc is None else _remap_val(inst.exc, rmap)
        nc = None if inst.cause is None else _remap_val(inst.cause, rmap)
        if ne != inst.exc or nc != inst.cause:
            return ir.Raise(exc=ne, cause=nc, span=sp)
    elif isinstance(inst, ir.Return):
        if inst.value is not None:
            nv = _remap_val(inst.value, rmap)
            if nv.ir_type == inst.value.ir_type and nv != inst.value:
                return ir.Return(value=nv, span=sp)
    return inst


def _eval_scalar_int(op: str, a: int, b: int) -> Optional[int]:
    try:
        if op == "+":
            r = a + b
        elif op == "-":
            r = a - b
        elif op == "*":
            r = a * b
        elif op == "//":
            if b == 0:
                return None
            r = a // b
        elif op == "%":
            if b == 0:
                return None
            r = a % b
        elif op == "&":
            r = a & b
        elif op == "|":
            r = a | b
        elif op == "^":
            r = a ^ b
        elif op == "<<":
            if b < 0 or b >= 64:
                return None
            r = a << b
        elif op == ">>":
            if b < 0 or b >= 64:
                return None
            r = a >> b
        else:
            return None
        return r if _INT64_MIN <= r <= _INT64_MAX else None
    except Exception:
        return None


def _eval_scalar_float(op: str, a: float, b: float) -> Optional[float]:
    try:
        if op == "+":
            return a + b
        if op == "-":
            return a - b
        if op == "*":
            return a * b
        if op == "/":
            if b == 0.0:
                return None
            return a / b
        return None
    except Exception:
        return None


_INV_CMP: Dict[str, str] = {
    "==": "!=",
    "!=": "==",
    "<": ">=",
    "<=": ">",
    ">": "<=",
    ">=": "<",
}


def _eval_cmp(op: str, a: Union[int, float, bool], b: Union[int, float, bool]) -> bool:
    if op == "==":
        return a == b
    if op == "!=":
        return a != b
    if op == "<":
        return a < b
    if op == "<=":
        return a <= b
    if op == ">":
        return a > b
    if op == ">=":
        return a >= b
    raise ValueError(op)


def _pass_ssa_peephole_and_fold(fn: ir.IRFunction) -> bool:
    """Fold single-definition constants, unwrap Box<->Unbox pairs, and propagate copies."""
    def_counts: Dict[int, int] = {}
    for p in fn.params:
        def_counts[p.slot_id] = def_counts.get(p.slot_id, 0) + 1
    if fn.vararg_slot is not None:
        def_counts[fn.vararg_slot.slot_id] = def_counts.get(fn.vararg_slot.slot_id, 0) + 1
    if fn.kwarg_slot is not None:
        def_counts[fn.kwarg_slot.slot_id] = def_counts.get(fn.kwarg_slot.slot_id, 0) + 1
    for blk in fn.blocks.values():
        for inst in blk.instructions:
            for d in _inst_extra_defs(inst):
                def_counts[d.slot_id] = def_counts.get(d.slot_id, 0) + 1

    # Single-def map: slot_id -> defining instruction (guaranteed immutable SSA value)
    single_defs: Dict[int, ir.IRInst] = {}
    for blk in fn.blocks.values():
        for inst in blk.instructions:
            dst = _inst_dst(inst)
            if dst is not None and def_counts.get(dst.slot_id, 0) == 1:
                single_defs[dst.slot_id] = inst

    consts: Dict[int, Union[int, float, bool]] = {}
    boxes: Dict[int, ir.IRValue] = {}
    none_slots: Set[int] = set()
    copy_map: Dict[int, ir.IRValue] = {}

    for sid, inst in single_defs.items():
        if isinstance(inst, ir.ConstInt):
            consts[sid] = inst.value
        elif isinstance(inst, ir.ConstFloat):
            consts[sid] = inst.value
        elif isinstance(inst, ir.ConstBool):
            consts[sid] = inst.value
        elif isinstance(inst, ir.ConstNone):
            none_slots.add(sid)
        elif isinstance(inst, ir.Box):
            boxes[sid] = inst.src
        elif isinstance(inst, ir.CopyVal):
            src_sid = inst.src.slot_id
            if def_counts.get(src_sid, 0) == 1:
                copy_map[sid] = inst.src

    # Resolve transitive copy chains on single-def temporaries
    resolved_copies: Dict[int, ir.IRValue] = {}
    for sid, target in copy_map.items():
        cur = target
        seen = {sid}
        while cur.slot_id in copy_map and cur.slot_id not in seen:
            seen.add(cur.slot_id)
            cur = copy_map[cur.slot_id]
        if cur.slot_id in consts:
            consts[sid] = consts[cur.slot_id]
        if cur.slot_id in boxes:
            boxes[sid] = boxes[cur.slot_id]
        if cur.slot_id in none_slots:
            none_slots.add(sid)
        resolved_copies[sid] = cur

    changed = False
    for blk in fn.blocks.values():
        new_insts: List[ir.IRInst] = []
        for inst in blk.instructions:
            sp = inst.span
            inst = _rewrite_inst_reads(inst, resolved_copies)

            # 1. Scalar constant folding & scalar conversions
            if isinstance(inst, ir.IntToFloat) and inst.src.slot_id in consts:
                new_insts.append(ir.ConstFloat(dst=inst.dst, value=float(consts[inst.src.slot_id]), span=sp))
                changed = True
                continue
            if isinstance(inst, ir.BoolToInt) and inst.src.slot_id in consts:
                new_insts.append(ir.ConstInt(dst=inst.dst, value=int(bool(consts[inst.src.slot_id])), span=sp))
                changed = True
                continue
            if isinstance(inst, ir.ScalarUnaryOp):
                ov = consts.get(inst.operand.slot_id)
                if ov is not None:
                    folded: Optional[ir.IRInst] = None
                    if inst.dst.ir_type == ir.IRType.BOOL and inst.op == "not":
                        folded = ir.ConstBool(dst=inst.dst, value=not bool(ov), span=sp)
                    elif inst.dst.ir_type == ir.IRType.INT64 and isinstance(ov, int) and not isinstance(ov, bool):
                        nv = -ov if inst.op == "-" else (~ov if inst.op == "~" else None)
                        if nv is not None and _INT64_MIN <= nv <= _INT64_MAX:
                            folded = ir.ConstInt(dst=inst.dst, value=nv, span=sp)
                    elif inst.dst.ir_type == ir.IRType.FLOAT64 and isinstance(ov, float) and inst.op == "-":
                        folded = ir.ConstFloat(dst=inst.dst, value=-ov, span=sp)
                    if folded is not None:
                        new_insts.append(folded)
                        changed = True
                        continue
                elif inst.dst.ir_type == ir.IRType.BOOL and inst.op == "not" and inst.operand.slot_id in single_defs:
                    inner = single_defs[inst.operand.slot_id]
                    if (
                        isinstance(inner, ir.ScalarUnaryOp)
                        and inner.op == "not"
                        and inner.operand.ir_type == ir.IRType.BOOL
                        and def_counts.get(inner.operand.slot_id, 0) == 1
                    ):
                        new_insts.append(ir.CopyVal(dst=inst.dst, src=inner.operand, span=sp))
                        changed = True
                        continue
                    if (
                        isinstance(inner, ir.ScalarCmp)
                        and def_counts.get(inner.lhs.slot_id, 0) == 1
                        and def_counts.get(inner.rhs.slot_id, 0) == 1
                        and (inner.lhs.ir_type != ir.IRType.FLOAT64 or inner.op in ("==", "!="))
                    ):
                        new_insts.append(
                            ir.ScalarCmp(dst=inst.dst, op=_INV_CMP[inner.op], lhs=inner.lhs, rhs=inner.rhs, span=sp)
                        )
                        changed = True
                        continue

            if isinstance(inst, ir.ScalarBinOp):
                ls, rs = inst.lhs.slot_id, inst.rhs.slot_id
                if ls in consts and rs in consts:
                    lv, rv = consts[ls], consts[rs]
                    if inst.dst.ir_type == ir.IRType.INT64 and isinstance(lv, int) and isinstance(rv, int):
                        res = _eval_scalar_int(inst.op, lv, rv)
                        if res is not None:
                            new_insts.append(ir.ConstInt(dst=inst.dst, value=res, span=sp))
                            changed = True
                            continue
                    elif inst.dst.ir_type == ir.IRType.FLOAT64 and isinstance(lv, float) and isinstance(rv, float):
                        res_f = _eval_scalar_float(inst.op, lv, rv)
                        if res_f is not None:
                            new_insts.append(ir.ConstFloat(dst=inst.dst, value=res_f, span=sp))
                            changed = True
                            continue
                # Algebraic identity & power-of-two modulo strength reductions (exact for two's complement int64)
                if inst.dst.ir_type == ir.IRType.INT64:
                    if rs in consts and isinstance(consts[rs], int) and not isinstance(consts[rs], bool):
                        rv = consts[rs]
                        if (inst.op in ("+", "-", "<<", ">>", "|", "^") and rv == 0) or (inst.op in ("*", "//") and rv == 1):
                            new_insts.append(ir.CopyVal(dst=inst.dst, src=inst.lhs, span=sp))
                            changed = True
                            continue
                        if inst.op == "*" and rv == 0:
                            new_insts.append(ir.ConstInt(dst=inst.dst, value=0, span=sp))
                            changed = True
                            continue
                        if inst.op == "*" and rv == -1:
                            new_insts.append(ir.ScalarUnaryOp(dst=inst.dst, op="-", operand=inst.lhs, span=sp))
                            changed = True
                            continue
                        if inst.op == "%" and rv > 0 and (rv & (rv - 1)) == 0:
                            mask_slot = fn.new_slot(f"_mask_{rv - 1}", ir.IRType.INT64)
                            new_insts.append(ir.ConstInt(dst=mask_slot, value=rv - 1, span=sp))
                            new_insts.append(ir.ScalarBinOp(dst=inst.dst, op="&", lhs=inst.lhs, rhs=mask_slot, span=sp))
                            consts[mask_slot.slot_id] = rv - 1
                            def_counts[mask_slot.slot_id] = 1
                            changed = True
                            continue
                    if ls in consts and isinstance(consts[ls], int) and not isinstance(consts[ls], bool):
                        lv = consts[ls]
                        if inst.op in ("+", "|", "^") and lv == 0:
                            new_insts.append(ir.CopyVal(dst=inst.dst, src=inst.rhs, span=sp))
                            changed = True
                            continue
                        if inst.op == "*" and lv == 1:
                            new_insts.append(ir.CopyVal(dst=inst.dst, src=inst.rhs, span=sp))
                            changed = True
                            continue
                        if inst.op == "*" and lv == 0:
                            new_insts.append(ir.ConstInt(dst=inst.dst, value=0, span=sp))
                            changed = True
                            continue
                        if inst.op == "*" and lv == -1:
                            new_insts.append(ir.ScalarUnaryOp(dst=inst.dst, op="-", operand=inst.rhs, span=sp))
                            changed = True
                            continue
                elif inst.dst.ir_type == ir.IRType.FLOAT64:
                    if rs in consts and isinstance(consts[rs], float):
                        rv_f = consts[rs]
                        if inst.op == "*" and rv_f == 1.0:
                            new_insts.append(ir.CopyVal(dst=inst.dst, src=inst.lhs, span=sp))
                            changed = True
                            continue
                        if inst.op == "/" and rv_f in (2.0, 4.0, 8.0, 16.0, 0.5, 0.25):
                            inv_slot = fn.new_slot("_inv_f64", ir.IRType.FLOAT64)
                            inv_val = 1.0 / rv_f
                            new_insts.append(ir.ConstFloat(dst=inv_slot, value=inv_val, span=sp))
                            new_insts.append(ir.ScalarBinOp(dst=inst.dst, op="*", lhs=inst.lhs, rhs=inv_slot, span=sp))
                            consts[inv_slot.slot_id] = inv_val
                            def_counts[inv_slot.slot_id] = 1
                            changed = True
                            continue
                    if ls in consts and isinstance(consts[ls], float) and inst.op == "*" and consts[ls] == 1.0:
                        new_insts.append(ir.CopyVal(dst=inst.dst, src=inst.rhs, span=sp))
                        changed = True
                        continue

            if isinstance(inst, ir.ScalarCmp) and inst.lhs.slot_id in consts and inst.rhs.slot_id in consts:
                res_b = _eval_cmp(inst.op, consts[inst.lhs.slot_id], consts[inst.rhs.slot_id])
                new_insts.append(ir.ConstBool(dst=inst.dst, value=res_b, span=sp))
                changed = True
                continue

            # 2. Box(x) -> Unbox(y) fusion (matching types & direct truthiness check on unboxed scalars)
            if isinstance(inst, ir.Unbox) and inst.src.slot_id in boxes:
                unb = boxes[inst.src.slot_id]
                if unb.ir_type == inst.dst.ir_type:
                    new_insts.append(ir.CopyVal(dst=inst.dst, src=unb, span=sp))
                    changed = True
                    continue
                if inst.dst.ir_type == ir.IRType.BOOL and unb.ir_type == ir.IRType.INT64:
                    z_slot = fn.new_slot(f"opt_nz_{inst.dst.slot_id}", ir.IRType.INT64)
                    new_insts.append(ir.ConstInt(dst=z_slot, value=0, span=sp))
                    new_insts.append(ir.ScalarCmp(dst=inst.dst, op="!=", lhs=unb, rhs=z_slot, span=sp))
                    consts[z_slot.slot_id] = 0
                    def_counts[z_slot.slot_id] = 1
                    changed = True
                    continue
                if inst.dst.ir_type == ir.IRType.BOOL and unb.ir_type == ir.IRType.FLOAT64:
                    zf_slot = fn.new_slot(f"opt_fnz_{inst.dst.slot_id}", ir.IRType.FLOAT64)
                    new_insts.append(ir.ConstFloat(dst=zf_slot, value=0.0, span=sp))
                    new_insts.append(ir.ScalarCmp(dst=inst.dst, op="!=", lhs=unb, rhs=zf_slot, span=sp))
                    consts[zf_slot.slot_id] = 0.0
                    def_counts[zf_slot.slot_id] = 1
                    changed = True
                    continue

            # 3. PyCompare / PyBinOp on two boxed unboxed scalars -> direct ScalarCmp / ScalarBinOp + Box
            if isinstance(inst, ir.PyCompare):
                lu = boxes.get(inst.lhs.slot_id)
                ru = boxes.get(inst.rhs.slot_id)
                if lu is not None and ru is not None and lu.ir_type == ru.ir_type and lu.ir_type in (
                    ir.IRType.INT64,
                    ir.IRType.FLOAT64,
                    ir.IRType.BOOL,
                ):
                    new_insts.append(ir.ScalarCmp(dst=inst.dst, op=inst.op, lhs=lu, rhs=ru, span=sp))
                    changed = True
                    continue
                if (
                    lu is not None
                    and ru is not None
                    and {lu.ir_type, ru.ir_type} == {ir.IRType.INT64, ir.IRType.BOOL}
                ):
                    if lu.ir_type == ir.IRType.BOOL:
                        li = fn.new_slot(f"opt_bi_{inst.dst.slot_id}", ir.IRType.INT64)
                        new_insts.append(ir.BoolToInt(dst=li, src=lu, span=sp))
                        lu = li
                    if ru.ir_type == ir.IRType.BOOL:
                        ri = fn.new_slot(f"opt_bi_{inst.dst.slot_id}", ir.IRType.INT64)
                        new_insts.append(ir.BoolToInt(dst=ri, src=ru, span=sp))
                        ru = ri
                    new_insts.append(ir.ScalarCmp(dst=inst.dst, op=inst.op, lhs=lu, rhs=ru, span=sp))
                    changed = True
                    continue

            if isinstance(inst, ir.PyBinOp):
                lu = boxes.get(inst.lhs.slot_id)
                ru = boxes.get(inst.rhs.slot_id)
                if (
                    inst.op == "**"
                    and lu is not None
                    and lu.ir_type in (ir.IRType.INT64, ir.IRType.FLOAT64)
                    and ru is not None
                    and ru.slot_id in consts
                    and consts[ru.slot_id] == 2
                    and not isinstance(consts[ru.slot_id], bool)
                ):
                    sq = fn.new_slot(f"opt_sq_{inst.dst.slot_id}", lu.ir_type)
                    new_insts.append(ir.ScalarBinOp(dst=sq, op="*", lhs=lu, rhs=lu, span=sp))
                    new_insts.append(ir.Box(dst=inst.dst, src=sq, span=sp))
                    changed = True
                    continue
                if inst.op != "**" and lu is not None and ru is not None and lu.ir_type.is_unboxed and ru.ir_type.is_unboxed:
                    if inst.op == "/" or lu.ir_type == ir.IRType.FLOAT64 or ru.ir_type == ir.IRType.FLOAT64:
                        if inst.op in ("+", "-", "*", "/"):
                            fl = lu
                            if lu.ir_type != ir.IRType.FLOAT64:
                                fl = fn.new_slot(f"opt_fl_{lu.slot_id}", ir.IRType.FLOAT64)
                                new_insts.append(ir.IntToFloat(dst=fl, src=lu, span=sp))
                            fr = ru
                            if ru.ir_type != ir.IRType.FLOAT64:
                                fr = fn.new_slot(f"opt_fr_{ru.slot_id}", ir.IRType.FLOAT64)
                                new_insts.append(ir.IntToFloat(dst=fr, src=ru, span=sp))
                            fres = fn.new_slot(f"opt_fres_{inst.dst.slot_id}", ir.IRType.FLOAT64)
                            new_insts.append(ir.ScalarBinOp(dst=fres, op=inst.op, lhs=fl, rhs=fr, span=sp))
                            new_insts.append(ir.Box(dst=inst.dst, src=fres, span=sp))
                            changed = True
                            continue
                    elif inst.op in ("+", "-", "*", "//", "%", "&", "|", "^", "<<", ">>"):
                        il = lu
                        if lu.ir_type == ir.IRType.BOOL:
                            il = fn.new_slot(f"opt_il_{lu.slot_id}", ir.IRType.INT64)
                            new_insts.append(ir.BoolToInt(dst=il, src=lu, span=sp))
                        ir_v = ru
                        if ru.ir_type == ir.IRType.BOOL:
                            ir_v = fn.new_slot(f"opt_ir_{ru.slot_id}", ir.IRType.INT64)
                            new_insts.append(ir.BoolToInt(dst=ir_v, src=ru, span=sp))
                        ires = fn.new_slot(f"opt_ires_{inst.dst.slot_id}", ir.IRType.INT64)
                        new_insts.append(ir.ScalarBinOp(dst=ires, op=inst.op, lhs=il, rhs=ir_v, span=sp))
                        new_insts.append(ir.Box(dst=inst.dst, src=ires, span=sp))
                        changed = True
                        continue

            # 4. PyIs(Box(...), ConstNone) -> constant False / True
            if isinstance(inst, ir.PyIs):
                ls, rs = inst.lhs.slot_id, inst.rhs.slot_id
                if ls in none_slots and rs in none_slots:
                    new_insts.append(ir.ConstBool(dst=inst.dst, value=not inst.negate, span=sp))
                    changed = True
                    continue
                if (ls in boxes and rs in none_slots) or (rs in boxes and ls in none_slots):
                    new_insts.append(ir.ConstBool(dst=inst.dst, value=inst.negate, span=sp))
                    changed = True
                    continue

            # 5. Constant Branch -> Jump
            if isinstance(inst, ir.Branch) and inst.cond.slot_id in consts:
                tgt = inst.true_target if bool(consts[inst.cond.slot_id]) else inst.false_target
                new_insts.append(ir.Jump(target=tgt, span=sp))
                changed = True
                continue

            # 6. Drop no-op self CopyVal
            if isinstance(inst, ir.CopyVal) and inst.dst.slot_id == inst.src.slot_id:
                changed = True
                continue

            new_insts.append(inst)

        if len(new_insts) != len(blk.instructions) or any(a is not b for a, b in zip(new_insts, blk.instructions)):
            blk.instructions = new_insts
            changed = True
    return changed


def _reachable_blocks(fn: ir.IRFunction) -> Set[str]:
    visited: Set[str] = set()
    q: deque[str] = deque([fn.entry_label])
    while q:
        lbl = q.popleft()
        if lbl in visited or lbl not in fn.blocks:
            continue
        visited.add(lbl)
        blk = fn.blocks[lbl]
        if blk.unwind_target:
            q.append(blk.unwind_target)
        term = blk.instructions[-1]
        if isinstance(term, ir.Jump):
            q.append(term.target)
        elif isinstance(term, ir.Branch):
            q.append(term.true_target)
            q.append(term.false_target)
        elif isinstance(term, ir.IterNext):
            q.append(term.body_target)
            q.append(term.exit_target)
    return visited


def _pass_cfg_simplify(fn: ir.IRFunction) -> bool:
    """Thread trivial Jump-only blocks and drop unreachable basic blocks."""
    changed = False

    # Collapse trivial trampoline blocks `B: [Jump(T)]`
    trampolines: Dict[str, str] = {}
    for lbl, blk in fn.blocks.items():
        if lbl == fn.entry_label:
            continue
        if len(blk.instructions) == 1 and isinstance(blk.instructions[0], ir.Jump):
            tgt = blk.instructions[0].target
            if tgt != lbl:
                trampolines[lbl] = tgt

    if trampolines:
        # Transitively resolve trampoline targets (guard cycles)
        resolved: Dict[str, str] = {}
        for src, tgt in trampolines.items():
            seen = {src}
            cur = tgt
            while cur in trampolines and cur not in seen:
                seen.add(cur)
                cur = trampolines[cur]
            resolved[src] = cur

        for blk in fn.blocks.values():
            if blk.unwind_target in resolved:
                blk.unwind_target = resolved[blk.unwind_target]
                changed = True
            term = blk.instructions[-1]
            if isinstance(term, ir.Jump) and term.target in resolved:
                term.target = resolved[term.target]
                changed = True
            elif isinstance(term, ir.Branch):
                if term.true_target in resolved:
                    term.true_target = resolved[term.true_target]
                    changed = True
                if term.false_target in resolved:
                    term.false_target = resolved[term.false_target]
                    changed = True
            elif isinstance(term, ir.IterNext):
                if term.body_target in resolved:
                    term.body_target = resolved[term.body_target]
                    changed = True
                if term.exit_target in resolved:
                    term.exit_target = resolved[term.exit_target]
                    changed = True

    reach = _reachable_blocks(fn)
    if len(reach) < len(fn.blocks):
        fn.blocks = {lbl: blk for lbl, blk in fn.blocks.items() if lbl in reach}
        changed = True
    return changed


def _pass_dce_and_compact_slots(fn: ir.IRFunction) -> bool:
    """Eliminate unused pure instructions and pack local `fn.slots` densely."""
    changed = False
    pinned: Set[int] = {p.slot_id for p in fn.params}
    if fn.vararg_slot is not None:
        pinned.add(fn.vararg_slot.slot_id)
    if fn.kwarg_slot is not None:
        pinned.add(fn.kwarg_slot.slot_id)

    while True:
        used: Set[int] = set(pinned)
        for blk in fn.blocks.values():
            for inst in blk.instructions:
                for rv in _inst_reads(inst):
                    used.add(rv.slot_id)

        removed_any = False
        for blk in fn.blocks.values():
            kept: List[ir.IRInst] = []
            for inst in blk.instructions:
                dst = _inst_dst(inst)
                is_pure = isinstance(inst, _SAFE_UNBOX_PURE_TYPES) or (
                    isinstance(inst, ir.ScalarBinOp) and inst.op not in ("/", "//", "%")
                )
                if dst is not None and is_pure and dst.slot_id not in used:
                    removed_any = True
                    changed = True
                    continue
                kept.append(inst)
            if len(kept) != len(blk.instructions):
                blk.instructions = kept
        if not removed_any:
            break

    # Compact unused slots so stack frame & Py_DecRef teardown contain zero dead slots
    referenced: Set[int] = set(pinned)
    for blk in fn.blocks.values():
        for inst in blk.instructions:
            for d in _inst_extra_defs(inst):
                referenced.add(d.slot_id)
            for rv in _inst_reads(inst):
                referenced.add(rv.slot_id)

    if len(referenced) < len(fn.slots):
        new_slots: List[ir.IRValue] = []
        remap: Dict[int, ir.IRValue] = {}
        for old_val in fn.slots:
            if old_val.slot_id not in referenced:
                continue
            new_val = ir.IRValue(
                slot_id=len(new_slots),
                name=old_val.name,
                ir_type=old_val.ir_type,
                ownership=old_val.ownership,
            )
            new_slots.append(new_val)
            remap[old_val.slot_id] = new_val

        fn.slots = new_slots
        fn.params = [remap[p.slot_id] for p in fn.params]
        if fn.vararg_slot is not None:
            fn.vararg_slot = remap[fn.vararg_slot.slot_id]
        if fn.kwarg_slot is not None:
            fn.kwarg_slot = remap[fn.kwarg_slot.slot_id]

        for blk in fn.blocks.values():
            for idx, inst in enumerate(blk.instructions):
                inst = _rewrite_inst_reads(inst, remap)
                if isinstance(inst, ir.FetchException):
                    inst = ir.FetchException(
                        exc_type=remap[inst.exc_type.slot_id],
                        exc_val=remap[inst.exc_val.slot_id],
                        exc_tb=remap[inst.exc_tb.slot_id],
                        span=inst.span,
                    )
                else:
                    dst = _inst_dst(inst)
                    if dst is not None and dst.slot_id in remap:
                        # Update dst attribute cleanly without mutating frozen IRValue
                        inst.dst = remap[dst.slot_id]  # type: ignore[attr-defined]
                blk.instructions[idx] = inst
        changed = True
    return changed


def _pass_local_cse(fn: ir.IRFunction) -> bool:
    """Eliminate duplicate pure scalar/constant computations on immutable SSA values within a block."""
    def_counts: Dict[int, int] = {}
    for p in fn.params:
        def_counts[p.slot_id] = def_counts.get(p.slot_id, 0) + 1
    if fn.vararg_slot is not None:
        def_counts[fn.vararg_slot.slot_id] = def_counts.get(fn.vararg_slot.slot_id, 0) + 1
    if fn.kwarg_slot is not None:
        def_counts[fn.kwarg_slot.slot_id] = def_counts.get(fn.kwarg_slot.slot_id, 0) + 1
    for blk in fn.blocks.values():
        for inst in blk.instructions:
            for d in _inst_extra_defs(inst):
                def_counts[d.slot_id] = def_counts.get(d.slot_id, 0) + 1

    changed = False
    _COMM_INT_F64 = frozenset({"+", "*"})
    _COMM_INT_ONLY = frozenset({"&", "|", "^"})
    for blk in fn.blocks.values():
        avail: Dict[Tuple[Any, ...], ir.IRValue] = {}
        new_insts: List[ir.IRInst] = []
        blk_changed = False
        for inst in blk.instructions:
            dst = _inst_dst(inst)
            key: Optional[Tuple[Any, ...]] = None
            if dst is not None and def_counts.get(dst.slot_id, 0) == 1:
                if isinstance(inst, ir.ConstInt):
                    key = ("ci", dst.ir_type, inst.value)
                elif isinstance(inst, ir.ConstFloat):
                    # Preserve -0.0 vs +0.0 bit-identity and distinct NaNs safely
                    if not math.isnan(inst.value):
                        key = ("cf", dst.ir_type, struct.pack("<d", inst.value))
                elif isinstance(inst, ir.ConstBool):
                    key = ("cb", dst.ir_type, inst.value)
                elif isinstance(inst, ir.ConstNone):
                    key = ("cn", dst.ir_type)
                elif isinstance(inst, ir.IntToFloat) and def_counts.get(inst.src.slot_id, 0) == 1:
                    key = ("i2f", dst.ir_type, inst.src.slot_id)
                elif isinstance(inst, ir.BoolToInt) and def_counts.get(inst.src.slot_id, 0) == 1:
                    key = ("b2i", dst.ir_type, inst.src.slot_id)
                elif isinstance(inst, ir.ScalarUnaryOp) and def_counts.get(inst.operand.slot_id, 0) == 1:
                    key = ("su", dst.ir_type, inst.op, inst.operand.slot_id)
                elif isinstance(inst, ir.ScalarCmp) and def_counts.get(inst.lhs.slot_id, 0) == 1 and def_counts.get(inst.rhs.slot_id, 0) == 1:
                    l_s, r_s = inst.lhs.slot_id, inst.rhs.slot_id
                    if inst.op in ("==", "!=") and l_s > r_s:
                        l_s, r_s = r_s, l_s
                    key = ("sc", dst.ir_type, inst.op, l_s, r_s)
                elif isinstance(inst, ir.ScalarBinOp) and def_counts.get(inst.lhs.slot_id, 0) == 1 and def_counts.get(inst.rhs.slot_id, 0) == 1:
                    l_s, r_s = inst.lhs.slot_id, inst.rhs.slot_id
                    if (
                        (inst.op in _COMM_INT_F64 or (dst.ir_type == ir.IRType.INT64 and inst.op in _COMM_INT_ONLY))
                        and l_s > r_s
                    ):
                        l_s, r_s = r_s, l_s
                    key = ("sb", dst.ir_type, inst.op, l_s, r_s)

            if key is not None and dst is not None:
                prev = avail.get(key)
                if prev is not None and prev.ir_type == dst.ir_type:
                    new_insts.append(ir.CopyVal(dst=dst, src=prev, span=inst.span))
                    blk_changed = True
                    changed = True
                    continue
                avail[key] = dst
            new_insts.append(inst)

        if blk_changed:
            blk.instructions = new_insts
    return changed


def optimize_ir_function(fn: ir.IRFunction, max_iterations: int = 4) -> None:
    """Run iterative fixed-point IR optimization passes on `fn`."""
    for _ in range(max_iterations):
        changed = False
        changed |= _pass_ssa_peephole_and_fold(fn)
        changed |= _pass_local_cse(fn)
        changed |= _pass_cfg_simplify(fn)
        changed |= _pass_dce_and_compact_slots(fn)
        if not changed:
            break


def optimize_ir_module(module: ir.IRModule, program: Optional[ir.IRProgram] = None) -> ir.IRModule:
    """Optimize every function in `module` and verify the resulting SSA/CFG IR."""
    ir.verify_ir_module(module, program=program)
    for fn in module.functions.values():
        optimize_ir_function(fn)
    ir.verify_ir_module(module, program=program)
    return module


def optimize_ir_program(program: ir.IRProgram) -> ir.IRProgram:
    """Optimize every compiled module in `program` and re-verify invariants."""
    ir.verify_ir_program(program)
    for mod in program.modules.values():
        for fn in mod.functions.values():
            optimize_ir_function(fn)
    ir.verify_ir_program(program)
    return program


def compute_scalar_stack_groups(fn: ir.IRFunction, excluded_slot_ids: Set[int]) -> Dict[int, int]:
    """Map single-block unboxed stack slots with disjoint intervals onto shared canonical slot IDs."""
    def_counts: Dict[int, int] = {}
    pinned: Set[int] = set(excluded_slot_ids)
    for p in fn.params:
        pinned.add(p.slot_id)
        def_counts[p.slot_id] = def_counts.get(p.slot_id, 0) + 1
    if fn.vararg_slot is not None:
        pinned.add(fn.vararg_slot.slot_id)
        def_counts[fn.vararg_slot.slot_id] = def_counts.get(fn.vararg_slot.slot_id, 0) + 1
    if fn.kwarg_slot is not None:
        pinned.add(fn.kwarg_slot.slot_id)
        def_counts[fn.kwarg_slot.slot_id] = def_counts.get(fn.kwarg_slot.slot_id, 0) + 1

    block_refs: Dict[int, Set[str]] = {}
    slot_types: Dict[int, ir.IRType] = {}
    for s in fn.slots:
        slot_types[s.slot_id] = s.ir_type

    for lbl, blk in fn.blocks.items():
        for inst in blk.instructions:
            for d in _inst_extra_defs(inst):
                def_counts[d.slot_id] = def_counts.get(d.slot_id, 0) + 1
                block_refs.setdefault(d.slot_id, set()).add(lbl)
                slot_types.setdefault(d.slot_id, d.ir_type)
            for rv in _inst_reads(inst):
                block_refs.setdefault(rv.slot_id, set()).add(lbl)

    rep_map: Dict[int, int] = {}
    for lbl, blk in fn.blocks.items():
        intervals: Dict[int, List[int]] = {}
        for idx, inst in enumerate(blk.instructions):
            for rv in _inst_reads(inst):
                sid = rv.slot_id
                if (
                    sid not in pinned
                    and def_counts.get(sid, 0) == 1
                    and len(block_refs.get(sid, ())) == 1
                    and slot_types.get(sid) in (ir.IRType.INT64, ir.IRType.FLOAT64, ir.IRType.BOOL)
                ):
                    iv = intervals.get(sid)
                    if iv is not None and idx > iv[1]:
                        iv[1] = idx
            for d in _inst_extra_defs(inst):
                sid = d.slot_id
                if (
                    sid not in pinned
                    and def_counts.get(sid, 0) == 1
                    and len(block_refs.get(sid, ())) == 1
                    and slot_types.get(sid) in (ir.IRType.INT64, ir.IRType.FLOAT64, ir.IRType.BOOL)
                ):
                    iv = intervals.get(sid)
                    if iv is None:
                        intervals[sid] = [idx, idx]
                    elif idx < iv[0]:
                        iv[0] = idx

        # Linear-scan interval coloring for 8-byte stack slots within this block
        bins: List[Tuple[int, int]] = []  # (rep_slot_id, end_idx)
        for sid, (start_idx, end_idx) in sorted(intervals.items(), key=lambda kv: (kv[1][0], kv[1][1], kv[0])):
            placed = False
            for b_i, (rep_sid, b_end) in enumerate(bins):
                if b_end < start_idx:
                    bins[b_i] = (rep_sid, end_idx)
                    rep_map[sid] = rep_sid
                    placed = True
                    break
            if not placed:
                bins.append((sid, end_idx))
                rep_map[sid] = sid
    return rep_map
