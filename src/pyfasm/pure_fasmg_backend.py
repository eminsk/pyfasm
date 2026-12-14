"""Zero-Python-Runtime Pure-Native ``fasmg`` Compiler Backend (``--profile pure-fasmg``).

Compiles verified scalar / control-flow / native-call ``ir.IRModule`` programs
directly into ultra-compact standalone native x86-64 executables on:
- Windows x64 (`PE64`, `VirtualAlloc` bounded arena + `WriteFile` + `ExitProcess`),
- Linux x86-64 (`ELF64` static direct-syscall binary, `mmap` arena + `sys_write`),
- macOS x86-64 (`MachO64` with `libSystem.B.dylib`, `16KB` page aligned).

Guarantees:
- Zero CPython DLL/interpreter runtime dependency,
- Checked signed 64-bit arithmetic overflow (`jo` -> exit 2) and division-by-zero (`exit 3`),
- Bounded arena heap manager with explicit OOM/capacity guards (`exit 4`),
- Direct native `print(...)` formatting (`int`, `float`, `bool`, UTF-8 `str`),
- Compatible with ``fasm-modern-sdk`` hashing/UI equates (``data_structures.inc``, ``ui_fluent.inc``).
"""
from __future__ import annotations

from dataclasses import dataclass
import struct
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from pyfasm import ir
from pyfasm.fasmg_backend import _abi_params, emit_stack_probe_sub
from pyfasm.ir_opt import optimize_ir_module


class PureUnsupportedOperationError(RuntimeError):
    """Raised when code uses dynamic CPython features unsupported by ``pure-fasmg``."""


_PURE_WIN64_REGS = ("r12", "r13", "r14", "r15", "rbx")
_PURE_SYSV_REGS = ("r12", "r13", "r14", "r15", "rbx")


def _analyze_pure_regs(fn: ir.IRFunction) -> Tuple[Dict[int, str], Dict[int, str]]:
    """Assign hot scalar loop variables to callee-saved GPRs and XMMs."""
    blocks = list(fn.blocks.values())
    idx_map = {b.label: i for i, b in enumerate(blocks)}
    weights = {b.label: 1 for b in blocks}
    for i, blk in enumerate(blocks):
        if not blk.instructions:
            continue
        last = blk.instructions[-1]
        succs: List[str] = []
        if isinstance(last, ir.Jump):
            succs = [last.target]
        elif isinstance(last, ir.Branch):
            succs = [last.true_target, last.false_target]
        for s in succs:
            si = idx_map.get(s)
            if si is not None and si <= i:
                for j in range(si, i + 1):
                    weights[blocks[j].label] = min(1000, weights[blocks[j].label] * 8)

    param_ids = {p.slot_id for p in fn.params}
    uses: Dict[int, int] = {}
    kinds: Dict[int, ir.IRType] = {}

    def _bump(v: Optional[ir.IRValue], w: int) -> None:
        if v is None or v.slot_id < 0:
            return
        kinds[v.slot_id] = v.ir_type
        uses[v.slot_id] = uses.get(v.slot_id, 0) + w

    for blk in blocks:
        w = weights.get(blk.label, 1)
        for inst in blk.instructions:
            d = getattr(inst, "dst", None)
            if isinstance(d, ir.IRValue):
                _bump(d, w)
            for attr in ("src", "operand", "lhs", "rhs", "cond", "value"):
                v = getattr(inst, attr, None)
                if isinstance(v, ir.IRValue):
                    _bump(v, w)
            for a in getattr(inst, "args", ()) or ():
                if isinstance(a, ir.IRValue):
                    _bump(a, w)

    gpr_cands = [
        (uses[vid], vid)
        for vid, t in kinds.items()
        if t in (ir.IRType.INT64, ir.IRType.BOOL) and vid not in param_ids
    ]
    xmm_cands = [
        (uses[vid], vid)
        for vid, t in kinds.items()
        if t == ir.IRType.FLOAT64 and vid not in param_ids
    ]
    gpr_cands.sort(reverse=True)
    xmm_cands.sort(reverse=True)
    gprs = {vid: _PURE_WIN64_REGS[i] for i, (_, vid) in enumerate(gpr_cands[: len(_PURE_WIN64_REGS)])}
    xmms = {vid: f"xmm{i + 6}" for i, (_, vid) in enumerate(xmm_cands[:6])}
    return gprs, xmms


def _fasm_bytes(data: bytes) -> str:
    return ", ".join(f"0x{b:02X}" for b in data)


@dataclass
class PureCompileArtifact:
    asm_code: str
    target: str
    entry_function: str
    function_count: int


