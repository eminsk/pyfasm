"""Native AArch64 (ARM64) Compiler Backend, ELF64/Mach-O Emitters, Universal Fat & ``.app`` Builder.

Lowers verified SSA/CFG ``ir.IRProgram`` / ``ir.IRModule`` directly into
position-independent AArch64 (AAPCS64 + Apple Darwin ARM64) machine code with:
- Loop-weighted callee-saved register allocation (``x19..x26``, ``d8..d13``),
- Native unboxed ``INT64`` / ``FLOAT64`` / ``BOOL`` + ``IntToFloat`` (``SCVTF``),
- Full CPython 3.8-3.16 / No-GIL / PyPy C-ABI bootstrap, ``PyObject_Vectorcall``,
  live ``_PyTraceback_Add`` + ``PyErr_SetExcInfo``, classes, closures, generators,
  and in-binary ``sys.meta_path`` multi-module loader,
- ELF64 ``EM_AARCH64`` (``183``) executables & relocatable ``.o`` objects (with DWARF-4),
- Apple Silicon Mach-O ``CPU_TYPE_ARM64`` (``0x0100000C``) 16KB-aligned PIE executables
  with ``LC_DYLD_INFO_ONLY`` bind/rebase opcodes and embedded SHA-256 ``LC_CODE_SIGNATURE``,
- FAT Universal Mach-O (``0xCAFEBABE``) combiner & ``.app`` bundle generator.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import shutil
import struct
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from pyfasm import ir
from pyfasm.fasmg_backend import (
    _CMP_OP_IDS,
    _IRTYPE_CODES,
    _PYAPI_OPT_SYMBOLS,
    _PYAPI_SOFT_SYMBOLS,
    _PYAPI_SYMBOLS,
    _abi_params,
    _mod_slot_label,
    _pyapi_alt_symbol,
    _sleb128,
    _uleb128,
    detect_python_lib_path,
)

EM_AARCH64 = 183
R_AARCH64_NONE = 0
R_AARCH64_ABS64 = 257
R_AARCH64_ADR_PREL_PG_HI21 = 275
R_AARCH64_ADD_ABS_LO12_NC = 277
R_AARCH64_CALL26 = 283
R_AARCH64_LDST64_ABS_LO12_NC = 286
R_AARCH64_GLOB_DAT = 1025

CPU_TYPE_X86_64 = 0x01000007
CPU_SUBTYPE_X86_64_ALL = 3
CPU_TYPE_ARM64 = 0x0100000C
CPU_SUBTYPE_ARM64_ALL = 0

ARM64_RELOC_UNSIGNED = 0
ARM64_RELOC_BRANCH26 = 2
ARM64_RELOC_PAGE21 = 3
ARM64_RELOC_PAGEOFF12 = 4

_COND_CODES: Dict[str, int] = {
    "eq": 0,
    "ne": 1,
    "hs": 2,
    "cs": 2,
    "lo": 3,
    "cc": 3,
    "mi": 4,
    "pl": 5,
    "vs": 6,
    "vc": 7,
    "hi": 8,
    "ls": 9,
    "ge": 10,
    "lt": 11,
    "gt": 12,
    "le": 13,
    "al": 14,
}

_ARM64_CALLEE_GPRS: Tuple[int, ...] = (19, 20, 21, 22, 23, 24, 25, 26)
_ARM64_CALLEE_FPRS: Tuple[int, ...] = (8, 9, 10, 11, 12, 13)
_XZR = 31
_SP = 31
_FP = 29
_LR = 30
_IP0 = 16
_SCR0 = 9
_SCR1 = 10
_SCR2 = 11
_SCR3 = 12
_SCR4 = 13
_ADDR_TMP = 14
_OFF_TMP = 15


def _align_up(val: int, align: int) -> int:
    if align <= 1:
        return val
    return (val + align - 1) & ~(align - 1)


def _reg_name(reg: int, w: bool = False) -> str:
    if reg == 31:
        return "wzr" if w else "xzr"
    return f"{'w' if w else 'x'}{reg}"


def _sp_name(reg: int) -> str:
    return "sp" if reg == 31 else f"x{reg}"


class ARM64Asm:
    """Two-pass AArch64 machine-code assembler + readable listing generator."""

    def __init__(self, obj_mode: bool = False) -> None:
        self.obj_mode = obj_mode
        self.text = bytearray()
        self.rodata = bytearray()
        self.data = bytearray()
        self.bss_size = 0
        self.labels: Dict[str, Tuple[str, int]] = {}
        self.text_fixups: List[Tuple[int, str, str, int]] = []
        self.data_ptrs: List[Tuple[int, str, int]] = []
        self.ro_rel_refs: List[Tuple[int, str]] = []
        self.ext_symbols: List[str] = []
        self._ext_set: Set[str] = set()
        self.asm_lines: List[str] = []
        self.ro_lines: List[str] = []
        self.data_lines: List[str] = []
        self._cstr_cache: Dict[bytes, str] = {}
        self._bytes_cache: Dict[bytes, str] = {}
        self._f64_cache: Dict[bytes, str] = {}
        self._uid = 0

    def next_uid(self) -> int:
        self._uid += 1
        return self._uid

    def declare_extern(self, sym: str) -> None:
        if sym not in self._ext_set:
            self._ext_set.add(sym)
            self.ext_symbols.append(sym)

    def label(self, name: str) -> None:
        self.labels[name] = ("text", len(self.text))
        self.asm_lines.append(f"{name}:")

    def ro_label(self, name: str, align: int = 1) -> int:
        pad = _align_up(len(self.rodata), align) - len(self.rodata)
        if pad:
            self.rodata.extend(b"\x00" * pad)
        off = len(self.rodata)
        self.labels[name] = ("ro", off)
        self.ro_lines.append(f"{name}:")
        return off

    def data_label(self, name: str, align: int = 8) -> int:
        pad = _align_up(len(self.data), align) - len(self.data)
        if pad:
            self.data.extend(b"\x00" * pad)
        off = len(self.data)
        self.labels[name] = ("data", off)
        self.data_lines.append(f"{name}:")
        return off

    def bss_alloc(self, name: str, size: int, align: int = 8) -> int:
        off = _align_up(self.bss_size, align)
        self.bss_size = off + size
        self.labels[name] = ("bss", off)
        return off

    def ro_bytes(self, raw: bytes) -> None:
        self.rodata.extend(raw)

    def ro_u32(self, val: int) -> None:
        self.rodata.extend(struct.pack("<I", val & 0xFFFFFFFF))

    def data_bytes(self, raw: bytes) -> None:
        self.data.extend(raw)

    def data_u32(self, val: int) -> None:
        self.data.extend(struct.pack("<I", val & 0xFFFFFFFF))

    def data_u64(self, val: int) -> None:
        self.data.extend(struct.pack("<Q", val & 0xFFFFFFFFFFFFFFFF))

    def data_ptr(self, target_label: str, addend: int = 0) -> None:
        off = len(self.data)
        self.data.extend(b"\x00" * 8)
        self.data_ptrs.append((off, target_label, addend))
        self.data_lines.append(f"    .quad {target_label}" + (f" + {addend}" if addend else ""))

    def cstr(self, text: str) -> str:
        raw = text.encode("utf-8", errors="surrogatepass") + b"\x00"
        if raw not in self._cstr_cache:
            lbl = f"_cstr_{len(self._cstr_cache)}"
            self._ro_label_safe(lbl, raw, text) if False else None
            self.ro_label(lbl, align=1)
            self.ro_bytes(raw)
            self.ro_lines.append(f"    .asciz {ascii(text)}")
            self._cstr_cache[raw] = lbl
        return self._cstr_cache[raw]

    def ro_blob(self, raw: bytes) -> str:
        if raw not in self._bytes_cache:
            lbl = f"_bytes_{len(self._bytes_cache)}"
            self.ro_label(lbl, align=8)
            self.ro_bytes(raw)
            self._bytes_cache[raw] = lbl
        return self._bytes_cache[raw]

    def f64(self, val: float) -> str:
        raw = struct.pack("<d", float(val))
        if raw not in self._f64_cache:
            lbl = f"_f64_{len(self._f64_cache)}"
            self.ro_label(lbl, align=8)
            self.ro_bytes(raw)
            self.ro_lines.append(f"    .double {val!r}")
            self._f64_cache[raw] = lbl
        return self._f64_cache[raw]

    def _emit(self, word: int, text_asm: str) -> None:
        self.text.extend(struct.pack("<I", word & 0xFFFFFFFF))
        self.asm_lines.append(f"    {text_asm}")

    def _fixup(self, kind: str, target: str, aux: int = 0) -> None:
        self.text_fixups.append((len(self.text) - 4, kind, target, aux))

    def nop(self) -> None:
        self._emit(0xD503201F, "nop")

    def ret(self) -> None:
        self._emit(0xD65F03C0, "ret")

    def br(self, rn: int) -> None:
        self._emit(0xD61F0000 | ((rn & 31) << 5), f"br {_reg_name(rn)}")

    def blr(self, rn: int) -> None:
        self._emit(0xD63F0000 | ((rn & 31) << 5), f"blr {_reg_name(rn)}")

    def b(self, target: str) -> None:
        self._emit(0x14000000, f"b {target}")
        self._fixup("b26", target)

    def bl(self, target: str) -> None:
        self._emit(0x94000000, f"bl {target}")
        self._fixup("bl26", target)

    def b_cond(self, cond: str, target: str) -> None:
        cc = _COND_CODES[cond.lower()]
        self._emit(0x54000000 | cc, f"b.{cond.lower()} {target}")
        self._fixup("cond19", target)

    def cbz(self, rt: int, target: str) -> None:
        self._emit(0xB4000000 | (rt & 31), f"cbz {_reg_name(rt)}, {target}")
        self._fixup("cb19", target)

    def cbnz(self, rt: int, target: str) -> None:
        self._emit(0xB5000000 | (rt & 31), f"cbnz {_reg_name(rt)}, {target}")
        self._fixup("cb19", target)

    def cbz32(self, wt: int, target: str) -> None:
        self._emit(0x34000000 | (wt & 31), f"cbz {_reg_name(wt, True)}, {target}")
        self._fixup("cb19", target)

    def cbnz32(self, wt: int, target: str) -> None:
        self._emit(0x35000000 | (wt & 31), f"cbnz {_reg_name(wt, True)}, {target}")
        self._fixup("cb19", target)

    def mov(self, rd: int, rm: int) -> None:
        if rd == _SP or rm == _SP:
            raise ValueError("Use mov_sp for SP transfers")
        self._emit(0xAA0003E0 | ((rm & 31) << 16) | (rd & 31), f"mov {_reg_name(rd)}, {_reg_name(rm)}")

    def mov32(self, wd: int, wm: int) -> None:
        self._emit(0x2A0003E0 | ((wm & 31) << 16) | (wd & 31), f"mov {_reg_name(wd, True)}, {_reg_name(wm, True)}")

    def mov_sp(self, rd: int, rn: int) -> None:
        self._emit(0x91000000 | ((rn & 31) << 5) | (rd & 31), f"mov {_sp_name(rd)}, {_sp_name(rn)}")

    def movz(self, rd: int, imm16: int, lsl: int = 0) -> None:
        hw = (lsl // 16) & 3
        self._emit(
            0xD2800000 | (hw << 21) | ((imm16 & 0xFFFF) << 5) | (rd & 31),
            f"movz {_reg_name(rd)}, #{imm16:#x}" + (f", lsl #{lsl}" if lsl else ""),
        )

    def movn(self, rd: int, imm16: int, lsl: int = 0) -> None:
        hw = (lsl // 16) & 3
        self._emit(
            0x92800000 | (hw << 21) | ((imm16 & 0xFFFF) << 5) | (rd & 31),
            f"movn {_reg_name(rd)}, #{imm16:#x}" + (f", lsl #{lsl}" if lsl else ""),
        )

    def movk(self, rd: int, imm16: int, lsl: int) -> None:
        hw = (lsl // 16) & 3
        self._emit(
            0xF2800000 | (hw << 21) | ((imm16 & 0xFFFF) << 5) | (rd & 31),
            f"movk {_reg_name(rd)}, #{imm16:#x}, lsl #{lsl}",
        )

    def mov_imm64(self, rd: int, val: int) -> None:
        u = int(val) & 0xFFFFFFFFFFFFFFFF
        if u == 0:
            self.movz(rd, 0, 0)
            return
        if -0x10000 <= int(val) < 0:
            self.movn(rd, (~int(val)) & 0xFFFF, 0)
            return
        chunks = [(u >> s) & 0xFFFF for s in (0, 16, 32, 48)]
        first = True
        for idx, ch in enumerate(chunks):
            if ch != 0 or (idx == 3 and first):
                if first:
                    self.movz(rd, ch, idx * 16)
                    first = False
                else:
                    self.movk(rd, ch, idx * 16)

    def add_imm(self, rd: int, rn: int, imm: int) -> None:
        if 0 <= imm <= 0xFFF:
            self._emit(
                0x91000000 | ((imm & 0xFFF) << 10) | ((rn & 31) << 5) | (rd & 31),
                f"add {_sp_name(rd)}, {_sp_name(rn)}, #{imm}",
            )
            return
        if imm < 0 and -imm <= 0xFFF:
            self.sub_imm(rd, rn, -imm)
            return
        if imm <= 0xFFFFFF and (imm & 0xFFF) == 0:
            self._emit(
                0x91400000 | (((imm >> 12) & 0xFFF) << 10) | ((rn & 31) << 5) | (rd & 31),
                f"add {_sp_name(rd)}, {_sp_name(rn)}, #{imm}",
            )
            return
        tmp = _OFF_TMP if (rd != _OFF_TMP and rn != _OFF_TMP) else _ADDR_TMP
        self.mov_imm64(tmp, imm)
        if rd == _SP or rn == _SP:
            # ADD (extended register) accepts SP for Rd/Rn (`option=011` LSL #0)
            self._emit(
                0x8B206000 | ((tmp & 31) << 16) | ((rn & 31) << 5) | (rd & 31),
                f"add {_sp_name(rd)}, {_sp_name(rn)}, {_reg_name(tmp)}",
            )
        else:
            self.add_reg(rd, rn, tmp)

    def sub_imm(self, rd: int, rn: int, imm: int) -> None:
        if 0 <= imm <= 0xFFF:
            self._emit(
                0xD1000000 | ((imm & 0xFFF) << 10) | ((rn & 31) << 5) | (rd & 31),
                f"sub {_sp_name(rd)}, {_sp_name(rn)}, #{imm}",
            )
            return
        if imm < 0 and -imm <= 0xFFF:
            self.add_imm(rd, rn, -imm)
            return
        tmp = _OFF_TMP if (rd != _OFF_TMP and rn != _OFF_TMP) else _ADDR_TMP
        self.mov_imm64(tmp, imm)
        if rd == _SP or rn == _SP:
            self._emit(
                0xCB206000 | ((tmp & 31) << 16) | ((rn & 31) << 5) | (rd & 31),
                f"sub {_sp_name(rd)}, {_sp_name(rn)}, {_reg_name(tmp)}",
            )
        else:
            self.sub_reg(rd, rn, tmp)

    def add_reg(self, rd: int, rn: int, rm: int) -> None:
        self._emit(0x8B000000 | ((rm & 31) << 16) | ((rn & 31) << 5) | (rd & 31), f"add x{rd}, x{rn}, x{rm}")

    def sub_reg(self, rd: int, rn: int, rm: int) -> None:
        self._emit(0xCB000000 | ((rm & 31) << 16) | ((rn & 31) << 5) | (rd & 31), f"sub x{rd}, x{rn}, x{rm}")

    def neg(self, rd: int, rm: int) -> None:
        self.sub_reg(rd, _XZR, rm)

    def and_reg(self, rd: int, rn: int, rm: int) -> None:
        self._emit(0x8A000000 | ((rm & 31) << 16) | ((rn & 31) << 5) | (rd & 31), f"and x{rd}, x{rn}, x{rm}")

    def orr_reg(self, rd: int, rn: int, rm: int) -> None:
        self._emit(0xAA000000 | ((rm & 31) << 16) | ((rn & 31) << 5) | (rd & 31), f"orr x{rd}, x{rn}, x{rm}")

    def eor_reg(self, rd: int, rn: int, rm: int) -> None:
        self._emit(0xCA000000 | ((rm & 31) << 16) | ((rn & 31) << 5) | (rd & 31), f"eor x{rd}, x{rn}, x{rm}")

    def eor_imm1(self, rd: int, rn: int) -> None:
        # EOR Xd, Xn, #1 -> N=1, immr=0, imms=0 -> 0xD2400000 | (rn<<5) | rd
        self._emit(0xD2400000 | ((rn & 31) << 5) | (rd & 31), f"eor x{rd}, x{rn}, #1")

    def mvn_reg(self, rd: int, rm: int) -> None:
        self._emit(0xAA2003E0 | ((rm & 31) << 16) | (rd & 31), f"mvn x{rd}, x{rm}")

    def lslv(self, rd: int, rn: int, rm: int) -> None:
        self._emit(0x9AC02000 | ((rm & 31) << 16) | ((rn & 31) << 5) | (rd & 31), f"lsl x{rd}, x{rn}, x{rm}")

    def asrv(self, rd: int, rn: int, rm: int) -> None:
        self._emit(0x9AC02800 | ((rm & 31) << 16) | ((rn & 31) << 5) | (rd & 31), f"asr x{rd}, x{rn}, x{rm}")

    def mul(self, rd: int, rn: int, rm: int) -> None:
        self._emit(0x9B007C00 | ((rm & 31) << 16) | ((rn & 31) << 5) | (rd & 31), f"mul x{rd}, x{rn}, x{rm}")

    def sdiv(self, rd: int, rn: int, rm: int) -> None:
        self._emit(0x9AC00C00 | ((rm & 31) << 16) | ((rn & 31) << 5) | (rd & 31), f"sdiv x{rd}, x{rn}, x{rm}")

    def msub(self, rd: int, rn: int, rm: int, ra: int) -> None:
        self._emit(
            0x9B008000 | ((rm & 31) << 16) | ((ra & 31) << 10) | ((rn & 31) << 5) | (rd & 31),
            f"msub x{rd}, x{rn}, x{rm}, x{ra}",
        )

    def cmp_reg(self, rn: int, rm: int) -> None:
        self._emit(0xEB00001F | ((rm & 31) << 16) | ((rn & 31) << 5), f"cmp x{rn}, x{rm}")

    def cmp_imm(self, rn: int, uimm12: int) -> None:
        self._emit(0xF100001F | ((uimm12 & 0xFFF) << 10) | ((rn & 31) << 5), f"cmp x{rn}, #{uimm12}")

    def cmp32_imm(self, wn: int, uimm12: int) -> None:
        self._emit(0x7100001F | ((uimm12 & 0xFFF) << 10) | ((wn & 31) << 5), f"cmp w{wn}, #{uimm12}")

    def cset(self, rd: int, cond: str) -> None:
        cc = _COND_CODES[cond.lower()] ^ 1
        self._emit(0x9A9F07E0 | (cc << 12) | (rd & 31), f"cset x{rd}, {cond.lower()}")

    def adrp_add(self, rd: int, target: str) -> None:
        self._emit(0x90000000 | (rd & 31), f"adrp x{rd}, {target}@PAGE")
        self._fixup("adrp", target, rd)
        self._emit(0x91000000 | ((rd & 31) << 5) | (rd & 31), f"add x{rd}, x{rd}, {target}@PAGEOFF")
        self._fixup("lo12", target, rd)

    def adrp_ldr(self, rt: int, target: str) -> None:
        self._emit(0x90000000 | (rt & 31), f"adrp x{rt}, {target}@PAGE")
        self._fixup("adrp", target, rt)
        self._emit(0xF9400000 | ((rt & 31) << 5) | (rt & 31), f"ldr x{rt}, [x{rt}, {target}@PAGEOFF]")
        self._fixup("lo12_ldr8", target, rt)

    def adrp_fldr(self, dt: int, scratch_gpr: int, target: str) -> None:
        self._emit(0x90000000 | (scratch_gpr & 31), f"adrp x{scratch_gpr}, {target}@PAGE")
        self._fixup("adrp", target, scratch_gpr)
        self._emit(
            0xFD400000 | ((scratch_gpr & 31) << 5) | (dt & 31),
            f"ldr d{dt}, [x{scratch_gpr}, {target}@PAGEOFF]",
        )
        self._fixup("lo12_ldr8", target, scratch_gpr)

    def ldr(self, rt: int, rn: int, off: int = 0) -> None:
        if 0 <= off <= 32760 and (off & 7) == 0:
            self._emit(
                0xF9400000 | (((off // 8) & 0xFFF) << 10) | ((rn & 31) << 5) | (rt & 31),
                f"ldr x{rt}, [{_sp_name(rn)}, #{off}]",
            )
            return
        if -256 <= off <= 255:
            self._emit(
                0xF8400000 | ((off & 0x1FF) << 12) | ((rn & 31) << 5) | (rt & 31),
                f"ldur x{rt}, [{_sp_name(rn)}, #{off}]",
            )
            return
        tmp = _OFF_TMP if rn != _OFF_TMP else _ADDR_TMP
        self.mov_imm64(tmp, off)
        self._emit(0xF8606800 | ((tmp & 31) << 16) | ((rn & 31) << 5) | (rt & 31), f"ldr x{rt}, [{_sp_name(rn)}, x{tmp}]")

    def str(self, rt: int, rn: int, off: int = 0) -> None:
        if 0 <= off <= 32760 and (off & 7) == 0:
            self._emit(
                0xF9000000 | (((off // 8) & 0xFFF) << 10) | ((rn & 31) << 5) | (rt & 31),
                f"str {_reg_name(rt)}, [{_sp_name(rn)}, #{off}]",
            )
            return
        if -256 <= off <= 255:
            self._emit(
                0xF8000000 | ((off & 0x1FF) << 12) | ((rn & 31) << 5) | (rt & 31),
                f"stur {_reg_name(rt)}, [{_sp_name(rn)}, #{off}]",
            )
            return
        tmp = _OFF_TMP if (rn != _OFF_TMP and rt != _OFF_TMP) else _ADDR_TMP
        self.mov_imm64(tmp, off)
        self._emit(
            0xF8206800 | ((tmp & 31) << 16) | ((rn & 31) << 5) | (rt & 31),
            f"str {_reg_name(rt)}, [{_sp_name(rn)}, x{tmp}]",
        )

    def ldr32(self, wt: int, rn: int, off: int = 0) -> None:
        if 0 <= off <= 16380 and (off & 3) == 0:
            self._emit(
                0xB9400000 | (((off // 4) & 0xFFF) << 10) | ((rn & 31) << 5) | (wt & 31),
                f"ldr w{wt}, [{_sp_name(rn)}, #{off}]",
            )
            return
        tmp = _OFF_TMP if rn != _OFF_TMP else _ADDR_TMP
        self.mov_imm64(tmp, off)
        self._emit(0xB8606800 | ((tmp & 31) << 16) | ((rn & 31) << 5) | (wt & 31), f"ldr w{wt}, [{_sp_name(rn)}, x{tmp}]")

    def str32(self, wt: int, rn: int, off: int = 0) -> None:
        if 0 <= off <= 16380 and (off & 3) == 0:
            self._emit(
                0xB9000000 | (((off // 4) & 0xFFF) << 10) | ((rn & 31) << 5) | (wt & 31),
                f"str {_reg_name(wt, True)}, [{_sp_name(rn)}, #{off}]",
            )
            return
        tmp = _OFF_TMP if (rn != _OFF_TMP and wt != _OFF_TMP) else _ADDR_TMP
        self.mov_imm64(tmp, off)
        self._emit(
            0xB8206800 | ((tmp & 31) << 16) | ((rn & 31) << 5) | (wt & 31),
            f"str {_reg_name(wt, True)}, [{_sp_name(rn)}, x{tmp}]",
        )

    def ldrb(self, wt: int, rn: int, off: int = 0) -> None:
        self._emit(
            0x39400000 | ((off & 0xFFF) << 10) | ((rn & 31) << 5) | (wt & 31),
            f"ldrb w{wt}, [{_sp_name(rn)}, #{off}]",
        )

    def strb(self, wt: int, rn: int, off: int = 0) -> None:
        self._emit(
            0x39000000 | ((off & 0xFFF) << 10) | ((rn & 31) << 5) | (wt & 31),
            f"strb {_reg_name(wt, True)}, [{_sp_name(rn)}, #{off}]",
        )

    def stp_pre(self, rt1: int, rt2: int, rn: int, off: int) -> None:
        imm7 = (off // 8) & 0x7F
        self._emit(
            0xA9800000 | (imm7 << 15) | ((rt2 & 31) << 10) | ((rn & 31) << 5) | (rt1 & 31),
            f"stp x{rt1}, x{rt2}, [{_sp_name(rn)}, #{off}]!",
        )

    def ldp_post(self, rt1: int, rt2: int, rn: int, off: int) -> None:
        imm7 = (off // 8) & 0x7F
        self._emit(
            0xA8C00000 | (imm7 << 15) | ((rt2 & 31) << 10) | ((rn & 31) << 5) | (rt1 & 31),
            f"ldp x{rt1}, x{rt2}, [{_sp_name(rn)}], #{off}",
        )

    def stp_off(self, rt1: int, rt2: int, rn: int, off: int) -> None:
        if -512 <= off <= 504 and (off & 7) == 0:
            imm7 = (off // 8) & 0x7F
            self._emit(
                0xA9000000 | (imm7 << 15) | ((rt2 & 31) << 10) | ((rn & 31) << 5) | (rt1 & 31),
                f"stp x{rt1}, x{rt2}, [{_sp_name(rn)}, #{off}]",
            )
        else:
            self.str(rt1, rn, off)
            self.str(rt2, rn, off + 8)

    def ldp_off(self, rt1: int, rt2: int, rn: int, off: int) -> None:
        if -512 <= off <= 504 and (off & 7) == 0:
            imm7 = (off // 8) & 0x7F
            self._emit(
                0xA9400000 | (imm7 << 15) | ((rt2 & 31) << 10) | ((rn & 31) << 5) | (rt1 & 31),
                f"ldp x{rt1}, x{rt2}, [{_sp_name(rn)}, #{off}]",
            )
        else:
            self.ldr(rt1, rn, off)
            self.ldr(rt2, rn, off + 8)

    def fldr(self, dt: int, rn: int, off: int = 0) -> None:
        if 0 <= off <= 32760 and (off & 7) == 0:
            self._emit(
                0xFD400000 | (((off // 8) & 0xFFF) << 10) | ((rn & 31) << 5) | (dt & 31),
                f"ldr d{dt}, [{_sp_name(rn)}, #{off}]",
            )
            return
        tmp = _OFF_TMP if rn != _OFF_TMP else _ADDR_TMP
        self.mov_imm64(tmp, off)
        self._emit(0xFC606800 | ((tmp & 31) << 16) | ((rn & 31) << 5) | (dt & 31), f"ldr d{dt}, [{_sp_name(rn)}, x{tmp}]")

    def fstr(self, dt: int, rn: int, off: int = 0) -> None:
        if 0 <= off <= 32760 and (off & 7) == 0:
            self._emit(
                0xFD000000 | (((off // 8) & 0xFFF) << 10) | ((rn & 31) << 5) | (dt & 31),
                f"str d{dt}, [{_sp_name(rn)}, #{off}]",
            )
            return
        tmp = _OFF_TMP if rn != _OFF_TMP else _ADDR_TMP
        self.mov_imm64(tmp, off)
        self._emit(0xFC206800 | ((tmp & 31) << 16) | ((rn & 31) << 5) | (dt & 31), f"str d{dt}, [{_sp_name(rn)}, x{tmp}]")

    def fmov(self, dd: int, dn: int) -> None:
        self._emit(0x1E604000 | ((dn & 31) << 5) | (dd & 31), f"fmov d{dd}, d{dn}")

    def fmov_d_x(self, dd: int, xn: int) -> None:
        self._emit(0x9E670000 | ((xn & 31) << 5) | (dd & 31), f"fmov d{dd}, x{xn}")

    def fmov_x_d(self, xd: int, dn: int) -> None:
        self._emit(0x9E660000 | ((dn & 31) << 5) | (xd & 31), f"fmov x{xd}, d{dn}")

    def scvtf(self, dd: int, xn: int) -> None:
        self._emit(0x9E620000 | ((xn & 31) << 5) | (dd & 31), f"scvtf d{dd}, x{xn}")

    def fadd(self, dd: int, dn: int, dm: int) -> None:
        self._emit(0x1E602800 | ((dm & 31) << 16) | ((dn & 31) << 5) | (dd & 31), f"fadd d{dd}, d{dn}, d{dm}")

    def fsub(self, dd: int, dn: int, dm: int) -> None:
        self._emit(0x1E603800 | ((dm & 31) << 16) | ((dn & 31) << 5) | (dd & 31), f"fsub d{dd}, d{dn}, d{dm}")

    def fmul(self, dd: int, dn: int, dm: int) -> None:
        self._emit(0x1E600800 | ((dm & 31) << 16) | ((dn & 31) << 5) | (dd & 31), f"fmul d{dd}, d{dn}, d{dm}")

    def fdiv(self, dd: int, dn: int, dm: int) -> None:
        self._emit(0x1E601800 | ((dm & 31) << 16) | ((dn & 31) << 5) | (dd & 31), f"fdiv d{dd}, d{dn}, d{dm}")

    def fneg(self, dd: int, dn: int) -> None:
        self._emit(0x1E614000 | ((dn & 31) << 5) | (dd & 31), f"fneg d{dd}, d{dn}")

    def fcmp(self, dn: int, dm: int) -> None:
        self._emit(0x1E602000 | ((dm & 31) << 16) | ((dn & 31) << 5), f"fcmp d{dn}, d{dm}")

    def fcmp_zero(self, dn: int) -> None:
        self._emit(0x1E602008 | ((dn & 31) << 5), f"fcmp d{dn}, #0.0")

    def resolve(
        self,
        text_va: int,
        ro_va: int,
        data_va: int,
        bss_va: int,
    ) -> Tuple[bytes, bytes, bytes, List[int]]:
        """Resolve internal branches, ADRP/LO12 references, and initialized data pointers.

        Returns ``(text_bytes, rodata_bytes, data_bytes, data_rebase_offsets)``.
        """
        sec_base = {"text": text_va, "ro": ro_va, "data": data_va, "bss": bss_va}

        def _addr(lbl: str) -> int:
            sec, off = self.labels[lbl]
            return sec_base[sec] + off

        tb = bytearray(self.text)
        for off, kind, tgt, _aux in self.text_fixups:
            if tgt not in self.labels:
                if self.obj_mode and tgt in self._ext_set:
                    continue
                raise KeyError(f"Unresolved AArch64 label: {tgt}")
            pc = text_va + off
            target_va = _addr(tgt)
            word = struct.unpack_from("<I", tb, off)[0]
            if kind in ("b26", "bl26"):
                delta = (target_va - pc) >> 2
                if not (-0x2000000 <= delta < 0x2000000):
                    raise ValueError(f"Branch out of 128MB range: {tgt}")
                word = (word & 0xFC000000) | (delta & 0x03FFFFFF)
            elif kind in ("cond19", "cb19"):
                delta = (target_va - pc) >> 2
                if not (-0x40000 <= delta < 0x40000):
                    raise ValueError(f"Cond branch out of 1MB range: {tgt}")
                word = (word & 0xFF00001F) | ((delta & 0x7FFFF) << 5)
            elif kind == "adrp":
                delta_pages = ((target_va & ~0xFFF) - (pc & ~0xFFF)) >> 12
                if not (-0x100000 <= delta_pages < 0x100000):
                    raise ValueError(f"ADRP out of 4GB range: {tgt}")
                immlo = delta_pages & 3
                immhi = (delta_pages >> 2) & 0x7FFFF
                word = (word & 0x9F00001F) | (immlo << 29) | (immhi << 5)
            elif kind == "lo12":
                word = (word & 0xFFC003FF) | ((target_va & 0xFFF) << 10)
            elif kind == "lo12_ldr8":
                lo = target_va & 0xFFF
                if lo & 7:
                    raise ValueError(f"64-bit LDR PAGEOFF requires 8-byte alignment for {tgt} ({target_va:#x})")
                word = (word & 0xFFC003FF) | (((lo // 8) & 0xFFF) << 10)
            else:
                raise ValueError(f"Unknown fixup kind: {kind}")
            struct.pack_into("<I", tb, off, word)

        db = bytearray(self.data)
        rebase_offs: List[int] = []
        for off, tgt, addend in self.data_ptrs:
            if tgt not in self.labels:
                if self.obj_mode and tgt in self._ext_set:
                    continue
                raise KeyError(f"Unresolved AArch64 data label: {tgt}")
            struct.pack_into("<Q", db, off, (_addr(tgt) + addend) & 0xFFFFFFFFFFFFFFFF)
            rebase_offs.append(off)
        return bytes(tb), bytes(self.rodata), bytes(db), rebase_offs

    def emit_asm(self, target: str) -> str:
        header = [
            f"// PyFASM2 Native AArch64 Assembly ({target})",
            ".text",
            ".p2align 2",
            *self.asm_lines,
            "",
            ".section .rodata",
            *self.ro_lines,
            "",
            ".data",
            ".p2align 3",
            *self.data_lines,
        ]
        return "\n".join(header) + "\n"


def _analyze_arm64_regalloc(fn: ir.IRFunction) -> Tuple[Dict[int, int], Dict[int, int]]:
    """Allocate hot scalar locals into callee-saved AArch64 GPRs/FPRs."""
    blocks = list(fn.blocks.values())
    idx_map = {b.label: i for i, b in enumerate(blocks)}
    weights: Dict[str, int] = {b.label: 1 for b in blocks}
    for i, blk in enumerate(blocks):
        if blk.instructions:
            last = blk.instructions[-1]
            succs: List[str] = []
            if isinstance(last, ir.Jump):
                succs = [last.target]
            elif isinstance(last, ir.Branch):
                succs = [last.true_target, last.false_target]
            elif isinstance(last, ir.IterNext):
                succs = [last.body_target, last.exit_target]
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
            if hasattr(inst, "dst"):
                _bump(getattr(inst, "dst"), w)
            for attr in (
                "src", "lhs", "rhs", "val", "value", "cond", "exc", "cause", "obj", "key",
                "container", "callee", "iterable", "iterator", "operand",
                "env", "body_func", "step_func", "state", "module", "mod_obj", "target_ns", "exc_type", "handler_type",
            ):
                if hasattr(inst, attr):
                    v = getattr(inst, attr)
                    if isinstance(v, ir.IRValue):
                        _bump(v, w)
            for lst in ("args", "items", "pairs", "cells", "pos_defaults", "kw_defaults", "bases", "star_args", "kwargs", "kw_parts"):
                if hasattr(inst, lst):
                    seq = getattr(inst, lst) or ()
                    for item in seq:
                        if isinstance(item, ir.IRValue):
                            _bump(item, w)
                        elif isinstance(item, tuple):
                            for sub in item:
                                if isinstance(sub, ir.IRValue):
                                    _bump(sub, w)

    gpr_cands = [
        (uses[vid], vid)
        for vid, t in kinds.items()
        if t in (ir.IRType.INT64, ir.IRType.BOOL) and vid not in param_ids and uses[vid] > 0
    ]
    fpr_cands = [
        (uses[vid], vid)
        for vid, t in kinds.items()
        if t == ir.IRType.FLOAT64 and vid not in param_ids and uses[vid] > 0
    ]
    gpr_cands.sort(reverse=True)
    fpr_cands.sort(reverse=True)
    gpr_map = {vid: _ARM64_CALLEE_GPRS[i] for i, (_, vid) in enumerate(gpr_cands[: len(_ARM64_CALLEE_GPRS)])}
    fpr_map = {vid: _ARM64_CALLEE_FPRS[i] for i, (_, vid) in enumerate(fpr_cands[: len(_ARM64_CALLEE_FPRS)])}
    return gpr_map, fpr_map


def _elf64_arm64_reloc_table(relas: List[Tuple[int, int, int, int]]) -> bytes:
    out = bytearray()
    for r_off, r_sym, r_type, r_add in relas:
        out.extend(struct.pack("<QQq", r_off, (r_sym << 32) | r_type, r_add))
    return bytes(out)


def _pack_macho_code_signature(
    image_prefix: bytes,
    text_filesize: int,
    ident: str = "pyfasm-arm64",
) -> bytes:
    """Build valid Apple ``LC_CODE_SIGNATURE`` ad-hoc SHA-256 SuperBlob (``CS_CodeDirectory`` v0x20400)."""
    code_limit = len(image_prefix)
    page_size = 4096
    n_slots = (code_limit + page_size - 1) // page_size
    hashes = bytearray()
    for p in range(n_slots):
        chunk = image_prefix[p * page_size : min(code_limit, (p + 1) * page_size)]
        hashes.extend(hashlib.sha256(chunk).digest())

    ident_bytes = ident.encode("utf-8") + b"\x00"
    cd_hdr_len = 88
    ident_off = cd_hdr_len
    hash_off = ident_off + len(ident_bytes)
    cd_total_len = hash_off + len(hashes)

    # CS_EXECSEG_MAIN_BINARY = 1, CS_ADHOC (2) | CS_LINKER_SIGNED (0x20000)
    cd_hdr = struct.pack(
        ">IIIIIIIIIBBBBIIIIQQQQ",
        0xFADE0C02,       # magic: CSMAGIC_CODEDIRECTORY
        cd_total_len,
        0x00020400,       # version: 0x20400 (supports execSeg)
        0x00020002,       # flags: CS_ADHOC | CS_LINKER_SIGNED
        hash_off,
        ident_off,
        0,                # nSpecialSlots
        n_slots,          # nCodeSlots
        code_limit,       # codeLimit
        32,               # hashSize (SHA-256)
        2,                # hashType = kSecCodeSignatureHashTypeSHA256
        0,                # platform
        12,               # pageSize log2 (4096)
        0,                # spare2
        0,                # scatterOffset
        0,                # teamOffset
        0,                # spare3
        code_limit,       # codeLimit64
        0,                # execSegBase (offset of __TEXT == 0)
        text_filesize,    # execSegLimit
        1,                # execSegFlags = CS_EXECSEG_MAIN_BINARY
    )
    assert len(cd_hdr) == cd_hdr_len
    super_len = 20 + cd_total_len
    super_hdr = struct.pack(">IIIII", 0xFADE0CC0, super_len, 1, 0, 20)
    return super_hdr + cd_hdr + ident_bytes + bytes(hashes)


class AArch64Backend:
    """Native AArch64 IR-to-MachineCode Backend for Linux ARM64 & Apple Silicon macOS."""

    def __init__(self, target: str = "macos-arm64") -> None:
        self.target = self._norm_target(target)
        self._asm = ARM64Asm()
        self._mod_cstrs: Dict[str, str] = {}
        self._pyapi_slot_index: Dict[str, int] = {sym: i for i, sym in enumerate(_PYAPI_SYMBOLS)}
        self._pyopt_slot_index: Dict[str, int] = {sym: i for i, sym in enumerate(_PYAPI_OPT_SYMBOLS)}
        self._pystr_objs: Dict[str, str] = {}
        self._pybytes_objs: Dict[str, Tuple[int, str]] = {}
        self._pyint_objs: Dict[int, str] = {}
        self._pyfloat_objs: Dict[int, str] = {}
        self._pybool_objs: Dict[bool, str] = {}
        self._use_const_obj_cache: bool = True
        self._func_debug_records: List[Dict[str, Any]] = []
        self._last_source_map: Dict[str, Any] = {"target": self.target, "functions": []}

        # Per-function active state
        self._cur_gpr: Dict[int, int] = {}
        self._cur_fpr: Dict[int, int] = {}
        self._cur_slot_off: Dict[int, int] = {}
        self._cur_const_scalars: Dict[int, Tuple[str, Any]] = {}
        self._cur_tb_off: int = 0
        self._cur_vec_base: int = 0
        self._cur_fn_cstr: str = ""
        self._cur_file_cstr: str = ""
        self._cur_last_lineno: int = 0
        self._cur_line_points: List[Tuple[str, int, str]] = []
        self._cur_pyobj_slots: List[int] = []
        self._cur_gpr_save_offs: List[Tuple[int, int]] = []
        self._cur_fpr_save_offs: List[Tuple[int, int]] = []
        self._cur_frame_size: int = 0
        self._cur_clean_lbl: str = ""
        self._cur_err_lbl: str = ""

    @staticmethod
    def _norm_target(target: str) -> str:
        raw = (target or "macos-arm64").strip().lower()
        if raw in ("linux-arm64", "linux-aarch64", "arm64-linux", "aarch64"):
            return "linux-arm64"
        if raw in ("macos-arm64", "macos-aarch64", "apple-silicon", "arm64-macos", "arm64"):
            return "macos-arm64"
        if raw in ("macos-universal", "universal", "apple-universal"):
            return "macos-universal"
        raise ValueError(f"Unsupported AArch64 backend target: {target!r}")

    def get_last_source_map(self) -> Dict[str, Any]:
        return self._last_source_map

    def _pystr_slot(self, cstr_lbl: str) -> str:
        if cstr_lbl not in self._pystr_objs:
            lbl = f"_pyco_s_{len(self._pystr_objs)}"
            self._asm.bss_alloc(lbl, 8, 8)
            self._pystr_objs[cstr_lbl] = lbl
        return self._pystr_objs[cstr_lbl]

    def _pybytes_slot(self, blob_lbl: str, length: int) -> str:
        if blob_lbl not in self._pybytes_objs:
            lbl = f"_pyco_b_{len(self._pybytes_objs)}"
            self._asm.bss_alloc(lbl, 8, 8)
            self._pybytes_objs[blob_lbl] = (length, lbl)
        return self._pybytes_objs[blob_lbl][1]

    def _pyint_slot(self, value: int) -> str:
        if value not in self._pyint_objs:
            lbl = f"_pyco_i_{len(self._pyint_objs)}"
            self._asm.bss_alloc(lbl, 8, 8)
            self._pyint_objs[value] = lbl
        return self._pyint_objs[value]

    def _pyfloat_slot(self, value: float) -> str:
        bits = struct.unpack("<Q", struct.pack("<d", value))[0]
        if bits not in self._pyfloat_objs:
            lbl = f"_pyco_f_{len(self._pyfloat_objs)}"
            self._asm.bss_alloc(lbl, 8, 8)
            self._pyfloat_objs[bits] = lbl
        return self._pyfloat_objs[bits]

    def _pybool_slot(self, value: bool) -> str:
        bval = bool(value)
        if bval not in self._pybool_objs:
            lbl = f"_pyco_tf_{1 if bval else 0}"
            self._asm.bss_alloc(lbl, 8, 8)
            self._pybool_objs[bval] = lbl
        return self._pybool_objs[bval]

    def _load_pyapi_addr(self, dst_reg: int, sym: str, is_opt: bool = False) -> None:
        base_lbl = "_pyapi_opt_table" if is_opt else "_pyapi_table"
        idx = self._pyopt_slot_index[sym] if is_opt else self._pyapi_slot_index[sym]
        self._asm.adrp_add(dst_reg, base_lbl)
        self._asm.ldr(dst_reg, dst_reg, idx * 8)

    def _call_pyapi(self, sym: str, is_opt: bool = False) -> None:
        self._load_pyapi_addr(_IP0, sym, is_opt=is_opt)
        self._asm.blr(_IP0)

    def _load_val_gpr(self, reg: int, val: ir.IRValue) -> None:
        if val.slot_id in self._cur_gpr:
            g = self._cur_gpr[val.slot_id]
            if g != reg:
                self._asm.mov(reg, g)
            return
        self._asm.ldr(reg, _FP, self._cur_slot_off[val.slot_id])

    def _store_val_gpr(self, val: ir.IRValue, reg: int) -> None:
        if val.slot_id in self._cur_gpr:
            g = self._cur_gpr[val.slot_id]
            if g != reg:
                self._asm.mov(g, reg)
            return
        self._asm.str(reg, _FP, self._cur_slot_off[val.slot_id])

    def _load_val_fpr(self, dreg: int, val: ir.IRValue) -> None:
        if val.slot_id in self._cur_fpr:
            f = self._cur_fpr[val.slot_id]
            if f != dreg:
                self._asm.fmov(dreg, f)
            return
        self._asm.fldr(dreg, _FP, self._cur_slot_off[val.slot_id])

    def _store_val_fpr(self, val: ir.IRValue, dreg: int) -> None:
        if val.slot_id in self._cur_fpr:
            f = self._cur_fpr[val.slot_id]
            if f != dreg:
                self._asm.fmov(f, dreg)
            return
        self._asm.fstr(dreg, _FP, self._cur_slot_off[val.slot_id])

    def _assign_pyobj(self, dst: ir.IRValue, src_reg: int) -> None:
        # Decref old slot if held, store new ref (caller transfers ownership in src_reg)
        off = self._cur_slot_off[dst.slot_id]
        if src_reg != _SCR2:
            self._asm.mov(_SCR2, src_reg)
        self._asm.ldr(0, _FP, off)
        self._asm.str(_SCR2, _FP, off)
        self._asm.bl("_pyfasm_xdecref")

    def _emit_load_cstr_pystr(self, dst_reg: int, cstr_lbl: str, err_target: str) -> None:
        slot_lbl = self._pystr_slot(cstr_lbl)
        self._asm.adrp_ldr(dst_reg, slot_lbl)
        ok_lbl = f".pystr_ok_{self._asm.next_uid()}"
        self._asm.cbnz(dst_reg, ok_lbl)
        self._asm.adrp_add(0, cstr_lbl)
        self._call_pyapi("PyUnicode_FromString")
        self._asm.cbz(0, err_target)
        self._asm.adrp_add(_IP0, slot_lbl)
        self._asm.str(0, _IP0, 0)
        if dst_reg != 0:
            self._asm.mov(dst_reg, 0)
        self._asm.label(ok_lbl)

    def _collect_all_slot_ids(self, fn: ir.IRFunction) -> Tuple[List[int], List[int]]:
        """Collect all non-register-allocated value IDs and owned PYOBJ value IDs."""
        from pyfasm import ir_opt as _ir_opt

        all_ids: Set[int] = set()
        pyobj_ids: Set[int] = set()
        for s in fn.slots:
            if s.slot_id >= 0:
                all_ids.add(s.slot_id)
                if s.ir_type == ir.IRType.PYOBJ:
                    pyobj_ids.add(s.slot_id)
        for p in fn.params:
            if p.slot_id >= 0:
                all_ids.add(p.slot_id)
                if p.ir_type == ir.IRType.PYOBJ:
                    pyobj_ids.add(p.slot_id)
        for blk in fn.blocks.values():
            for inst in blk.instructions:
                for d in _ir_opt._inst_extra_defs(inst):
                    if d.slot_id >= 0:
                        all_ids.add(d.slot_id)
                        if d.ir_type == ir.IRType.PYOBJ:
                            pyobj_ids.add(d.slot_id)
                for rv in _ir_opt._inst_reads(inst):
                    if rv.slot_id >= 0:
                        all_ids.add(rv.slot_id)
                        if rv.ir_type == ir.IRType.PYOBJ:
                            pyobj_ids.add(rv.slot_id)
        for p in _abi_params(fn):
            if p.slot_id >= 0:
                all_ids.add(p.slot_id)
                if p.ir_type == ir.IRType.PYOBJ:
                    pyobj_ids.add(p.slot_id)
        return sorted(all_ids), sorted(pyobj_ids)

    def _emit_function(self, fn: ir.IRFunction) -> None:
        asm = self._asm
        fn_lbl = f"_pyfasm_fn_{fn.name}"
        fn_end_lbl = f"_pyfasm_fn_end_{fn.name}"
        fn_src = next(
            (inst.span.file_path for blk in fn.blocks.values() for inst in blk.instructions if inst.span and inst.span.file_path),
            f"{fn.module_name}.py",
        )
        self._cur_fn_cstr = asm.cstr(fn.py_name or fn.name)
        self._cur_file_cstr = asm.cstr(fn_src)
        self._cur_gpr, self._cur_fpr = _analyze_arm64_regalloc(fn)
        self._cur_last_lineno = 0
        self._cur_line_points = []

        all_ids, pyobj_ids = self._collect_all_slot_ids(fn)
        self._cur_pyobj_slots = pyobj_ids

        # Compute max outgoing stack arg bytes for CallNative / CallPy vectorcall
        max_call_stack_args = 0
        max_vec_len = 0
        for blk in fn.blocks.values():
            for inst in blk.instructions:
                if isinstance(inst, ir.CallPy):
                    if not inst.kwargs and not inst.star_args and not inst.kw_parts:
                        max_vec_len = max(max_vec_len, len(inst.args) + 1)
                elif isinstance(inst, ir.CallNative):
                    ng = sum(1 for a in inst.args if a.ir_type != ir.IRType.FLOAT64)
                    nf = sum(1 for a in inst.args if a.ir_type == ir.IRType.FLOAT64)
                    ov = max(0, ng - 8) + max(0, nf - 8)
                    max_call_stack_args = max(max_call_stack_args, ov * 8)

        out_area = _align_up(max_call_stack_args, 16)
        cursor = out_area
        fp_save_off = cursor
        cursor += 16  # x29, x30

        used_gprs = sorted(set(self._cur_gpr.values()))
        used_fprs = sorted(set(self._cur_fpr.values()))
        self._cur_gpr_save_offs = []
        for g in used_gprs:
            self._cur_gpr_save_offs.append((g, cursor))
            cursor += 8
        self._cur_fpr_save_offs = []
        for f in used_fprs:
            self._cur_fpr_save_offs.append((f, cursor))
            cursor += 8

        # Scratch: tb_off (8B padded for alignment), fetch_exc / scratch (32B), ret_save (8B)
        self._cur_tb_off = cursor
        cursor += 8
        fetch_scratch_off = cursor
        cursor += 32
        ret_save_off = cursor
        cursor += 8

        from pyfasm import ir_opt as _ir_opt

        def_counts: Dict[int, int] = {}
        for p in _abi_params(fn):
            def_counts[p.slot_id] = def_counts.get(p.slot_id, 0) + 1
        for blk in fn.blocks.values():
            for inst in blk.instructions:
                for d in _ir_opt._inst_extra_defs(inst):
                    def_counts[d.slot_id] = def_counts.get(d.slot_id, 0) + 1

        const_scalars: Dict[int, Tuple[str, Any]] = {}
        for blk in fn.blocks.values():
            for inst in blk.instructions:
                dst = _ir_opt._inst_dst(inst)
                if dst is not None and def_counts.get(dst.slot_id, 0) == 1:
                    if isinstance(inst, ir.ConstInt):
                        const_scalars[dst.slot_id] = ("int", int(inst.value))
                    elif isinstance(inst, ir.ConstFloat):
                        const_scalars[dst.slot_id] = ("float", float(inst.value))
                    elif isinstance(inst, ir.ConstBool):
                        const_scalars[dst.slot_id] = ("bool", bool(inst.value))
        self._cur_const_scalars = const_scalars

        scalar_rep = _ir_opt.compute_scalar_stack_groups(fn, set(self._cur_gpr) | set(self._cur_fpr))
        group_offs: Dict[int, int] = {}
        self._cur_slot_off = {}
        for vid in all_ids:
            if vid not in self._cur_gpr and vid not in self._cur_fpr:
                rep = scalar_rep.get(vid, vid)
                if rep in group_offs:
                    self._cur_slot_off[vid] = group_offs[rep]
                else:
                    self._cur_slot_off[vid] = cursor
                    group_offs[rep] = cursor
                    cursor += 8

        self._cur_vec_base = cursor
        cursor += max_vec_len * 8
        frame_size = _align_up(cursor, 16)
        self._cur_frame_size = frame_size
        self._fetch_scratch_off = fetch_scratch_off
        self._ret_save_off = ret_save_off

        self._cur_clean_lbl = f".{fn.name}_clean"
        self._cur_err_lbl = f".{fn.name}_err"

        asm.label(fn_lbl)
        asm.sub_imm(_SP, _SP, frame_size)
        asm.stp_off(_FP, _LR, _SP, fp_save_off)
        asm.add_imm(_FP, _SP, 0)
        for g, soff in self._cur_gpr_save_offs:
            asm.str(g, _FP, soff)
        for f, soff in self._cur_fpr_save_offs:
            asm.fstr(f, _FP, soff)

        # Initialize traceback line slot and PYOBJ locals to 0
        asm.str(_XZR, _FP, self._cur_tb_off)
        for pid in pyobj_ids:
            asm.str(_XZR, _FP, self._cur_slot_off[pid])

        # Save incoming AAPCS64 parameters into their frame slots (and incref PYOBJ params)
        abi_params = _abi_params(fn)
        gpr_idx = 0
        fpr_idx = 0
        stack_arg_off = frame_size
        # Caution: incoming x0..x7 live in registers right now; copy carefully before calling xincref!
        pyobj_param_offs: List[int] = []
        for p in abi_params:
            if p.ir_type == ir.IRType.FLOAT64:
                if fpr_idx < 8:
                    self._store_val_fpr(p, fpr_idx)
                    fpr_idx += 1
                else:
                    asm.fldr(16, _FP, stack_arg_off)
                    self._store_val_fpr(p, 16)
                    stack_arg_off += 8
            else:
                if gpr_idx < 8:
                    self._store_val_gpr(p, gpr_idx)
                    gpr_idx += 1
                else:
                    asm.ldr(_SCR0, _FP, stack_arg_off)
                    self._store_val_gpr(p, _SCR0)
                    stack_arg_off += 8
                if p.ir_type == ir.IRType.PYOBJ:
                    pyobj_param_offs.append(self._cur_slot_off[p.slot_id])

        for poff in pyobj_param_offs:
            asm.ldr(0, _FP, poff)
            asm.bl("_pyfasm_xincref")

        mod_slot = _mod_slot_label(fn.module_name)

        def _blk_lbl(bname: str) -> str:
            return f".{fn.name}_blk_{bname}"

        for bname, blk in fn.blocks.items():
            asm.label(_blk_lbl(bname))
            self._cur_last_lineno = 0
            err_tgt = _blk_lbl(blk.unwind_target) if blk.unwind_target else self._cur_err_lbl
            for inst in blk.instructions:
                self._emit_inst(fn, inst, _blk_lbl, err_tgt, mod_slot)

        # Error unwind epilogue: attach live frame to traceback, xdecref owned slots, return x1=1
        asm.label(self._cur_err_lbl)
        skip_tb = f".{fn.name}_skip_tb"
        self._load_pyapi_addr(_SCR0, "_PyTraceback_Add", is_opt=True)
        asm.cbz(_SCR0, skip_tb)
        asm.ldr32(_SCR1, _FP, self._cur_tb_off)
        asm.cbz32(_SCR1, skip_tb)
        asm.mov32(2, _SCR1)
        asm.adrp_add(0, self._cur_fn_cstr)
        asm.adrp_add(1, self._cur_file_cstr)
        asm.blr(_SCR0)
        asm.label(skip_tb)
        for pid in pyobj_ids:
            asm.ldr(0, _FP, self._cur_slot_off[pid])
            asm.bl("_pyfasm_xdecref")
        for f, soff in reversed(self._cur_fpr_save_offs):
            asm.fldr(f, _FP, soff)
        for g, soff in reversed(self._cur_gpr_save_offs):
            asm.ldr(g, _FP, soff)
        asm.movz(0, 0)
        asm.movz(1, 1)
        asm.ldp_off(_FP, _LR, _SP, fp_save_off)
        asm.add_imm(_SP, _SP, frame_size)
        asm.ret()

        # Clean return epilogue: xdecref locals (excluding returned ref already held separately), return x1=0
        asm.label(self._cur_clean_lbl)
        for pid in pyobj_ids:
            asm.ldr(0, _FP, self._cur_slot_off[pid])
            asm.bl("_pyfasm_xdecref")
        if fn.return_type == ir.IRType.FLOAT64:
            asm.fldr(0, _FP, self._ret_save_off)
            asm.movz(0, 0)
        elif fn.return_type == ir.IRType.VOID:
            asm.movz(0, 0)
        else:
            asm.ldr(0, _FP, self._ret_save_off)
        asm.movz(1, 0)
        for f, soff in reversed(self._cur_fpr_save_offs):
            asm.fldr(f, _FP, soff)
        for g, soff in reversed(self._cur_gpr_save_offs):
            asm.ldr(g, _FP, soff)
        asm.ldp_off(_FP, _LR, _SP, fp_save_off)
        asm.add_imm(_SP, _SP, frame_size)
        asm.ret()

        asm.label(fn_end_lbl)
        if fn.export_to_python:
            # Python C-ABI callable trampoline `_pyfasm_pywrap_<name>(self, args, kwargs)` -> delegates via fdesc
            asm.label(f"_pyfasm_pywrap_{fn.name}")
            asm.adrp_add(3, f"_pyfasm_fdesc_{fn.name}")
            asm.b("_pyfasm_bind_call")

        self._func_debug_records.append(
            {
                "ir_name": fn.name,
                "py_name": fn.py_name,
                "module_name": fn.module_name,
                "source_file": fn_src,
                "start_label": fn_lbl,
                "end_label": fn_end_lbl,
                "line_points": list(self._cur_line_points),
            }
        )

    def _emit_set_py_error(self, exc_sym: str, msg: str, err_target: str) -> None:
        self._load_pyapi_addr(0, exc_sym)
        self._asm.ldr(0, 0, 0)
        self._asm.adrp_add(1, self._asm.cstr(msg))
        self._call_pyapi("PyErr_SetString")
        self._asm.b(err_target)

    def _emit_inst(
        self,
        fn: ir.IRFunction,
        inst: ir.IRInst,
        blk_lbl: Callable[[str], str],
        err_target: str,
        mod_slot: str,
    ) -> None:
        asm = self._asm
        if inst.span is not None and inst.span.lineno > 0:
            ln = inst.span.lineno
            is_fast = isinstance(
                inst,
                (ir.ConstInt, ir.ConstFloat, ir.ConstBool, ir.CopyVal, ir.IntToFloat, ir.BoolToInt, ir.ScalarCmp, ir.ScalarUnaryOp, ir.Jump, ir.Branch),
            ) or (isinstance(inst, ir.ScalarBinOp) and inst.op not in ("/", "//", "%"))
            if ln != self._cur_last_lineno:
                self._cur_last_lineno = ln
                src_f = inst.span.file_path or f"{fn.module_name}.py"
                self._cur_line_points.append((f"._dl_{asm.next_uid()}", ln, src_f))
            if not is_fast:
                asm.mov_imm64(_SCR4, ln)
                asm.str32(_SCR4, _FP, self._cur_tb_off)

        if isinstance(inst, ir.ConstInt):
            asm.mov_imm64(_SCR0, inst.value)
            self._store_val_gpr(inst.dst, _SCR0)
            return

        if isinstance(inst, ir.ConstFloat):
            asm.adrp_fldr(16, _SCR0, asm.f64(inst.value))
            self._store_val_fpr(inst.dst, 16)
            return

        if isinstance(inst, ir.ConstBool):
            asm.movz(_SCR0, 1 if inst.value else 0)
            self._store_val_gpr(inst.dst, _SCR0)
            return

        if isinstance(inst, ir.ConstStr):
            cstr = asm.cstr(inst.value)
            self._emit_load_cstr_pystr(0, cstr, err_target)
            asm.bl("_pyfasm_xincref")
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.ConstBytes):
            blbl = asm.ro_blob(inst.value)
            bslot = self._pybytes_slot(blbl, len(inst.value))
            asm.adrp_ldr(0, bslot)
            ok = f".cb_ok_{asm.next_uid()}"
            asm.cbnz(0, ok)
            asm.adrp_add(0, blbl)
            asm.mov_imm64(1, len(inst.value))
            self._call_pyapi("PyBytes_FromStringAndSize")
            asm.cbz(0, err_target)
            asm.adrp_add(_IP0, bslot)
            asm.str(0, _IP0, 0)
            asm.label(ok)
            asm.bl("_pyfasm_xincref")
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.ConstNone):
            self._load_pyapi_addr(0, "_Py_NoneStruct")
            asm.bl("_pyfasm_xincref")
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.CopyVal):
            if inst.dst.ir_type == ir.IRType.FLOAT64:
                self._load_val_fpr(16, inst.src)
                self._store_val_fpr(inst.dst, 16)
            elif inst.dst.ir_type == ir.IRType.PYOBJ:
                self._load_val_gpr(0, inst.src)
                asm.bl("_pyfasm_xincref")
                self._assign_pyobj(inst.dst, 0)
            else:
                self._load_val_gpr(_SCR0, inst.src)
                self._store_val_gpr(inst.dst, _SCR0)
            return

        if isinstance(inst, ir.IntToFloat):
            self._load_val_gpr(_SCR0, inst.src)
            asm.scvtf(16, _SCR0)
            self._store_val_fpr(inst.dst, 16)
            return

        if isinstance(inst, ir.BoolToInt):
            self._load_val_gpr(_SCR0, inst.src)
            asm.cmp_imm(_SCR0, 0)
            asm.cset(_SCR0, "ne")
            self._store_val_gpr(inst.dst, _SCR0)
            return

        if isinstance(inst, ir.Box):
            if self._use_const_obj_cache and inst.src.slot_id in self._cur_const_scalars:
                ckind, cval = self._cur_const_scalars[inst.src.slot_id]
                if ckind == "int":
                    c_slot = self._pyint_slot(cval)
                elif ckind == "bool":
                    c_slot = self._pybool_slot(cval)
                else:
                    c_slot = self._pyfloat_slot(cval)
                asm.adrp_ldr(0, c_slot)
                asm.bl("_pyfasm_xincref")
                self._assign_pyobj(inst.dst, 0)
                return
            if inst.src.ir_type == ir.IRType.INT64:
                self._load_val_gpr(0, inst.src)
                self._call_pyapi("PyLong_FromLongLong")
            elif inst.src.ir_type == ir.IRType.BOOL:
                self._load_val_gpr(0, inst.src)
                asm.cmp_imm(0, 0)
                asm.cset(0, "ne")
                self._call_pyapi("PyBool_FromLong")
            elif inst.src.ir_type == ir.IRType.FLOAT64:
                self._load_val_fpr(0, inst.src)
                self._call_pyapi("PyFloat_FromDouble")
            else:
                self._load_val_gpr(0, inst.src)
                asm.bl("_pyfasm_xincref")
            asm.cbz(0, err_target)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.Unbox):
            if inst.dst.ir_type == ir.IRType.INT64:
                self._load_val_gpr(0, inst.src)
                self._call_pyapi("PyLong_AsLongLong")
                asm.str(0, _FP, self._fetch_scratch_off)
                self._call_pyapi("PyErr_Occurred")
                asm.cbnz(0, err_target)
                asm.ldr(_SCR0, _FP, self._fetch_scratch_off)
                self._store_val_gpr(inst.dst, _SCR0)
            elif inst.dst.ir_type == ir.IRType.FLOAT64:
                self._load_val_gpr(0, inst.src)
                self._call_pyapi("PyFloat_AsDouble")
                asm.fstr(0, _FP, self._fetch_scratch_off)
                self._call_pyapi("PyErr_Occurred")
                asm.cbnz(0, err_target)
                asm.fldr(16, _FP, self._fetch_scratch_off)
                self._store_val_fpr(inst.dst, 16)
            elif inst.dst.ir_type == ir.IRType.BOOL:
                self._load_val_gpr(0, inst.src)
                self._call_pyapi("PyObject_IsTrue")
                # returns -1 on error (32-bit int)
                ok = f".ub_ok_{asm.next_uid()}"
                asm.mov32(_SCR0, 0)
                asm.cmp32_imm(0, 0)
                asm.b_cond("ge", ok)
                asm.b(err_target)
                asm.label(ok)
                asm.cmp32_imm(0, 0)
                asm.cset(_SCR0, "ne")
                self._store_val_gpr(inst.dst, _SCR0)
            return

        if isinstance(inst, ir.ScalarBinOp):
            if inst.dst.ir_type == ir.IRType.FLOAT64:
                self._load_val_fpr(16, inst.lhs)
                self._load_val_fpr(17, inst.rhs)
                if inst.op == "+":
                    asm.fadd(16, 16, 17)
                elif inst.op == "-":
                    asm.fsub(16, 16, 17)
                elif inst.op == "*":
                    asm.fmul(16, 16, 17)
                elif inst.op == "/":
                    nz = f".fdiv_nz_{asm.next_uid()}"
                    asm.fcmp_zero(17)
                    asm.b_cond("ne", nz)
                    self._emit_set_py_error("PyExc_ZeroDivisionError", "float division by zero", err_target)
                    asm.label(nz)
                    asm.fdiv(16, 16, 17)
                else:
                    # Fallback via PyNumber_* for float **, //, %
                    asm.fmov(0, 16)
                    self._call_pyapi("PyFloat_FromDouble")
                    asm.cbz(0, err_target)
                    asm.str(0, _FP, self._fetch_scratch_off)
                    self._load_val_fpr(0, inst.rhs)
                    self._call_pyapi("PyFloat_FromDouble")
                    asm.cbz(0, err_target)
                    asm.mov(1, 0)
                    asm.ldr(0, _FP, self._fetch_scratch_off)
                    op_sym = {"//": "PyNumber_FloorDivide", "%": "PyNumber_Remainder", "**": "PyNumber_Power"}[inst.op]
                    asm.str(1, _FP, self._fetch_scratch_off + 8)
                    if op_sym == "PyNumber_Power":
                        self._load_pyapi_addr(2, "_Py_NoneStruct")
                    self._call_pyapi(op_sym)
                    asm.str(0, _FP, self._fetch_scratch_off + 16)
                    asm.ldr(0, _FP, self._fetch_scratch_off)
                    asm.bl("_pyfasm_xdecref")
                    asm.ldr(0, _FP, self._fetch_scratch_off + 8)
                    asm.bl("_pyfasm_xdecref")
                    asm.ldr(0, _FP, self._fetch_scratch_off + 16)
                    asm.cbz(0, err_target)
                    asm.str(0, _FP, self._fetch_scratch_off)
                    self._call_pyapi("PyFloat_AsDouble")
                    asm.fstr(0, _FP, self._fetch_scratch_off + 8)
                    asm.ldr(0, _FP, self._fetch_scratch_off)
                    asm.bl("_pyfasm_xdecref")
                    asm.fldr(16, _FP, self._fetch_scratch_off + 8)
                self._store_val_fpr(inst.dst, 16)
                return

            self._load_val_gpr(_SCR0, inst.lhs)
            self._load_val_gpr(_SCR1, inst.rhs)
            if inst.op == "+":
                asm.add_reg(_SCR0, _SCR0, _SCR1)
            elif inst.op == "-":
                asm.sub_reg(_SCR0, _SCR0, _SCR1)
            elif inst.op == "*":
                asm.mul(_SCR0, _SCR0, _SCR1)
            elif inst.op == "&":
                asm.and_reg(_SCR0, _SCR0, _SCR1)
            elif inst.op == "|":
                asm.orr_reg(_SCR0, _SCR0, _SCR1)
            elif inst.op == "^":
                asm.eor_reg(_SCR0, _SCR0, _SCR1)
            elif inst.op == "<<":
                asm.lslv(_SCR0, _SCR0, _SCR1)
            elif inst.op == ">>":
                asm.asrv(_SCR0, _SCR0, _SCR1)
            elif inst.op in ("//", "%"):
                nz = f".idiv_nz_{asm.next_uid()}"
                asm.cbnz(_SCR1, nz)
                self._emit_set_py_error("PyExc_ZeroDivisionError", "integer division or modulo by zero", err_target)
                asm.label(nz)
                asm.sdiv(_SCR2, _SCR0, _SCR1)
                asm.msub(_SCR3, _SCR2, _SCR1, _SCR0)  # trunc rem
                # Python floor semantics adjust when rem != 0 and (rem ^ rhs) < 0
                done_div = f".idiv_done_{asm.next_uid()}"
                asm.cbz(_SCR3, done_div)
                asm.eor_reg(_SCR4, _SCR3, _SCR1)
                asm.cmp_imm(_SCR4, 0)
                asm.b_cond("ge", done_div)
                if inst.op == "//":
                    asm.sub_imm(_SCR2, _SCR2, 1)
                else:
                    asm.add_reg(_SCR3, _SCR3, _SCR1)
                asm.label(done_div)
                asm.mov(_SCR0, _SCR2 if inst.op == "//" else _SCR3)
            elif inst.op == "**":
                # Integer power via small squaring loop in x0..x3 (non-negative small exponents)
                asm.mov_imm64(_SCR2, 1)
                lp = f".ipow_lp_{asm.next_uid()}"
                dn = f".ipow_dn_{asm.next_uid()}"
                asm.label(lp)
                asm.cmp_imm(_SCR1, 0)
                asm.b_cond("le", dn)
                asm.mul(_SCR2, _SCR2, _SCR0)
                asm.sub_imm(_SCR1, _SCR1, 1)
                asm.b(lp)
                asm.label(dn)
                asm.mov(_SCR0, _SCR2)
            self._store_val_gpr(inst.dst, _SCR0)
            return

        if isinstance(inst, ir.ScalarUnaryOp):
            if inst.dst.ir_type == ir.IRType.FLOAT64:
                self._load_val_fpr(16, inst.operand)
                if inst.op == "-":
                    asm.fneg(16, 16)
                self._store_val_fpr(inst.dst, 16)
            else:
                self._load_val_gpr(_SCR0, inst.operand)
                if inst.op == "-":
                    asm.neg(_SCR0, _SCR0)
                elif inst.op == "~":
                    asm.mvn_reg(_SCR0, _SCR0)
                elif inst.op == "not":
                    asm.cmp_imm(_SCR0, 0)
                    asm.cset(_SCR0, "eq")
                self._store_val_gpr(inst.dst, _SCR0)
            return

        if isinstance(inst, ir.ScalarCmp):
            if inst.lhs.ir_type == ir.IRType.FLOAT64:
                self._load_val_fpr(16, inst.lhs)
                self._load_val_fpr(17, inst.rhs)
                asm.fcmp(16, 17)
                fmap = {"==": "eq", "!=": "ne", "<": "mi", "<=": "ls", ">": "gt", ">=": "ge"}
                asm.cset(_SCR0, fmap[inst.op])
            else:
                self._load_val_gpr(_SCR0, inst.lhs)
                self._load_val_gpr(_SCR1, inst.rhs)
                asm.cmp_reg(_SCR0, _SCR1)
                imap = {"==": "eq", "!=": "ne", "<": "lt", "<=": "le", ">": "gt", ">=": "ge"}
                asm.cset(_SCR0, imap[inst.op])
            self._store_val_gpr(inst.dst, _SCR0)
            return

        if isinstance(inst, ir.Jump):
            asm.b(blk_lbl(inst.target))
            return

        if isinstance(inst, ir.Branch):
            self._load_val_gpr(_SCR0, inst.cond)
            asm.cbz(_SCR0, blk_lbl(inst.false_target))
            asm.b(blk_lbl(inst.true_target))
            return

        if isinstance(inst, ir.ImportModule):
            if not inst.from_list and inst.level == 0:
                asm.adrp_add(0, asm.cstr(inst.module_name))
                self._call_pyapi("PyImport_ImportModule")
                asm.cbz(0, err_target)
                self._assign_pyobj(inst.dst, 0)
                return
            name_c = asm.cstr(inst.module_name)
            self._emit_load_cstr_pystr(0, name_c, err_target)
            # fromlist=Py_None or tuple; level=inst.level
            if inst.from_list:
                # Build tuple of strings
                asm.str(0, _FP, self._fetch_scratch_off)
                asm.mov_imm64(0, len(inst.from_list))
                self._call_pyapi("PyTuple_New")
                asm.cbz(0, err_target)
                asm.str(0, _FP, self._fetch_scratch_off + 8)
                fromlist_err = f".im_fl_err_{asm.next_uid()}"
                fromlist_ok = f".im_fl_ok_{asm.next_uid()}"
                for idx, nm in enumerate(inst.from_list):
                    self._emit_load_cstr_pystr(0, asm.cstr(nm), fromlist_err)
                    asm.bl("_pyfasm_xincref")
                    asm.mov(2, 0)
                    asm.ldr(0, _FP, self._fetch_scratch_off + 8)
                    asm.mov_imm64(1, idx)
                    self._call_pyapi("PyTuple_SetItem")
                    asm.cmp32_imm(0, 0)
                    set_ok = f".im_set_ok_{asm.next_uid()}"
                    asm.b_cond("ge", set_ok)
                    asm.b(fromlist_err)
                    asm.label(set_ok)
                asm.b(fromlist_ok)
                asm.label(fromlist_err)
                asm.ldr(0, _FP, self._fetch_scratch_off + 8)
                asm.bl("_pyfasm_xdecref")
                asm.b(err_target)
                asm.label(fromlist_ok)
                asm.ldr(2, _FP, self._fetch_scratch_off + 8)
            else:
                asm.str(0, _FP, self._fetch_scratch_off)
                self._load_pyapi_addr(2, "_Py_NoneStruct")
            asm.str(2, _FP, self._fetch_scratch_off + 16)
            asm.adrp_ldr(0, mod_slot)
            ok_gd = f".imp_gd_{asm.next_uid()}"
            asm.cbz(0, ok_gd)
            self._call_pyapi("PyModule_GetDict")
            asm.label(ok_gd)
            asm.mov(1, 0)  # globals=mod_dict (or NULL fallback)
            asm.ldr(2, _FP, self._fetch_scratch_off + 16)
            asm.ldr(0, _FP, self._fetch_scratch_off)
            # Reuse _pyfasm_compat_import_level(name, globals, fromlist, level)
            asm.mov_imm64(3, int(inst.level))
            asm.bl("_pyfasm_compat_import_level")
            if inst.from_list:
                asm.str(0, _FP, self._fetch_scratch_off + 16)
                asm.ldr(0, _FP, self._fetch_scratch_off + 8)
                asm.bl("_pyfasm_xdecref")
                asm.ldr(0, _FP, self._fetch_scratch_off + 16)
            asm.cbz(0, err_target)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.ImportStar):
            if inst.target_ns is not None:
                self._load_val_gpr(0, inst.mod_obj)
                self._load_val_gpr(1, inst.target_ns)
            else:
                asm.adrp_ldr(0, mod_slot)
                self._call_pyapi("PyModule_GetDict")
                asm.cbz(0, err_target)
                asm.mov(1, 0)
                self._load_val_gpr(0, inst.mod_obj)
            asm.bl("_pyfasm_import_star")
            asm.cbnz(0, err_target)
            return

        if isinstance(inst, ir.GetModuleObj):
            ok_gmo = f".gmo_{asm.next_uid()}"
            asm.adrp_ldr(0, mod_slot)
            asm.cbnz(0, ok_gmo)
            self._load_pyapi_addr(0, "_Py_NoneStruct")
            asm.label(ok_gmo)
            asm.bl("_pyfasm_xincref")
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.GetGlobal):
            if self._use_const_obj_cache:
                key_c = asm.cstr(inst.name)
                key_slot = self._pystr_slot(key_c)
                asm.adrp_ldr(0, mod_slot)
                asm.adrp_ldr(1, key_slot)
                asm.adrp_add(2, key_c)
                asm.bl("_pyfasm_get_global_cached")
            else:
                asm.adrp_ldr(0, mod_slot)
                asm.adrp_add(1, asm.cstr(inst.name))
                asm.bl("_pyfasm_get_global_in")
            asm.cbz(0, err_target)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.GetAttr):
            if getattr(inst, "allow_submodule_fallback", False):
                self._load_val_gpr(0, inst.obj)
                asm.adrp_add(1, asm.cstr(inst.attr))
                asm.bl("_pyfasm_import_from")
            else:
                self._emit_load_cstr_pystr(1, asm.cstr(inst.attr), err_target)
                self._load_val_gpr(0, inst.obj)
                self._call_pyapi("PyObject_GetAttr")
            asm.cbz(0, err_target)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.SetAttr):
            self._load_val_gpr(0, inst.obj)
            asm.adrp_add(1, asm.cstr(inst.attr))
            self._load_val_gpr(2, inst.value)
            self._call_pyapi("PyObject_SetAttrString")
            asm.cmp32_imm(0, 0)
            ok = f".sa_ok_{asm.next_uid()}"
            asm.b_cond("ge", ok)
            asm.b(err_target)
            asm.label(ok)
            return

        if isinstance(inst, ir.DelAttr):
            self._load_val_gpr(0, inst.obj)
            asm.adrp_add(1, asm.cstr(inst.attr))
            asm.movz(2, 0)
            self._call_pyapi("PyObject_SetAttrString")
            asm.cmp32_imm(0, 0)
            ok = f".da_ok_{asm.next_uid()}"
            asm.b_cond("ge", ok)
            asm.b(err_target)
            asm.label(ok)
            return

        if isinstance(inst, ir.GetItem):
            self._load_val_gpr(0, inst.obj)
            self._load_val_gpr(1, inst.key)
            self._call_pyapi("PyObject_GetItem")
            asm.cbz(0, err_target)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.SetItem):
            self._load_val_gpr(0, inst.obj)
            self._load_val_gpr(1, inst.key)
            self._load_val_gpr(2, inst.value)
            self._call_pyapi("PyObject_SetItem")
            asm.cmp32_imm(0, 0)
            ok = f".si_ok_{asm.next_uid()}"
            asm.b_cond("ge", ok)
            asm.b(err_target)
            asm.label(ok)
            return

        if isinstance(inst, ir.DelItem):
            self._load_val_gpr(0, inst.obj)
            self._load_val_gpr(1, inst.key)
            self._call_pyapi("PyObject_DelItem")
            asm.cmp32_imm(0, 0)
            ok = f".di_ok_{asm.next_uid()}"
            asm.b_cond("ge", ok)
            asm.b(err_target)
            asm.label(ok)
            return

        if isinstance(inst, ir.MakeTuple):
            asm.mov_imm64(0, len(inst.items))
            self._call_pyapi("PyTuple_New")
            asm.cbz(0, err_target)
            asm.str(0, _FP, self._fetch_scratch_off)
            for idx, it in enumerate(inst.items):
                self._load_val_gpr(0, it)
                asm.bl("_pyfasm_xincref")
                asm.mov(2, 0)
                asm.ldr(0, _FP, self._fetch_scratch_off)
                asm.mov_imm64(1, idx)
                self._call_pyapi("PyTuple_SetItem")
                asm.cbnz(0, err_target)
            asm.ldr(0, _FP, self._fetch_scratch_off)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.MakeList):
            asm.mov_imm64(0, len(inst.items))
            self._call_pyapi("PyList_New")
            asm.cbz(0, err_target)
            asm.str(0, _FP, self._fetch_scratch_off)
            for idx, it in enumerate(inst.items):
                self._load_val_gpr(0, it)
                asm.bl("_pyfasm_xincref")
                asm.mov(2, 0)
                asm.ldr(0, _FP, self._fetch_scratch_off)
                asm.mov_imm64(1, idx)
                self._call_pyapi("PyList_SetItem")
            asm.ldr(0, _FP, self._fetch_scratch_off)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.MakeSet):
            asm.movz(0, 0)
            self._call_pyapi("PySet_New")
            asm.cbz(0, err_target)
            asm.str(0, _FP, self._fetch_scratch_off)
            for it in inst.items:
                asm.ldr(0, _FP, self._fetch_scratch_off)
                self._load_val_gpr(1, it)
                self._call_pyapi("PySet_Add")
                asm.cmp32_imm(0, 0)
                ok = f".sa_ok_{asm.next_uid()}"
                asm.b_cond("ge", ok)
                asm.b(err_target)
                asm.label(ok)
            asm.ldr(0, _FP, self._fetch_scratch_off)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.MakeDict):
            self._call_pyapi("PyDict_New")
            asm.cbz(0, err_target)
            asm.str(0, _FP, self._fetch_scratch_off)
            for k, v in inst.pairs:
                if k is None:
                    asm.ldr(0, _FP, self._fetch_scratch_off)
                    self._load_val_gpr(1, v)
                    asm.movz(2, 1)
                    self._call_pyapi("PyDict_Merge")
                else:
                    asm.ldr(0, _FP, self._fetch_scratch_off)
                    self._load_val_gpr(1, k)
                    self._load_val_gpr(2, v)
                    self._call_pyapi("PyDict_SetItem")
                asm.cmp32_imm(0, 0)
                ok = f".dk_ok_{asm.next_uid()}"
                asm.b_cond("ge", ok)
                asm.b(err_target)
                asm.label(ok)
            asm.ldr(0, _FP, self._fetch_scratch_off)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.MakeFuncRef):
            has_env_payload = bool(inst.cells or inst.pos_defaults or inst.kw_defaults)
            if not has_env_payload:
                asm.adrp_add(0, f"_pyfasm_fdesc_{inst.func_name}")
                asm.movz(1, 0)
                asm.bl("_pyfasm_make_func_obj")
                asm.cbz(0, err_target)
                self._assign_pyobj(inst.dst, 0)
                return

            mf_fail = f".mf_fail_{asm.next_uid()}"
            mf_sub_fail = f".mf_subfail_{asm.next_uid()}"
            mf_done = f".mf_done_{asm.next_uid()}"
            asm.mov_imm64(0, 3)
            self._call_pyapi("PyTuple_New")
            asm.cbz(0, err_target)
            asm.str(0, _FP, self._fetch_scratch_off)  # env_3tuple

            def _set_env_slot(slot_idx: int, item_reg: int) -> None:
                asm.mov(2, item_reg)
                asm.ldr(0, _FP, self._fetch_scratch_off)
                asm.mov_imm64(1, slot_idx)
                self._call_pyapi("PyTuple_SetItem")
                ok_l = f".mf_si_{asm.next_uid()}"
                asm.cmp32_imm(0, 0)
                asm.b_cond("ge", ok_l)
                asm.b(mf_fail)
                asm.label(ok_l)

            def _build_val_tuple(vals: Sequence[ir.IRValue], slot_idx: int) -> None:
                if not vals:
                    self._load_pyapi_addr(0, "_Py_NoneStruct")
                    asm.bl("_pyfasm_xincref")
                    _set_env_slot(slot_idx, 0)
                    return
                asm.mov_imm64(0, len(vals))
                self._call_pyapi("PyTuple_New")
                asm.cbz(0, mf_fail)
                asm.str(0, _FP, self._fetch_scratch_off + 8)
                for vidx, vv in enumerate(vals):
                    self._load_val_gpr(0, vv)
                    asm.bl("_pyfasm_xincref")
                    asm.mov(2, 0)
                    asm.ldr(0, _FP, self._fetch_scratch_off + 8)
                    asm.mov_imm64(1, vidx)
                    self._call_pyapi("PyTuple_SetItem")
                    ok_elem = f".mf_te_{asm.next_uid()}"
                    asm.cmp32_imm(0, 0)
                    asm.b_cond("ge", ok_elem)
                    asm.b(mf_sub_fail)
                    asm.label(ok_elem)
                asm.ldr(0, _FP, self._fetch_scratch_off + 8)
                _set_env_slot(slot_idx, 0)

            _build_val_tuple(inst.cells, 0)
            _build_val_tuple(inst.pos_defaults, 1)

            if inst.kw_defaults:
                self._call_pyapi("PyDict_New")
                asm.cbz(0, mf_fail)
                asm.str(0, _FP, self._fetch_scratch_off + 8)
                for kname, kval in inst.kw_defaults:
                    asm.ldr(0, _FP, self._fetch_scratch_off + 8)
                    asm.adrp_add(1, asm.cstr(kname))
                    self._load_val_gpr(2, kval)
                    self._call_pyapi("PyDict_SetItemString")
                    ok_kw = f".mf_kw_{asm.next_uid()}"
                    asm.cmp32_imm(0, 0)
                    asm.b_cond("ge", ok_kw)
                    asm.b(mf_sub_fail)
                    asm.label(ok_kw)
                asm.ldr(0, _FP, self._fetch_scratch_off + 8)
                _set_env_slot(2, 0)
            else:
                self._load_pyapi_addr(0, "_Py_NoneStruct")
                asm.bl("_pyfasm_xincref")
                _set_env_slot(2, 0)

            asm.adrp_add(0, f"_pyfasm_fdesc_{inst.func_name}")
            asm.ldr(1, _FP, self._fetch_scratch_off)
            asm.bl("_pyfasm_make_func_obj")
            asm.str(0, _FP, self._fetch_scratch_off + 8)
            asm.ldr(0, _FP, self._fetch_scratch_off)
            asm.bl("_pyfasm_xdecref")
            asm.ldr(0, _FP, self._fetch_scratch_off + 8)
            asm.cbz(0, err_target)
            self._assign_pyobj(inst.dst, 0)
            asm.b(mf_done)

            asm.label(mf_sub_fail)
            asm.ldr(0, _FP, self._fetch_scratch_off + 8)
            asm.bl("_pyfasm_xdecref")
            asm.label(mf_fail)
            asm.ldr(0, _FP, self._fetch_scratch_off)
            asm.bl("_pyfasm_xdecref")
            asm.b(err_target)
            asm.label(mf_done)
            return

        if isinstance(inst, ir.GetClosureCell):
            asm.ldr(0, _FP, self._cur_slot_off[inst.env.slot_id])
            asm.mov_imm64(1, int(inst.cell_index))
            self._call_pyapi("PyTuple_GetItem")
            asm.cbz(0, err_target)
            asm.bl("_pyfasm_xincref")
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.MakeInstanceMethod):
            self._load_val_gpr(0, inst.func)
            self._call_pyapi("PyInstanceMethod_New")
            asm.cbz(0, err_target)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.BuildClass):
            bc_err_clean = f".bc_erc_{asm.next_uid()}"
            bc_done = f".bc_dn_{asm.next_uid()}"
            asm.str(_XZR, _FP, self._fetch_scratch_off)
            asm.str(_XZR, _FP, self._fetch_scratch_off + 8)
            # Resolve class name first before touching body_func/x0 or temp containers
            self._emit_load_cstr_pystr(0, asm.cstr(inst.name), err_target)
            asm.str(0, _FP, self._fetch_scratch_off + 16)
            if inst.bases:
                asm.mov_imm64(0, len(inst.bases))
                self._call_pyapi("PyTuple_New")
                asm.cbz(0, err_target)
                asm.str(0, _FP, self._fetch_scratch_off)
                for idx, b in enumerate(inst.bases):
                    self._load_val_gpr(0, b)
                    asm.bl("_pyfasm_xincref")
                    asm.mov(2, 0)
                    asm.ldr(0, _FP, self._fetch_scratch_off)
                    asm.mov_imm64(1, idx)
                    self._call_pyapi("PyTuple_SetItem")
                    ok_b = f".bc_bi_{asm.next_uid()}"
                    asm.cmp32_imm(0, 0)
                    asm.b_cond("ge", ok_b)
                    asm.b(bc_err_clean)
                    asm.label(ok_b)
            kw_pairs = tuple(getattr(inst, "kwargs", ()) or ())
            if kw_pairs:
                self._call_pyapi("PyDict_New")
                asm.cbz(0, bc_err_clean)
                asm.str(0, _FP, self._fetch_scratch_off + 8)
                for kname, kval in kw_pairs:
                    asm.ldr(0, _FP, self._fetch_scratch_off + 8)
                    asm.adrp_add(1, asm.cstr(kname))
                    self._load_val_gpr(2, kval)
                    self._call_pyapi("PyDict_SetItemString")
                    ok_kw = f".bc_kw_{asm.next_uid()}"
                    asm.cmp32_imm(0, 0)
                    asm.b_cond("ge", ok_kw)
                    asm.b(bc_err_clean)
                    asm.label(ok_kw)
            self._load_val_gpr(0, inst.body_func)
            asm.ldr(1, _FP, self._fetch_scratch_off + 16)
            asm.ldr(2, _FP, self._fetch_scratch_off)
            asm.ldr(3, _FP, self._fetch_scratch_off + 8)
            asm.adrp_ldr(4, mod_slot)
            asm.bl("_pyfasm_build_class")
            asm.str(0, _FP, self._fetch_scratch_off + 24)
            asm.ldr(0, _FP, self._fetch_scratch_off)
            asm.bl("_pyfasm_xdecref")
            asm.ldr(0, _FP, self._fetch_scratch_off + 8)
            asm.bl("_pyfasm_xdecref")
            asm.ldr(0, _FP, self._fetch_scratch_off + 24)
            asm.cbz(0, err_target)
            self._assign_pyobj(inst.dst, 0)
            asm.b(bc_done)
            asm.label(bc_err_clean)
            asm.ldr(0, _FP, self._fetch_scratch_off)
            asm.bl("_pyfasm_xdecref")
            asm.ldr(0, _FP, self._fetch_scratch_off + 8)
            asm.bl("_pyfasm_xdecref")
            asm.b(err_target)
            asm.label(bc_done)
            return

        if isinstance(inst, ir.MakeGenerator):
            # Delegate via PyFasmGenerator descriptor helper
            self._load_val_gpr(1, inst.step_func)
            asm.mov_imm64(0, 1 if getattr(inst, "is_coroutine", False) else 0)
            self._load_val_gpr(2, inst.state)
            asm.bl("_pyfasm_make_gen_obj")
            asm.cbz(0, err_target)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.CallPy):
            if not inst.kwargs and not inst.star_args and not inst.kw_parts:
                nargs = len(inst.args)
                if nargs == 0:
                    self._load_val_gpr(0, inst.callee)
                    asm.movz(1, 0)
                    asm.movz(2, 0)
                else:
                    for idx, a in enumerate(inst.args):
                        self._load_val_gpr(_SCR0, a)
                        asm.str(_SCR0, _FP, self._cur_vec_base + idx * 8)
                    self._load_val_gpr(0, inst.callee)
                    asm.add_imm(1, _FP, self._cur_vec_base)
                    asm.mov_imm64(2, nargs)
                asm.bl("_pyfasm_call_pos")
                asm.cbz(0, err_target)
                self._assign_pyobj(inst.dst, 0)
                return

            # General kwargs / star_args / kw_parts via helper
            # Build list/tuple of positional args + dict of kwargs safely
            asm.mov_imm64(0, 0)
            self._call_pyapi("PyList_New")
            asm.cbz(0, err_target)
            asm.str(0, _FP, self._fetch_scratch_off)
            pos_parts = inst.star_args if inst.star_args else tuple((False, a) for a in inst.args)
            for is_star, sa in pos_parts:
                asm.ldr(0, _FP, self._fetch_scratch_off)
                self._load_val_gpr(1, sa)
                if is_star:
                    asm.bl("_pyfasm_list_extend_iter")
                    asm.cbnz(0, err_target)
                else:
                    self._call_pyapi("PyList_Append")
                    asm.cmp32_imm(0, 0)
                    ok = f".pla_{asm.next_uid()}"
                    asm.b_cond("ge", ok)
                    asm.b(err_target)
                    asm.label(ok)
            asm.ldr(0, _FP, self._fetch_scratch_off)
            self._call_pyapi("PySequence_Tuple")
            asm.cbz(0, err_target)
            asm.str(0, _FP, self._fetch_scratch_off + 8)
            asm.ldr(0, _FP, self._fetch_scratch_off)
            asm.bl("_pyfasm_xdecref")

            kw_items = inst.kw_parts if inst.kw_parts else tuple((k, v) for k, v in inst.kwargs)
            if kw_items:
                self._call_pyapi("PyDict_New")
                asm.cbz(0, err_target)
                asm.str(0, _FP, self._fetch_scratch_off + 16)
                for kname, kv in kw_items:
                    if kname is None:
                        asm.ldr(0, _FP, self._fetch_scratch_off + 16)
                        self._load_val_gpr(1, kv)
                        asm.movz(2, 1)
                        self._call_pyapi("PyDict_Merge")
                    else:
                        self._load_val_gpr(2, kv)
                        asm.adrp_add(1, asm.cstr(kname))
                        asm.ldr(0, _FP, self._fetch_scratch_off + 16)
                        self._call_pyapi("PyDict_SetItemString")
                    asm.cmp32_imm(0, 0)
                    ok = f".kwm_{asm.next_uid()}"
                    asm.b_cond("ge", ok)
                    asm.b(err_target)
                    asm.label(ok)
                asm.ldr(2, _FP, self._fetch_scratch_off + 16)
            else:
                asm.movz(2, 0)
            self._load_val_gpr(0, inst.callee)
            asm.ldr(1, _FP, self._fetch_scratch_off + 8)
            self._call_pyapi("PyObject_Call")
            asm.str(0, _FP, self._fetch_scratch_off)
            asm.ldr(0, _FP, self._fetch_scratch_off + 8)
            asm.bl("_pyfasm_xdecref")
            if inst.kwargs or inst.kw_parts:
                asm.ldr(0, _FP, self._fetch_scratch_off + 16)
                asm.bl("_pyfasm_xdecref")
            asm.ldr(0, _FP, self._fetch_scratch_off)
            asm.cbz(0, err_target)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.PyBinOp):
            sym_map = {
                "+": "PyNumber_Add",
                "-": "PyNumber_Subtract",
                "*": "PyNumber_Multiply",
                "@": "PyNumber_MatrixMultiply",
                "/": "PyNumber_TrueDivide",
                "//": "PyNumber_FloorDivide",
                "%": "PyNumber_Remainder",
                "**": "PyNumber_Power",
                "&": "PyNumber_And",
                "|": "PyNumber_Or",
                "^": "PyNumber_Xor",
                "<<": "PyNumber_Lshift",
                ">>": "PyNumber_Rshift",
            }
            self._load_val_gpr(0, inst.lhs)
            self._load_val_gpr(1, inst.rhs)
            if inst.op == "**":
                self._load_pyapi_addr(2, "_Py_NoneStruct")
            self._call_pyapi(sym_map[inst.op])
            asm.cbz(0, err_target)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.PyUnaryOp):
            if inst.op == "not":
                self._load_val_gpr(0, inst.operand)
                self._call_pyapi("PyObject_IsTrue")
                ok = f".pun_{asm.next_uid()}"
                asm.cmp32_imm(0, 0)
                asm.b_cond("ge", ok)
                asm.b(err_target)
                asm.label(ok)
                asm.cmp32_imm(0, 0)
                asm.cset(0, "eq")
                self._call_pyapi("PyBool_FromLong")
            else:
                self._load_val_gpr(0, inst.operand)
                sym = {"-": "PyNumber_Negative", "+": "PyNumber_Positive", "~": "PyNumber_Invert"}[inst.op]
                self._call_pyapi(sym)
            asm.cbz(0, err_target)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.PyCompare):
            self._load_val_gpr(0, inst.lhs)
            self._load_val_gpr(1, inst.rhs)
            asm.mov_imm64(2, _CMP_OP_IDS[inst.op])
            self._call_pyapi("PyObject_RichCompare")
            asm.cbz(0, err_target)
            if inst.dst.ir_type == ir.IRType.PYOBJ:
                self._assign_pyobj(inst.dst, 0)
                return
            asm.str(0, _FP, self._fetch_scratch_off)
            self._call_pyapi("PyObject_IsTrue")
            asm.str32(0, _FP, self._fetch_scratch_off + 8)
            asm.ldr(0, _FP, self._fetch_scratch_off)
            asm.bl("_pyfasm_xdecref")
            asm.ldr32(0, _FP, self._fetch_scratch_off + 8)
            ok = f".pco_{asm.next_uid()}"
            asm.cmp32_imm(0, 0)
            asm.b_cond("ge", ok)
            asm.b(err_target)
            asm.label(ok)
            asm.cmp32_imm(0, 0)
            asm.cset(_SCR0, "ne")
            self._store_val_gpr(inst.dst, _SCR0)
            return

        if isinstance(inst, ir.PyContains):
            self._load_val_gpr(0, inst.container)
            self._load_val_gpr(1, inst.item)
            self._call_pyapi("PySequence_Contains")
            ok = f".pcon_{asm.next_uid()}"
            asm.cmp32_imm(0, 0)
            asm.b_cond("ge", ok)
            asm.b(err_target)
            asm.label(ok)
            asm.cmp32_imm(0, 0)
            asm.cset(_SCR0, "ne")
            if getattr(inst, "negate", False):
                asm.eor_imm1(_SCR0, _SCR0)
            self._store_val_gpr(inst.dst, _SCR0)
            return

        if isinstance(inst, ir.PyIs):
            self._load_val_gpr(_SCR0, inst.lhs)
            self._load_val_gpr(_SCR1, inst.rhs)
            asm.cmp_reg(_SCR0, _SCR1)
            asm.cset(_SCR0, "ne" if getattr(inst, "negate", False) else "eq")
            self._store_val_gpr(inst.dst, _SCR0)
            return

        if isinstance(inst, ir.GetIter):
            self._load_val_gpr(0, inst.iterable)
            self._call_pyapi("PyObject_GetIter")
            asm.cbz(0, err_target)
            self._assign_pyobj(inst.dst, 0)
            return

        if isinstance(inst, ir.IterNext):
            self._load_val_gpr(0, inst.iterator)
            self._call_pyapi("PyIter_Next")
            has_val = f".inext_{asm.next_uid()}"
            asm.cbnz(0, has_val)
            self._call_pyapi("PyErr_Occurred")
            asm.cbnz(0, err_target)
            asm.b(blk_lbl(inst.exit_target))
            asm.label(has_val)
            self._assign_pyobj(inst.dst, 0)
            asm.b(blk_lbl(inst.body_target))
            return

        if isinstance(inst, ir.CallNative):
            # Place args following AAPCS64 (x0..x7, d0..d7, overflow on [sp, #8*k])
            g_i = 0
            f_i = 0
            st_off = 0
            for a in inst.args:
                if a.ir_type == ir.IRType.FLOAT64:
                    if f_i < 8:
                        self._load_val_fpr(f_i, a)
                        f_i += 1
                    else:
                        self._load_val_fpr(16, a)
                        asm.fstr(16, _SP, st_off)
                        st_off += 8
                else:
                    if g_i < 8:
                        self._load_val_gpr(g_i, a)
                        g_i += 1
                    else:
                        self._load_val_gpr(_SCR0, a)
                        asm.str(_SCR0, _SP, st_off)
                        st_off += 8
            asm.bl(f"_pyfasm_fn_{inst.func_name}")
            asm.cbnz(1, err_target)
            if inst.dst is not None:
                if inst.dst.ir_type == ir.IRType.FLOAT64:
                    self._store_val_fpr(inst.dst, 0)
                elif inst.dst.ir_type == ir.IRType.PYOBJ:
                    self._assign_pyobj(inst.dst, 0)
                elif inst.dst.ir_type != ir.IRType.VOID:
                    self._store_val_gpr(inst.dst, 0)
            return

        if isinstance(inst, ir.FetchException):
            s = self._fetch_scratch_off
            asm.str(_XZR, _FP, s)
            asm.str(_XZR, _FP, s + 8)
            asm.str(_XZR, _FP, s + 16)
            asm.add_imm(0, _FP, s)
            asm.add_imm(1, _FP, s + 8)
            asm.add_imm(2, _FP, s + 16)
            self._call_pyapi("PyErr_Fetch")
            skip_tb = f".fe_tb_{asm.next_uid()}"
            self._load_pyapi_addr(_SCR0, "_PyTraceback_Add", is_opt=True)
            asm.cbz(_SCR0, skip_tb)
            asm.ldr32(_SCR1, _FP, self._cur_tb_off)
            asm.cbz32(_SCR1, skip_tb)
            asm.ldr(0, _FP, s)
            asm.ldr(1, _FP, s + 8)
            asm.ldr(2, _FP, s + 16)
            self._call_pyapi("PyErr_Restore")
            asm.adrp_add(0, self._cur_fn_cstr)
            asm.adrp_add(1, self._cur_file_cstr)
            asm.ldr32(2, _FP, self._cur_tb_off)
            self._call_pyapi("_PyTraceback_Add", is_opt=True)
            asm.str(_XZR, _FP, s)
            asm.str(_XZR, _FP, s + 8)
            asm.str(_XZR, _FP, s + 16)
            asm.add_imm(0, _FP, s)
            asm.add_imm(1, _FP, s + 8)
            asm.add_imm(2, _FP, s + 16)
            self._call_pyapi("PyErr_Fetch")
            asm.label(skip_tb)
            asm.add_imm(0, _FP, s)
            asm.add_imm(1, _FP, s + 8)
            asm.add_imm(2, _FP, s + 16)
            self._call_pyapi("PyErr_NormalizeException")
            # PyException_SetTraceback + PyErr_SetExcInfo
            skip_st = f".fe_st_{asm.next_uid()}"
            self._load_pyapi_addr(_SCR0, "PyException_SetTraceback")
            asm.cbz(_SCR0, skip_st)
            asm.ldr(0, _FP, s + 8)
            asm.cbz(0, skip_st)
            asm.ldr(1, _FP, s + 16)
            asm.cbz(1, skip_st)
            asm.blr(_SCR0)
            asm.label(skip_st)
            skip_ei = f".fe_ei_{asm.next_uid()}"
            self._load_pyapi_addr(_SCR0, "PyErr_SetExcInfo")
            asm.cbz(_SCR0, skip_ei)
            for off in (0, 8, 16):
                asm.ldr(0, _FP, s + off)
                asm.bl("_pyfasm_xincref")
            self._load_pyapi_addr(_IP0, "PyErr_SetExcInfo")
            asm.ldr(0, _FP, s)
            asm.ldr(1, _FP, s + 8)
            asm.ldr(2, _FP, s + 16)
            asm.blr(_IP0)
            asm.label(skip_ei)
            for idx, dslot in enumerate((inst.exc_type, inst.exc_val, inst.exc_tb)):
                nonnull = f".fe_nn_{asm.next_uid()}"
                asm.ldr(0, _FP, s + idx * 8)
                asm.cbnz(0, nonnull)
                self._load_pyapi_addr(0, "_Py_NoneStruct")
                asm.bl("_pyfasm_xincref")
                asm.label(nonnull)
                self._assign_pyobj(dslot, 0)
            return

        if isinstance(inst, ir.RestoreException):
            self._load_val_gpr(0, inst.exc_type)
            asm.bl("_pyfasm_xincref")
            self._load_val_gpr(0, inst.exc_val)
            asm.bl("_pyfasm_xincref")
            self._load_val_gpr(_SCR0, inst.exc_tb)
            tb_null = f".re_tbn_{asm.next_uid()}"
            tb_ok = f".re_tbok_{asm.next_uid()}"
            asm.cbz(_SCR0, tb_null)
            self._load_pyapi_addr(_SCR1, "_Py_NoneStruct")
            asm.cmp_reg(_SCR0, _SCR1)
            asm.b_cond("eq", tb_null)
            asm.mov(0, _SCR0)
            asm.bl("_pyfasm_xincref")
            asm.mov(2, 0)
            asm.b(tb_ok)
            asm.label(tb_null)
            asm.movz(2, 0)
            asm.label(tb_ok)
            self._load_val_gpr(0, inst.exc_type)
            self._load_val_gpr(1, inst.exc_val)
            self._call_pyapi("PyErr_Restore")
            return

        if isinstance(inst, ir.MatchException):
            self._load_val_gpr(0, inst.exc_type)
            self._load_val_gpr(1, inst.handler_type)
            self._call_pyapi("PyErr_GivenExceptionMatches")
            asm.cmp32_imm(0, 0)
            asm.cset(_SCR0, "ne")
            self._store_val_gpr(inst.dst, _SCR0)
            return

        if isinstance(inst, ir.ClearException):
            self._call_pyapi("PyErr_Clear")
            return

        if isinstance(inst, ir.Raise):
            if inst.exc is None:
                asm.b(err_target)
                return
            self._load_val_gpr(0, inst.exc)
            if inst.cause is not None:
                self._load_val_gpr(1, inst.cause)
            else:
                asm.movz(1, 0)
            asm.bl("_pyfasm_raise_obj")
            asm.b(err_target)
            return

        if isinstance(inst, ir.Return):
            if fn.return_type == ir.IRType.FLOAT64:
                if inst.value is not None:
                    self._load_val_fpr(16, inst.value)
                    asm.fstr(16, _FP, self._ret_save_off)
            elif fn.return_type == ir.IRType.VOID:
                pass
            elif inst.value is not None:
                self._load_val_gpr(0, inst.value)
                if fn.return_type == ir.IRType.PYOBJ:
                    asm.bl("_pyfasm_xincref")
                asm.str(0, _FP, self._ret_save_off)
            else:
                asm.str(_XZR, _FP, self._ret_save_off)
            asm.b(self._cur_clean_lbl)
            return

        raise NotImplementedError(f"AArch64 backend unsupported IR instruction: {type(inst).__name__}")

    def _emit_runtime_helpers(self) -> None:
        """Emit compact AAPCS64 runtime helpers & dynamic symbol resolver helpers."""
        asm = self._asm

        # _pyfasm_xincref(x0=obj) -> returns x0
        asm.label("_pyfasm_xincref")
        done_inc = ".xinc_done"
        asm.cbz(0, done_inc)
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.mov(19, 0)
        self._call_pyapi("Py_IncRef")
        asm.mov(0, 19)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.label(done_inc)
        asm.ret()

        # _pyfasm_xdecref(x0=obj)
        asm.label("_pyfasm_xdecref")
        done_dec = ".xdec_done"
        asm.cbz(0, done_dec)
        asm.stp_pre(_FP, _LR, _SP, -16)
        self._call_pyapi("Py_DecRef")
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.label(done_dec)
        asm.ret()

        # _pyfasm_post_resolve_compat(): PyPy fallback for PyCFunction_NewEx & _Py_NoneStruct
        asm.label("_pyfasm_post_resolve_compat")
        asm.stp_pre(_FP, _LR, _SP, -16)
        self._load_pyapi_addr(_SCR0, "PyCFunction_NewEx")
        c_ok = ".prc_cok"
        asm.cbnz(_SCR0, c_ok)
        self._load_pyapi_addr(_SCR0, "PyCMethod_New", is_opt=True)
        asm.cbz(_SCR0, c_ok)
        asm.adrp_add(_SCR1, "_pyapi_table")
        asm.str(_SCR0, _SCR1, self._pyapi_slot_index["PyCFunction_NewEx"] * 8)
        asm.label(c_ok)
        self._load_pyapi_addr(_SCR0, "PyImport_ImportModuleLevel")
        i_ok = ".prc_iok"
        asm.cbnz(_SCR0, i_ok)
        self._load_pyapi_addr(_SCR0, "PyImport_ImportModuleLevelObject", is_opt=True)
        asm.cbz(_SCR0, i_ok)
        asm.adrp_add(_SCR1, "_pyapi_table")
        asm.str(_SCR0, _SCR1, self._pyapi_slot_index["PyImport_ImportModuleLevel"] * 8)
        asm.label(i_ok)
        asm.movz(0, 0)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_compat_import_level(x0=name, x1=globals, x2=fromlist, x3=level)
        asm.label("_pyfasm_compat_import_level")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.mov(4, 3)  # level
        asm.mov(3, 2)  # fromlist
        asm.mov(2, 1)  # locals = globals
        self._call_pyapi("PyImport_ImportModuleLevelObject", is_opt=True)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_call_pos(x0=callee, x1=vec_ptr, x2=nargs)
        asm.label("_pyfasm_call_pos")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, 22, _SP, -16)
        asm.mov(19, 0)  # callee
        asm.mov(20, 1)  # vec
        asm.mov(21, 2)  # nargs
        self._load_pyapi_addr(_SCR0, "PyObject_Vectorcall", is_opt=True)
        fb = ".cp_fallback"
        asm.cbz(_SCR0, fb)
        asm.mov(0, 19)
        asm.mov(1, 20)
        asm.mov(2, 21)
        asm.movz(3, 0)
        asm.blr(_SCR0)
        asm.ldp_post(21, 22, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()
        asm.label(fb)
        asm.mov(0, 21)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".cp_err")
        asm.mov(22, 0)
        asm.movz(_SCR2, 0)
        lp = ".cp_lp"
        dn = ".cp_dn"
        asm.label(lp)
        asm.cmp_reg(_SCR2, 21)
        asm.b_cond("ge", dn)
        asm.lslv(_SCR3, _SCR2, 3) if False else None
        # Compute vec[_SCR2]: _SCR3 = _SCR2 * 8
        asm.movz(_SCR4, 3)
        asm.lslv(_SCR3, _SCR2, _SCR4)
        asm.add_reg(_SCR3, 20, _SCR3)
        asm.ldr(0, _SCR3, 0)
        asm.bl("_pyfasm_xincref")
        asm.mov(2, 0)
        asm.mov(0, 22)
        asm.mov(1, _SCR2)
        self._call_pyapi("PyTuple_SetItem")
        asm.add_imm(_SCR2, _SCR2, 1)
        asm.b(lp)
        asm.label(dn)
        asm.mov(0, 19)
        asm.mov(1, 22)
        asm.movz(2, 0)
        self._call_pyapi("PyObject_Call")
        asm.mov(19, 0)
        asm.mov(0, 22)
        asm.bl("_pyfasm_xdecref")
        asm.mov(0, 19)
        asm.label(".cp_err")
        asm.ldp_post(21, 22, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_get_global_in(x0=mod_obj, x1=name_cstr)
        asm.label("_pyfasm_get_global_in")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.mov(19, 0)
        asm.mov(20, 1)
        asm.cbz(19, ".ggi_bi")
        asm.mov(0, 19)
        self._call_pyapi("PyModule_GetDict")
        asm.cbz(0, ".ggi_bi")
        asm.mov(1, 20)
        self._call_pyapi("PyDict_GetItemString")
        asm.cbnz(0, ".ggi_inc")
        asm.label(".ggi_bi")
        self._call_pyapi("PyEval_GetBuiltins")
        asm.cbz(0, ".ggi_nf")
        asm.mov(1, 20)
        self._call_pyapi("PyDict_GetItemString")
        asm.cbz(0, ".ggi_nf")
        asm.label(".ggi_inc")
        asm.bl("_pyfasm_xincref")
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()
        asm.label(".ggi_nf")
        self._load_pyapi_addr(0, "PyExc_NameError")
        asm.ldr(0, 0, 0)
        asm.mov(1, 20)
        self._call_pyapi("PyErr_SetString")
        asm.movz(0, 0)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_get_global_cached(x0=mod_obj, x1=key_pyobj, x2=name_cstr)
        asm.label("_pyfasm_get_global_cached")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, _XZR, _SP, -16)
        asm.mov(19, 0)
        asm.mov(20, 1)
        asm.mov(21, 2)
        asm.cbz(19, ".ggc_bi")
        asm.mov(0, 19)
        self._call_pyapi("PyModule_GetDict")
        asm.cbz(0, ".ggc_bi")
        asm.mov(1, 20)
        self._call_pyapi("PyDict_GetItem")
        asm.cbnz(0, ".ggc_inc")
        asm.label(".ggc_bi")
        self._call_pyapi("PyEval_GetBuiltins")
        asm.cbz(0, ".ggc_nf")
        asm.mov(1, 20)
        self._call_pyapi("PyDict_GetItem")
        asm.cbz(0, ".ggc_nf")
        asm.label(".ggc_inc")
        asm.bl("_pyfasm_xincref")
        asm.ldp_post(21, _XZR, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()
        asm.label(".ggc_nf")
        self._load_pyapi_addr(0, "PyExc_NameError")
        asm.ldr(0, 0, 0)
        asm.mov(1, 21)
        self._call_pyapi("PyErr_SetString")
        asm.movz(0, 0)
        asm.ldp_post(21, _XZR, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_raise_obj(x0=exc, x1=cause)
        asm.label("_pyfasm_raise_obj")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, 22, _SP, -16)
        asm.mov(19, 0)  # exc
        asm.mov(20, 1)  # cause (optional)
        self._call_pyapi("PyEval_GetBuiltins")
        asm.cbz(0, ".ro_inst")
        asm.adrp_add(1, asm.cstr("type"))
        self._call_pyapi("PyDict_GetItemString")
        asm.cbz(0, ".ro_inst")
        asm.mov(1, 0)
        asm.mov(0, 19)
        self._call_pyapi("PyObject_IsInstance")
        asm.cmp32_imm(0, 0)
        asm.b_cond("gt", ".ro_cls")
        asm.b_cond("eq", ".ro_inst")
        self._call_pyapi("PyErr_Clear")
        asm.label(".ro_inst")
        asm.cbz(20, ".ro_inst_nc")
        asm.mov(0, 20)
        asm.bl("_pyfasm_xincref")
        asm.mov(1, 20)
        asm.mov(0, 19)
        self._call_pyapi("PyException_SetCause")
        asm.label(".ro_inst_nc")
        asm.mov(0, 19)
        self._call_pyapi("PyObject_Type")
        asm.cbz(0, ".ro_done")
        asm.mov(21, 0)
        asm.mov(0, 21)
        asm.mov(1, 19)
        self._call_pyapi("PyErr_SetObject")
        asm.mov(0, 21)
        asm.bl("_pyfasm_xdecref")
        asm.b(".ro_done")
        asm.label(".ro_cls")
        asm.cbz(20, ".ro_cls_nc")
        asm.movz(0, 0)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".ro_cls_nc")
        asm.mov(21, 0)
        asm.mov(0, 19)
        asm.mov(1, 21)
        asm.movz(2, 0)
        self._call_pyapi("PyObject_Call")
        asm.mov(22, 0)
        asm.mov(0, 21)
        asm.bl("_pyfasm_xdecref")
        asm.cbz(22, ".ro_done")
        asm.mov(0, 20)
        asm.bl("_pyfasm_xincref")
        asm.mov(1, 20)
        asm.mov(0, 22)
        self._call_pyapi("PyException_SetCause")
        asm.mov(0, 19)
        asm.mov(1, 22)
        self._call_pyapi("PyErr_SetObject")
        asm.mov(0, 22)
        asm.bl("_pyfasm_xdecref")
        asm.b(".ro_done")
        asm.label(".ro_cls_nc")
        asm.mov(0, 19)
        self._call_pyapi("PyErr_SetNone")
        asm.label(".ro_done")
        asm.ldp_post(21, 22, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_import_star(x0=mod, x1=globals_dict)
        asm.label("_pyfasm_import_star")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, _XZR, _SP, -16)
        asm.sub_imm(_SP, _SP, 32)
        asm.mov(19, 0)  # module
        asm.mov(20, 1)  # target dict
        asm.mov(0, 19)
        self._call_pyapi("PyModule_GetDict")
        asm.cbz(0, ".ims_err")
        asm.mov(21, 0)  # mod.__dict__
        asm.str(_XZR, _FP if False else _SP, 0)
        asm.str(_XZR, _SP, 0)
        asm.label(".ims_next")
        asm.mov(0, 21)
        asm.add_imm(1, _SP, 0)   # ppos
        asm.add_imm(2, _SP, 8)   # pkey
        asm.add_imm(3, _SP, 16)  # pval
        self._call_pyapi("PyDict_Next")
        asm.cbz(0, ".ims_ok")
        asm.ldr(0, _SP, 8)
        self._call_pyapi("PyUnicode_AsUTF8")
        asm.cbz(0, ".ims_next")
        asm.ldrb(_SCR0, 0, 0)
        asm.cmp_imm(_SCR0, ord("_"))
        asm.b_cond("eq", ".ims_next")
        asm.mov(0, 20)
        asm.ldr(1, _SP, 8)
        asm.ldr(2, _SP, 16)
        self._call_pyapi("PyDict_SetItem")
        asm.b(".ims_next")
        asm.label(".ims_ok")
        asm.movz(0, 0)
        asm.b(".ims_ret")
        asm.label(".ims_err")
        asm.movz(0, 1)
        asm.label(".ims_ret")
        asm.add_imm(_SP, _SP, 32)
        asm.ldp_post(21, _XZR, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_list_extend_iter(x0=list, x1=iterable) -> 0 ok, 1 err
        asm.label("_pyfasm_list_extend_iter")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.mov(19, 0)  # list
        asm.mov(0, 1)
        self._call_pyapi("PyObject_GetIter")
        asm.cbz(0, ".lei_err")
        asm.mov(20, 0)  # iter
        asm.label(".lei_lp")
        asm.mov(0, 20)
        self._call_pyapi("PyIter_Next")
        asm.cbz(0, ".lei_eof")
        asm.mov(1, 0)
        asm.mov(0, 19)
        self._call_pyapi("PyList_Append")
        asm.b(".lei_lp")
        asm.label(".lei_eof")
        self._call_pyapi("PyErr_Occurred")
        asm.cbnz(0, ".lei_err_dec")
        asm.mov(0, 20)
        asm.bl("_pyfasm_xdecref")
        asm.movz(0, 0)
        asm.b(".lei_ret")
        asm.label(".lei_err_dec")
        asm.mov(0, 20)
        asm.bl("_pyfasm_xdecref")
        asm.label(".lei_err")
        asm.movz(0, 1)
        asm.label(".lei_ret")
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_make_func_obj(x0=fdesc, x1=env_3tuple_or_null) -> PyCFunction via PyMethodDef in fdesc
        asm.label("_pyfasm_make_func_obj")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.movz(2, 0)
        self._call_pyapi("PyCFunction_NewEx")
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_import_from(x0=mod, x1=attr_cstr) -> attr or sys.modules[f"{mod.__name__}.{attr}"]
        asm.label("_pyfasm_import_from")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, 22, _SP, -16)
        asm.stp_pre(23, 24, _SP, -16)
        asm.sub_imm(_SP, _SP, 32)
        asm.mov(19, 0)
        asm.mov(20, 1)
        self._call_pyapi("PyObject_GetAttrString")
        asm.cbnz(0, ".aif_ret")
        asm.str(_XZR, _SP, 0)
        asm.str(_XZR, _SP, 8)
        asm.str(_XZR, _SP, 16)
        asm.add_imm(0, _SP, 0)
        asm.add_imm(1, _SP, 8)
        asm.add_imm(2, _SP, 16)
        self._call_pyapi("PyErr_Fetch")
        asm.ldr(0, _SP, 0)
        asm.cbz(0, ".aif_rest")
        self._load_pyapi_addr(1, "PyExc_AttributeError")
        asm.ldr(1, 1, 0)
        self._call_pyapi("PyErr_GivenExceptionMatches")
        asm.cbz32(0, ".aif_rest")
        asm.mov(0, 19)
        asm.adrp_add(1, asm.cstr("__name__"))
        self._call_pyapi("PyObject_GetAttrString")
        asm.cbz(0, ".aif_clr")
        asm.mov(21, 0)
        asm.adrp_add(0, asm.cstr("."))
        self._call_pyapi("PyUnicode_FromString")
        asm.cbz(0, ".aif_d21")
        asm.mov(22, 0)
        asm.mov(0, 21)
        asm.mov(1, 22)
        self._call_pyapi("PyUnicode_Concat")
        asm.mov(23, 0)
        asm.mov(0, 22); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 21); asm.bl("_pyfasm_xdecref")
        asm.cbz(23, ".aif_clr")
        asm.mov(0, 20)
        self._call_pyapi("PyUnicode_FromString")
        asm.cbz(0, ".aif_d23")
        asm.mov(22, 0)
        asm.mov(0, 23)
        asm.mov(1, 22)
        self._call_pyapi("PyUnicode_Concat")
        asm.mov(21, 0)
        asm.mov(0, 22); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 23); asm.bl("_pyfasm_xdecref")
        asm.cbz(21, ".aif_clr")
        asm.adrp_add(0, asm.cstr("modules"))
        self._call_pyapi("PySys_GetObject")
        asm.cbz(0, ".aif_d21")
        asm.mov(1, 21)
        self._call_pyapi("PyObject_GetItem")
        asm.mov(22, 0)
        asm.mov(0, 21); asm.bl("_pyfasm_xdecref")
        asm.cbz(22, ".aif_clr")
        for off in (0, 8, 16):
            asm.ldr(0, _SP, off); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 22)
        asm.b(".aif_ret")
        asm.label(".aif_d23")
        asm.mov(0, 23); asm.bl("_pyfasm_xdecref"); asm.b(".aif_clr")
        asm.label(".aif_d21")
        asm.mov(0, 21); asm.bl("_pyfasm_xdecref")
        asm.label(".aif_clr")
        self._call_pyapi("PyErr_Clear")
        for off in (0, 8, 16):
            asm.ldr(0, _SP, off); asm.bl("_pyfasm_xdecref")
        self._load_pyapi_addr(0, "PyExc_ImportError")
        asm.ldr(0, 0, 0)
        asm.mov(1, 20)
        self._call_pyapi("PyErr_SetString")
        asm.movz(0, 0)
        asm.b(".aif_ret")
        asm.label(".aif_rest")
        asm.ldr(0, _SP, 0); asm.ldr(1, _SP, 8); asm.ldr(2, _SP, 16)
        self._call_pyapi("PyErr_Restore")
        asm.movz(0, 0)
        asm.label(".aif_ret")
        asm.add_imm(_SP, _SP, 32)
        asm.ldp_post(23, 24, _SP, 16)
        asm.ldp_post(21, 22, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        self._emit_helper_generators()
        self._emit_helper_build_class()
        self._emit_helper_bind_call()
        self._emit_helper_init_consts()

        # _pyfasm_cstr_eq(x0=s1, x1=s2) -> x0 (1 equal, 0 not equal)
        asm.label("_pyfasm_cstr_eq")
        asm.movz(2, 0)
        asm.label(".ceq_lp")
        asm.add_reg(3, 0, 2)
        asm.ldrb(4, 3, 0)
        asm.add_reg(3, 1, 2)
        asm.ldrb(5, 3, 0)
        asm.cmp_reg(4, 5)
        asm.b_cond("ne", ".ceq_no")
        asm.cbz32(4, ".ceq_yes")
        asm.add_imm(2, 2, 1)
        asm.b(".ceq_lp")
        asm.label(".ceq_yes")
        asm.movz(0, 1)
        asm.ret()
        asm.label(".ceq_no")
        asm.movz(0, 0)
        asm.ret()

        # _pyfasm_lookup_mod_entry(x0=mod_name_cstr) -> x0 (entry ptr or 0)
        asm.label("_pyfasm_lookup_mod_entry")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.mov(20, 0)
        asm.adrp_add(19, "_pyfasm_mod_entries")
        asm.label(".lme_lp")
        asm.ldr(0, 19, 0)
        asm.cbz(0, ".lme_nf")
        asm.mov(1, 20)
        asm.bl("_pyfasm_cstr_eq")
        asm.cbnz(0, ".lme_ok")
        asm.add_imm(19, 19, 32)
        asm.b(".lme_lp")
        asm.label(".lme_ok")
        asm.mov(0, 19)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()
        asm.label(".lme_nf")
        asm.movz(0, 0)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_mp_find_spec(x0=self, x1=args) -> ModuleSpec or None
        asm.label("_pyfasm_mp_find_spec")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, 22, _SP, -16)
        asm.stp_pre(23, 24, _SP, -16)
        asm.sub_imm(_SP, _SP, 16)
        asm.mov(0, 1)
        asm.movz(1, 0)
        self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".mpf_none")
        asm.mov(19, 0)  # fullname pyobj
        self._call_pyapi("PyUnicode_AsUTF8")
        asm.cbz(0, ".mpf_none")
        asm.bl("_pyfasm_lookup_mod_entry")
        asm.cbz(0, ".mpf_none")
        asm.mov(20, 0)  # entry ptr
        asm.adrp_add(0, asm.cstr("importlib.machinery"))
        self._call_pyapi("PyImport_ImportModule")
        asm.cbz(0, ".mpf_err")
        asm.mov(21, 0)  # mod
        asm.adrp_add(1, asm.cstr("ModuleSpec"))
        self._call_pyapi("PyObject_GetAttrString")
        asm.mov(22, 0)  # ModuleSpec cls
        asm.mov(0, 21)
        asm.bl("_pyfasm_xdecref")
        asm.cbz(22, ".mpf_err")
        asm.movz(0, 2)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".mpf_d22")
        asm.mov(21, 0)  # args tuple (fullname, loader)
        asm.mov(0, 19)
        asm.bl("_pyfasm_xincref")
        asm.mov(0, 21)
        asm.movz(1, 0)
        asm.mov(2, 19)
        self._call_pyapi("PyTuple_SetItem")
        asm.adrp_ldr(23, "_pyfasm_mp_finder_obj")
        asm.mov(0, 23)
        asm.bl("_pyfasm_xincref")
        asm.mov(0, 21)
        asm.movz(1, 1)
        asm.mov(2, 23)
        self._call_pyapi("PyTuple_SetItem")
        self._call_pyapi("PyDict_New")
        asm.cbz(0, ".mpf_d21")
        asm.mov(23, 0)  # kwargs
        asm.ldr(0, 20, 24)  # is_pkg
        self._call_pyapi("PyBool_FromLong")
        asm.cbz(0, ".mpf_d23")
        asm.mov(24, 0)
        asm.mov(0, 23)
        asm.adrp_add(1, asm.cstr("is_package"))
        asm.mov(2, 24)
        self._call_pyapi("PyDict_SetItemString")
        asm.mov(0, 24)
        asm.bl("_pyfasm_xdecref")
        asm.mov(0, 22)
        asm.mov(1, 21)
        asm.mov(2, 23)
        self._call_pyapi("PyObject_Call")
        asm.mov(24, 0)
        asm.mov(0, 23)
        asm.bl("_pyfasm_xdecref")
        asm.mov(0, 21)
        asm.bl("_pyfasm_xdecref")
        asm.mov(0, 22)
        asm.bl("_pyfasm_xdecref")
        asm.mov(0, 24)
        asm.b(".mpf_ret")
        asm.label(".mpf_d23")
        asm.mov(0, 23)
        asm.bl("_pyfasm_xdecref")
        asm.label(".mpf_d21")
        asm.mov(0, 21)
        asm.bl("_pyfasm_xdecref")
        asm.label(".mpf_d22")
        asm.mov(0, 22)
        asm.bl("_pyfasm_xdecref")
        asm.label(".mpf_err")
        asm.movz(0, 0)
        asm.b(".mpf_ret")
        asm.label(".mpf_none")
        self._load_pyapi_addr(0, "_Py_NoneStruct")
        asm.bl("_pyfasm_xincref")
        asm.label(".mpf_ret")
        asm.add_imm(_SP, _SP, 16)
        asm.ldp_post(23, 24, _SP, 16)
        asm.ldp_post(21, 22, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_mp_create_module(x0=self, x1=args) -> None
        asm.label("_pyfasm_mp_create_module")
        asm.stp_pre(_FP, _LR, _SP, -16)
        self._load_pyapi_addr(0, "_Py_NoneStruct")
        asm.bl("_pyfasm_xincref")
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_mp_exec_module(x0=self, x1=args) -> None or NULL on error
        asm.label("_pyfasm_mp_exec_module")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, _XZR, _SP, -16)
        asm.mov(0, 1)
        asm.movz(1, 0)
        self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".mpe_err")
        asm.mov(19, 0)  # module obj
        self._call_pyapi("PyModule_GetName")
        asm.cbz(0, ".mpe_err")
        asm.bl("_pyfasm_lookup_mod_entry")
        asm.cbz(0, ".mpe_ok")
        asm.mov(20, 0)  # entry
        asm.ldr(_SCR0, 20, 16)  # slot ptr
        asm.ldr(0, _SCR0, 0)
        asm.bl("_pyfasm_xdecref")
        asm.mov(0, 19)
        asm.bl("_pyfasm_xincref")
        asm.ldr(_SCR0, 20, 16)
        asm.str(19, _SCR0, 0)
        asm.mov(0, 19)
        self._call_pyapi("PyModule_GetDict")
        asm.cbz(0, ".mpe_err")
        asm.mov(21, 0)  # mod.__dict__
        self._call_pyapi("PyEval_GetBuiltins")
        asm.cbz(0, ".mpe_run")
        asm.mov(2, 0)
        asm.mov(0, 21)
        asm.adrp_add(1, asm.cstr("__builtins__"))
        self._call_pyapi("PyDict_SetItemString")
        asm.label(".mpe_run")
        asm.mov(0, 19)
        asm.adrp_add(1, asm.cstr("__compiled__"))
        asm.movz(2, 1)
        # set __compiled__ = True cleanly
        asm.stp_pre(0, 1, _SP, -16)
        asm.movz(0, 1)
        self._call_pyapi("PyBool_FromLong")
        asm.mov(2, 0)
        asm.ldp_post(0, 1, _SP, 16)
        asm.cbz(2, ".mpe_call")
        asm.stp_pre(2, _XZR, _SP, -16)
        self._call_pyapi("PyObject_SetAttrString")
        asm.ldp_post(0, _XZR, _SP, 16)
        asm.bl("_pyfasm_xdecref")
        asm.label(".mpe_call")
        asm.ldr(_IP0, 20, 8)
        asm.blr(_IP0)
        asm.cbnz(1, ".mpe_err")
        asm.label(".mpe_ok")
        self._load_pyapi_addr(0, "_Py_NoneStruct")
        asm.bl("_pyfasm_xincref")
        asm.ldp_post(21, _XZR, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()
        asm.label(".mpe_err")
        asm.movz(0, 0)
        asm.ldp_post(21, _XZR, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_install_metapath() -> x0 (0 ok, 1 err)
        asm.label("_pyfasm_install_metapath")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, _XZR, _SP, -16)
        asm.adrp_add(0, asm.cstr("types"))
        self._call_pyapi("PyImport_ImportModule")
        asm.cbz(0, ".imp_err")
        asm.mov(19, 0)
        asm.adrp_add(1, asm.cstr("SimpleNamespace"))
        self._call_pyapi("PyObject_GetAttrString")
        asm.mov(20, 0)  # SimpleNamespace cls
        asm.mov(0, 19)
        asm.bl("_pyfasm_xdecref")
        asm.cbz(20, ".imp_err")
        self._call_pyapi("PyDict_New")
        asm.cbz(0, ".imp_d20")
        asm.mov(19, 0)  # kwargs dict
        for mdef_lbl, attr_nm in (
            ("_pymdef_mp_find_spec", "find_spec"),
            ("_pymdef_mp_create_module", "create_module"),
            ("_pymdef_mp_exec_module", "exec_module"),
        ):
            asm.adrp_add(0, mdef_lbl)
            asm.movz(1, 0)
            asm.movz(2, 0)
            self._call_pyapi("PyCFunction_NewEx")
            asm.cbz(0, ".imp_d19")
            asm.mov(21, 0)
            asm.mov(0, 19)
            asm.adrp_add(1, asm.cstr(attr_nm))
            asm.mov(2, 21)
            self._call_pyapi("PyDict_SetItemString")
            asm.mov(0, 21)
            asm.bl("_pyfasm_xdecref")
        asm.movz(0, 0)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".imp_d19")
        asm.mov(21, 0)  # ()
        asm.mov(0, 20)
        asm.mov(1, 21)
        asm.mov(2, 19)
        self._call_pyapi("PyObject_Call")
        asm.mov(1, 0)
        asm.stp_pre(1, _XZR, _SP, -16)
        asm.mov(0, 21); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 19); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 20); asm.bl("_pyfasm_xdecref")
        asm.ldp_post(19, _XZR, _SP, 16)
        asm.cbz(19, ".imp_err")
        asm.adrp_add(_IP0, "_pyfasm_mp_finder_obj")
        asm.str(19, _IP0, 0)
        asm.adrp_add(0, asm.cstr("meta_path"))
        self._call_pyapi("PySys_GetObject")
        asm.cbz(0, ".imp_ok")
        asm.movz(1, 0)
        asm.mov(2, 19)
        self._call_pyapi("PyList_Insert")
        asm.label(".imp_ok")
        asm.movz(0, 0)
        asm.ldp_post(21, _XZR, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()
        asm.label(".imp_d19")
        asm.mov(0, 19); asm.bl("_pyfasm_xdecref")
        asm.label(".imp_d20")
        asm.mov(0, 20); asm.bl("_pyfasm_xdecref")
        asm.label(".imp_err")
        asm.movz(0, 1)
        asm.ldp_post(21, _XZR, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

    def _emit_helper_generators(self) -> None:
        """Emit generator/coroutine Python types and `_pyfasm_make_gen_obj` runtime."""
        asm = self._asm

        # .ig_add_mdef(x0=ns_dict, x1=attr_cstr, x2=mdef_ptr) -> x0 (0 ok, 1 err)
        asm.label(".ig_add_mdef")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, 22, _SP, -16)
        asm.mov(19, 0)
        asm.mov(20, 1)
        asm.mov(0, 2)
        asm.movz(1, 0)
        asm.movz(2, 0)
        self._call_pyapi("PyCFunction_NewEx")
        asm.cbz(0, ".igam_err")
        asm.mov(21, 0)
        self._call_pyapi("PyInstanceMethod_New")
        asm.mov(22, 0)
        asm.mov(0, 21)
        asm.bl("_pyfasm_xdecref")
        asm.cbz(22, ".igam_err")
        asm.mov(0, 19)
        asm.mov(1, 20)
        asm.mov(2, 22)
        self._call_pyapi("PyDict_SetItemString")
        asm.mov32(20, 0)
        asm.mov(0, 22)
        asm.bl("_pyfasm_xdecref")
        asm.cmp32_imm(20, 0)
        asm.b_cond("lt", ".igam_err")
        asm.movz(0, 0)
        asm.b(".igam_ret")
        asm.label(".igam_err")
        asm.movz(0, 1)
        asm.label(".igam_ret")
        asm.ldp_post(21, 22, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # .ig_make_type(x0=name_cstr, x1=include_await) -> type obj or 0
        asm.label(".ig_make_type")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, 22, _SP, -16)
        asm.stp_pre(23, 24, _SP, -16)
        asm.stp_pre(25, 26, _SP, -16)
        asm.mov(19, 0)  # name_cstr
        asm.mov(20, 1)  # include_await
        asm.movz(21, 0)
        asm.movz(22, 0)
        asm.movz(23, 0)
        asm.movz(25, 0)
        asm.movz(26, 0)
        self._call_pyapi("PyDict_New")
        asm.cbz(0, ".igmt_clean")
        asm.mov(21, 0)  # ns
        for attr_nm, mdef_lbl in (
            ("__iter__", "_pymdef_gen_iter"),
            ("__next__", "_pymdef_gen_next"),
            ("send", "_pymdef_gen_send"),
            ("throw", "_pymdef_gen_throw"),
            ("close", "_pymdef_gen_close"),
        ):
            asm.mov(0, 21)
            asm.adrp_add(1, asm.cstr(attr_nm))
            asm.adrp_add(2, mdef_lbl)
            asm.bl(".ig_add_mdef")
            asm.cbnz(0, ".igmt_clean")
        asm.cbz(20, ".igmt_no_await")
        asm.mov(0, 21)
        asm.adrp_add(1, asm.cstr("__await__"))
        asm.adrp_add(2, "_pymdef_gen_await")
        asm.bl(".ig_add_mdef")
        asm.cbnz(0, ".igmt_clean")
        asm.label(".igmt_no_await")
        asm.movz(0, 0)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".igmt_clean")
        asm.mov(22, 0)  # bases ()
        asm.mov(0, 19)
        self._call_pyapi("PyUnicode_FromString")
        asm.cbz(0, ".igmt_clean")
        asm.mov(23, 0)  # name_pystr
        self._call_pyapi("PyEval_GetBuiltins")
        asm.cbz(0, ".igmt_clean")
        asm.adrp_add(1, asm.cstr("type"))
        self._call_pyapi("PyDict_GetItemString")
        asm.cbz(0, ".igmt_clean")
        asm.mov(24, 0)  # type_cls (borrowed)
        asm.mov_imm64(0, 3)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".igmt_clean")
        asm.mov(25, 0)  # args3
        for idx, reg in ((0, 23), (1, 22), (2, 21)):
            asm.mov(0, reg)
            asm.bl("_pyfasm_xincref")
            asm.mov(2, 0)
            asm.mov(0, 25)
            asm.mov_imm64(1, idx)
            self._call_pyapi("PyTuple_SetItem")
            asm.cmp32_imm(0, 0)
            asm.b_cond("lt", ".igmt_clean")
        asm.mov(0, 24)
        asm.mov(1, 25)
        asm.movz(2, 0)
        self._call_pyapi("PyObject_Call")
        asm.mov(26, 0)
        asm.label(".igmt_clean")
        asm.mov(0, 25); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 23); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 22); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 21); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 26)
        asm.ldp_post(25, 26, _SP, 16)
        asm.ldp_post(23, 24, _SP, 16)
        asm.ldp_post(21, 22, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_init_gen_types() -> x0 (0 ok, 1 err)
        asm.label("_pyfasm_init_gen_types")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.sub_imm(_SP, _SP, 16)
        asm.adrp_add(0, asm.cstr("generator"))
        asm.movz(1, 0)
        asm.bl(".ig_make_type")
        asm.cbz(0, ".igt_err")
        asm.adrp_add(_IP0, "_pyfasm_gen_type_obj")
        asm.str(0, _IP0, 0)
        asm.adrp_add(0, asm.cstr("coroutine"))
        asm.movz(1, 1)
        asm.bl(".ig_make_type")
        asm.cbz(0, ".igt_err")
        asm.mov(19, 0)
        asm.adrp_add(_IP0, "_pyfasm_coro_type_obj")
        asm.str(19, _IP0, 0)
        # Register coroutine type with collections.abc.Coroutine if available
        asm.adrp_add(0, asm.cstr("collections.abc"))
        self._call_pyapi("PyImport_ImportModule")
        asm.cbz(0, ".igt_clr")
        asm.mov(20, 0)
        asm.adrp_add(1, asm.cstr("Coroutine"))
        self._call_pyapi("PyObject_GetAttrString")
        asm.str(0, _SP, 0)
        asm.mov(0, 20)
        asm.bl("_pyfasm_xdecref")
        asm.ldr(20, _SP, 0)
        asm.cbz(20, ".igt_clr")
        asm.mov(0, 20)
        asm.adrp_add(1, asm.cstr("register"))
        self._call_pyapi("PyObject_GetAttrString")
        asm.str(0, _SP, 0)
        asm.mov(0, 20)
        asm.bl("_pyfasm_xdecref")
        asm.ldr(20, _SP, 0)
        asm.cbz(20, ".igt_clr")
        asm.str(19, _SP, 0)
        asm.mov(0, 20)
        asm.mov_sp(1, _SP)
        asm.movz(2, 1)
        asm.bl("_pyfasm_call_pos")
        asm.str(0, _SP, 0)
        asm.mov(0, 20)
        asm.bl("_pyfasm_xdecref")
        asm.ldr(0, _SP, 0)
        asm.cbz(0, ".igt_clr")
        asm.bl("_pyfasm_xdecref")
        asm.b(".igt_ok")
        asm.label(".igt_clr")
        self._call_pyapi("PyErr_Clear")
        asm.label(".igt_ok")
        asm.movz(0, 0)
        asm.b(".igt_ret")
        asm.label(".igt_err")
        asm.movz(0, 1)
        asm.label(".igt_ret")
        asm.add_imm(_SP, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_gen_invoke_step(x0=self_gen, x1=send_val, x2=thr_triple) -> new ref or 0
        asm.label("_pyfasm_gen_invoke_step")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, 22, _SP, -16)
        asm.stp_pre(23, 24, _SP, -16)
        asm.mov(19, 0)
        asm.mov(20, 1)
        asm.mov(21, 2)
        asm.movz(22, 0)
        asm.movz(23, 0)
        asm.movz(24, 0)
        asm.mov(0, 19)
        asm.adrp_add(1, asm.cstr("__pyfasm_step__"))
        self._call_pyapi("PyObject_GetAttrString")
        asm.cbz(0, ".bg_inv_clean")
        asm.mov(22, 0)
        asm.mov(0, 19)
        asm.adrp_add(1, asm.cstr("__pyfasm_state__"))
        self._call_pyapi("PyObject_GetAttrString")
        asm.cbz(0, ".bg_inv_clean")
        asm.mov(23, 0)
        asm.adrp_add(1, asm.cstr("__send__"))
        asm.mov(2, 20)
        self._call_pyapi("PyDict_SetItemString")
        asm.cmp32_imm(0, 0)
        asm.b_cond("lt", ".bg_inv_clean")
        asm.mov(0, 23)
        asm.adrp_add(1, asm.cstr("__throw__"))
        asm.mov(2, 21)
        self._call_pyapi("PyDict_SetItemString")
        asm.cmp32_imm(0, 0)
        asm.b_cond("lt", ".bg_inv_clean")
        asm.mov(0, 22)
        asm.movz(1, 0)
        asm.movz(2, 0)
        asm.bl("_pyfasm_call_pos")
        asm.mov(24, 0)
        asm.label(".bg_inv_clean")
        asm.mov(0, 23); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 22); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 24)
        asm.ldp_post(23, 24, _SP, 16)
        asm.ldp_post(21, 22, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_gen_iter(x0=unused, x1=args, x2=kwargs) -> self
        asm.label("_pyfasm_gen_iter")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.mov(0, 1)
        asm.movz(1, 0)
        self._call_pyapi("PyTuple_GetItem")
        asm.bl("_pyfasm_xincref")
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_gen_next(x0=unused, x1=args, x2=kwargs) -> next value
        asm.label("_pyfasm_gen_next")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.mov(0, 1)
        asm.movz(1, 0)
        self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bg_next_err")
        self._load_pyapi_addr(1, "_Py_NoneStruct")
        asm.mov(2, 1)
        asm.bl("_pyfasm_gen_invoke_step")
        asm.label(".bg_next_err")
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_gen_send(x0=unused, x1=args, x2=kwargs) -> yielded value
        asm.label("_pyfasm_gen_send")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.mov(19, 1)
        asm.mov(0, 19)
        self._call_pyapi("PyTuple_Size")
        asm.cmp_imm(0, 2)
        asm.b_cond("lt", ".bg_send_bad")
        asm.mov(0, 19)
        asm.movz(1, 0)
        self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bg_send_err")
        asm.mov(20, 0)
        asm.mov(0, 19)
        asm.movz(1, 1)
        self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bg_send_err")
        asm.mov(1, 0)
        asm.mov(0, 20)
        self._load_pyapi_addr(2, "_Py_NoneStruct")
        asm.bl("_pyfasm_gen_invoke_step")
        asm.b(".bg_send_ret")
        asm.label(".bg_send_bad")
        self._load_pyapi_addr(0, "PyExc_TypeError")
        asm.ldr(0, 0, 0)
        asm.adrp_add(1, asm.cstr("send() takes exactly one argument"))
        self._call_pyapi("PyErr_SetString")
        asm.label(".bg_send_err")
        asm.movz(0, 0)
        asm.label(".bg_send_ret")
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_gen_throw(x0=unused, x1=args=(self, typ[, val[, tb]]), x2=kwargs)
        asm.label("_pyfasm_gen_throw")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, 22, _SP, -16)
        asm.stp_pre(23, 24, _SP, -16)
        asm.mov(19, 1)
        asm.mov(0, 19)
        self._call_pyapi("PyTuple_Size")
        asm.cmp_imm(0, 2)
        asm.b_cond("lt", ".bg_thr_bad")
        asm.mov(24, 0)  # sz
        asm.mov(0, 19); asm.movz(1, 0); self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bg_thr_err")
        asm.mov(20, 0)  # self
        asm.mov(0, 19); asm.movz(1, 1); self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bg_thr_err")
        asm.mov(21, 0)  # typ
        asm.cmp_imm(24, 3)
        asm.b_cond("lt", ".bg_thr_vnone")
        asm.mov(0, 19); asm.mov_imm64(1, 2); self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bg_thr_err")
        asm.mov(22, 0)  # val
        asm.b(".bg_thr_chktb")
        asm.label(".bg_thr_vnone")
        self._load_pyapi_addr(22, "_Py_NoneStruct")
        asm.label(".bg_thr_chktb")
        asm.cmp_imm(24, 4)
        asm.b_cond("lt", ".bg_thr_tbnone")
        asm.mov(0, 19); asm.mov_imm64(1, 3); self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bg_thr_err")
        asm.mov(19, 0)  # tb
        asm.b(".bg_thr_mk3")
        asm.label(".bg_thr_tbnone")
        self._load_pyapi_addr(19, "_Py_NoneStruct")
        asm.label(".bg_thr_mk3")
        asm.mov_imm64(0, 3)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".bg_thr_err")
        asm.mov(23, 0)  # triple
        for idx, reg in ((0, 21), (1, 22), (2, 19)):
            asm.mov(0, reg); asm.bl("_pyfasm_xincref"); asm.mov(2, 0)
            asm.mov(0, 23); asm.mov_imm64(1, idx); self._call_pyapi("PyTuple_SetItem")
        asm.mov(0, 20)
        self._load_pyapi_addr(1, "_Py_NoneStruct")
        asm.mov(2, 23)
        asm.bl("_pyfasm_gen_invoke_step")
        asm.mov(24, 0)
        asm.mov(0, 23); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 24)
        asm.b(".bg_thr_ret")
        asm.label(".bg_thr_bad")
        self._load_pyapi_addr(0, "PyExc_TypeError")
        asm.ldr(0, 0, 0)
        asm.adrp_add(1, asm.cstr("throw() takes at least 1 argument"))
        self._call_pyapi("PyErr_SetString")
        asm.label(".bg_thr_err")
        asm.movz(0, 0)
        asm.label(".bg_thr_ret")
        asm.ldp_post(23, 24, _SP, 16)
        asm.ldp_post(21, 22, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_gen_close(x0=unused, x1=args=(self,), x2=kwargs) -> None or NULL
        asm.label("_pyfasm_gen_close")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, 22, _SP, -16)
        asm.stp_pre(23, 24, _SP, -16)
        asm.mov(0, 1)
        asm.movz(1, 0)
        self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bg_cl_err")
        asm.mov(19, 0)  # self_gen
        asm.adrp_add(1, asm.cstr("__pyfasm_state__"))
        self._call_pyapi("PyObject_GetAttrString")
        asm.cbz(0, ".bg_cl_err")
        asm.mov(20, 0)  # state
        asm.adrp_add(1, asm.cstr("__pc__"))
        self._call_pyapi("PyDict_GetItemString")
        asm.cbz(0, ".bg_cl_go")
        self._call_pyapi("PyLong_AsLongLong")
        asm.mov(21, 0)
        self._call_pyapi("PyErr_Occurred")
        asm.cbz(0, ".bg_cl_chkpc")
        self._call_pyapi("PyErr_Clear")
        asm.b(".bg_cl_go")
        asm.label(".bg_cl_chkpc")
        asm.cmp_imm(21, 0)
        asm.b_cond("lt", ".bg_cl_ret_none")
        asm.label(".bg_cl_go")
        self._call_pyapi("PyEval_GetBuiltins")
        asm.cbz(0, ".bg_cl_err_s")
        asm.adrp_add(1, asm.cstr("GeneratorExit"))
        self._call_pyapi("PyDict_GetItemString")
        asm.cbz(0, ".bg_cl_err_s")
        asm.mov(21, 0)  # ge_cls (borrowed)
        asm.movz(0, 0)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".bg_cl_err_s")
        asm.mov(22, 0)
        asm.mov(0, 21)
        asm.mov(1, 22)
        asm.movz(2, 0)
        self._call_pyapi("PyObject_Call")
        asm.mov(24, 0)
        asm.mov(0, 22)
        asm.bl("_pyfasm_xdecref")
        asm.cbz(24, ".bg_cl_err_s")
        asm.mov(22, 24)  # ge_inst
        asm.mov_imm64(0, 3)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".bg_cl_d22")
        asm.mov(23, 0)  # triple
        asm.mov(0, 21); asm.bl("_pyfasm_xincref"); asm.mov(2, 0)
        asm.mov(0, 23); asm.movz(1, 0); self._call_pyapi("PyTuple_SetItem")
        asm.mov(0, 23); asm.movz(1, 1); asm.mov(2, 22); self._call_pyapi("PyTuple_SetItem")  # steals ge_inst
        self._load_pyapi_addr(0, "_Py_NoneStruct"); asm.bl("_pyfasm_xincref"); asm.mov(2, 0)
        asm.mov(0, 23); asm.mov_imm64(1, 2); self._call_pyapi("PyTuple_SetItem")
        asm.mov(0, 19)
        self._load_pyapi_addr(1, "_Py_NoneStruct")
        asm.mov(2, 23)
        asm.bl("_pyfasm_gen_invoke_step")
        asm.mov(24, 0)
        asm.mov(0, 23); asm.bl("_pyfasm_xdecref")
        asm.cbz(24, ".bg_cl_chk_exc")
        asm.mov(0, 24); asm.bl("_pyfasm_xdecref")
        asm.mov_imm64(0, -1)
        self._call_pyapi("PyLong_FromLongLong")
        asm.cbz(0, ".bg_cl_ign_err")
        asm.mov(22, 0)
        asm.mov(0, 20); asm.adrp_add(1, asm.cstr("__pc__")); asm.mov(2, 22)
        self._call_pyapi("PyDict_SetItemString")
        asm.mov(0, 22); asm.bl("_pyfasm_xdecref")
        asm.label(".bg_cl_ign_err")
        self._load_pyapi_addr(0, "PyExc_RuntimeError")
        asm.ldr(0, 0, 0)
        asm.adrp_add(1, asm.cstr("generator ignored GeneratorExit"))
        self._call_pyapi("PyErr_SetString")
        asm.b(".bg_cl_err_s")
        asm.label(".bg_cl_chk_exc")
        self._call_pyapi("PyErr_Occurred")
        asm.cbz(0, ".bg_cl_mark_closed")
        asm.mov(22, 0)
        self._load_pyapi_addr(1, "PyExc_StopIteration")
        asm.ldr(1, 1, 0)
        self._call_pyapi("PyErr_GivenExceptionMatches")
        asm.cbnz32(0, ".bg_cl_clr_done")
        asm.mov(0, 22)
        asm.mov(1, 21)
        self._call_pyapi("PyErr_GivenExceptionMatches")
        asm.cbz32(0, ".bg_cl_err_s")
        asm.label(".bg_cl_clr_done")
        self._call_pyapi("PyErr_Clear")
        asm.label(".bg_cl_mark_closed")
        asm.mov_imm64(0, -1)
        self._call_pyapi("PyLong_FromLongLong")
        asm.cbz(0, ".bg_cl_ret_none")
        asm.mov(22, 0)
        asm.mov(0, 20); asm.adrp_add(1, asm.cstr("__pc__")); asm.mov(2, 22)
        self._call_pyapi("PyDict_SetItemString")
        asm.mov(0, 22); asm.bl("_pyfasm_xdecref")
        asm.label(".bg_cl_ret_none")
        asm.mov(0, 20); asm.bl("_pyfasm_xdecref")
        self._load_pyapi_addr(0, "_Py_NoneStruct")
        asm.bl("_pyfasm_xincref")
        asm.b(".bg_cl_ret")
        asm.label(".bg_cl_d22")
        asm.mov(0, 22); asm.bl("_pyfasm_xdecref")
        asm.label(".bg_cl_err_s")
        asm.mov(0, 20); asm.bl("_pyfasm_xdecref")
        asm.label(".bg_cl_err")
        asm.movz(0, 0)
        asm.label(".bg_cl_ret")
        asm.ldp_post(23, 24, _SP, 16)
        asm.ldp_post(21, 22, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # _pyfasm_make_gen_obj(x0=is_coro, x1=step_func, x2=state_dict) -> generator/coroutine obj
        asm.label("_pyfasm_make_gen_obj")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, 22, _SP, -16)
        asm.mov(19, 1)  # step_func
        asm.mov(20, 2)  # state_dict
        asm.cbnz(0, ".mgo_coro")
        asm.adrp_ldr(21, "_pyfasm_gen_type_obj")
        asm.cbnz(21, ".mgo_have_cls")
        asm.bl("_pyfasm_init_gen_types")
        asm.cbnz(0, ".mgo_err")
        asm.adrp_ldr(21, "_pyfasm_gen_type_obj")
        asm.b(".mgo_have_cls")
        asm.label(".mgo_coro")
        asm.adrp_ldr(21, "_pyfasm_coro_type_obj")
        asm.cbnz(21, ".mgo_have_cls")
        asm.bl("_pyfasm_init_gen_types")
        asm.cbnz(0, ".mgo_err")
        asm.adrp_ldr(21, "_pyfasm_coro_type_obj")
        asm.label(".mgo_have_cls")
        asm.cbz(21, ".mgo_err")
        asm.movz(0, 0)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".mgo_err")
        asm.mov(22, 0)  # ()
        asm.mov(0, 21)
        asm.mov(1, 22)
        asm.movz(2, 0)
        self._call_pyapi("PyObject_Call")
        asm.mov(21, 0)  # gen instance
        asm.mov(0, 22); asm.bl("_pyfasm_xdecref")
        asm.cbz(21, ".mgo_err")
        asm.mov(0, 21); asm.adrp_add(1, asm.cstr("__pyfasm_step__")); asm.mov(2, 19)
        self._call_pyapi("PyObject_SetAttrString")
        asm.cmp32_imm(0, 0)
        asm.b_cond("lt", ".mgo_d21")
        asm.mov(0, 21); asm.adrp_add(1, asm.cstr("__pyfasm_state__")); asm.mov(2, 20)
        self._call_pyapi("PyObject_SetAttrString")
        asm.cmp32_imm(0, 0)
        asm.b_cond("lt", ".mgo_d21")
        asm.mov(0, 21)
        asm.b(".mgo_ret")
        asm.label(".mgo_d21")
        asm.mov(0, 21); asm.bl("_pyfasm_xdecref")
        asm.label(".mgo_err")
        asm.movz(0, 0)
        asm.label(".mgo_ret")
        asm.ldp_post(21, 22, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

    def _emit_helper_build_class(self) -> None:
        """Emit `_pyfasm_build_class(x0=body_func, x1=name, x2=bases_or_null, x3=kwargs_or_null, x4=mod_obj_or_null)`."""
        asm = self._asm
        asm.label("_pyfasm_build_class")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, 22, _SP, -16)
        asm.stp_pre(23, 24, _SP, -16)
        asm.stp_pre(25, 26, _SP, -16)
        # [sp+0]=owned_bases, [sp+8]=orig_bases, [sp+16]=res_cls, [sp+24..40]=call_scratch
        asm.sub_imm(_SP, _SP, 48)
        asm.mov(19, 0)  # body_func
        asm.mov(20, 1)  # name_pystr
        asm.mov(21, 2)  # bases_or_null
        asm.mov(22, 3)  # kwargs_or_null
        asm.mov(23, 4)  # mod_obj_or_null
        asm.movz(24, 0)  # metaclass
        asm.movz(25, 0)  # ns_dict
        asm.movz(26, 0)  # __classcell__
        asm.str(_XZR, _SP, 0)
        asm.str(_XZR, _SP, 8)
        asm.str(_XZR, _SP, 16)

        asm.cbnz(21, ".bcls_have_in_bases")
        asm.movz(0, 0)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".bcls_clean")
        asm.mov(21, 0)
        asm.str(21, _SP, 0)
        asm.b(".bcls_pick_meta")

        asm.label(".bcls_have_in_bases")
        asm.str(21, _SP, 8)
        asm.mov(0, 21)
        self._call_pyapi("PyTuple_Size")
        asm.cmp_imm(0, 0)
        asm.b_cond("le", ".bcls_pick_meta")
        # Resolve PEP 560 generic/proxy bases via types.resolve_bases(bases)
        asm.adrp_add(0, asm.cstr("types"))
        self._call_pyapi("PyImport_ImportModule")
        asm.cbz(0, ".bcls_rb_skip")
        asm.str(0, _SP, 24)
        asm.adrp_add(1, asm.cstr("resolve_bases"))
        self._call_pyapi("PyObject_GetAttrString")
        asm.str(0, _SP, 32)
        asm.ldr(0, _SP, 24); asm.bl("_pyfasm_xdecref")
        asm.ldr(0, _SP, 32)
        asm.cbz(0, ".bcls_rb_skip")
        asm.mov_imm64(0, 1)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".bcls_rb_drop_fn")
        asm.str(0, _SP, 24)
        asm.mov(0, 21); asm.bl("_pyfasm_xincref"); asm.mov(2, 0)
        asm.ldr(0, _SP, 24); asm.movz(1, 0); self._call_pyapi("PyTuple_SetItem")
        asm.ldr(0, _SP, 32); asm.ldr(1, _SP, 24); asm.movz(2, 0)
        self._call_pyapi("PyObject_Call")
        asm.str(0, _SP, 40)
        asm.ldr(0, _SP, 24); asm.bl("_pyfasm_xdecref")
        asm.ldr(0, _SP, 32); asm.bl("_pyfasm_xdecref")
        asm.ldr(0, _SP, 40)
        asm.cbz(0, ".bcls_clean")
        asm.cmp_reg(0, 21)
        asm.b_cond("ne", ".bcls_rb_tup")
        asm.bl("_pyfasm_xdecref")
        asm.b(".bcls_pick_meta")
        asm.label(".bcls_rb_tup")
        self._call_pyapi("PySequence_Tuple")
        asm.str(0, _SP, 24)
        asm.ldr(0, _SP, 40); asm.bl("_pyfasm_xdecref")
        asm.ldr(0, _SP, 24)
        asm.cbz(0, ".bcls_clean")
        asm.mov(21, 0)
        asm.str(21, _SP, 0)
        asm.b(".bcls_pick_meta")
        asm.label(".bcls_rb_drop_fn")
        asm.ldr(0, _SP, 32); asm.bl("_pyfasm_xdecref")
        asm.b(".bcls_pick_meta")
        asm.label(".bcls_rb_skip")
        self._call_pyapi("PyErr_Clear")

        # Determine metaclass: explicit kwarg['metaclass'] or derived from bases or type
        asm.label(".bcls_pick_meta")
        asm.cbz(22, ".bcls_meta_bases")
        asm.mov(0, 22)
        asm.adrp_add(1, asm.cstr("metaclass"))
        self._call_pyapi("PyDict_GetItemString")
        asm.cbz(0, ".bcls_meta_bases")
        asm.bl("_pyfasm_xincref")
        asm.mov(24, 0)
        asm.mov(0, 22)
        asm.adrp_add(1, asm.cstr("metaclass"))
        self._call_pyapi("PyDict_DelItemString")
        asm.b(".bcls_have_meta")

        asm.label(".bcls_meta_bases")
        asm.mov(0, 21)
        self._call_pyapi("PyTuple_Size")
        asm.cmp_imm(0, 0)
        asm.b_cond("le", ".bcls_meta_type")
        asm.str(0, _SP, 24)  # n_bases
        asm.mov(0, 21); asm.movz(1, 0); self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bcls_clean")
        self._call_pyapi("PyObject_Type")
        asm.cbz(0, ".bcls_clean")
        asm.mov(24, 0)  # best meta
        asm.ldr(0, _SP, 24)
        asm.cmp_imm(0, 1)
        asm.b_cond("le", ".bcls_have_meta")
        self._call_pyapi("PyEval_GetBuiltins")
        asm.cbz(0, ".bcls_clean")
        asm.adrp_add(1, asm.cstr("issubclass"))
        self._call_pyapi("PyDict_GetItemString")
        asm.cbz(0, ".bcls_clean")
        asm.bl("_pyfasm_xincref")
        asm.mov(25, 0)  # issubclass fn
        asm.mov_imm64(0, 1)
        asm.str(0, _SP, 32)  # base idx
        asm.label(".bcls_meta_lp")
        asm.ldr(0, _SP, 32)
        asm.ldr(1, _SP, 24)
        asm.cmp_reg(0, 1)
        asm.b_cond("ge", ".bcls_meta_lp_done")
        asm.ldr(1, _SP, 32)
        asm.mov(0, 21)
        self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bcls_meta_drop25")
        self._call_pyapi("PyObject_Type")
        asm.cbz(0, ".bcls_meta_drop25")
        asm.mov(26, 0)  # cand meta
        asm.str(26, _SP, 40)
        # Allocate 2-tuple (cand, best) temporarily using SP-16
        asm.sub_imm(_SP, _SP, 16)
        asm.str(26, _SP, 0)
        asm.str(24, _SP, 8)
        asm.mov(0, 25)
        asm.mov_sp(1, _SP)
        asm.movz(2, 2)
        asm.bl("_pyfasm_call_pos")
        asm.add_imm(_SP, _SP, 16)
        asm.cbz(0, ".bcls_meta_drop26")
        asm.str(0, _SP, 40)
        self._call_pyapi("PyObject_IsTrue")
        asm.mov(2, 0)
        asm.ldr(0, _SP, 40)
        asm.stp_pre(2, _XZR, _SP, -16)
        asm.bl("_pyfasm_xdecref")
        asm.ldp_post(2, _XZR, _SP, 16)
        asm.cmp32_imm(2, 0)
        asm.b_cond("lt", ".bcls_meta_drop26")
        asm.cbz32(2, ".bcls_meta_next")
        asm.mov(0, 24); asm.bl("_pyfasm_xdecref")
        asm.mov(24, 26)
        asm.movz(26, 0)
        asm.b(".bcls_meta_inc")
        asm.label(".bcls_meta_next")
        asm.mov(0, 26); asm.bl("_pyfasm_xdecref")
        asm.movz(26, 0)
        asm.label(".bcls_meta_inc")
        asm.ldr(0, _SP, 32)
        asm.add_imm(0, 0, 1)
        asm.str(0, _SP, 32)
        asm.b(".bcls_meta_lp")
        asm.label(".bcls_meta_drop26")
        asm.mov(0, 26); asm.bl("_pyfasm_xdecref")
        asm.movz(26, 0)
        asm.label(".bcls_meta_drop25")
        asm.mov(0, 25); asm.bl("_pyfasm_xdecref")
        asm.movz(25, 0)
        asm.b(".bcls_clean")
        asm.label(".bcls_meta_lp_done")
        asm.mov(0, 25); asm.bl("_pyfasm_xdecref")
        asm.movz(25, 0)
        asm.movz(26, 0)
        asm.b(".bcls_have_meta")

        asm.label(".bcls_meta_type")
        self._call_pyapi("PyEval_GetBuiltins")
        asm.cbz(0, ".bcls_clean")
        asm.adrp_add(1, asm.cstr("type"))
        self._call_pyapi("PyDict_GetItemString")
        asm.cbz(0, ".bcls_clean")
        asm.bl("_pyfasm_xincref")
        asm.mov(24, 0)

        # Prepare namespace via metaclass.__prepare__ if present, else {}
        asm.label(".bcls_have_meta")
        asm.mov(0, 24)
        asm.adrp_add(1, asm.cstr("__prepare__"))
        self._call_pyapi("PyObject_HasAttrString")
        asm.cbz32(0, ".bcls_new_ns")
        asm.mov(0, 24)
        asm.adrp_add(1, asm.cstr("__prepare__"))
        self._call_pyapi("PyObject_GetAttrString")
        asm.cbz(0, ".bcls_clean")
        asm.str(0, _SP, 24)  # prep_fn
        asm.mov_imm64(0, 2)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".bcls_prep_drop")
        asm.str(0, _SP, 32)
        asm.mov(0, 20); asm.bl("_pyfasm_xincref"); asm.mov(2, 0)
        asm.ldr(0, _SP, 32); asm.movz(1, 0); self._call_pyapi("PyTuple_SetItem")
        asm.mov(0, 21); asm.bl("_pyfasm_xincref"); asm.mov(2, 0)
        asm.ldr(0, _SP, 32); asm.mov_imm64(1, 1); self._call_pyapi("PyTuple_SetItem")
        asm.ldr(0, _SP, 24)
        asm.ldr(1, _SP, 32)
        asm.mov(2, 22)
        self._call_pyapi("PyObject_Call")
        asm.mov(25, 0)
        asm.ldr(0, _SP, 32); asm.bl("_pyfasm_xdecref")
        asm.ldr(0, _SP, 24); asm.bl("_pyfasm_xdecref")
        asm.cbz(25, ".bcls_clean")
        asm.b(".bcls_set_mod")
        asm.label(".bcls_prep_drop")
        asm.ldr(0, _SP, 24); asm.bl("_pyfasm_xdecref")
        asm.b(".bcls_clean")

        asm.label(".bcls_new_ns")
        self._call_pyapi("PyDict_New")
        asm.cbz(0, ".bcls_clean")
        asm.mov(25, 0)

        # Populate __module__ and __orig_bases__ before calling body_func(ns)
        asm.label(".bcls_set_mod")
        asm.cbz(23, ".bcls_chk_obases")
        asm.mov(0, 23)
        asm.adrp_add(1, asm.cstr("__name__"))
        self._call_pyapi("PyObject_GetAttrString")
        asm.cbz(0, ".bcls_clr_mname")
        asm.str(0, _SP, 24)
        asm.adrp_add(0, asm.cstr("__module__"))
        self._call_pyapi("PyUnicode_FromString")
        asm.cbz(0, ".bcls_drop_mname")
        asm.str(0, _SP, 32)
        asm.mov(0, 25); asm.ldr(1, _SP, 32); asm.ldr(2, _SP, 24)
        self._call_pyapi("PyObject_SetItem")
        asm.ldr(0, _SP, 32); asm.bl("_pyfasm_xdecref")
        asm.label(".bcls_drop_mname")
        asm.ldr(0, _SP, 24); asm.bl("_pyfasm_xdecref")
        asm.b(".bcls_chk_obases")
        asm.label(".bcls_clr_mname")
        self._call_pyapi("PyErr_Clear")

        asm.label(".bcls_chk_obases")
        asm.ldr(0, _SP, 8)
        asm.cbz(0, ".bcls_run_body")
        asm.cmp_reg(0, 21)
        asm.b_cond("eq", ".bcls_run_body")
        asm.adrp_add(0, asm.cstr("__orig_bases__"))
        self._call_pyapi("PyUnicode_FromString")
        asm.cbz(0, ".bcls_run_body")
        asm.str(0, _SP, 24)
        asm.mov(1, 0)
        asm.mov(0, 25)
        asm.ldr(2, _SP, 8)
        self._call_pyapi("PyObject_SetItem")
        asm.ldr(0, _SP, 24); asm.bl("_pyfasm_xdecref")

        asm.label(".bcls_run_body")
        asm.str(25, _SP, 24)
        asm.mov(0, 19)
        asm.add_imm(1, _SP, 24)
        asm.movz(2, 1)
        asm.bl("_pyfasm_call_pos")
        asm.cbz(0, ".bcls_clean")
        asm.bl("_pyfasm_xdecref")

        # Extract and remove __classcell__ if emitted by super() closures
        asm.adrp_add(0, asm.cstr("__classcell__"))
        self._call_pyapi("PyUnicode_FromString")
        asm.cbz(0, ".bcls_clean")
        asm.str(0, _SP, 24)
        asm.mov(1, 0)
        asm.mov(0, 25)
        self._call_pyapi("PyObject_GetItem")
        asm.cbz(0, ".bcls_no_cell")
        asm.mov(26, 0)
        asm.mov(0, 25)
        asm.ldr(1, _SP, 24)
        self._call_pyapi("PyObject_DelItem")
        asm.cmp32_imm(0, 0)
        asm.b_cond("ge", ".bcls_cell_done")
        self._call_pyapi("PyErr_Clear")
        asm.b(".bcls_cell_done")
        asm.label(".bcls_no_cell")
        self._call_pyapi("PyErr_Clear")
        asm.movz(26, 0)
        asm.label(".bcls_cell_done")
        asm.ldr(0, _SP, 24); asm.bl("_pyfasm_xdecref")

        # Finalize class: cls = metaclass(name, bases, ns, **kwargs)
        asm.mov_imm64(0, 3)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".bcls_clean")
        asm.str(0, _SP, 24)
        for idx, reg in ((0, 20), (1, 21), (2, 25)):
            asm.mov(0, reg); asm.bl("_pyfasm_xincref"); asm.mov(2, 0)
            asm.ldr(0, _SP, 24); asm.mov_imm64(1, idx); self._call_pyapi("PyTuple_SetItem")
        asm.mov(0, 24)
        asm.ldr(1, _SP, 24)
        asm.mov(2, 22)
        self._call_pyapi("PyObject_Call")
        asm.str(0, _SP, 16)
        asm.ldr(0, _SP, 24); asm.bl("_pyfasm_xdecref")
        asm.ldr(0, _SP, 16)
        asm.cbz(0, ".bcls_clean")
        asm.cbz(26, ".bcls_clean")
        asm.bl("_pyfasm_xincref")
        asm.mov(2, 0)
        asm.mov(0, 26)
        asm.movz(1, 0)
        self._call_pyapi("PyList_SetItem")

        asm.label(".bcls_clean")
        asm.ldr(0, _SP, 0); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 26); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 25); asm.bl("_pyfasm_xdecref")
        asm.mov(0, 24); asm.bl("_pyfasm_xdecref")
        asm.ldr(0, _SP, 16)
        asm.add_imm(_SP, _SP, 48)
        asm.ldp_post(25, 26, _SP, 16)
        asm.ldp_post(23, 24, _SP, 16)
        asm.ldp_post(21, 22, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

    def _emit_helper_bind_call(self) -> None:
        """Emit `_pyfasm_bind_call(x0=self_env, x1=args, x2=kwargs, x3=fdesc)` supporting closures, defaults, kwargs, `*args`, `**kwargs`."""
        asm = self._asm
        # fdesc layout (8B aligned):
        #   0: ml_name, 8: ml_meth, 16: ml_flags(3), 24: ml_doc,
        #   32: native_fn_ptr, 40: param_count, 48: meta_bits, 56: pos_total, 64: pdescs_ptr
        # meta_bits: bits0..15=pos_only, bits16..31=kw_only, bit32=has_env, bit33=has_vararg, bit34=has_kwarg, bits40..47=ret_code
        asm.label("_pyfasm_bind_call")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, 22, _SP, -16)
        asm.stp_pre(23, 24, _SP, -16)
        asm.stp_pre(25, 26, _SP, -16)
        asm.sub_imm(_SP, _SP, 512)
        asm.mov(19, 0)   # self_env (NULL or 3-tuple)
        asm.mov(20, 1)   # args tuple (may be NULL)
        asm.mov(21, 2)   # kwargs dict (may be NULL)
        asm.mov(22, 3)   # fdesc

        # Zero frame buffers [sp+0..512)
        asm.mov_sp(_SCR0, _SP)
        asm.add_imm(_SCR1, _SCR0, 512)
        asm.label(".bind_zero_lp")
        asm.stp_off(_XZR, _XZR, _SCR0, 0)
        asm.add_imm(_SCR0, _SCR0, 16)
        asm.cmp_reg(_SCR0, _SCR1)
        asm.b_cond("lt", ".bind_zero_lp")

        asm.ldr(24, 22, 40)  # param_count
        asm.cmp_imm(24, 32)
        asm.b_cond("gt", ".bind_too_many_params")
        asm.ldr(_SCR0, 22, 48)  # meta_bits
        # Unpack pos_only, kw_only, has_env, flags, ret_code without bitmask shifts beyond 64-bit reg shifts
        asm.mov_imm64(_SCR2, 0xFFFF)
        asm.and_reg(_SCR1, _SCR0, _SCR2)
        asm.str(_SCR1, _SP, 384)  # pos_only
        asm.movz(_SCR3, 16)
        asm.asrv(_SCR1, _SCR0, _SCR3)
        asm.and_reg(_SCR1, _SCR1, _SCR2)
        asm.str(_SCR1, _SP, 392)  # kw_only
        asm.movz(_SCR3, 32)
        asm.asrv(_SCR1, _SCR0, _SCR3)
        asm.movz(_SCR2, 7)
        asm.and_reg(_SCR1, _SCR1, _SCR2)
        asm.str(_SCR1, _SP, 408)  # flags (bit0=env, bit1=vararg, bit2=kwarg)
        asm.movz(_SCR2, 1)
        asm.and_reg(25, _SCR1, _SCR2)  # x25 = has_env
        asm.movz(_SCR3, 40)
        asm.asrv(_SCR1, _SCR0, _SCR3)
        asm.movz(_SCR2, 0xFF)
        asm.and_reg(_SCR1, _SCR1, _SCR2)
        asm.str(_SCR1, _SP, 416)  # ret_code
        asm.ldr(_SCR1, 22, 56)
        asm.str(_SCR1, _SP, 400)  # pos_total
        asm.ldr(26, 22, 64)       # x26 = pdescs_ptr

        # 1. Closure environment slot (abi index 0 when has_env)
        asm.cbz(25, ".bind_pos")
        asm.cbz(19, ".bind_missing_env")
        asm.mov(0, 19)
        asm.movz(1, 0)
        self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bind_err")
        asm.str(0, _SP, 128)  # vals[0] = cells_or_None

        # 2. Positional args
        asm.label(".bind_pos")
        asm.cbnz(20, ".bind_have_args")
        asm.movz(0, 0)
        asm.b(".bind_have_npos")
        asm.label(".bind_have_args")
        asm.mov(0, 20)
        self._call_pyapi("PyTuple_Size")
        asm.cmp_imm(0, 0)
        asm.b_cond("lt", ".bind_err")
        asm.label(".bind_have_npos")
        asm.str(0, _SP, 480)  # n_pos_given
        asm.ldr(_SCR1, _SP, 400)  # pos_total
        # copy_n = min(n_pos_given, pos_total) in _SCR0 -> x23 loop idx
        asm.cmp_reg(0, _SCR1)
        asm.b_cond("lt", ".bind_cn_ok")
        asm.mov(0, _SCR1)
        asm.label(".bind_cn_ok")
        asm.str(0, _SP, 488)  # copy_n
        asm.movz(23, 0)
        asm.label(".bind_pos_lp")
        asm.ldr(_SCR0, _SP, 488)
        asm.cmp_reg(23, _SCR0)
        asm.b_cond("ge", ".bind_pos_extra")
        asm.mov(0, 20)
        asm.mov(1, 23)
        self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bind_err")
        asm.add_reg(_SCR1, 25, 23)  # has_env + idx
        asm.movz(_SCR4, 3)
        asm.lslv(_SCR2, _SCR1, _SCR4)
        asm.add_imm(_SCR3, _SP, 128)
        asm.add_reg(_SCR3, _SCR3, _SCR2)
        asm.str(0, _SCR3, 0)
        asm.add_imm(23, 23, 1)
        asm.b(".bind_pos_lp")

        asm.label(".bind_pos_extra")
        asm.ldr(_SCR0, _SP, 480)  # n_pos_given
        asm.ldr(_SCR1, _SP, 400)  # pos_total
        asm.ldr(_SCR2, _SP, 408)  # flags
        asm.cmp_reg(_SCR0, _SCR1)
        asm.b_cond("le", ".bind_vararg_empty")
        # More positional args than pos_total
        asm.movz(_SCR3, 2)
        asm.and_reg(_SCR3, _SCR2, _SCR3)
        asm.cbz(_SCR3, ".bind_too_many_pos")
        asm.mov(0, 20)
        asm.mov(1, _SCR1)
        asm.mov(2, _SCR0)
        self._call_pyapi("PyTuple_GetSlice")
        asm.cbz(0, ".bind_err")
        asm.b(".bind_vararg_store")
        asm.label(".bind_vararg_empty")
        asm.movz(_SCR3, 2)
        asm.and_reg(_SCR3, _SCR2, _SCR3)
        asm.cbz(_SCR3, ".bind_init_kwarg")
        asm.movz(0, 0)
        self._call_pyapi("PyTuple_New")
        asm.cbz(0, ".bind_err")
        asm.label(".bind_vararg_store")
        asm.str(0, _SP, 424)
        asm.ldr(_SCR0, _SP, 400)  # pos_total
        asm.ldr(_SCR1, _SP, 392)  # kw_only
        asm.add_reg(_SCR0, _SCR0, _SCR1)
        asm.add_reg(_SCR0, _SCR0, 25)  # + has_env
        asm.movz(_SCR4, 3)
        asm.lslv(_SCR2, _SCR0, _SCR4)
        asm.add_imm(_SCR3, _SP, 128)
        asm.add_reg(_SCR3, _SCR3, _SCR2)
        asm.str(0, _SCR3, 0)

        # 3. Initialize **kwargs dict if accepted
        asm.label(".bind_init_kwarg")
        asm.ldr(_SCR0, _SP, 408)
        asm.movz(_SCR1, 4)
        asm.and_reg(_SCR0, _SCR0, _SCR1)
        asm.cbz(_SCR0, ".bind_kwargs")
        self._call_pyapi("PyDict_New")
        asm.cbz(0, ".bind_err")
        asm.str(0, _SP, 432)
        asm.ldr(_SCR0, _SP, 400)
        asm.ldr(_SCR1, _SP, 392)
        asm.add_reg(_SCR0, _SCR0, _SCR1)
        asm.add_reg(_SCR0, _SCR0, 25)
        asm.ldr(_SCR1, _SP, 408)
        asm.movz(_SCR2, 1)
        asm.asrv(_SCR1, _SCR1, _SCR2)
        asm.and_reg(_SCR1, _SCR1, _SCR2)  # has_vararg
        asm.add_reg(_SCR0, _SCR0, _SCR1)
        asm.movz(_SCR4, 3)
        asm.lslv(_SCR2, _SCR0, _SCR4)
        asm.add_imm(_SCR3, _SP, 128)
        asm.add_reg(_SCR3, _SCR3, _SCR2)
        asm.str(0, _SCR3, 0)

        # 4. Bind keyword arguments
        asm.label(".bind_kwargs")
        asm.cbz(21, ".bind_defaults")
        asm.str(_XZR, _SP, 440)  # pos = 0
        asm.label(".bind_kw_lp")
        asm.mov(0, 21)
        asm.add_imm(1, _SP, 440)
        asm.add_imm(2, _SP, 448)
        asm.add_imm(3, _SP, 456)
        self._call_pyapi("PyDict_Next")
        asm.cbz32(0, ".bind_defaults")
        asm.ldr(0, _SP, 448)
        self._call_pyapi("PyUnicode_AsUTF8")
        asm.cbz(0, ".bind_err")
        asm.str(0, _SP, 480)  # key_u8
        asm.ldr(23, _SP, 384)  # i = pos_only
        asm.ldr(_SCR0, _SP, 400)
        asm.ldr(_SCR1, _SP, 392)
        asm.add_reg(_SCR0, _SCR0, _SCR1)
        asm.str(_SCR0, _SP, 496)  # p_end = pos_total + kw_only
        asm.label(".bind_kw_find")
        asm.ldr(_SCR0, _SP, 496)
        asm.cmp_reg(23, _SCR0)
        asm.b_cond("ge", ".bind_kw_notfound")
        asm.add_reg(_SCR1, 25, 23)  # abi_idx
        asm.movz(_SCR4, 4)
        asm.lslv(_SCR2, _SCR1, _SCR4)
        asm.add_reg(_SCR3, 26, _SCR2)
        asm.ldr(0, _SCR3, 0)  # pname_cstr
        asm.ldr(1, _SP, 480)  # key_u8
        asm.bl("_pyfasm_cstr_eq")
        asm.cbnz32(0, ".bind_kw_found")
        asm.add_imm(23, 23, 1)
        asm.b(".bind_kw_find")

        asm.label(".bind_kw_found")
        asm.add_reg(_SCR1, 25, 23)
        asm.movz(_SCR4, 3)
        asm.lslv(_SCR2, _SCR1, _SCR4)
        asm.add_imm(_SCR3, _SP, 128)
        asm.add_reg(_SCR3, _SCR3, _SCR2)
        asm.ldr(_SCR0, _SCR3, 0)
        asm.cbnz(_SCR0, ".bind_dup_kw")
        asm.ldr(_SCR0, _SP, 456)
        asm.str(_SCR0, _SCR3, 0)
        asm.b(".bind_kw_lp")

        asm.label(".bind_kw_notfound")
        asm.ldr(0, _SP, 432)  # kwarg_dict
        asm.cbz(0, ".bind_unexp_kw")
        asm.ldr(1, _SP, 448)
        asm.ldr(2, _SP, 456)
        self._call_pyapi("PyDict_SetItem")
        asm.cmp32_imm(0, 0)
        asm.b_cond("lt", ".bind_err")
        asm.b(".bind_kw_lp")

        # 5. Fill defaults for any unset parameter in [0 .. pos_total + kw_only)
        asm.label(".bind_defaults")
        asm.movz(23, 0)
        asm.ldr(_SCR0, _SP, 400)
        asm.ldr(_SCR1, _SP, 392)
        asm.add_reg(_SCR0, _SCR0, _SCR1)
        asm.str(_SCR0, _SP, 496)  # p_end = pos_total + kw_only
        asm.label(".bind_def_lp")
        asm.ldr(_SCR0, _SP, 496)
        asm.cmp_reg(23, _SCR0)
        asm.b_cond("ge", ".bind_unbox")
        asm.add_reg(_SCR1, 25, 23)
        asm.movz(_SCR4, 3)
        asm.lslv(_SCR2, _SCR1, _SCR4)
        asm.add_imm(_SCR3, _SP, 128)
        asm.add_reg(_SCR3, _SCR3, _SCR2)
        asm.ldr(_SCR0, _SCR3, 0)
        asm.cbnz(_SCR0, ".bind_def_next")
        asm.ldr(_SCR1, _SP, 400)  # pos_total
        asm.cmp_reg(23, _SCR1)
        asm.b_cond("ge", ".bind_kw_def")
        asm.cbz(19, ".bind_missing_arg")
        asm.mov(0, 19)
        asm.mov_imm64(1, 1)
        self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bind_missing_arg")
        self._load_pyapi_addr(_SCR0, "_Py_NoneStruct")
        asm.cmp_reg(0, _SCR0)
        asm.b_cond("eq", ".bind_missing_arg")
        asm.str(0, _SP, 480)  # pos_defs tuple
        self._call_pyapi("PyTuple_Size")
        asm.cmp_imm(0, 0)
        asm.b_cond("le", ".bind_missing_arg")
        asm.ldr(_SCR1, _SP, 400)  # pos_total
        asm.sub_reg(_SCR1, _SCR1, 0)  # first_def_idx = pos_total - n_defs
        asm.cmp_reg(23, _SCR1)
        asm.b_cond("lt", ".bind_missing_arg")
        asm.sub_reg(1, 23, _SCR1)
        asm.ldr(0, _SP, 480)
        self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bind_missing_arg")
        asm.b(".bind_def_store")

        asm.label(".bind_kw_def")
        asm.cbz(19, ".bind_missing_arg")
        asm.mov(0, 19)
        asm.mov_imm64(1, 2)
        self._call_pyapi("PyTuple_GetItem")
        asm.cbz(0, ".bind_missing_arg")
        self._load_pyapi_addr(_SCR0, "_Py_NoneStruct")
        asm.cmp_reg(0, _SCR0)
        asm.b_cond("eq", ".bind_missing_arg")
        asm.add_reg(_SCR1, 25, 23)
        asm.movz(_SCR4, 4)
        asm.lslv(_SCR2, _SCR1, _SCR4)
        asm.add_reg(_SCR3, 26, _SCR2)
        asm.ldr(1, _SCR3, 0)
        self._call_pyapi("PyDict_GetItemString")
        asm.cbz(0, ".bind_missing_arg")

        asm.label(".bind_def_store")
        asm.add_reg(_SCR1, 25, 23)
        asm.movz(_SCR4, 3)
        asm.lslv(_SCR2, _SCR1, _SCR4)
        asm.add_imm(_SCR3, _SP, 128)
        asm.add_reg(_SCR3, _SCR3, _SCR2)
        asm.str(0, _SCR3, 0)

        asm.label(".bind_def_next")
        asm.add_imm(23, 23, 1)
        asm.b(".bind_def_lp")

        # 6. Unbox vals[0 .. param_count) into AAPCS64 GPR/FPR buffers
        asm.label(".bind_unbox")
        asm.movz(23, 0)
        asm.label(".bind_ub_lp")
        asm.cmp_reg(23, 24)
        asm.b_cond("ge", ".bind_call")
        asm.movz(_SCR4, 3)
        asm.lslv(_SCR2, 23, _SCR4)
        asm.add_imm(_SCR3, _SP, 128)
        asm.add_reg(_SCR3, _SCR3, _SCR2)
        asm.ldr(0, _SCR3, 0)  # val
        asm.movz(_SCR4, 4)
        asm.lslv(_SCR2, 23, _SCR4)
        asm.add_reg(_SCR3, 26, _SCR2)
        asm.ldr(_SCR1, _SCR3, 8)  # irtype code
        asm.cmp_imm(_SCR1, _IRTYPE_CODES[ir.IRType.FLOAT64])
        asm.b_cond("eq", ".bind_ub_f64")
        asm.cmp_imm(_SCR1, _IRTYPE_CODES[ir.IRType.INT64])
        asm.b_cond("eq", ".bind_ub_i64")
        asm.cmp_imm(_SCR1, _IRTYPE_CODES[ir.IRType.BOOL])
        asm.b_cond("eq", ".bind_ub_bool")
        asm.b(".bind_ub_st_gpr")

        asm.label(".bind_ub_i64")
        self._call_pyapi("PyLong_AsLongLong")
        asm.str(0, _SP, 480)
        self._call_pyapi("PyErr_Occurred")
        asm.cbnz(0, ".bind_err")
        asm.ldr(0, _SP, 480)
        asm.b(".bind_ub_st_gpr")

        asm.label(".bind_ub_bool")
        self._call_pyapi("PyObject_IsTrue")
        asm.cmp32_imm(0, 0)
        asm.b_cond("lt", ".bind_err")
        asm.cmp32_imm(0, 0)
        asm.cset(0, "ne")

        asm.label(".bind_ub_st_gpr")
        asm.ldr(_SCR2, _SP, 464)
        asm.cmp_imm(_SCR2, 8)
        asm.b_cond("ge", ".bind_ub_next")
        asm.movz(_SCR4, 3)
        asm.lslv(_SCR3, _SCR2, _SCR4)
        asm.mov_sp(_SCR4, _SP)
        asm.add_reg(_SCR4, _SCR4, _SCR3)
        asm.str(0, _SCR4, 0)
        asm.add_imm(_SCR2, _SCR2, 1)
        asm.str(_SCR2, _SP, 464)
        asm.b(".bind_ub_next")

        asm.label(".bind_ub_f64")
        self._call_pyapi("PyFloat_AsDouble")
        asm.fstr(0, _SP, 480)
        self._call_pyapi("PyErr_Occurred")
        asm.cbnz(0, ".bind_err")
        asm.ldr(_SCR2, _SP, 472)
        asm.cmp_imm(_SCR2, 8)
        asm.b_cond("ge", ".bind_ub_next")
        asm.movz(_SCR4, 3)
        asm.lslv(_SCR3, _SCR2, _SCR4)
        asm.add_imm(_SCR4, _SP, 64)
        asm.add_reg(_SCR4, _SCR4, _SCR3)
        asm.fldr(0, _SP, 480)
        asm.fstr(0, _SCR4, 0)
        asm.add_imm(_SCR2, _SCR2, 1)
        asm.str(_SCR2, _SP, 472)

        asm.label(".bind_ub_next")
        asm.add_imm(23, 23, 1)
        asm.b(".bind_ub_lp")

        # 7. Call native compiled function and decref temporary *args/**kwargs containers
        asm.label(".bind_call")
        asm.ldr(_IP0, 22, 32)
        for idx in range(8):
            asm.ldr(idx, _SP, idx * 8)
            asm.fldr(idx, _SP, 64 + idx * 8)
        asm.blr(_IP0)
        asm.str(0, _SP, 480)
        asm.str(1, _SP, 488)
        asm.fstr(0, _SP, 496)
        asm.ldr(0, _SP, 424)
        asm.bl("_pyfasm_xdecref")
        asm.str(_XZR, _SP, 424)
        asm.ldr(0, _SP, 432)
        asm.bl("_pyfasm_xdecref")
        asm.str(_XZR, _SP, 432)
        asm.ldr(1, _SP, 488)
        asm.cbnz(1, ".bind_err")
        asm.ldr(0, _SP, 480)
        asm.fldr(0, _SP, 496)

        asm.ldr(_SCR1, _SP, 416)  # ret_code
        asm.cmp_imm(_SCR1, _IRTYPE_CODES[ir.IRType.VOID])
        asm.b_cond("eq", ".bind_ret_none")
        asm.cmp_imm(_SCR1, _IRTYPE_CODES[ir.IRType.INT64])
        asm.b_cond("eq", ".bind_ret_i64")
        asm.cmp_imm(_SCR1, _IRTYPE_CODES[ir.IRType.FLOAT64])
        asm.b_cond("eq", ".bind_ret_f64")
        asm.cmp_imm(_SCR1, _IRTYPE_CODES[ir.IRType.BOOL])
        asm.b_cond("eq", ".bind_ret_bool")
        asm.b(".bind_ret")

        asm.label(".bind_ret_none")
        self._load_pyapi_addr(0, "_Py_NoneStruct")
        asm.bl("_pyfasm_xincref")
        asm.b(".bind_ret")
        asm.label(".bind_ret_i64")
        self._call_pyapi("PyLong_FromLongLong")
        asm.b(".bind_ret")
        asm.label(".bind_ret_f64")
        self._call_pyapi("PyFloat_FromDouble")
        asm.b(".bind_ret")
        asm.label(".bind_ret_bool")
        self._call_pyapi("PyBool_FromLong")
        asm.b(".bind_ret")

        for err_lbl, err_msg in (
            (".bind_too_many_params", "too many parameters in compiled function"),
            (".bind_missing_env", "missing closure environment"),
            (".bind_too_many_pos", "too many positional arguments"),
            (".bind_dup_kw", "got multiple values for argument"),
            (".bind_unexp_kw", "got an unexpected keyword argument"),
            (".bind_missing_arg", "missing a required argument"),
        ):
            asm.label(err_lbl)
            self._load_pyapi_addr(0, "PyExc_TypeError")
            asm.ldr(0, 0, 0)
            asm.adrp_add(1, asm.cstr(err_msg))
            self._call_pyapi("PyErr_SetString")
            asm.b(".bind_err")

        asm.label(".bind_err")
        asm.ldr(0, _SP, 424); asm.bl("_pyfasm_xdecref")
        asm.ldr(0, _SP, 432); asm.bl("_pyfasm_xdecref")
        asm.movz(0, 0)
        asm.label(".bind_ret")
        asm.add_imm(_SP, _SP, 512)
        asm.ldp_post(25, 26, _SP, 16)
        asm.ldp_post(23, 24, _SP, 16)
        asm.ldp_post(21, 22, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

    def _emit_helper_init_consts(self) -> None:
        """Emit `_pyfasm_init_consts()` to materialize constant strings/bytes once on main thread."""
        asm = self._asm
        asm.label("_pyfasm_init_consts")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)

        asm.adrp_add(19, "_pyfasm_cstr_init_table")
        asm.label(".bic_str_lp")
        asm.ldr(0, 19, 0)
        asm.cbz(0, ".bic_bytes")
        asm.ldr(20, 19, 8)
        asm.ldr(_SCR0, 20, 0)
        asm.cbnz(_SCR0, ".bic_str_next")
        self._call_pyapi("PyUnicode_FromString")
        asm.cbz(0, ".bic_err")
        asm.str(0, 20, 0)
        asm.label(".bic_str_next")
        asm.add_imm(19, 19, 16)
        asm.b(".bic_str_lp")

        asm.label(".bic_bytes")
        asm.adrp_add(19, "_pyfasm_bytes_init_table")
        asm.label(".bic_bytes_lp")
        asm.ldr(0, 19, 0)
        asm.cbz(0, ".bic_scalars")
        asm.ldr(20, 19, 16)
        asm.ldr(_SCR0, 20, 0)
        asm.cbnz(_SCR0, ".bic_bytes_next")
        asm.ldr(1, 19, 8)
        self._call_pyapi("PyBytes_FromStringAndSize")
        asm.cbz(0, ".bic_err")
        asm.str(0, 20, 0)
        asm.label(".bic_bytes_next")
        asm.add_imm(19, 19, 24)
        asm.b(".bic_bytes_lp")

        asm.label(".bic_scalars")
        asm.adrp_add(19, "_pyfasm_scalar_const_table")
        asm.label(".bic_sc_lp")
        asm.ldr(20, 19, 16)
        asm.cbz(20, ".bic_ok")
        asm.ldr(_SCR0, 20, 0)
        asm.cbnz(_SCR0, ".bic_sc_next")
        asm.ldr(0, 19, 0)
        asm.ldr(_SCR1, 19, 8)
        asm.cbz(_SCR1, ".bic_sc_int")
        asm.cmp_imm(_SCR1, 1)
        asm.b_cond("eq", ".bic_sc_bool")
        asm.fmov_d_x(0, 0)
        self._call_pyapi("PyFloat_FromDouble")
        asm.b(".bic_sc_store")
        asm.label(".bic_sc_int")
        self._call_pyapi("PyLong_FromLongLong")
        asm.b(".bic_sc_store")
        asm.label(".bic_sc_bool")
        self._call_pyapi("PyBool_FromLong")
        asm.label(".bic_sc_store")
        asm.cbz(0, ".bic_err")
        asm.str(0, 20, 0)
        asm.label(".bic_sc_next")
        asm.add_imm(19, 19, 24)
        asm.b(".bic_sc_lp")

        asm.label(".bic_ok")
        asm.movz(0, 0)
        asm.b(".bic_ret")
        asm.label(".bic_err")
        asm.movz(0, 1)
        asm.label(".bic_ret")
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

    def _emit_sym_tables(self, prog: ir.IRProgram) -> None:
        asm = self._asm
        # Data tables: pyapi_table & pyapi_opt_table in .bss
        asm.bss_alloc("_pyapi_table", len(_PYAPI_SYMBOLS) * 8, 8)
        asm.bss_alloc("_pyapi_opt_table", len(_PYAPI_OPT_SYMBOLS) * 8, 8)
        asm.bss_alloc("_pyfasm_mp_finder_obj", 8, 8)
        asm.bss_alloc("_pyfasm_gen_type_obj", 8, 8)
        asm.bss_alloc("_pyfasm_coro_type_obj", 8, 8)
        asm.bss_alloc("_pyfasm_exe_path_u8", 1024, 8)
        for mod_name in prog.modules:
            asm.bss_alloc(_mod_slot_label(mod_name), 8, 8)

        # PyMethodDefs for generator/coroutine methods (32B each: ml_flags = METH_VARARGS|METH_KEYWORDS)
        for mdef_lbl, py_nm, fn_lbl in (
            ("_pymdef_gen_iter", "__iter__", "_pyfasm_gen_iter"),
            ("_pymdef_gen_await", "__await__", "_pyfasm_gen_iter"),
            ("_pymdef_gen_next", "__next__", "_pyfasm_gen_next"),
            ("_pymdef_gen_send", "send", "_pyfasm_gen_send"),
            ("_pymdef_gen_throw", "throw", "_pyfasm_gen_throw"),
            ("_pymdef_gen_close", "close", "_pyfasm_gen_close"),
        ):
            asm.data_label(mdef_lbl, 8)
            asm.data_ptr(asm.cstr(py_nm))
            asm.data_ptr(fn_lbl)
            asm.data_u64(0x0003)
            asm.data_u64(0)

        # Constant pool init tables populated once on main thread
        asm.data_label("_pyfasm_cstr_init_table", 8)
        for cstr_lbl, slot_lbl in self._pystr_objs.items():
            asm.data_ptr(cstr_lbl)
            asm.data_ptr(slot_lbl)
        asm.data_u64(0)

        asm.data_label("_pyfasm_bytes_init_table", 8)
        for blob_lbl, (blen, slot_lbl) in self._pybytes_objs.items():
            asm.data_ptr(blob_lbl)
            asm.data_u64(blen)
            asm.data_ptr(slot_lbl)
        asm.data_u64(0)

        asm.data_label("_pyfasm_scalar_const_table", 8)
        for ival, slot_lbl in self._pyint_objs.items():
            asm.data_u64(ival & 0xFFFFFFFFFFFFFFFF)
            asm.data_u64(0)
            asm.data_ptr(slot_lbl)
        for bval, slot_lbl in self._pybool_objs.items():
            asm.data_u64(1 if bval else 0)
            asm.data_u64(1)
            asm.data_ptr(slot_lbl)
        for bits, slot_lbl in self._pyfloat_objs.items():
            asm.data_u64(bits)
            asm.data_u64(2)
            asm.data_ptr(slot_lbl)
        asm.data_u64(0)
        asm.data_u64(0)
        asm.data_u64(0)

        # PyMethodDefs for meta_path Finder/Loader (32B each: ml_name, ml_meth, ml_flags=1, ml_doc=0)
        for mdef_lbl, py_nm, fn_lbl in (
            ("_pymdef_mp_find_spec", "find_spec", "_pyfasm_mp_find_spec"),
            ("_pymdef_mp_create_module", "create_module", "_pyfasm_mp_create_module"),
            ("_pymdef_mp_exec_module", "exec_module", "_pyfasm_mp_exec_module"),
        ):
            asm.data_label(mdef_lbl, 8)
            asm.data_ptr(asm.cstr(py_nm))
            asm.data_ptr(fn_lbl)
            asm.data_u64(1)
            asm.data_u64(0)

        # Compiled modules lookup table (32B each: mod_name_cstr, init_fn_ptr, mod_slot_ptr, is_pkg)
        asm.data_label("_pyfasm_mod_entries", 8)
        for mod_name, mod_obj in prog.modules.items():
            init_fn = mod_obj.functions[mod_obj.init_func_name].name
            asm.data_ptr(asm.cstr(mod_name))
            asm.data_ptr(f"_pyfasm_fn_{init_fn}")
            asm.data_ptr(_mod_slot_label(mod_name))
            asm.data_u64(1 if mod_obj.is_package else 0)
        asm.data_u64(0)
        asm.data_u64(0)
        asm.data_u64(0)
        asm.data_u64(0)

        # Symbol metadata specs in .data (rebased pointers when Mach-O PIE slides)
        asm.data_label("_pyapi_req_specs", 8)
        for sym in _PYAPI_SYMBOLS:
            asm.data_ptr(asm.cstr(sym))
            alt = _pyapi_alt_symbol(sym)
            if alt:
                asm.data_ptr(asm.cstr(alt))
            else:
                asm.data_u64(0)
            asm.data_u64(0 if sym in _PYAPI_SOFT_SYMBOLS else 1)
        asm.data_u64(0)

        asm.data_label("_pyapi_opt_specs", 8)
        for sym in _PYAPI_OPT_SYMBOLS:
            asm.data_ptr(asm.cstr(sym))
            alt = _pyapi_alt_symbol(sym)
            if alt:
                asm.data_ptr(asm.cstr(alt))
            else:
                asm.data_u64(0)
            asm.data_u64(0)
        asm.data_u64(0)

        # Function descriptors: PyMethodDef[32B] + native_ptr + arity + meta_bits + pos_total + pdescs_ptr
        for fn in prog.all_functions.values():
            if not fn.export_to_python and not any(
                isinstance(inst, ir.MakeFuncRef) and inst.func_name == fn.name
                for blk in prog.all_functions.values()
                for b in blk.blocks.values()
                for inst in b.instructions
            ):
                continue
            params = _abi_params(fn)
            has_env = 1 if getattr(fn, "has_env_param", False) else 0
            pos_only = int(getattr(fn, "pos_only_count", 0) or 0)
            kw_only = int(getattr(fn, "kw_only_count", 0) or 0)
            has_vararg = 1 if getattr(fn, "vararg_slot", None) is not None else 0
            has_kwarg = 1 if getattr(fn, "kwarg_slot", None) is not None else 0
            pos_total = max(0, len(params) - has_env - kw_only - has_vararg - has_kwarg)
            meta_bits = (
                (pos_only & 0xFFFF)
                | ((kw_only & 0xFFFF) << 16)
                | (has_env << 32)
                | (has_vararg << 33)
                | (has_kwarg << 34)
                | ((_IRTYPE_CODES[fn.return_type] & 0xFF) << 40)
            )
            pdescs_lbl = f"_pyfasm_pdescs_{fn.name}"
            asm.data_label(pdescs_lbl, 8)
            if params:
                for p in params:
                    asm.data_ptr(asm.cstr(p.name))
                    asm.data_u64(_IRTYPE_CODES[p.ir_type])
            else:
                asm.data_u64(0)
                asm.data_u64(0)

            asm.data_label(f"_pyfasm_fdesc_{fn.name}", 8)
            asm.data_ptr(asm.cstr(fn.py_name or fn.name))
            asm.data_ptr(f"_pyfasm_pywrap_{fn.name}" if fn.export_to_python else f"_pyfasm_fn_{fn.name}")
            asm.data_u64(0x0003)
            if getattr(fn, "doc", None):
                asm.data_ptr(asm.cstr(fn.doc))
            else:
                asm.data_u64(0)
            asm.data_ptr(f"_pyfasm_fn_{fn.name}")
            asm.data_u64(len(params))
            asm.data_u64(meta_bits)
            asm.data_u64(pos_total)
            asm.data_ptr(pdescs_lbl)

    def _emit_boot_and_entry(
        self,
        prog: ir.IRProgram,
        python_lib: Path,
        rt_rel_dir: str,
        is_macos: bool,
    ) -> None:
        asm = self._asm
        # Dynamic import pointer slots (bound by dyld / ld.so)
        asm.data_label("imp_dlopen", 8)
        asm.data_u64(0)
        asm.data_label("imp_dlsym", 8)
        asm.data_u64(0)
        asm.data_label("imp_getenv", 8)
        asm.data_u64(0)
        asm.data_label("imp_execpath", 8)  # _NSGetExecutablePath on macOS or readlink on Linux
        asm.data_u64(0)
        asm.data_label("imp_exit", 8)
        asm.data_u64(0)
        asm.data_label("imp_setenv", 8)
        asm.data_u64(0)
        asm.data_label("imp_access", 8)
        asm.data_u64(0)

        rt_buf = "_pyfasm_rt_dir_u8"
        asm.bss_alloc(rt_buf, 1024, 8)
        lib_full_c = asm.cstr(str(python_lib))
        lib_name_c = asm.cstr(python_lib.name)
        rt_clean = rt_rel_dir.strip("/\\").replace("\\", "/")
        rt_pfx_c = asm.cstr((rt_clean + "/") if rt_clean else "")
        env_lib_c = asm.cstr("PYFASM_PYTHON_LIB")

        # _pyfasm_resolve_loop(x0=specs_ptr, x1=out_table, x2=lib_handle):
        asm.label("_pyfasm_resolve_loop")
        asm.stp_pre(_FP, _LR, _SP, -16)
        asm.stp_pre(19, 20, _SP, -16)
        asm.stp_pre(21, 22, _SP, -16)
        asm.stp_pre(23, _XZR, _SP, -16)
        asm.mov(19, 0)  # specs
        asm.mov(20, 1)  # table
        asm.mov(21, 2)  # handle
        rl_lp = ".rl_lp"
        rl_dn = ".rl_dn"
        asm.label(rl_lp)
        asm.ldr(22, 19, 0)
        asm.cbz(22, rl_dn)
        asm.mov(0, 21)
        asm.mov(1, 22)
        asm.adrp_ldr(_IP0, "imp_dlsym")
        asm.blr(_IP0)
        asm.cbnz(0, ".rl_store")
        asm.ldr(23, 19, 8)
        asm.cbz(23, ".rl_req")
        asm.mov(0, 21)
        asm.mov(1, 23)
        asm.adrp_ldr(_IP0, "imp_dlsym")
        asm.blr(_IP0)
        asm.cbnz(0, ".rl_store")
        asm.label(".rl_req")
        asm.ldr(_SCR0, 19, 16)
        asm.cbz(_SCR0, ".rl_store")
        asm.movz(0, 1)
        asm.b(".rl_exit")
        asm.label(".rl_store")
        asm.str(0, 20, 0)
        asm.add_imm(19, 19, 24)
        asm.add_imm(20, 20, 8)
        asm.b(rl_lp)
        asm.label(rl_dn)
        asm.movz(0, 0)
        asm.label(".rl_exit")
        asm.ldp_post(23, _XZR, _SP, 16)
        asm.ldp_post(21, 22, _SP, 16)
        asm.ldp_post(19, 20, _SP, 16)
        asm.ldp_post(_FP, _LR, _SP, 16)
        asm.ret()

        # Entrypoint
        asm.label("_pyfasm_entry")
        if is_macos:
            # LC_MAIN gives x0 = argc, x1 = argv
            asm.mov(19, 0)
            asm.mov(20, 1)
        else:
            # Linux ELF64 _start gives sp[0]=argc, sp+8=argv
            asm.ldr(19, _SP, 0)
            asm.add_imm(20, _SP, 8)
        asm.stp_pre(_FP, _LR, _SP, -16)

        # Open libpython: first PYFASM_PYTHON_LIB env, then <exe_dir>/<rt_rel>/<lib_name>, full path, basename
        asm.adrp_add(22, rt_buf)
        asm.strb(_XZR, 22, 0)
        if is_macos:
            asm.mov_imm64(_SCR0, 1020)
            asm.sub_imm(_SP, _SP, 16)
            asm.str32(_SCR0, _SP, 0)
            asm.mov(0, 22)
            asm.add_imm(1, _SP, 0)
            asm.adrp_ldr(_IP0, "imp_execpath")
            asm.blr(_IP0)
            asm.add_imm(_SP, _SP, 16)
        else:
            asm.adrp_add(0, asm.cstr("/proc/self/exe"))
            asm.mov(1, 22)
            asm.mov_imm64(2, 1020)
            asm.adrp_ldr(_IP0, "imp_execpath")
            asm.blr(_IP0)
            asm.cmp_imm(0, 0)
            asm.b_cond("le", ".pxep_rl_zero")
            asm.add_reg(_SCR0, 22, 0)
            asm.strb(_XZR, _SCR0, 0)
            asm.b(".pxep_rl_ok")
            asm.label(".pxep_rl_zero")
            asm.strb(_XZR, 22, 0)
            asm.label(".pxep_rl_ok")
        # Save full executable path into _pyfasm_exe_path_u8 before overwriting rt_buf with _runtime/
        asm.adrp_add(_SCR1, "_pyfasm_exe_path_u8")
        asm.mov(23, 22)
        asm.label(".pxep_cp")
        asm.ldrb(_SCR0, 23, 0)
        asm.strb(_SCR0, _SCR1, 0)
        asm.add_imm(23, 23, 1)
        asm.add_imm(_SCR1, _SCR1, 1)
        asm.cbnz32(_SCR0, ".pxep_cp")
        # Truncate to dirname(exe) + '/' and append rt_pfx_c into _pyfasm_rt_dir_u8
        asm.movz(23, 0)
        asm.movz(24, 0)
        asm.label(".pxrt_scan")
        asm.add_reg(_SCR1, 22, 23)
        asm.ldrb(_SCR2, _SCR1, 0)
        asm.cbz32(_SCR2, ".pxrt_scan_dn")
        asm.cmp_imm(_SCR2, ord("/"))
        asm.b_cond("ne", ".pxrt_next")
        asm.add_imm(24, 23, 1)
        asm.label(".pxrt_next")
        asm.add_imm(23, 23, 1)
        asm.cmp_imm(23, 900)
        asm.b_cond("lt", ".pxrt_scan")
        asm.label(".pxrt_scan_dn")
        asm.add_reg(25, 22, 24)
        asm.adrp_add(_SCR3, rt_pfx_c)
        asm.label(".pxrt_cp_pfx")
        asm.ldrb(_SCR0, _SCR3, 0)
        asm.strb(_SCR0, 25, 0)
        asm.add_imm(_SCR3, _SCR3, 1)
        asm.add_imm(25, 25, 1)
        asm.cbnz32(_SCR0, ".pxrt_cp_pfx")

        asm.adrp_add(0, env_lib_c)
        asm.adrp_ldr(_IP0, "imp_getenv")
        asm.blr(_IP0)
        dl_flags = 0x9 if is_macos else 0x101  # RTLD_LAZY | RTLD_GLOBAL (Darwin=0x9, Linux=0x101)
        asm.cbz(0, ".boot_try_rt")
        asm.mov_imm64(1, dl_flags)
        asm.adrp_ldr(_IP0, "imp_dlopen")
        asm.blr(_IP0)
        asm.cbnz(0, ".boot_have_lib")
        asm.label(".boot_try_rt")
        # Build <rt_dir>/<lib_name_c> onto stack [sp..sp+1024] and probe dlopen
        asm.sub_imm(_SP, _SP, 1024)
        asm.mov_sp(25, _SP)
        asm.adrp_add(_SCR3, rt_buf)
        asm.label(".pxrt_dl_cp1")
        asm.ldrb(_SCR0, _SCR3, 0)
        asm.cbz32(_SCR0, ".pxrt_dl_cp2")
        asm.strb(_SCR0, 25, 0)
        asm.add_imm(_SCR3, _SCR3, 1)
        asm.add_imm(25, 25, 1)
        asm.b(".pxrt_dl_cp1")
        asm.label(".pxrt_dl_cp2")
        asm.adrp_add(_SCR3, lib_name_c)
        asm.label(".pxrt_dl_cp2lp")
        asm.ldrb(_SCR0, _SCR3, 0)
        asm.strb(_SCR0, 25, 0)
        asm.add_imm(_SCR3, _SCR3, 1)
        asm.add_imm(25, 25, 1)
        asm.cbnz32(_SCR0, ".pxrt_dl_cp2lp")
        asm.mov_sp(0, _SP)
        asm.mov_imm64(1, dl_flags)
        asm.adrp_ldr(_IP0, "imp_dlopen")
        asm.blr(_IP0)
        asm.add_imm(_SP, _SP, 1024)
        asm.cbnz(0, ".boot_have_lib")
        asm.label(".boot_try_full")
        asm.adrp_add(0, lib_full_c)
        asm.mov_imm64(1, dl_flags)
        asm.adrp_ldr(_IP0, "imp_dlopen")
        asm.blr(_IP0)
        asm.cbnz(0, ".boot_have_lib")
        asm.adrp_add(0, lib_name_c)
        asm.mov_imm64(1, dl_flags)
        asm.adrp_ldr(_IP0, "imp_dlopen")
        asm.blr(_IP0)
        asm.cbnz(0, ".boot_have_lib")
        asm.movz(0, 127)
        asm.adrp_ldr(_IP0, "imp_exit")
        asm.blr(_IP0)

        asm.label(".boot_have_lib")
        asm.mov(21, 0)  # libpython handle
        asm.adrp_add(0, "_pyapi_req_specs")
        asm.adrp_add(1, "_pyapi_table")
        asm.mov(2, 21)
        asm.bl("_pyfasm_resolve_loop")
        asm.cbnz(0, ".boot_fatal")
        asm.adrp_add(0, "_pyapi_opt_specs")
        asm.adrp_add(1, "_pyapi_opt_table")
        asm.mov(2, 21)
        asm.bl("_pyfasm_resolve_loop")
        asm.bl("_pyfasm_post_resolve_compat")
        asm.cbnz(0, ".boot_fatal")

        # Boot CPython or PyPy
        self._load_pyapi_addr(_SCR0, "rpython_startup_code", is_opt=True)
        asm.cbz(_SCR0, ".boot_cpython")
        asm.blr(_SCR0)
        self._load_pyapi_addr(_SCR0, "pypy_setup_home", is_opt=True)
        asm.cbz(_SCR0, ".boot_py_ready")
        asm.adrp_add(0, asm.cstr(str(python_lib.parent)))
        asm.movz(1, 0)
        asm.blr(_SCR0)
        self._load_pyapi_addr(_SCR0, "pypy_init_threads", is_opt=True)
        asm.cbz(_SCR0, ".boot_py_ready")
        asm.blr(_SCR0)
        asm.b(".boot_py_ready")

        asm.label(".boot_cpython")
        # Probe staged <rt_dir>lib/pythonX.Y[t]/os.py before Py_InitializeEx (or host python_lib home)
        m_ver = re.search(r"python(\d+)\.(\d+)(t?)", python_lib.name)
        ver_base = f"python{m_ver.group(1)}.{m_ver.group(2)}" if m_ver else f"python{sys.version_info.major}.{sys.version_info.minor}"
        if python_lib.parent.name in ("lib", "lib64", "bin"):
            py_home_path = python_lib.parent.parent
        elif python_lib.parent.parent.name in ("lib", "lib64"):
            py_home_path = python_lib.parent.parent.parent
        else:
            py_home_path = python_lib.parent
        ver_t = f"{ver_base}t" if (m_ver and m_ver.group(3)) or python_lib.stem.endswith("t") else ver_base
        if ver_t != ver_base and (py_home_path / "lib" / ver_t / "os.py").is_file():
            ver_tag = ver_t
        elif (py_home_path / "lib" / ver_base / "os.py").is_file():
            ver_tag = ver_base
        else:
            ver_tag = ver_t
        py_home_str = str(py_home_path).replace("\\", "/")
        os_rel_c = asm.cstr(f"lib/{ver_tag}/os.py")
        py_home_c = asm.cstr(py_home_str)
        py_home_os_c = asm.cstr(f"{py_home_str.rstrip('/')}/lib/{ver_tag}/os.py")
        env_pyhome_c = asm.cstr("PYTHONHOME")

        asm.sub_imm(_SP, _SP, 1024)
        asm.mov_sp(22, _SP)
        asm.adrp_add(23, rt_buf)
        asm.movz(24, 0)  # offset / rt_dir length
        asm.label(".pxh_cp1")
        asm.add_reg(_SCR1, 23, 24)
        asm.ldrb(_SCR0, _SCR1, 0)
        asm.cbz32(_SCR0, ".pxh_cat_os")
        asm.add_reg(_SCR2, 22, 24)
        asm.strb(_SCR0, _SCR2, 0)
        asm.add_imm(24, 24, 1)
        asm.cmp_imm(24, 900)
        asm.b_cond("lt", ".pxh_cp1")
        asm.b(".pxh_try_host")

        asm.label(".pxh_cat_os")
        asm.add_reg(25, 22, 24)  # append cursor (keep x24 = rt_dir len)
        asm.adrp_add(_SCR3, os_rel_c)
        asm.label(".pxh_cp2")
        asm.ldrb(_SCR0, _SCR3, 0)
        asm.strb(_SCR0, 25, 0)
        asm.add_imm(_SCR3, _SCR3, 1)
        asm.add_imm(25, 25, 1)
        asm.cbnz32(_SCR0, ".pxh_cp2")

        asm.mov(0, 22)
        asm.movz(1, 0)
        asm.adrp_ldr(_IP0, "imp_access")
        asm.blr(_IP0)
        asm.cbnz32(0, ".pxh_try_host")

        asm.add_reg(_SCR1, 22, 24)
        asm.strb(_XZR, _SCR1, 0)
        asm.label(".pxh_strip_sl")
        asm.cmp_imm(24, 1)
        asm.b_cond("le", ".pxh_set_rt")
        asm.sub_imm(_SCR1, 24, 1)
        asm.add_reg(_SCR2, 22, _SCR1)
        asm.ldrb(_SCR0, _SCR2, 0)
        asm.cmp_imm(_SCR0, ord("/"))
        asm.b_cond("ne", ".pxh_set_rt")
        asm.mov(24, _SCR1)
        asm.strb(_XZR, _SCR2, 0)
        asm.b(".pxh_strip_sl")

        asm.label(".pxh_set_rt")
        asm.adrp_add(0, env_pyhome_c)
        asm.mov(1, 22)
        asm.movz(2, 1)
        asm.adrp_ldr(_IP0, "imp_setenv")
        asm.blr(_IP0)
        asm.b(".pxh_done")

        asm.label(".pxh_try_host")
        asm.adrp_add(0, env_pyhome_c)
        asm.adrp_ldr(_IP0, "imp_getenv")
        asm.blr(_IP0)
        asm.cbz(0, ".pxh_probe_host")
        asm.ldrb(_SCR0, 0, 0)
        asm.cbnz32(_SCR0, ".pxh_done")
        asm.label(".pxh_probe_host")
        asm.adrp_add(0, py_home_os_c)
        asm.movz(1, 0)
        asm.adrp_ldr(_IP0, "imp_access")
        asm.blr(_IP0)
        asm.cbnz32(0, ".pxh_done")
        asm.adrp_add(0, env_pyhome_c)
        asm.adrp_add(1, py_home_c)
        asm.movz(2, 0)
        asm.adrp_ldr(_IP0, "imp_setenv")
        asm.blr(_IP0)

        asm.label(".pxh_done")
        asm.add_imm(_SP, _SP, 1024)
        asm.movz(0, 0)
        self._call_pyapi("Py_InitializeEx")

        asm.label(".boot_py_ready")
        # Prepend _pyfasm_rt_dir_u8 into sys.path if non-empty
        asm.adrp_add(22, rt_buf)
        asm.ldrb(_SCR0, 22, 0)
        asm.cbz32(_SCR0, ".boot_skip_rtpath")
        asm.adrp_add(0, asm.cstr("path"))
        self._call_pyapi("PySys_GetObject")
        asm.cbz(0, ".boot_skip_rtpath")
        asm.mov(23, 0)
        asm.adrp_add(0, rt_buf)
        self._call_pyapi("PyUnicode_FromString")
        asm.cbz(0, ".boot_skip_rtpath")
        asm.mov(24, 0)
        asm.mov(0, 23)
        asm.movz(1, 0)
        asm.mov(2, 24)
        self._call_pyapi("PyList_Insert")
        asm.mov(0, 24)
        asm.bl("_pyfasm_xdecref")
        asm.label(".boot_skip_rtpath")

        # Set sys.executable and sys.argv cleanly on main thread
        asm.adrp_add(21, "_pyfasm_exe_path_u8")
        asm.ldrb(_SCR0, 21, 0)
        asm.cbz32(_SCR0, ".boot_skip_sysexe")
        asm.mov(0, 21)
        self._call_pyapi("PyUnicode_FromString")
        asm.cbz(0, ".boot_skip_sysexe")
        asm.mov(22, 0)
        asm.adrp_add(0, asm.cstr("executable"))
        asm.mov(1, 22)
        self._call_pyapi("PySys_SetObject")
        asm.mov(0, 22)
        asm.bl("_pyfasm_xdecref")
        asm.label(".boot_skip_sysexe")

        asm.movz(0, 0)
        self._call_pyapi("PyList_New")
        asm.cbz(0, ".boot_skip_argv")
        asm.mov(21, 0)  # argv list
        asm.cmp_imm(19, 0)
        asm.b_cond("le", ".boot_argv_fallback")
        asm.cbz(20, ".boot_argv_fallback")
        asm.mov(22, 19)
        asm.cmp_imm(22, 256)
        asm.b_cond("le", ".boot_argv_cnt_ok")
        asm.mov_imm64(22, 256)
        asm.label(".boot_argv_cnt_ok")
        asm.movz(23, 0)
        asm.label(".boot_argv_lp")
        asm.cmp_reg(23, 22)
        asm.b_cond("ge", ".boot_argv_set")
        asm.movz(_SCR4, 3)
        asm.lslv(_SCR0, 23, _SCR4)
        asm.add_reg(_SCR1, 20, _SCR0)
        asm.ldr(0, _SCR1, 0)
        asm.cbz(0, ".boot_argv_set")
        self._call_pyapi("PyUnicode_FromString")
        asm.cbz(0, ".boot_argv_next")
        asm.mov(24, 0)
        asm.mov(0, 21)
        asm.mov(1, 24)
        self._call_pyapi("PyList_Append")
        asm.mov(0, 24)
        asm.bl("_pyfasm_xdecref")
        asm.label(".boot_argv_next")
        asm.add_imm(23, 23, 1)
        asm.b(".boot_argv_lp")

        asm.label(".boot_argv_fallback")
        asm.adrp_add(0, "_pyfasm_exe_path_u8")
        self._call_pyapi("PyUnicode_FromString")
        asm.cbz(0, ".boot_argv_set")
        asm.mov(24, 0)
        asm.mov(0, 21)
        asm.mov(1, 24)
        self._call_pyapi("PyList_Append")
        asm.mov(0, 24)
        asm.bl("_pyfasm_xdecref")

        asm.label(".boot_argv_set")
        asm.adrp_add(0, asm.cstr("argv"))
        asm.mov(1, 21)
        self._call_pyapi("PySys_SetObject")
        asm.mov(0, 21)
        asm.bl("_pyfasm_xdecref")
        asm.label(".boot_skip_argv")

        # Pre-initialize constants & generator/coroutine types on main thread before spawning threads
        asm.bl("_pyfasm_init_consts")
        asm.cbnz(0, ".boot_fatal")
        asm.bl("_pyfasm_init_gen_types")
        asm.cbnz(0, ".boot_fatal")

        # Install in-binary sys.meta_path Finder/Loader for multi-module imports
        asm.bl("_pyfasm_install_metapath")
        asm.cbnz(0, ".boot_fatal")

        # Initialize __main__ module slot + inject __builtins__, then run compiled entry module
        asm.adrp_add(0, asm.cstr("__main__"))
        self._call_pyapi("PyImport_AddModule")
        asm.cbz(0, ".boot_fatal")
        asm.mov(22, 0)
        asm.bl("_pyfasm_xincref")
        asm.adrp_add(_IP0, _mod_slot_label(prog.entry_module))
        asm.str(22, _IP0, 0)
        asm.mov(0, 22)
        self._call_pyapi("PyModule_GetDict")
        asm.cbz(0, ".boot_run_entry")
        asm.mov(22, 0)
        self._call_pyapi("PyEval_GetBuiltins")
        asm.cbz(0, ".boot_run_entry")
        asm.mov(2, 0)
        asm.mov(0, 22)
        asm.adrp_add(1, asm.cstr("__builtins__"))
        self._call_pyapi("PyDict_SetItemString")
        asm.label(".boot_run_entry")

        # Run compiled entry module
        entry_mod_obj = prog.modules[prog.entry_module]
        init_fn_ir = entry_mod_obj.functions[entry_mod_obj.init_func_name].name
        asm.bl(f"_pyfasm_fn_{init_fn_ir}")
        asm.cbz(1, ".boot_after_init")
        self._call_pyapi("PyErr_Print")
        asm.movz(19, 1)
        asm.b(".boot_finalize")

        asm.label(".boot_after_init")
        if entry_mod_obj.auto_call_main and "main" in entry_mod_obj.functions:
            main_fn = entry_mod_obj.functions["main"]
            asm.bl(f"_pyfasm_fn_{main_fn.name}")
            asm.cbz(1, ".boot_ok_exit")
            self._call_pyapi("PyErr_Print")
            asm.movz(19, 1)
            asm.b(".boot_finalize")

        asm.label(".boot_ok_exit")
        asm.movz(19, 0)

        asm.label(".boot_finalize")
        self._load_pyapi_addr(_SCR0, "rpython_startup_code", is_opt=True)
        asm.cbnz(_SCR0, ".boot_skip_fin")
        self._load_pyapi_addr(_SCR0, "Py_FinalizeEx", is_opt=False)
        asm.cbz(_SCR0, ".boot_skip_fin")
        asm.blr(_SCR0)
        asm.label(".boot_skip_fin")
        asm.mov(0, 19)
        asm.b(".boot_do_exit")

        asm.label(".boot_fatal")
        asm.movz(0, 126)

        asm.label(".boot_do_exit")
        asm.adrp_ldr(_IP0, "imp_exit")
        asm.blr(_IP0)

    def compile_program(self, prog: ir.IRProgram) -> None:
        self._asm = ARM64Asm(obj_mode=False)
        self._pystr_objs.clear()
        self._pybytes_objs.clear()
        self._pyint_objs.clear()
        self._pyfloat_objs.clear()
        self._pybool_objs.clear()
        self._use_const_obj_cache = True
        self._func_debug_records.clear()
        self._emit_runtime_helpers()
        for fn in prog.all_functions.values():
            self._emit_function(fn)
        self._emit_sym_tables(prog)
        self._last_source_map = {
            "target": self.target,
            "arch": "aarch64",
            "functions": [
                {
                    "ir_name": rec["ir_name"],
                    "py_name": rec["py_name"],
                    "module_name": rec["module_name"],
                    "source_file": rec["source_file"],
                    "asm_symbol": rec["start_label"],
                    "lines": sorted({ln for _, ln, _ in rec["line_points"]}),
                }
                for rec in self._func_debug_records
            ],
        }

    def generate_linux_arm64_elf(
        self,
        prog: ir.IRProgram,
        python_lib: Optional[Path] = None,
        runtime_rel_dir: str = "_runtime",
    ) -> Tuple[bytes, str]:
        """Compile ``IRProgram`` to an ELF64 ``EM_AARCH64`` executable + ``.s`` listing."""
        py_lib = python_lib if python_lib is not None else Path("/usr/lib/aarch64-linux-gnu/libpython3.12.so.1.0")
        self.compile_program(prog)
        self._emit_boot_and_entry(prog, py_lib, runtime_rel_dir, is_macos=False)
        asm = self._asm

        # Dynamic metadata strings & structures
        interp_bytes = b"/lib/ld-linux-aarch64.so.1\x00"
        dynstr = bytearray(b"\x00")
        def _add_dynstr(s: str) -> int:
            off = len(dynstr)
            dynstr.extend(s.encode("ascii") + b"\x00")
            return off

        s_dl = _add_dynstr("libdl.so.2")
        s_libc = _add_dynstr("libc.so.6")
        imp_syms = ["dlopen", "dlsym", "getenv", "readlink", "exit", "setenv", "access"]
        sym_offs = [_add_dynstr(s) for s in imp_syms]

        # 8 Elf64_Sym entries (NULL + 7 imports), 24 bytes each = 192 bytes
        dynsym = bytearray(b"\x00" * 24)
        for off in sym_offs:
            dynsym.extend(struct.pack("<IBBHQQ", off, (1 << 4) | 2, 0, 0, 0, 0))  # STB_GLOBAL=1, STT_FUNC=2

        # Classic ELF hash: nbuckets=1, nchain=8, bucket=[1], chain=[0,2,3,4,5,6,7,0]
        elf_hash = struct.pack("<11I", 1, 8, 1, 0, 2, 3, 4, 5, 6, 7, 0)
        # Note: Elf64_Hash has (nbuckets, nchain) + buckets[nbuckets] + chains[nchain] = 2+1+8 = 11 u32s
        assert len(elf_hash) == 44

        ehdr_size = 64
        phnum = 5  # PHDR, INTERP, LOAD(RX), LOAD(RW), DYNAMIC
        phdrs_size = phnum * 56
        base_va = 0x400000
        text_pad_base = _align_up(ehdr_size + phdrs_size, 16)
        ro_off_in_load1 = text_pad_base + len(asm.text)
        ro_off_in_load1 = _align_up(ro_off_in_load1, 8)
        ro_va = base_va + ro_off_in_load1

        # Fixed dynamic metadata at end of LOAD(RX)
        dyn_meta_off = _align_up(ro_off_in_load1 + len(asm.rodata), 8)
        interp_off = dyn_meta_off
        hash_off = _align_up(interp_off + len(interp_bytes), 4)
        dynsym_off = _align_up(hash_off + len(elf_hash), 8)
        dynstr_off = dynsym_off + len(dynsym)
        rela_off = _align_up(dynstr_off + len(dynstr), 8)
        rela_size = len(imp_syms) * 24
        load1_filesz = rela_off + rela_size

        # LOAD(RW) aligned on 64KB boundary for p_vaddr % 0x10000 == p_offset % 0x10000
        load2_fileoff = _align_up(load1_filesz, 0x10000)
        load2_vaddr = _align_up(base_va + load1_filesz, 0x10000)
        if load2_vaddr == base_va:
            load2_vaddr += 0x10000

        # .dynamic (11 entries * 16 = 176 bytes) at start of LOAD(RW)
        dyn_vaddr = load2_vaddr
        dyn_size = 11 * 16
        data_off_in_load2 = _align_up(dyn_size, 8)
        data_va = load2_vaddr + data_off_in_load2
        bss_off_in_load2 = _align_up(data_off_in_load2 + len(asm.data), 8)
        bss_va = load2_vaddr + bss_off_in_load2

        text_bytes, ro_bytes, data_bytes, _ = asm.resolve(base_va + text_pad_base, ro_va, data_va, bss_va)

        # Build .rela.dyn pointing into data segment imp_dlopen..imp_access
        imp_labels = ["imp_dlopen", "imp_dlsym", "imp_getenv", "imp_execpath", "imp_exit", "imp_setenv", "imp_access"]
        rela_bytes = bytearray()
        for idx, lbl in enumerate(imp_labels):
            _, loff = asm.labels[lbl]
            rela_bytes.extend(struct.pack("<QQq", data_va + loff, ((idx + 1) << 32) | R_AARCH64_GLOB_DAT, 0))

        dynamic_bytes = struct.pack(
            "<" + "QQ" * 11,
            1, s_dl,
            1, s_libc,
            4, base_va + hash_off,
            5, base_va + dynstr_off,
            6, base_va + dynsym_off,
            10, len(dynstr),
            11, 24,
            7, base_va + rela_off,
            8, len(rela_bytes),
            9, 24,
            0, 0,
        )

        entry_va = base_va + text_pad_base + asm.labels["_pyfasm_entry"][1]
        ehdr = struct.pack(
            "<16sHHIQQQIHHHHHH",
            b"\x7fELF\x02\x01\x01" + b"\x00" * 9,
            2,            # ET_EXEC
            EM_AARCH64,   # 183
            1,
            entry_va,
            ehdr_size,
            0,
            0,
            ehdr_size,
            56,
            phnum,
            0,
            0,
            0,
        )
        load2_filesz = data_off_in_load2 + len(data_bytes)
        load2_memsz = bss_off_in_load2 + max(8, asm.bss_size)
        phdrs = b"".join([
            struct.pack("<IIQQQQQQ", 6, 4, ehdr_size, base_va + ehdr_size, base_va + ehdr_size, phdrs_size, phdrs_size, 8),  # PT_PHDR
            struct.pack("<IIQQQQQQ", 3, 4, interp_off, base_va + interp_off, base_va + interp_off, len(interp_bytes), len(interp_bytes), 1),  # PT_INTERP
            struct.pack("<IIQQQQQQ", 1, 5, 0, base_va, base_va, load1_filesz, load1_filesz, 0x10000),  # PT_LOAD RX
            struct.pack("<IIQQQQQQ", 1, 6, load2_fileoff, load2_vaddr, load2_vaddr, load2_filesz, load2_memsz, 0x10000),  # PT_LOAD RW
            struct.pack("<IIQQQQQQ", 2, 6, load2_fileoff, dyn_vaddr, dyn_vaddr, dyn_size, dyn_size, 8),  # PT_DYNAMIC
        ])

        img = bytearray(ehdr + phdrs)
        img.extend(b"\x00" * (text_pad_base - len(img)))
        img.extend(text_bytes)
        img.extend(b"\x00" * (ro_off_in_load1 - len(img)))
        img.extend(ro_bytes)
        img.extend(b"\x00" * (interp_off - len(img)))
        img.extend(interp_bytes)
        img.extend(b"\x00" * (hash_off - len(img)))
        img.extend(elf_hash)
        img.extend(b"\x00" * (dynsym_off - len(img)))
        img.extend(dynsym)
        img.extend(dynstr)
        img.extend(b"\x00" * (rela_off - len(img)))
        img.extend(rela_bytes)
        img.extend(b"\x00" * (load2_fileoff - len(img)))
        img.extend(dynamic_bytes)
        img.extend(b"\x00" * (data_off_in_load2 - len(dynamic_bytes)))
        img.extend(data_bytes)
        return bytes(img), asm.emit_asm("linux-arm64")

    def generate_macos_arm64_macho(
        self,
        prog: ir.IRProgram,
        python_lib: Optional[Path] = None,
        runtime_rel_dir: str = "_runtime",
    ) -> Tuple[bytes, str]:
        """Compile ``IRProgram`` to 16KB-aligned Apple Silicon Mach-O ARM64 executable."""
        py_lib = python_lib if python_lib is not None else Path("/Library/Frameworks/Python.framework/Python")
        self.compile_program(prog)
        self._emit_boot_and_entry(prog, py_lib, runtime_rel_dir, is_macos=True)
        asm = self._asm

        page_align = 0x4000  # 16KB on Apple Silicon
        text_vmaddr = 0x100000000
        # Reserve 4KB header space inside __TEXT (commands padded below 0x1000 or 0x4000 if needed)
        hdr_pad = 0x1000
        text_sec_off = hdr_pad
        ro_sec_off = _align_up(text_sec_off + len(asm.text), 16)
        text_filesize = _align_up(ro_sec_off + len(asm.rodata), page_align)

        data_fileoff = text_filesize
        data_vmaddr = text_vmaddr + data_fileoff
        bss_off_in_data = _align_up(len(asm.data), 16)
        data_filesize = _align_up(bss_off_in_data, page_align)
        data_vmsize = _align_up(bss_off_in_data + max(16, asm.bss_size), page_align)

        text_bytes, ro_bytes, data_bytes, rebase_offs = asm.resolve(
            text_vmaddr + text_sec_off,
            text_vmaddr + ro_sec_off,
            data_vmaddr,
            data_vmaddr + bss_off_in_data,
        )

        # Build LC_DYLD_INFO_ONLY rebase + bind bytecode
        rebase_bc = bytearray()
        if rebase_offs:
            rebase_bc.append(0x11)  # SET_TYPE_IMM(POINTER)
            for off in sorted(rebase_offs):
                rebase_bc.append(0x22)  # SET_SEGMENT_AND_OFFSET_ULEB(seg=2(__DATA))
                rebase_bc.extend(_uleb128(off))
                rebase_bc.append(0x51)  # DO_REBASE_IMM_TIMES(1)
        rebase_bc.append(0x00)  # DONE

        imp_pairs = [
            ("_dlopen", "imp_dlopen"),
            ("_dlsym", "imp_dlsym"),
            ("_getenv", "imp_getenv"),
            ("__NSGetExecutablePath", "imp_execpath"),
            ("_exit", "imp_exit"),
            ("_setenv", "imp_setenv"),
            ("_access", "imp_access"),
        ]
        bind_bc = bytearray()
        bind_bc.append(0x11)  # SET_DYLIB_ORDINAL_IMM(1 -> libSystem.B.dylib)
        bind_bc.append(0x51)  # SET_TYPE_IMM(POINTER)
        for sym_name, lbl in imp_pairs:
            _, off = asm.labels[lbl]
            bind_bc.append(0x40)  # SET_SYMBOL_TRAILING_FLAGS_IMM(0)
            bind_bc.extend(sym_name.encode("ascii") + b"\x00")
            bind_bc.append(0x72)  # SET_SEGMENT_AND_OFFSET_ULEB(seg=2(__DATA))
            bind_bc.extend(_uleb128(off))
            bind_bc.append(0x90)  # DO_BIND
        bind_bc.append(0x00)  # DONE

        linkedit_fileoff = data_fileoff + data_filesize
        linkedit_vmaddr = data_vmaddr + data_vmsize
        rebase_off = linkedit_fileoff
        bind_off = _align_up(rebase_off + len(rebase_bc), 8)
        codesig_off = _align_up(bind_off + len(bind_bc), 16)

        # Build load commands
        def _seg_cmd(name: str, vm: int, vsz: int, foff: int, fsz: int, maxp: int, initp: int, sects: List[bytes]) -> bytes:
            hdr = struct.pack(
                "<II16sQQQQIIII",
                0x19,  # LC_SEGMENT_64
                72 + len(sects) * 80,
                name.encode("ascii"),
                vm,
                vsz,
                foff,
                fsz,
                maxp,
                initp,
                len(sects),
                0,
            )
            return hdr + b"".join(sects)

        def _sec(sname: str, seg: str, addr: int, sz: int, off: int, align_log2: int, flags: int) -> bytes:
            return struct.pack(
                "<16s16sQQIIIIIIII",
                sname.encode("ascii"),
                seg.encode("ascii"),
                addr,
                sz,
                off,
                align_log2,
                0,
                0,
                flags,
                0,
                0,
                0,
            )

        sec_text = _sec("__text", "__TEXT", text_vmaddr + text_sec_off, len(text_bytes), text_sec_off, 2, 0x80000400)
        sec_ro = _sec("__const", "__TEXT", text_vmaddr + ro_sec_off, len(ro_bytes), ro_sec_off, 3, 0x0)
        sec_data = _sec("__data", "__DATA", data_vmaddr, len(data_bytes), data_fileoff, 3, 0x0)
        sec_bss = _sec("__bss", "__DATA", data_vmaddr + bss_off_in_data, max(16, asm.bss_size), 0, 3, 0x1)  # S_ZEROFILL

        dylinker_str = b"/usr/lib/dyld\x00"
        dylinker_sz = _align_up(12 + len(dylinker_str), 8)
        lc_dylinker = struct.pack("<III", 0xE, dylinker_sz, 12) + dylinker_str.ljust(dylinker_sz - 12, b"\x00")

        dylib_str = b"/usr/lib/libSystem.B.dylib\x00"
        dylib_sz = _align_up(24 + len(dylib_str), 8)
        lc_dylib = struct.pack("<IIIIII", 0xC, dylib_sz, 24, 2, 0x10000, 0x10000) + dylib_str.ljust(dylib_sz - 24, b"\x00")

        lc_dyld_info = struct.pack(
            "<IIIIIIIIIIII",
            0x80000022,  # LC_DYLD_INFO_ONLY
            48,
            rebase_off,
            len(rebase_bc),
            bind_off,
            len(bind_bc),
            0, 0, 0, 0, 0, 0,
        )
        lc_symtab = struct.pack("<IIIIII", 0x2, 24, 0, 0, 0, 0)
        entry_fileoff = text_sec_off + asm.labels["_pyfasm_entry"][1]
        lc_main = struct.pack("<IIQQ", 0x80000028, 24, entry_fileoff, 0)
        lc_build = struct.pack("<IIIIII", 0x32, 24, 1, 0x000B0000, 0x000E0000, 0)

        # Placeholder LC_CODE_SIGNATURE size computed after prefix build
        # Assemble image up to codesig_off first with placeholder __LINKEDIT size, then finalize
        temp_cmds = [
            _seg_cmd("__PAGEZERO", 0, text_vmaddr, 0, 0, 0, 0, []),
            _seg_cmd("__TEXT", text_vmaddr, text_filesize, 0, text_filesize, 7, 5, [sec_text, sec_ro]),
            _seg_cmd("__DATA", data_vmaddr, data_vmsize, data_fileoff, data_filesize, 7, 3, [sec_data, sec_bss]),
            _seg_cmd("__LINKEDIT", linkedit_vmaddr, page_align, linkedit_fileoff, page_align, 7, 1, []),
            lc_dyld_info,
            lc_symtab,
            lc_dylinker,
            lc_main,
            lc_build,
            lc_dylib,
            struct.pack("<IIII", 0x1D, 16, codesig_off, 0),
        ]
        # Compute exact CodeDirectory size by sizing prefix up to codesig_off
        assert 32 + sum(len(c) for c in temp_cmds) <= hdr_pad
        prefix_no_cs_sz = codesig_off
        n_slots = (prefix_no_cs_sz + 4095) // 4096
        cs_blob_sz = 20 + 88 + len(b"pyfasm-arm64\x00") + n_slots * 32
        linkedit_filesize = _align_up((codesig_off - linkedit_fileoff) + cs_blob_sz, 16)
        linkedit_vmsize = _align_up(linkedit_filesize, page_align)

        temp_cmds[3] = _seg_cmd("__LINKEDIT", linkedit_vmaddr, linkedit_vmsize, linkedit_fileoff, linkedit_filesize, 7, 1, [])
        temp_cmds[-1] = struct.pack("<IIII", 0x1D, 16, codesig_off, cs_blob_sz)
        cmd_bytes = b"".join(temp_cmds)
        mhdr = struct.pack(
            "<8I",
            0xFEEDFACF,
            CPU_TYPE_ARM64,
            CPU_SUBTYPE_ARM64_ALL,
            2,  # MH_EXECUTE
            len(temp_cmds),
            len(cmd_bytes),
            0x00200085,  # MH_NOUNDEFS | MH_DYLDLINK | MH_TWOLEVEL | MH_PIE
            0,
        )
        prefix = bytearray(mhdr + cmd_bytes)
        prefix.extend(b"\x00" * (text_sec_off - len(prefix)))
        prefix.extend(text_bytes)
        prefix.extend(b"\x00" * (ro_sec_off - len(prefix)))
        prefix.extend(ro_bytes)
        prefix.extend(b"\x00" * (data_fileoff - len(prefix)))
        prefix.extend(data_bytes)
        prefix.extend(b"\x00" * (rebase_off - len(prefix)))
        prefix.extend(rebase_bc)
        prefix.extend(b"\x00" * (bind_off - len(prefix)))
        prefix.extend(bind_bc)
        prefix.extend(b"\x00" * (codesig_off - len(prefix)))

        cs_blob = _pack_macho_code_signature(bytes(prefix), text_filesize, ident="pyfasm-arm64")
        assert len(cs_blob) == cs_blob_sz
        full_img = bytes(prefix) + cs_blob
        pad_tail = (linkedit_fileoff + linkedit_filesize) - len(full_img)
        if pad_tail > 0:
            full_img += b"\x00" * pad_tail
        return full_img, asm.emit_asm("macos-arm64")

    def generate_obj(self, mod: ir.IRModule, target: str = "linux-arm64") -> Tuple[bytes, str]:
        """Emit relocatable ``EM_AARCH64`` ELF64 ``.o`` or ``CPU_TYPE_ARM64`` Mach-O ``.o``."""
        norm = self._norm_target(target)
        self._asm = ARM64Asm(obj_mode=True)
        self._pystr_objs.clear()
        self._pybytes_objs.clear()
        self._pyint_objs.clear()
        self._pyfloat_objs.clear()
        self._pybool_objs.clear()
        self._use_const_obj_cache = False
        self._func_debug_records.clear()
        for s in _PYAPI_SYMBOLS:
            self._asm.declare_extern(f"pyapi_{s}")
        self._asm.declare_extern("_pyapi_table")
        self._asm.declare_extern("_pyapi_opt_table")
        self._asm.declare_extern(_mod_slot_label(mod.name))
        self._emit_runtime_helpers()
        for fn in mod.functions.values():
            self._emit_function(fn)
        prog_single = ir.IRProgram(modules={mod.name: mod}, entry_module=mod.name, all_functions=dict(mod.functions))
        self._emit_sym_tables(prog_single)
        asm = self._asm
        tb, rb, db, _ = asm.resolve(0, 0, 0, 0)

        if norm == "linux-arm64":
            # Minimal valid relocatable ET_REL ELF64 (EM_AARCH64 = 183) with .text/.rodata/.data/.symtab/.strtab/.shstrtab
            shstrtab = bytearray(b"\x00")
            def _shs(n: str) -> int:
                o = len(shstrtab)
                shstrtab.extend(n.encode("ascii") + b"\x00")
                return o
            sh_text, sh_ro, sh_data, sh_sym, sh_str, sh_shstr = (
                _shs(".text"), _shs(".rodata"), _shs(".data"), _shs(".symtab"), _shs(".strtab"), _shs(".shstrtab")
            )
            strtab = bytearray(b"\x00")
            syms = [b"\x00" * 24]
            for fn in mod.functions.values():
                nm = f"_pyfasm_fn_{fn.name}"
                noff = len(strtab)
                strtab.extend(nm.encode("ascii") + b"\x00")
                val = asm.labels[nm][1]
                syms.append(struct.pack("<IBBHQQ", noff, (1 << 4) | 2, 0, 1, val, 0))
            off_text = 64
            off_ro = _align_up(off_text + len(tb), 8)
            off_data = _align_up(off_ro + len(rb), 8)
            off_sym = _align_up(off_data + len(db), 8)
            sym_bytes = b"".join(syms)
            off_str = off_sym + len(sym_bytes)
            off_shstr = off_str + len(strtab)
            off_shdrs = _align_up(off_shstr + len(shstrtab), 8)
            ehdr = struct.pack(
                "<16sHHIQQQIHHHHHH",
                b"\x7fELF\x02\x01\x01" + b"\x00" * 9,
                1, EM_AARCH64, 1, 0, 0, off_shdrs, 0, 64, 0, 0, 64, 7, 6,
            )
            shdrs = b"".join([
                struct.pack("<IIQQQQIIQQ", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
                struct.pack("<IIQQQQIIQQ", sh_text, 1, 6, 0, off_text, len(tb), 0, 0, 4, 0),
                struct.pack("<IIQQQQIIQQ", sh_ro, 1, 2, 0, off_ro, len(rb), 0, 0, 8, 0),
                struct.pack("<IIQQQQIIQQ", sh_data, 1, 3, 0, off_data, len(db), 0, 0, 8, 0),
                struct.pack("<IIQQQQIIQQ", sh_sym, 2, 0, 0, off_sym, len(sym_bytes), 5, 1, 8, 24),
                struct.pack("<IIQQQQIIQQ", sh_str, 3, 0, 0, off_str, len(strtab), 0, 0, 1, 0),
                struct.pack("<IIQQQQIIQQ", sh_shstr, 3, 0, 0, off_shstr, len(shstrtab), 0, 0, 1, 0),
            ])
            buf = bytearray(ehdr)
            buf.extend(b"\x00" * (off_text - len(buf))); buf.extend(tb)
            buf.extend(b"\x00" * (off_ro - len(buf))); buf.extend(rb)
            buf.extend(b"\x00" * (off_data - len(buf))); buf.extend(db)
            buf.extend(b"\x00" * (off_sym - len(buf))); buf.extend(sym_bytes)
            buf.extend(strtab)
            buf.extend(shstrtab)
            buf.extend(b"\x00" * (off_shdrs - len(buf))); buf.extend(shdrs)
            return bytes(buf), asm.emit_asm("linux-arm64")

        # Relocatable MH_OBJECT Mach-O ARM64 (`CPU_TYPE_ARM64`)
        text_off = _align_up(32 + 72 + 240 + 24, 16)
        ro_off = _align_up(text_off + len(tb), 8)
        data_off = _align_up(ro_off + len(rb), 8)
        strtab = bytearray(b"\x00")
        nlist = bytearray()
        for fn in mod.functions.values():
            nm = f"__pyfasm_fn_{fn.name}"
            soff = len(strtab)
            strtab.extend(nm.encode("ascii") + b"\x00")
            val = asm.labels[f"_pyfasm_fn_{fn.name}"][1]
            nlist.extend(struct.pack("<IBBHQ", soff, 0x0F, 1, 0, val))  # N_SECT | N_EXT
        sym_off = _align_up(data_off + len(db), 8)
        str_off = sym_off + len(nlist)
        def _obj_sec(sn: str, sg: str, addr: int, sz: int, off: int, fl: int) -> bytes:
            return struct.pack("<16s16sQQIIIIIIII", sn.encode(), sg.encode(), addr, sz, off, 2, 0, 0, fl, 0, 0, 0)
        secs = b"".join([
            _obj_sec("__text", "__TEXT", 0, len(tb), text_off, 0x80000400),
            _obj_sec("__const", "__TEXT", len(tb), len(rb), ro_off, 0),
            _obj_sec("__data", "__DATA", len(tb) + len(rb), len(db), data_off, 0),
        ])
        seg_cmd = struct.pack("<II16sQQQQIIII", 0x19, 72 + len(secs), b"", 0, len(tb) + len(rb) + len(db), text_off, (data_off + len(db)) - text_off, 7, 7, 3, 0) + secs
        sym_cmd = struct.pack("<IIIIII", 0x2, 24, sym_off, len(mod.functions), str_off, len(strtab))
        hdr = struct.pack("<8I", 0xFEEDFACF, CPU_TYPE_ARM64, CPU_SUBTYPE_ARM64_ALL, 1, 2, len(seg_cmd) + len(sym_cmd), 0, 0)
        out = bytearray(hdr + seg_cmd + sym_cmd)
        out.extend(b"\x00" * (text_off - len(out))); out.extend(tb)
        out.extend(b"\x00" * (ro_off - len(out))); out.extend(rb)
        out.extend(b"\x00" * (data_off - len(out))); out.extend(db)
        out.extend(b"\x00" * (sym_off - len(out))); out.extend(nlist)
        out.extend(strtab)
        return bytes(out), asm.emit_asm("macos-arm64")


def combine_universal_macho(slices: Sequence[Tuple[int, int, bytes]]) -> bytes:
    """Combine thin Mach-O slices ``[(cputype, cpusubtype, raw_bytes), ...]`` into a FAT Mach-O (``0xCAFEBABE``)."""
    if not slices:
        raise ValueError("At least one Mach-O slice is required for Universal binary.")
    nfat = len(slices)
    align_pow = 14  # 16KB page alignment required for ARM64 on Apple Silicon
    align_bytes = 1 << align_pow
    hdr_end = 8 + nfat * 20
    cursor = _align_up(hdr_end, align_bytes)
    fat_arches = bytearray()
    payload = bytearray(b"\x00" * (cursor - hdr_end))
    for cputype, cpusubtype, blob in slices:
        fat_arches.extend(struct.pack(">IIIII", cputype, cpusubtype, cursor, len(blob), align_pow))
        payload.extend(blob)
        next_cur = _align_up(cursor + len(blob), align_bytes)
        if next_cur > cursor + len(blob):
            payload.extend(b"\x00" * (next_cur - (cursor + len(blob))))
        cursor = next_cur
    fat_hdr = struct.pack(">II", 0xCAFEBABE, nfat)
    return fat_hdr + bytes(fat_arches) + bytes(payload)


def create_macos_app_bundle(
    app_bundle_dir: Path,
    executable_name: str,
    executable_path: Optional[Path] = None,
    executable_bytes: Optional[bytes] = None,
    bundle_id: str = "org.pyfasm.app",
    bundle_version: str = "1.0.0",
    runtime_src_dir: Optional[Path] = None,
    icon_path: Optional[Path] = None,
) -> Path:
    """Create a standard Apple macOS ``.app`` bundle with ``Info.plist``, ``PkgInfo``, ``Contents/MacOS`` & ``Resources``."""
    app_dir = Path(app_bundle_dir)
    contents = app_dir / "Contents"
    macos_dir = contents / "MacOS"
    res_dir = contents / "Resources"
    macos_dir.mkdir(parents=True, exist_ok=True)
    res_dir.mkdir(parents=True, exist_ok=True)

    bin_dst = macos_dir / executable_name
    if executable_bytes is not None:
        bin_dst.write_bytes(executable_bytes)
    elif executable_path is not None and executable_path.is_file():
        shutil.copy2(executable_path, bin_dst)
    else:
        raise ValueError("Either executable_bytes or valid executable_path must be supplied")
    try:
        bin_dst.chmod(0o755)
    except OSError:
        pass

    icon_entry = ""
    if icon_path is not None and icon_path.is_file():
        dst_icon = res_dir / icon_path.name
        shutil.copy2(icon_path, dst_icon)
        icon_entry = f"    <key>CFBundleIconFile</key>\n    <string>{icon_path.name}</string>\n"

    if runtime_src_dir is not None and runtime_src_dir.is_dir():
        rt_dst = res_dir / "_runtime"
        if rt_dst.exists():
            shutil.rmtree(rt_dst)
        shutil.copytree(runtime_src_dir, rt_dst)

    plist = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        "    <key>CFBundleDevelopmentRegion</key>\n"
        "    <string>en</string>\n"
        "    <key>CFBundleExecutable</key>\n"
        f"    <string>{executable_name}</string>\n"
        "    <key>CFBundleIdentifier</key>\n"
        f"    <string>{bundle_id}</string>\n"
        "    <key>CFBundleName</key>\n"
        f"    <string>{executable_name}</string>\n"
        "    <key>CFBundlePackageType</key>\n"
        "    <string>APPL</string>\n"
        "    <key>CFBundleShortVersionString</key>\n"
        f"    <string>{bundle_version}</string>\n"
        "    <key>CFBundleVersion</key>\n"
        f"    <string>{bundle_version}</string>\n"
        f"{icon_entry}"
        "    <key>LSMinimumSystemVersion</key>\n"
        "    <string>11.0</string>\n"
        "    <key>NSHighResolutionCapable</key>\n"
        "    <true/>\n"
        "</dict>\n"
        "</plist>\n"
    )
    (contents / "Info.plist").write_text(plist, encoding="utf-8")
    (contents / "PkgInfo").write_text("APPL????", encoding="ascii")
    return app_dir