class PureFasmgBackend:
    """Zero-runtime native x86-64 ``fasmg`` code generator with checked safety."""

    def __init__(self, target: str = "win64", arena_bytes: int = 1048576) -> None:
        raw = (target or "win64").strip().lower()
        if raw in ("win64", "windows", "win", "pe64"):
            self.target = "win64"
        elif raw in ("linux", "elf", "elf64"):
            self.target = "linux"
        elif raw in ("macos", "darwin", "apple", "macho", "macho64"):
            self.target = "macos"
        else:
            raise ValueError(f"Unsupported pure-fasmg target (requires x86-64 OS): {target!r}")
        self.arena_bytes = max(65536, int(arena_bytes))
        self._cstrs: Dict[bytes, str] = {}
        self._f64s: Dict[bytes, str] = {}
        self._uid = 0

    def _next_uid(self) -> int:
        self._uid += 1
        return self._uid

    def _cstr(self, s: str) -> str:
        raw = s.encode("utf-8") + b"\x00"
        if raw not in self._cstrs:
            self._cstrs[raw] = f"_pcstr_{len(self._cstrs)}"
        return self._cstrs[raw]

    def _f64(self, val: float) -> str:
        raw = struct.pack("<d", float(val))
        if raw not in self._f64s:
            self._f64s[raw] = f"_pf64_{len(self._f64s)}"
        return self._f64s[raw]

    def _arg_reg(self, idx: int) -> str:
        win = ("rcx", "rdx", "r8", "r9")
        sysv = ("rdi", "rsi", "rdx", "rcx", "r8", "r9")
        return (win if self.target == "win64" else sysv)[idx]

    def _emit_pure_function(
        self,
        fn: ir.IRFunction,
        mod: ir.IRModule,
        mod_globals: Dict[str, ir.IRFunction],
    ) -> List[str]:
        gprs, xmms = _analyze_pure_regs(fn)
        params = _abi_params(fn)
        slot_offs: Dict[int, int] = {}
        used_gprs = sorted(set(gprs.values()))
        used_xmms = sorted(set(xmms.values()))

        gpr_saves: List[Tuple[str, int]] = []
        cursor = 0
        for s in fn.slots:
            if s.slot_id not in gprs and s.slot_id not in xmms:
                cursor += 8
                slot_offs[s.slot_id] = cursor
        for g in used_gprs:
            cursor += 8
            gpr_saves.append((g, cursor))
        xmm_saves: List[Tuple[str, int]] = []
        for x in used_xmms:
            cursor += 8
            xmm_saves.append((x, cursor))
        cursor += 8
        arena_mark_off = cursor
        # Scratch 32B shadow space + extra alignment
        frame_bytes = ((cursor + 48 + 15) // 16) * 16

        # Track compile-time identities inside this function so module init & print work natively
        boxed_src: Dict[int, ir.IRValue] = {}
        virtual_scalar: Dict[int, ir.IRType] = {}
        const_strs: Dict[int, str] = {}
        builtin_targets: Dict[int, str] = {}
        mod_obj_ids: Set[int] = set()
        func_ref_targets: Dict[int, ir.IRFunction] = {}

        def _op_gpr(v: ir.IRValue) -> str:
            if v.slot_id in gprs:
                return gprs[v.slot_id]
            return f"qword [rbp - {slot_offs[v.slot_id]}]"

        def _store_gpr(out_l: List[str], dst: ir.IRValue, reg: str) -> None:
            if dst.slot_id in gprs:
                if gprs[dst.slot_id] != reg:
                    out_l.append(f"    mov {gprs[dst.slot_id]}, {reg}")
            else:
                out_l.append(f"    mov qword [rbp - {slot_offs[dst.slot_id]}], {reg}")

        def _op_xmm(v: ir.IRValue) -> str:
            if v.slot_id in xmms:
                return xmms[v.slot_id]
            return f"qword [rbp - {slot_offs[v.slot_id]}]"

        def _store_xmm(out_l: List[str], dst: ir.IRValue, xreg: str) -> None:
            if dst.slot_id in xmms:
                if xmms[dst.slot_id] != xreg:
                    out_l.append(f"    movsd {xmms[dst.slot_id]}, {xreg}")
            else:
                out_l.append(f"    movsd qword [rbp - {slot_offs[dst.slot_id]}], {xreg}")

        def _resolve_scalar(v: ir.IRValue) -> Optional[Tuple[ir.IRType, str]]:
            if v.slot_id in virtual_scalar:
                return virtual_scalar[v.slot_id], f"qword [rbp - {slot_offs[v.slot_id]}]"
            if v.slot_id in boxed_src:
                orig = boxed_src[v.slot_id]
                op = _op_xmm(orig) if orig.ir_type == ir.IRType.FLOAT64 else _op_gpr(orig)
                return orig.ir_type, op
            if v.ir_type != ir.IRType.PYOBJ:
                op = _op_xmm(v) if v.ir_type == ir.IRType.FLOAT64 else _op_gpr(v)
                return v.ir_type, op
            return None

        def _store_virtual_scalar(dst: ir.IRValue, ir_type: ir.IRType, reg: str) -> None:
            if ir_type == ir.IRType.FLOAT64:
                if dst.slot_id in xmms:
                    if xmms[dst.slot_id] != reg:
                        lines.append(f"    movsd {xmms[dst.slot_id]}, {reg}")
                else:
                    lines.append(f"    movsd qword [rbp - {slot_offs[dst.slot_id]}], {reg}")
            else:
                if dst.slot_id in gprs:
                    if gprs[dst.slot_id] != reg:
                        lines.append(f"    mov {gprs[dst.slot_id]}, {reg}")
                else:
                    lines.append(f"    mov qword [rbp - {slot_offs[dst.slot_id]}], {reg}")
            if dst.ir_type == ir.IRType.PYOBJ:
                virtual_scalar[dst.slot_id] = ir_type

        def _emit_cmp(op: str, l_t: ir.IRType, l_op: str, r_t: ir.IRType, r_op: str, dst: ir.IRValue) -> None:
            if l_t == ir.IRType.FLOAT64 or r_t == ir.IRType.FLOAT64:
                if l_t == ir.IRType.FLOAT64:
                    lines.append(f"    movsd xmm0, {l_op}")
                else:
                    lines.append(f"    cvtsi2sd xmm0, {l_op}")
                if r_t == ir.IRType.FLOAT64:
                    lines.append(f"    movsd xmm1, {r_op}")
                else:
                    lines.append(f"    cvtsi2sd xmm1, {r_op}")
                if op == "<":
                    # Swap operands so NaN (CF=1, ZF=1) yields False for `seta`
                    lines.append("    ucomisd xmm1, xmm0")
                    lines.append("    seta al")
                elif op == "<=":
                    lines.append("    ucomisd xmm1, xmm0")
                    lines.append("    setae al")
                elif op == ">":
                    lines.append("    ucomisd xmm0, xmm1")
                    lines.append("    seta al")
                elif op == ">=":
                    lines.append("    ucomisd xmm0, xmm1")
                    lines.append("    setae al")
                elif op == "==":
                    lines.append("    ucomisd xmm0, xmm1")
                    lines.append("    sete al")
                    lines.append("    setnp r10b")
                    lines.append("    and al, r10b")
                elif op == "!=":
                    lines.append("    ucomisd xmm0, xmm1")
                    lines.append("    setne al")
                    lines.append("    setp r10b")
                    lines.append("    or al, r10b")
                else:
                    raise PureUnsupportedOperationError(f"Unsupported float compare {op!r} in pure-fasmg")
            else:
                lines.append(f"    mov rax, {l_op}")
                lines.append(f"    cmp rax, {r_op}")
                imap = {"==": "sete", "!=": "setne", "<": "setl", "<=": "setle", ">": "setg", ">=": "setge"}
                if op not in imap:
                    raise PureUnsupportedOperationError(f"Unsupported scalar compare {op!r} in pure-fasmg")
                lines.append(f"    {imap[op]} al")
            lines.append("    movzx eax, al")
            _store_virtual_scalar(dst, ir.IRType.BOOL, "rax")

        def _emit_binop(
            op: str,
            l_t: ir.IRType,
            l_op: str,
            r_t: ir.IRType,
            r_op: str,
            dst: ir.IRValue,
        ) -> None:
            out_t = dst.ir_type
            if out_t == ir.IRType.PYOBJ:
                if op == "/" or l_t == ir.IRType.FLOAT64 or r_t == ir.IRType.FLOAT64:
                    out_t = ir.IRType.FLOAT64
                else:
                    out_t = ir.IRType.INT64
            if out_t == ir.IRType.FLOAT64:
                if l_t == ir.IRType.FLOAT64:
                    lines.append(f"    movsd xmm0, {l_op}")
                else:
                    lines.append(f"    cvtsi2sd xmm0, {l_op}")
                if r_t == ir.IRType.FLOAT64:
                    lines.append(f"    movsd xmm2, {r_op}")
                else:
                    lines.append(f"    cvtsi2sd xmm2, {r_op}")
                if op == "+":
                    lines.append("    addsd xmm0, xmm2")
                elif op == "-":
                    lines.append("    subsd xmm0, xmm2")
                elif op == "*":
                    lines.append("    mulsd xmm0, xmm2")
                elif op == "/":
                    lines.append("    pxor xmm1, xmm1")
                    lines.append("    ucomisd xmm2, xmm1")
                    lines.append("    je _pyfasm_pure_trap_div0")
                    lines.append("    divsd xmm0, xmm2")
                else:
                    raise PureUnsupportedOperationError(f"Float operator {op!r} unsupported in pure-fasmg")
                _store_virtual_scalar(dst, ir.IRType.FLOAT64, "xmm0")
                return

            lines.append(f"    mov rax, {l_op}")
            if op == "+":
                lines.append(f"    add rax, {r_op}")
                lines.append("    jo _pyfasm_pure_trap_ovf")
            elif op == "-":
                lines.append(f"    sub rax, {r_op}")
                lines.append("    jo _pyfasm_pure_trap_ovf")
            elif op == "*":
                lines.append(f"    imul rax, {r_op}")
                lines.append("    jo _pyfasm_pure_trap_ovf")
            elif op in ("//", "%"):
                a0 = self._arg_reg(0)
                a1 = self._arg_reg(1)
                lines.append(f"    mov r10, {r_op}")
                lines.append(f"    mov {a0}, rax")
                lines.append(f"    mov {a1}, r10")
                lines.append(f"    call {'_pyfasm_pure_floordiv' if op == '//' else '_pyfasm_pure_mod'}")
            elif op == "**":
                a0 = self._arg_reg(0)
                a1 = self._arg_reg(1)
                lines.append(f"    mov r10, {r_op}")
                lines.append(f"    mov {a0}, rax")
                lines.append(f"    mov {a1}, r10")
                lines.append("    call _pyfasm_pure_ipow")
            elif op == "&":
                lines.append(f"    and rax, {r_op}")
            elif op == "|":
                lines.append(f"    or rax, {r_op}")
            elif op == "^":
                lines.append(f"    xor rax, {r_op}")
            elif op == "<<":
                lines.append(f"    mov rcx, {r_op}")
                lines.append("    shl rax, cl")
            elif op == ">>":
                lines.append(f"    mov rcx, {r_op}")
                lines.append("    sar rax, cl")
            else:
                raise PureUnsupportedOperationError(f"Int operator {op!r} unsupported in pure-fasmg")
            _store_virtual_scalar(dst, ir.IRType.INT64, "rax")

        def _emit_unop(op: str, s_t: ir.IRType, s_op: str, dst: ir.IRValue) -> None:
            if op == "not":
                if s_t == ir.IRType.FLOAT64:
                    lines.append(f"    movsd xmm0, {s_op}")
                    lines.append("    pxor xmm1, xmm1")
                    lines.append("    ucomisd xmm0, xmm1")
                    lines.append("    sete al")
                    lines.append("    setnp r10b")
                    lines.append("    and al, r10b")
                else:
                    lines.append(f"    mov rax, {s_op}")
                    lines.append("    test rax, rax")
                    lines.append("    setz al")
                lines.append("    movzx eax, al")
                _store_virtual_scalar(dst, ir.IRType.BOOL, "rax")
            elif s_t == ir.IRType.FLOAT64:
                lines.append(f"    movsd xmm0, {s_op}")
                if op == "-":
                    lines.append("    movq rax, xmm0")
                    lines.append("    mov r10, 1")
                    lines.append("    ror r10, 1")
                    lines.append("    xor rax, r10")
                    lines.append("    movq xmm0, rax")
                _store_virtual_scalar(dst, ir.IRType.FLOAT64, "xmm0")
            else:
                lines.append(f"    mov rax, {s_op}")
                if op == "-":
                    lines.append("    neg rax")
                    lines.append("    jo _pyfasm_pure_trap_ovf")
                elif op == "~":
                    lines.append("    not rax")
                _store_virtual_scalar(dst, ir.IRType.INT64, "rax")

        lines: List[str] = [
            f"_pyfasm_pure_{fn.name}:",
            "    push rbp",
            "    mov rbp, rsp",
        ]
        emit_stack_probe_sub(
            lines,
            frame_bytes,
            f".sp_lp_{self._next_uid()}",
            is_win64=(self.target == "win64"),
        )
        for g, off in gpr_saves:
            lines.append(f"    mov qword [rbp - {off}], {g}")
        for x, off in xmm_saves:
            lines.append(f"    movsd qword [rbp - {off}], {x}")
        # Function-scoped arena watermark reset for scalar/void returns (G1.5 bounded memory reuse)
        lines.append("    mov rax, qword [pure_arena_used]")
        lines.append(f"    mov qword [rbp - {arena_mark_off}], rax")

        # Save incoming params according to target ABI
        max_gpr = 4 if self.target == "win64" else 6
        max_xmm = 4 if self.target == "win64" else 8
        g_i = 0
        x_i = 0
        for idx, p in enumerate(params):
            if self.target == "win64":
                if idx < 4:
                    if p.ir_type == ir.IRType.FLOAT64:
                        _store_xmm(lines, p, f"xmm{idx}")
                    else:
                        _store_gpr(lines, p, ("rcx", "rdx", "r8", "r9")[idx])
                else:
                    lines.append(f"    mov rax, qword [rbp + {16 + idx * 8}]")
                    if p.ir_type == ir.IRType.FLOAT64:
                        lines.append(f"    mov qword [rbp - {slot_offs[p.slot_id]}], rax")
                    else:
                        _store_gpr(lines, p, "rax")
            else:
                if p.ir_type == ir.IRType.FLOAT64:
                    if x_i < max_xmm:
                        _store_xmm(lines, p, f"xmm{x_i}")
                        x_i += 1
                    else:
                        raise PureUnsupportedOperationError("Too many float stack arguments for pure-fasmg SysV64")
                else:
                    if g_i < max_gpr:
                        _store_gpr(lines, p, ("rdi", "rsi", "rdx", "rcx", "r8", "r9")[g_i])
                        g_i += 1
                    else:
                        raise PureUnsupportedOperationError("Too many GPR stack arguments for pure-fasmg SysV64")

        def _blk(lbl: str) -> str:
            return f".pure_{fn.name}_{lbl}"

        ret_lbl = f".pure_{fn.name}_epilogue"

        for bname, blk in fn.blocks.items():
            lines.append(f"{_blk(bname)}:")
            for inst in blk.instructions:
                if isinstance(inst, ir.ConstInt):
                    if -2147483648 <= inst.value <= 2147483647:
                        lines.append(f"    mov {_op_gpr(inst.dst)}, {inst.value}")
                    else:
                        lines.append(f"    mov rax, 0x{inst.value & 0xFFFFFFFFFFFFFFFF:016X}")
                        _store_gpr(lines, inst.dst, "rax")
                elif isinstance(inst, ir.ConstFloat):
                    lbl = self._f64(inst.value)
                    if inst.dst.slot_id in xmms:
                        lines.append(f"    movsd {xmms[inst.dst.slot_id]}, qword [{lbl}]")
                    else:
                        lines.append(f"    movsd xmm0, qword [{lbl}]")
                        lines.append(f"    movsd qword [rbp - {slot_offs[inst.dst.slot_id]}], xmm0")
                elif isinstance(inst, ir.ConstBool):
                    lines.append(f"    mov {_op_gpr(inst.dst)}, {1 if inst.value else 0}")
                elif isinstance(inst, ir.ConstStr):
                    const_strs[inst.dst.slot_id] = inst.value
                elif isinstance(inst, ir.ConstNone):
                    pass
                elif isinstance(inst, ir.GetModuleObj):
                    mod_obj_ids.add(inst.dst.slot_id)
                elif isinstance(inst, ir.GetGlobal):
                    if inst.name in ("print", "abs", "min", "max", "int", "float", "bool"):
                        builtin_targets[inst.dst.slot_id] = inst.name
                    elif inst.name in mod_globals:
                        func_ref_targets[inst.dst.slot_id] = mod_globals[inst.name]
                    else:
                        raise PureUnsupportedOperationError(
                            f"Global {inst.name!r} requires CPython runtime; compile with --profile compiled-python"
                        )
                elif isinstance(inst, ir.MakeFuncRef):
                    if inst.func_name in mod.functions:
                        func_ref_targets[inst.dst.slot_id] = mod.functions[inst.func_name]
                elif isinstance(inst, ir.SetAttr):
                    if inst.obj.slot_id in mod_obj_ids and inst.value.slot_id in func_ref_targets:
                        mod_globals[inst.attr] = func_ref_targets[inst.value.slot_id]
                        continue
                    raise PureUnsupportedOperationError(
                        "Dynamic attribute mutation is unsupported in --profile pure-fasmg; use --profile compiled-python"
                    )
                elif isinstance(inst, ir.Box):
                    if inst.src.slot_id in virtual_scalar:
                        virtual_scalar[inst.dst.slot_id] = virtual_scalar[inst.src.slot_id]
                        lines.append(f"    mov rax, qword [rbp - {slot_offs[inst.src.slot_id]}]")
                        lines.append(f"    mov qword [rbp - {slot_offs[inst.dst.slot_id]}], rax")
                    elif inst.src.ir_type == ir.IRType.PYOBJ and inst.src.slot_id in boxed_src:
                        boxed_src[inst.dst.slot_id] = boxed_src[inst.src.slot_id]
                    elif inst.src.ir_type == ir.IRType.PYOBJ and inst.src.slot_id in const_strs:
                        const_strs[inst.dst.slot_id] = const_strs[inst.src.slot_id]
                    else:
                        boxed_src[inst.dst.slot_id] = inst.src
                elif isinstance(inst, ir.Unbox):
                    sc = _resolve_scalar(inst.src)
                    if sc is None:
                        raise PureUnsupportedOperationError(
                            "Dynamic Unbox from Python object requires --profile compiled-python"
                        )
                    st, sop = sc
                    dt = inst.dst.ir_type
                    if dt == ir.IRType.FLOAT64:
                        if st == ir.IRType.FLOAT64:
                            lines.append(f"    movsd xmm0, {sop}")
                        else:
                            lines.append(f"    cvtsi2sd xmm0, {sop}")
                        _store_xmm(lines, inst.dst, "xmm0")
                    elif dt == ir.IRType.BOOL:
                        if st == ir.IRType.FLOAT64:
                            lines.append(f"    movsd xmm0, {sop}")
                            lines.append("    pxor xmm1, xmm1")
                            lines.append("    ucomisd xmm0, xmm1")
                            lines.append("    setne al")
                            lines.append("    setp r10b")
                            lines.append("    or al, r10b")
                            lines.append("    movzx eax, al")
                        else:
                            lines.append(f"    mov rax, {sop}")
                            lines.append("    test rax, rax")
                            lines.append("    setnz al")
                            lines.append("    movzx eax, al")
                        _store_gpr(lines, inst.dst, "rax")
                    elif dt == ir.IRType.INT64:
                        if st == ir.IRType.FLOAT64:
                            lines.append(f"    cvttsd2si rax, {sop}")
                        else:
                            lines.append(f"    mov rax, {sop}")
                        _store_gpr(lines, inst.dst, "rax")
                    else:
                        raise PureUnsupportedOperationError(
                            f"Unsupported Unbox target {dt.value!r} in pure-fasmg"
                        )
                elif isinstance(inst, ir.CopyVal):
                    if inst.dst.ir_type == ir.IRType.FLOAT64:
                        lines.append(f"    movsd xmm0, {_op_xmm(inst.src)}")
                        _store_xmm(lines, inst.dst, "xmm0")
                    elif inst.dst.ir_type == ir.IRType.PYOBJ:
                        if inst.src.slot_id in virtual_scalar:
                            virtual_scalar[inst.dst.slot_id] = virtual_scalar[inst.src.slot_id]
                            lines.append(f"    mov rax, qword [rbp - {slot_offs[inst.src.slot_id]}]")
                            lines.append(f"    mov qword [rbp - {slot_offs[inst.dst.slot_id]}], rax")
                        if inst.src.slot_id in boxed_src:
                            boxed_src[inst.dst.slot_id] = boxed_src[inst.src.slot_id]
                        if inst.src.slot_id in const_strs:
                            const_strs[inst.dst.slot_id] = const_strs[inst.src.slot_id]
                        if inst.src.slot_id in builtin_targets:
                            builtin_targets[inst.dst.slot_id] = builtin_targets[inst.src.slot_id]
                        if inst.src.slot_id in func_ref_targets:
                            func_ref_targets[inst.dst.slot_id] = func_ref_targets[inst.src.slot_id]
                    else:
                        lines.append(f"    mov rax, {_op_gpr(inst.src)}")
                        _store_gpr(lines, inst.dst, "rax")
                elif isinstance(inst, ir.IntToFloat):
                    lines.append(f"    cvtsi2sd xmm0, {_op_gpr(inst.src)}")
                    _store_xmm(lines, inst.dst, "xmm0")
                elif isinstance(inst, ir.BoolToInt):
                    lines.append(f"    mov rax, {_op_gpr(inst.src)}")
                    lines.append("    test rax, rax")
                    lines.append("    setnz al")
                    lines.append("    movzx eax, al")
                    _store_gpr(lines, inst.dst, "rax")
                elif isinstance(inst, ir.ScalarBinOp):
                    l_t = inst.lhs.ir_type
                    r_t = inst.rhs.ir_type
                    l_op = _op_xmm(inst.lhs) if l_t == ir.IRType.FLOAT64 else _op_gpr(inst.lhs)
                    r_op = _op_xmm(inst.rhs) if r_t == ir.IRType.FLOAT64 else _op_gpr(inst.rhs)
                    _emit_binop(inst.op, l_t, l_op, r_t, r_op, inst.dst)
                elif isinstance(inst, ir.PyBinOp):
                    sl = _resolve_scalar(inst.lhs)
                    sr = _resolve_scalar(inst.rhs)
                    if sl is None or sr is None:
                        raise PureUnsupportedOperationError("Dynamic PyBinOp requires --profile compiled-python")
                    _emit_binop(inst.op, sl[0], sl[1], sr[0], sr[1], inst.dst)
                elif isinstance(inst, ir.ScalarUnaryOp):
                    s_t = inst.operand.ir_type
                    s_op = _op_xmm(inst.operand) if s_t == ir.IRType.FLOAT64 else _op_gpr(inst.operand)
                    _emit_unop(inst.op, s_t, s_op, inst.dst)
                elif isinstance(inst, ir.PyUnaryOp):
                    sc = _resolve_scalar(inst.operand)
                    if sc is None:
                        raise PureUnsupportedOperationError("Dynamic PyUnaryOp requires --profile compiled-python")
                    _emit_unop(inst.op, sc[0], sc[1], inst.dst)
                elif isinstance(inst, ir.ScalarCmp):
                    l_t = inst.lhs.ir_type
                    r_t = inst.rhs.ir_type
                    l_op = _op_xmm(inst.lhs) if l_t == ir.IRType.FLOAT64 else _op_gpr(inst.lhs)
                    r_op = _op_xmm(inst.rhs) if r_t == ir.IRType.FLOAT64 else _op_gpr(inst.rhs)
                    _emit_cmp(inst.op, l_t, l_op, r_t, r_op, inst.dst)
                elif isinstance(inst, ir.CallNative):
                    if len(inst.args) > (4 if self.target == "win64" else 6):
                        raise PureUnsupportedOperationError("Too many args in CallNative for pure-fasmg")
                    g_i = 0
                    x_i = 0
                    for idx, a in enumerate(inst.args):
                        if self.target == "win64":
                            if a.ir_type == ir.IRType.FLOAT64:
                                lines.append(f"    movsd xmm{idx}, {_op_xmm(a)}")
                            else:
                                lines.append(f"    mov {('rcx', 'rdx', 'r8', 'r9')[idx]}, {_op_gpr(a)}")
                        else:
                            if a.ir_type == ir.IRType.FLOAT64:
                                lines.append(f"    movsd xmm{x_i}, {_op_xmm(a)}")
                                x_i += 1
                            else:
                                lines.append(f"    mov {('rdi', 'rsi', 'rdx', 'rcx', 'r8', 'r9')[g_i]}, {_op_gpr(a)}")
                                g_i += 1
                    lines.append(f"    call _pyfasm_pure_{inst.func_name}")
                    if inst.dst is not None:
                        if inst.dst.ir_type == ir.IRType.FLOAT64:
                            _store_xmm(lines, inst.dst, "xmm0")
                        elif inst.dst.ir_type != ir.IRType.VOID:
                            _store_gpr(lines, inst.dst, "rax")
                elif isinstance(inst, ir.CallPy):
                    b_name = builtin_targets.get(inst.callee.slot_id)
                    if b_name == "print" and not inst.kwargs and not inst.star_args and not inst.kw_parts:
                        a0 = self._arg_reg(0)
                        for idx, a in enumerate(inst.args):
                            if idx > 0:
                                lines.append("    call _pyfasm_pure_print_space")
                            if a.slot_id in const_strs:
                                clbl = self._cstr(const_strs[a.slot_id])
                                lines.append(f"    lea {a0}, [{clbl}]")
                                lines.append("    call _pyfasm_pure_print_cstr")
                            else:
                                sc = _resolve_scalar(a)
                                if sc is None:
                                    raise PureUnsupportedOperationError("Dynamic object in print() requires --profile compiled-python")
                                stype, sop = sc
                                if stype == ir.IRType.FLOAT64:
                                    lines.append(f"    movsd xmm0, {sop}")
                                    lines.append("    call _pyfasm_pure_print_f64")
                                elif stype == ir.IRType.BOOL:
                                    lines.append(f"    mov {a0}, {sop}")
                                    lines.append("    call _pyfasm_pure_print_bool")
                                else:
                                    lines.append(f"    mov {a0}, {sop}")
                                    lines.append("    call _pyfasm_pure_print_i64")
                        lines.append("    call _pyfasm_pure_print_nl")
                    elif b_name == "abs" and len(inst.args) == 1 and not inst.kwargs and not inst.star_args and not inst.kw_parts:
                        sc = _resolve_scalar(inst.args[0])
                        if sc is None:
                            raise PureUnsupportedOperationError("abs() on dynamic object requires --profile compiled-python")
                        stype, sop = sc
                        if stype == ir.IRType.FLOAT64:
                            lines.append(f"    mov rax, {sop}")
                            lines.append("    btr rax, 63")
                            lines.append("    movq xmm0, rax")
                            _store_virtual_scalar(inst.dst, ir.IRType.FLOAT64, "xmm0")
                        else:
                            lbl_abs = f".abs_ok_{self._next_uid()}"
                            lines.append(f"    mov rax, {sop}")
                            lines.append("    test rax, rax")
                            lines.append(f"    jns {lbl_abs}")
                            lines.append("    neg rax")
                            lines.append("    jo _pyfasm_pure_trap_ovf")
                            lines.append(f"{lbl_abs}:")
                            _store_virtual_scalar(inst.dst, ir.IRType.INT64, "rax")
                    elif b_name in ("min", "max") and len(inst.args) == 2 and not inst.kwargs and not inst.star_args and not inst.kw_parts:
                        sl = _resolve_scalar(inst.args[0])
                        sr = _resolve_scalar(inst.args[1])
                        if sl is None or sr is None:
                            raise PureUnsupportedOperationError(f"{b_name}() on dynamic objects requires --profile compiled-python")
                        l_t, l_op = sl
                        r_t, r_op = sr
                        use_lt = b_name == "min"
                        if l_t == ir.IRType.FLOAT64 or r_t == ir.IRType.FLOAT64:
                            if l_t == ir.IRType.FLOAT64:
                                lines.append(f"    movsd xmm0, {l_op}")
                            else:
                                lines.append(f"    cvtsi2sd xmm0, {l_op}")
                            if r_t == ir.IRType.FLOAT64:
                                lines.append(f"    movsd xmm1, {r_op}")
                            else:
                                lines.append(f"    cvtsi2sd xmm1, {r_op}")
                            lbl_pick = f".mm_pick_{self._next_uid()}"
                            lines.append("    ucomisd xmm0, xmm1" if not use_lt else "    ucomisd xmm1, xmm0")
                            lines.append(f"    seta al")
                            lines.append("    test al, al")
                            lines.append(f"    jnz {lbl_pick}")
                            lines.append("    movsd xmm0, xmm1")
                            lines.append(f"{lbl_pick}:")
                            _store_virtual_scalar(inst.dst, ir.IRType.FLOAT64, "xmm0")
                        else:
                            lines.append(f"    mov rax, {l_op}")
                            lines.append(f"    mov r10, {r_op}")
                            lines.append("    cmp rax, r10")
                            lines.append("    cmovg rax, r10" if use_lt else "    cmovl rax, r10")
                            _store_virtual_scalar(inst.dst, ir.IRType.INT64, "rax")
                    elif b_name in ("int", "float", "bool") and len(inst.args) <= 1 and not inst.kwargs and not inst.star_args and not inst.kw_parts:
                        if not inst.args:
                            if b_name == "float":
                                lines.append("    pxor xmm0, xmm0")
                                _store_virtual_scalar(inst.dst, ir.IRType.FLOAT64, "xmm0")
                            else:
                                lines.append("    xor eax, eax")
                                _store_virtual_scalar(inst.dst, ir.IRType.BOOL if b_name == "bool" else ir.IRType.INT64, "rax")
                        else:
                            arg0 = inst.args[0]
                            if arg0.slot_id in const_strs and b_name in ("int", "float"):
                                try:
                                    if b_name == "float":
                                        f_val = float(const_strs[arg0.slot_id].strip())
                                        lines.append(f"    movsd xmm0, qword [{self._f64(f_val)}]")
                                        _store_virtual_scalar(inst.dst, ir.IRType.FLOAT64, "xmm0")
                                    else:
                                        i_val = int(const_strs[arg0.slot_id].strip(), 0)
                                        if not (-2**63 <= i_val < 2**63):
                                            raise PureUnsupportedOperationError("int() constant exceeds signed int64 range")
                                        lines.append(f"    mov rax, {i_val}")
                                        _store_virtual_scalar(inst.dst, ir.IRType.INT64, "rax")
                                except ValueError as exc:
                                    raise PureUnsupportedOperationError(f"Invalid literal for {b_name}(): {const_strs[arg0.slot_id]!r}") from exc
                            else:
                                sc = _resolve_scalar(arg0)
                                if sc is None:
                                    raise PureUnsupportedOperationError(f"{b_name}() on dynamic object requires --profile compiled-python")
                                stype, sop = sc
                                if b_name == "float":
                                    if stype == ir.IRType.FLOAT64:
                                        lines.append(f"    movsd xmm0, {sop}")
                                    else:
                                        lines.append(f"    cvtsi2sd xmm0, {sop}")
                                    _store_virtual_scalar(inst.dst, ir.IRType.FLOAT64, "xmm0")
                                elif b_name == "bool":
                                    if stype == ir.IRType.FLOAT64:
                                        lines.append(f"    movsd xmm0, {sop}")
                                        lines.append("    pxor xmm1, xmm1")
                                        lines.append("    ucomisd xmm0, xmm1")
                                        lines.append("    setne al")
                                        lines.append("    setp r10b")
                                        lines.append("    or al, r10b")
                                        lines.append("    movzx eax, al")
                                    else:
                                        lines.append(f"    mov rax, {sop}")
                                        lines.append("    test rax, rax")
                                        lines.append("    setnz al")
                                        lines.append("    movzx eax, al")
                                    _store_virtual_scalar(inst.dst, ir.IRType.BOOL, "rax")
                                else:
                                    if stype == ir.IRType.FLOAT64:
                                        lines.append(f"    cvttsd2si rax, {sop}")
                                    else:
                                        lines.append(f"    mov rax, {sop}")
                                    _store_virtual_scalar(inst.dst, ir.IRType.INT64, "rax")
                    elif inst.callee.slot_id in func_ref_targets and not inst.kwargs and not inst.star_args and not inst.kw_parts:
                        tgt_fn = func_ref_targets[inst.callee.slot_id]
                        t_params = _abi_params(tgt_fn)
                        if len(inst.args) != len(t_params) or len(inst.args) > (4 if self.target == "win64" else 6):
                            raise PureUnsupportedOperationError(f"Unsupported pure call arity for {tgt_fn.py_name}")
                        g_i = 0
                        x_i = 0
                        for idx, (a, tp) in enumerate(zip(inst.args, t_params)):
                            sc = _resolve_scalar(a)
                            if sc is None:
                                raise PureUnsupportedOperationError(f"Dynamic arg in {tgt_fn.py_name} requires --profile compiled-python")
                            stype, sop = sc
                            if tp.ir_type == ir.IRType.FLOAT64:
                                xreg = f"xmm{idx}" if self.target == "win64" else f"xmm{x_i}"
                                x_i += 1
                                if stype == ir.IRType.FLOAT64:
                                    lines.append(f"    movsd {xreg}, {sop}")
                                else:
                                    lines.append(f"    cvtsi2sd {xreg}, {sop}")
                            else:
                                gregs = ("rcx", "rdx", "r8", "r9") if self.target == "win64" else ("rdi", "rsi", "rdx", "rcx", "r8", "r9")
                                greg = gregs[idx if self.target == "win64" else g_i]
                                g_i += 1
                                lines.append(f"    mov {greg}, {sop}")
                        lines.append(f"    call _pyfasm_pure_{tgt_fn.name}")
                        if inst.dst is not None:
                            if tgt_fn.return_type == ir.IRType.FLOAT64:
                                _store_virtual_scalar(inst.dst, ir.IRType.FLOAT64, "xmm0")
                            elif tgt_fn.return_type != ir.IRType.VOID:
                                _store_virtual_scalar(inst.dst, tgt_fn.return_type, "rax")
                    else:
                        raise PureUnsupportedOperationError(
                            "Dynamic Python calls require CPython runtime; use --profile compiled-python"
                        )
                elif isinstance(inst, ir.PyCompare):
                    sl = _resolve_scalar(inst.lhs)
                    sr = _resolve_scalar(inst.rhs)
                    if sl is None or sr is None:
                        raise PureUnsupportedOperationError("Dynamic PyCompare requires --profile compiled-python")
                    l_t, l_op = sl
                    r_t, r_op = sr
                    _emit_cmp(inst.op, l_t, l_op, r_t, r_op, inst.dst)
                elif isinstance(inst, ir.Jump):
                    lines.append(f"    jmp {_blk(inst.target)}")
                elif isinstance(inst, ir.Branch):
                    lines.append(f"    mov rax, {_op_gpr(inst.cond)}")
                    lines.append("    test rax, rax")
                    lines.append(f"    jz {_blk(inst.false_target)}")
                    lines.append(f"    jmp {_blk(inst.true_target)}")
                elif isinstance(inst, ir.Return):
                    if fn.return_type == ir.IRType.FLOAT64 and inst.value is not None:
                        lines.append(f"    movsd xmm0, {_op_xmm(inst.value)}")
                    elif fn.return_type != ir.IRType.VOID and inst.value is not None:
                        lines.append(f"    mov rax, {_op_gpr(inst.value)}")
                    else:
                        lines.append("    xor eax, eax")
                    lines.append(f"    jmp {ret_lbl}")
                elif isinstance(inst, (ir.ClearException,)):
                    pass
                else:
                    raise PureUnsupportedOperationError(
                        f"IR instruction {type(inst).__name__} requires CPython runtime; compile with --profile compiled-python"
                    )

        lines.append(f"{ret_lbl}:")
        lines.append(f"    mov r10, qword [rbp - {arena_mark_off}]")
        lines.append("    mov qword [pure_arena_used], r10")
        for x, off in reversed(xmm_saves):
            lines.append(f"    movsd {x}, qword [rbp - {off}]")
        for g, off in reversed(gpr_saves):
            lines.append(f"    mov {g}, qword [rbp - {off}]")
        lines.extend(["    leave", "    ret", ""])
        return lines

    def _emit_runtime_and_arena(self) -> List[str]:
        a0 = self._arg_reg(0)
        a1 = self._arg_reg(1)
        a2 = self._arg_reg(2)
        c_true = self._cstr("True")
        c_false = self._cstr("False")
        c_nan = self._cstr("nan")
        c_inf = self._cstr("inf")
        c_ninf = self._cstr("-inf")
        ovf_msg = "OverflowError: int64 arithmetic overflow\n"
        div0_msg = "ZeroDivisionError: division by zero\n"
        oom_msg = "MemoryError: bounded pure-fasmg arena exhausted\n"
        c_ovf = self._cstr(ovf_msg)
        c_div0 = self._cstr(div0_msg)
        c_oom = self._cstr(oom_msg)
        ovf_len = len(ovf_msg.encode("utf-8"))
        div0_len = len(div0_msg.encode("utf-8"))
        oom_len = len(oom_msg.encode("utf-8"))

        if self.target == "win64":
            write_helper = [
                "_pyfasm_pure_write:",
                "    push rbp",
                "    mov rbp, rsp",
                "    sub rsp, 48",
                "    mov qword [rbp - 8], rcx",   # buf
                "    mov qword [rbp - 16], rdx",  # len
                "    mov ecx, -11",
                "    cmp r8d, 2",
                "    jne .pw_std",
                "    mov ecx, -12",
                ".pw_std:",
                "    call qword [GetStdHandle]",
                "    mov rcx, rax",
                "    mov rdx, qword [rbp - 8]",
                "    mov r8d, dword [rbp - 16]",
                "    lea r9, [rbp - 24]",
                "    mov qword [rsp + 32], 0",
                "    call qword [WriteFile]",
                "    leave",
                "    ret",
            ]
            exit_code_stub = [
                "    mov ecx, edi",
                "    call qword [ExitProcess]",
            ]
            arena_init = [
                "_pyfasm_arena_init:",
                "    sub rsp, 40",
                "    xor ecx, ecx",
                f"    mov rdx, {self.arena_bytes}",
                "    mov r8d, 0x3000",
                "    mov r9d, 4",
                "    call qword [VirtualAlloc]",
                "    test rax, rax",
                "    jz _pyfasm_pure_trap_oom",
                "    mov qword [pure_arena_base], rax",
                "    mov qword [pure_arena_used], 0",
                "    add rsp, 40",
                "    ret",
                "_pyfasm_arena_free:",
                "    sub rsp, 40",
                "    mov rcx, qword [pure_arena_base]",
                "    test rcx, rcx",
                "    jz .af_done",
                "    xor edx, edx",
                "    mov r8d, 0x8000",
                "    call qword [VirtualFree]",
                ".af_done:",
                "    add rsp, 40",
                "    ret",
            ]
        elif self.target == "linux":
            write_helper = [
                "_pyfasm_pure_write:",
                "    mov rax, rdi",  # buf
                "    mov rdi, rdx",  # fd
                "    test rdi, rdi",
                "    jnz .lw_fd_ok",
                "    mov edi, 1",
                ".lw_fd_ok:",
                "    mov rdx, rsi",  # len
                "    mov rsi, rax",  # buf
                "    mov rax, 1",
                "    syscall",
                "    ret",
            ]
            exit_code_stub = [
                "    mov rax, 60",
                "    syscall",
            ]
            arena_init = [
                "_pyfasm_arena_init:",
                "    mov rax, 9",
                "    xor edi, edi",
                f"    mov rsi, {self.arena_bytes}",
                "    mov edx, 3",
                "    mov r10d, 0x22",
                "    mov r8, -1",
                "    xor r9d, r9d",
                "    syscall",
                "    cmp rax, -4096",
                "    jae _pyfasm_pure_trap_oom",
                "    mov qword [pure_arena_base], rax",
                "    mov qword [pure_arena_used], 0",
                "    ret",
                "_pyfasm_arena_free:",
                "    mov rdi, qword [pure_arena_base]",
                "    test rdi, rdi",
                "    jz .af_done",
                f"    mov rsi, {self.arena_bytes}",
                "    mov rax, 11",
                "    syscall",
                ".af_done:",
                "    ret",
            ]
        else:
            write_helper = [
                "_pyfasm_pure_write:",
                "    push rbx",
                "    mov rax, rdi",
                "    mov rdi, rdx",
                "    mov rdx, rsi",
                "    mov rsi, rax",
                "    call m_write",
                "    pop rbx",
                "    ret",
            ]
            exit_code_stub = [
                "    call m_exit",
            ]
            arena_init = [
                "_pyfasm_arena_init:",
                "    push rbx",
                f"    mov rdi, {self.arena_bytes}",
                "    call m_malloc",
                "    test rax, rax",
                "    jz _pyfasm_pure_trap_oom",
                "    mov qword [pure_arena_base], rax",
                "    mov qword [pure_arena_used], 0",
                "    pop rbx",
                "    ret",
                "_pyfasm_arena_free:",
                "    push rbx",
                "    mov rdi, qword [pure_arena_base]",
                "    test rdi, rdi",
                "    jz .af_done",
                "    call m_free",
                ".af_done:",
                "    pop rbx",
                "    ret",
            ]

        return [
            *write_helper,
            "",
            *arena_init,
            "",
            "_pyfasm_arena_alloc:",
            f"    add {a0}, 15",
            f"    jb _pyfasm_pure_trap_oom",
            f"    and {a0}, -16",
            "    mov rax, qword [pure_arena_used]",
            f"    add rax, {a0}",
            "    jo _pyfasm_pure_trap_oom",
            f"    cmp rax, {self.arena_bytes}",
            "    ja _pyfasm_pure_trap_oom",
            "    mov r10, qword [pure_arena_base]",
            "    mov r11, qword [pure_arena_used]",
            "    mov qword [pure_arena_used], rax",
            "    lea rax, [r10 + r11]",
            "    ret",
            "",
            "_pyfasm_sdk_fnv1a64:",
            "    mov rax, 0CBF29CE484222325h",
            "    mov r10, 100000001B3h",
            f"    test {a0}, {a0}",
            "    jz .fnv_done",
            ".fnv_lp:",
            f"    movzx r11d, byte [{a0}]",
            "    test r11b, r11b",
            "    jz .fnv_done",
            "    xor rax, r11",
            "    imul rax, r10",
            f"    inc {a0}",
            "    jmp .fnv_lp",
            ".fnv_done:",
            "    ret",
            "",
            "_pyfasm_pure_print_cstr:",
            "    push rbx",
            f"    mov rbx, {a0}",
            "    xor eax, eax",
            ".pcl:",
            "    cmp byte [rbx + rax], 0",
            "    je .pcd",
            "    inc rax",
            "    jmp .pcl",
            ".pcd:",
            f"    mov {a0}, rbx",
            f"    mov {a1}, rax",
            f"    mov {a2}, 1",
            "    call _pyfasm_pure_write",
            "    pop rbx",
            "    ret",
            "",
            "_pyfasm_pure_print_space:",
            "    lea rax, [pure_sp_ch]",
            f"    mov {a0}, rax",
            f"    mov {a1}, 1",
            f"    mov {a2}, 1",
            "    jmp _pyfasm_pure_write",
            "",
            "_pyfasm_pure_print_nl:",
            "    lea rax, [pure_nl_ch]",
            f"    mov {a0}, rax",
            f"    mov {a1}, 1",
            f"    mov {a2}, 1",
            "    jmp _pyfasm_pure_write",
            "",
            "_pyfasm_pure_print_bool:",
            f"    test {a0}, {a0}",
            "    jz .pbf",
            f"    lea {a0}, [{c_true}]",
            "    jmp _pyfasm_pure_print_cstr",
            ".pbf:",
            f"    lea {a0}, [{c_false}]",
            "    jmp _pyfasm_pure_print_cstr",
            "",
            "_pyfasm_pure_print_i64:",
            "    push rbp",
            "    mov rbp, rsp",
            "    sub rsp, 64",
            f"    mov rax, {a0}",
            "    lea r10, [rbp - 1]",
            "    mov byte [r10], 0",
            "    xor r11d, r11d",
            "    test rax, rax",
            "    jns .pi_pos",
            "    mov r11d, 1",
            "    neg rax",
            ".pi_pos:",
            "    mov rcx, 10",
            ".pi_lp:",
            "    xor edx, edx",
            "    div rcx",
            "    add dl, '0'",
            "    dec r10",
            "    mov byte [r10], dl",
            "    test rax, rax",
            "    jnz .pi_lp",
            "    test r11d, r11d",
            "    jz .pi_emit",
            "    dec r10",
            "    mov byte [r10], '-'",
            ".pi_emit:",
            "    lea rcx, [rbp - 1]",
            "    sub rcx, r10",
            f"    mov {a1}, rcx",
            f"    mov {a0}, r10",
            f"    mov {a2}, 1",
            "    call _pyfasm_pure_write",
            "    leave",
            "    ret",
            "",
            "_pyfasm_pure_floordiv:",
            "    xor r9d, r9d",
            "    jmp _pyfasm_pure_divmod_core",
            "_pyfasm_pure_mod:",
            "    mov r9d, 1",
            "_pyfasm_pure_divmod_core:",
            f"    mov r10, {a1}",
            "    test r10, r10",
            "    jz _pyfasm_pure_trap_div0",
            f"    mov rax, {a0}",
            "    mov r11, 1",
            "    ror r11, 1",
            "    cmp rax, r11",
            "    jne .dm_do_idiv",
            "    cmp r10, -1",
            "    jne .dm_do_idiv",
            "    test r9d, r9d",
            "    jz _pyfasm_pure_trap_ovf",
            "    xor eax, eax",
            "    ret",
            ".dm_do_idiv:",
            "    cqo",
            "    idiv r10",
            "    test rdx, rdx",
            "    jz .dm_done",
            "    mov r11, rdx",
            "    xor r11, r10",
            "    jns .dm_done",
            "    dec rax",
            "    add rdx, r10",
            ".dm_done:",
            "    test r9d, r9d",
            "    jz .dm_ret_q",
            "    mov rax, rdx",
            ".dm_ret_q:",
            "    ret",
            "",
            "_pyfasm_pure_ipow:",
            f"    mov r10, {a0}",
            f"    mov r11, {a1}",
            "    mov rax, 1",
            "    test r11, r11",
            "    jnz .ipw_nz",
            "    ret",
            ".ipw_nz:",
            "    js _pyfasm_pure_trap_ovf",
            ".ipw_lp:",
            "    test r11, 1",
            "    jz .ipw_sq",
            "    imul rax, r10",
            "    jo _pyfasm_pure_trap_ovf",
            ".ipw_sq:",
            "    shr r11, 1",
            "    jz .ipw_done",
            "    imul r10, r10",
            "    jo _pyfasm_pure_trap_ovf",
            "    jmp .ipw_lp",
            ".ipw_done:",
            "    ret",
            "",
            "_pyfasm_pure_print_f64:",
            "    push rbp",
            "    mov rbp, rsp",
            "    sub rsp, 64",
            "    movq rax, xmm0",
            "    mov r10, 0x7FF0000000000000",
            "    mov r11, rax",
            "    and r11, r10",
            "    cmp r11, r10",
            "    jne .pf_finite",
            "    mov r10, 0x000FFFFFFFFFFFFF",
            "    test rax, r10",
            "    jz .pf_is_inf",
            f"    lea {a0}, [{c_nan}]",
            "    call _pyfasm_pure_print_cstr",
            "    leave",
            "    ret",
            ".pf_is_inf:",
            "    test rax, rax",
            "    js .pf_is_ninf",
            f"    lea {a0}, [{c_inf}]",
            "    call _pyfasm_pure_print_cstr",
            "    leave",
            "    ret",
            ".pf_is_ninf:",
            f"    lea {a0}, [{c_ninf}]",
            "    call _pyfasm_pure_print_cstr",
            "    leave",
            "    ret",
            ".pf_finite:",
            "    cvttsd2si rcx, xmm0",
            "    mov r10, 1",
            "    ror r10, 1",
            "    cmp rcx, r10",
            "    je .pf_is_inf",
            "    test rax, rax",
            "    jns .pf_nonneg",
            "    btr rax, 63",
            "    movq xmm0, rax",
            "    movsd qword [rbp - 8], xmm0",
            f"    lea {a0}, [pure_minus_ch]",
            f"    mov {a1}, 1",
            f"    mov {a2}, 1",
            "    call _pyfasm_pure_write",
            "    movsd xmm0, qword [rbp - 8]",
            ".pf_nonneg:",
            "    cvttsd2si rax, xmm0",
            "    movsd qword [rbp - 8], xmm0",
            "    mov qword [rbp - 16], rax",
            f"    mov {a0}, rax",
            "    call _pyfasm_pure_print_i64",
            f"    lea {a0}, [pure_dot_ch]",
            f"    mov {a1}, 1",
            f"    mov {a2}, 1",
            "    call _pyfasm_pure_write",
            "    movsd xmm0, qword [rbp - 8]",
            "    cvtsi2sd xmm1, qword [rbp - 16]",
            "    subsd xmm0, xmm1",
            f"    mulsd xmm0, qword [{self._f64(1000000.0)}]",
            f"    addsd xmm0, qword [{self._f64(0.5)}]",
            "    cvttsd2si rax, xmm0",
            "    cmp rax, 999999",
            "    jbe .pf_fr_ok",
            "    mov rax, 999999",
            ".pf_fr_ok:",
            "    lea r10, [rbp - 24]",
            "    mov byte [r10 + 6], 0",
            "    mov rcx, 5",
            "    mov r8, 10",
            ".pf_fr_lp:",
            "    xor edx, edx",
            "    div r8",
            "    add dl, '0'",
            "    mov byte [r10 + rcx], dl",
            "    dec rcx",
            "    jns .pf_fr_lp",
            "    mov qword [rbp - 32], r10",
            f"    mov {a0}, r10",
            f"    mov {a1}, 6",
            f"    mov {a2}, 1",
            "    call _pyfasm_pure_write",
            "    leave",
            "    ret",
            "",
            "_pyfasm_pure_trap_ovf:",
            "    and rsp, -16",
            "    sub rsp, 32",
            f"    lea {a0}, [{c_ovf}]",
            f"    mov {a1}, {ovf_len}",
            f"    mov {a2}, 2",
            "    call _pyfasm_pure_write",
            "    mov edi, 2",
            *exit_code_stub,
            "",
            "_pyfasm_pure_trap_div0:",
            "    and rsp, -16",
            "    sub rsp, 32",
            f"    lea {a0}, [{c_div0}]",
            f"    mov {a1}, {div0_len}",
            f"    mov {a2}, 2",
            "    call _pyfasm_pure_write",
            "    mov edi, 3",
            *exit_code_stub,
            "",
            "_pyfasm_pure_trap_oom:",
            "    and rsp, -16",
            "    sub rsp, 32",
            f"    lea {a0}, [{c_oom}]",
            f"    mov {a1}, {oom_len}",
            f"    mov {a2}, 2",
            "    call _pyfasm_pure_write",
            "    mov edi, 4",
            *exit_code_stub,
        ]

    def generate_pure_exe(self, source_code: str, source_path: str = "<pure>.py") -> PureCompileArtifact:
        """Lower, optimize, verify, and emit standalone zero-runtime ``fasmg`` x64 ASM."""
        mod = ir.lower_python_to_ir(
            source_code,
            module_name="__main__",
            source_path=source_path,
            auto_call_main=False,
            optimize=True,
        )
        mod = optimize_ir_module(mod)
        ir.verify_ir_module(mod)

        self._cstrs.clear()
        self._f64s.clear()
        self._uid = 0

        mod_globals: Dict[str, ir.IRFunction] = {}
        func_lines: List[str] = []
        # Emit non-init functions first so helpers are registered if referenced at module scope
        for fn in mod.functions.values():
            if fn.name != mod.init_func_name:
                mod_globals[fn.py_name] = fn
                func_lines.extend(self._emit_pure_function(fn, mod, mod_globals))
        func_lines.extend(self._emit_pure_function(mod.functions[mod.init_func_name], mod, mod_globals))

        rt_lines = self._emit_runtime_and_arena()
        init_fn = mod.functions[mod.init_func_name].name

        data_lines: List[str] = [
            "align 8",
            "pure_arena_base dq 0",
            "pure_arena_used dq 0",
            "pure_sp_ch db 32",
            "pure_nl_ch db 10",
            "pure_minus_ch db 45",
            "pure_dot_ch db 46",
        ]
        for raw, lbl in self._cstrs.items():
            data_lines.append(f"{lbl} db {_fasm_bytes(raw)}")
        data_lines.append("align 8")
        for raw, lbl in self._f64s.items():
            val_u64 = struct.unpack("<Q", raw)[0]
            data_lines.append(f"{lbl} dq 0x{val_u64:016X}")

        if self.target == "win64":
            entry_lines = [
                "include 'fasm2.inc'",
                "include 'macro/import64.inc'",
                "format PE64 console",
                "entry _pyfasm_pure_entry",
                "",
                "section '.text' code readable executable",
                "_pyfasm_pure_entry:",
                "    sub rsp, 40",
                "    call _pyfasm_arena_init",
                f"    call _pyfasm_pure_{init_fn}",
                "    mov rbx, rax",
                "    call _pyfasm_arena_free",
                "    mov rcx, rbx",
                "    call qword [ExitProcess]",
                "",
                *rt_lines,
                "",
                *func_lines,
                "section '.data' data readable writeable",
                *data_lines,
                "",
                "section '.idata' import data readable writeable",
                "    library kernel32, 'KERNEL32.DLL'",
                "    import kernel32, \\",
                "        ExitProcess, 'ExitProcess', \\",
                "        GetStdHandle, 'GetStdHandle', \\",
                "        VirtualAlloc, 'VirtualAlloc', \\",
                "        VirtualFree, 'VirtualFree', \\",
                "        WriteFile, 'WriteFile'",
            ]
        elif self.target == "linux":
            entry_lines = [
                "include 'fasm2.inc'",
                "format ELF64 executable 3 at 0x400000",
                "entry _pyfasm_pure_entry",
                "",
                "segment readable executable",
                "_pyfasm_pure_entry:",
                "    and rsp, -16",
                "    call _pyfasm_arena_init",
                f"    call _pyfasm_pure_{init_fn}",
                "    mov rbx, rax",
                "    call _pyfasm_arena_free",
                "    mov rdi, rbx",
                "    mov rax, 60",
                "    syscall",
                "",
                *rt_lines,
                "",
                *func_lines,
                "segment readable writeable",
                *data_lines,
            ]
        else:
            entry_lines = [
                "include 'fasm2.inc'",
                "MachO.Settings.SegmentAlignment = 4000h",
                "MachO.Settings.FileAlignment = 4000h",
                "MachO.Settings.HeaderPad = 1024",
                "format MachO64 executable",
                "entry _pyfasm_pure_entry",
                "interpreter '/usr/lib/dyld'",
                "uses '/usr/lib/libSystem.B.dylib'",
                "import m_write, '_write', m_malloc, '_malloc', m_free, '_free', m_exit, '_exit'",
                "MachO.command 32h ; LC_BUILD_VERSION (macOS 11.0+)",
                "dd 1, 0B0000h, 0B0000h, 0",
                "",
                "segment '__TEXT' readable executable",
                "section '__text' align 16",
                "_pyfasm_pure_entry:",
                "    push rbp",
                "    mov rbp, rsp",
                "    call _pyfasm_arena_init",
                f"    call _pyfasm_pure_{init_fn}",
                "    mov rbx, rax",
                "    call _pyfasm_arena_free",
                "    mov rdi, rbx",
                "    call m_exit",
                "",
                *rt_lines,
                "",
                *func_lines,
                "segment '__DATA' readable writeable",
                "section '__data' align 8",
                *data_lines,
            ]

        return PureCompileArtifact(
            asm_code="\n".join(entry_lines) + "\n",
            target=self.target,
            entry_function=init_fn,
            function_count=len(mod.functions),
        )
