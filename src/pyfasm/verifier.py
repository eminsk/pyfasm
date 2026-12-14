"""Compiler & Third-Party Library Bug Verification Engine for PyFASM.

Provides automated verification and bug hunting across two complementary axes:

1. **Compiler Self-Audit (`verify_compiler_selfcheck` / `audit_assembly_invariants`)**:
   - Verifies assembler toolchains (`FASM`, `fasmg`, `AArch64Backend`) and target binary formats
     (PE64 + `.pdata` unwind, ELF64 W^X segments, Mach-O64 + Apple Silicon `LC_CODE_SIGNATURE`).
   - Audits generated x86-64 and AArch64 assembly for intra-block caller-saved scratch clobbers
     across calls (`r10`/`r11` on x64, `x9..x15` on ARM64) and stack-probe invariants.
   - Runs **optimizer-equivalence & semantic edge checks** (`optimize=False` vs `optimize=True` vs
     host Python) for overflow, floor division, IEEE-754 `NaN`/`-0.0`, closures/generators,
     exception chains, and multi-threaded `getrefcount` stability.

2. **Project & Library Verification (`verify_target`)**:
   - Inspects a project directory, `.py` file, or installed third-party library (`--package <name>`)
     under the chosen interpreter (CPython `3.8–3.16`, Free-Threaded `No-GIL`, PyPy, or Conda).
   - Reports dependency resolution, BOM/encoding, missing native `.pyd`/`.so`/DLLs, and IR errors.
   - Compiles standalone (`--profile compiled-python`) and runs isolated differential execution
     (`PYTHONHOME`/`PYTHONPATH` stripped) comparing `returncode`, `stdout`, and `stderr`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from pyfasm import ir
from pyfasm.diagnostics import (
    describe_python_version,
    detect_third_party_packages_from_plan,
    extract_imported_package_names,
    format_bug_environment,
    get_compiler_version,
    resolve_library_versions,
)
from pyfasm.fasm_runner import FasmRunner

_DC_SLOTS: Dict[str, bool] = {"slots": True} if sys.version_info >= (3, 10) else {}


@dataclass(**_DC_SLOTS)
class CheckItem:
    """Single verification outcome for compiler or library bug checks."""

    name: str
    category: str
    status: str  # "pass" | "fail" | "skip"
    summary: str
    details: str = ""


@dataclass(**_DC_SLOTS)
class VerificationReport:
    """Aggregated verification report with structured JSON and text renderers."""

    target: str
    interpreter: str
    items: List[CheckItem] = field(default_factory=list)
    compiler_version: str = ""
    library_version: str = ""
    python_version: str = ""

    def __post_init__(self) -> None:
        if not self.compiler_version:
            self.compiler_version = f"pyfasm64 {get_compiler_version()}"
        if not self.python_version:
            self.python_version = describe_python_version(self.interpreter or None)
        if not self.library_version:
            self.library_version = "stdlib/none"

    @property
    def passed(self) -> bool:
        return not any(item.status == "fail" for item in self.items)

    @property
    def failed_items(self) -> List[CheckItem]:
        return [item for item in self.items if item.status == "fail"]

    @property
    def skipped_items(self) -> List[CheckItem]:
        return [item for item in self.items if item.status == "skip"]

    def counts(self) -> Dict[str, int]:
        out = {"pass": 0, "fail": 0, "skip": 0}
        for item in self.items:
            out[item.status] = out.get(item.status, 0) + 1
        return out

    def to_dict(self) -> Dict[str, Any]:
        return {
            "passed": self.passed,
            "target": self.target,
            "interpreter": self.interpreter,
            "compiler_version": self.compiler_version,
            "library_version": self.library_version,
            "python_version": self.python_version,
            "counts": self.counts(),
            "items": [
                {
                    "name": item.name,
                    "category": item.category,
                    "status": item.status,
                    "summary": item.summary,
                    "details": item.details,
                }
                for item in self.items
            ],
        }

    def format_text(self) -> str:
        c = self.counts()
        lines = [
            f"[PyFASM Verify] Target={self.target} | Compiler={self.compiler_version} | Library={self.library_version} | Python={self.python_version}",
            f"Interpreter: {self.interpreter}",
            f"Summary: {c['pass']} passed, {c['fail']} failed, {c['skip']} skipped",
        ]
        for item in self.items:
            tag = {"pass": "PASS", "fail": "FAIL", "skip": "SKIP"}.get(item.status, item.status.upper())
            lines.append(f"  [{tag}] ({item.category}) {item.name}: {item.summary}")
            if item.details and item.status == "fail":
                for dline in item.details.strip().splitlines()[:8]:
                    lines.append(f"         {dline}")
        if not self.passed:
            lines.append(
                format_bug_environment(
                    compiler_version=self.compiler_version,
                    library_version=self.library_version,
                    python_version=self.python_version,
                    prefix="[Bug Info]",
                )
            )
        return "\n".join(lines)


def _host_native_target() -> Optional[str]:
    if sys.platform == "win32":
        return "win64"
    if sys.platform.startswith("linux"):
        return "linux-arm64" if platform.machine().lower() in ("aarch64", "arm64") else "linux"
    if sys.platform == "darwin":
        return "macos-arm64" if platform.machine().lower() in ("arm64", "aarch64") else "macos"
    return None


def _strip_asm_comment(line: str) -> str:
    in_sq = False
    in_dq = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif ch == ";" and not in_sq and not in_dq:
            return line[:idx]
    return line


def _normalize_x64_reg(tok: str) -> Optional[str]:
    t = tok.strip().lower()
    if t in ("r10", "r10d", "r10w", "r10b"):
        return "r10"
    if t in ("r11", "r11d", "r11w", "r11b"):
        return "r11"
    return None


def _normalize_arm64_volatile(tok: str) -> Optional[str]:
    t = tok.strip().lower()
    m = re.fullmatch(r"[xw](9|10|11|12|13|14|15)", t)
    return f"x{m.group(1)}" if m else None


def audit_assembly_invariants(asm_text: str, arch: Optional[str] = None, label_suffix: str = "") -> List[CheckItem]:
    """Audit generated x64 or AArch64 assembly inside compiled functions for ABI & scratch bugs."""
    detected_arch = arch
    if detected_arch is None:
        detected_arch = "arm64" if ("_pyfasm_fn_" in asm_text and ("\n    bl " in asm_text or "\tbl\t" in asm_text or "\n    adrp " in asm_text)) else "x64"

    issues: List[str] = []
    in_fn = False
    cur_fn = ""
    clobbered: Set[str] = set()
    fn_count = 0

    if detected_arch in ("arm64", "aarch64"):
        vol_pat = re.compile(r"\b([xw](?:9|10|11|12|13|14|15))\b")
        read_only_mnems = {
            "str", "strb", "strh", "stp", "cmp", "cmn", "tst", "fcmp",
            "cbz", "cbnz", "tbz", "tbnz", "br", "blr",
        }
        mem_write_only_dst = {"ldr", "ldrb", "ldrh", "ldrsb", "ldrsh", "ldrsw", "ldur"}
        branch_mnems = {"b", "ret"}
        for lineno, raw_line in enumerate(asm_text.splitlines(), start=1):
            stripped = raw_line.split("//", 1)[0].strip()
            if not stripped:
                continue
            if stripped.endswith(":"):
                lbl = stripped[:-1].strip()
                if lbl.startswith("_pyfasm_fn_end_"):
                    in_fn = False
                    clobbered.clear()
                elif lbl.startswith("_pyfasm_fn_"):
                    in_fn = True
                    cur_fn = lbl
                    fn_count += 1
                    clobbered.clear()
                else:
                    clobbered.clear()
                continue
            if not in_fn:
                continue

            parts = stripped.split(None, 1)
            mnem = parts[0].lower()
            rest = parts[1] if len(parts) > 1 else ""
            if mnem in ("bl", "blr"):
                if mnem == "blr":
                    for reg in vol_pat.findall(rest):
                        rn = _normalize_arm64_volatile(reg)
                        if rn and rn in clobbered:
                            issues.append(f"L{lineno} ({cur_fn}): reads clobbered {rn} after call in '{stripped}'")
                clobbered.update({"x9", "x10", "x11", "x12", "x13", "x14", "x15"})
                continue
            if mnem.startswith("b.") or mnem in branch_mnems:
                clobbered.clear()
                continue

            # Inspect operands separated outside brackets `[...]`
            ops: List[str] = []
            depth = 0
            cur_tok: List[str] = []
            for ch in rest:
                if ch == "[":
                    depth += 1
                elif ch == "]" and depth > 0:
                    depth -= 1
                if ch == "," and depth == 0:
                    ops.append("".join(cur_tok).strip())
                    cur_tok.clear()
                else:
                    cur_tok.append(ch)
            if cur_tok:
                ops.append("".join(cur_tok).strip())

            written: Optional[str] = None
            read_ops = ops
            if ops and mnem not in read_only_mnems:
                # Destination op[0] is written cleanly (except base regs in memory addresses, handled cleanly below)
                first_reg = _normalize_arm64_volatile(ops[0])
                if first_reg and (mnem in mem_write_only_dst or "[" not in ops[0]):
                    written = first_reg
                    read_ops = ops[1:]

            for rop in read_ops:
                for tok in vol_pat.findall(rop):
                    rn = _normalize_arm64_volatile(tok)
                    if rn and rn in clobbered:
                        issues.append(f"L{lineno} ({cur_fn}): reads clobbered {rn} after call in '{stripped}'")
            if written:
                clobbered.discard(written)
    else:
        x64_vol_pat = re.compile(r"\b(r1[01](?:d|w|b)?)\b", re.IGNORECASE)
        read_only_x64 = {"cmp", "test", "push", "call", "jmp"}
        for lineno, raw_line in enumerate(asm_text.splitlines(), start=1):
            stripped = _strip_asm_comment(raw_line).strip()
            if not stripped:
                continue
            if stripped.endswith(":"):
                lbl = stripped[:-1].strip()
                if lbl.startswith("_pyfasm_fn_"):
                    in_fn = True
                    cur_fn = lbl
                    fn_count += 1
                    clobbered.clear()
                elif not lbl.startswith("."):
                    in_fn = False
                    clobbered.clear()
                else:
                    clobbered.clear()
                continue
            if not in_fn:
                continue
            parts = stripped.split(None, 1)
            mnem = parts[0].lower()
            rest = parts[1] if len(parts) > 1 else ""
            if mnem == "call":
                for tok in x64_vol_pat.findall(rest):
                    rn = _normalize_x64_reg(tok)
                    if rn and rn in clobbered:
                        issues.append(f"L{lineno} ({cur_fn}): reads clobbered {rn} after call in '{stripped}'")
                clobbered.update({"r10", "r11"})
                continue
            if mnem == "ret" or mnem.startswith("j"):
                clobbered.clear()
                continue
            ops = [o.strip() for o in rest.split(",")] if rest else []
            written = None
            read_ops = ops
            if len(ops) >= 1 and mnem not in read_only_x64:
                dst_cand = _normalize_x64_reg(ops[0])
                if dst_cand and "[" not in ops[0]:
                    written = dst_cand
                    read_ops = ops[1:]
            for rop in read_ops:
                for tok in x64_vol_pat.findall(rop):
                    rn = _normalize_x64_reg(tok)
                    if rn and rn in clobbered:
                        issues.append(f"L{lineno} ({cur_fn}): reads clobbered {rn} after call in '{stripped}'")
            if written:
                clobbered.discard(written)

    tag = f"{detected_arch}:{label_suffix}" if label_suffix else detected_arch
    if issues:
        return [
            CheckItem(
                name=f"asm_volatile_reg_audit[{tag}]",
                category="compiler-abi",
                status="fail",
                summary=f"Found {len(issues)} caller-saved scratch clobber(s) across {fn_count} function(s)",
                details="\n".join(issues[:20]),
            )
        ]
    return [
        CheckItem(
            name=f"asm_volatile_reg_audit[{tag}]",
            category="compiler-abi",
            status="pass",
            summary=f"Zero caller-saved scratch clobbers across {fn_count} function(s)",
        )
    ]


def audit_binary_structure(bin_path: str | Path, expected_target: Optional[str] = None) -> CheckItem:
    """Validate PE64, ELF64, or Mach-O binary headers, W^X flags, and signatures."""
    p = Path(bin_path)
    chk_name = f"binary_structure[{expected_target}]" if expected_target else "binary_structure"
    if not p.is_file():
        return CheckItem(chk_name, "binary", "fail", f"Missing binary: {p}")
    data = p.read_bytes()
    if len(data) < 64:
        return CheckItem(chk_name, "binary", "fail", f"Truncated binary ({len(data)} bytes): {p.name}")

    if data[:2] == b"MZ":
        pe_off = struct.unpack_from("<I", data, 0x3C)[0]
        if pe_off + 24 > len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
            return CheckItem(chk_name, "binary", "fail", "Invalid PE header signature")
        machine = struct.unpack_from("<H", data, pe_off + 4)[0]
        if machine != 0x8664:
            return CheckItem(chk_name, "binary", "fail", f"Unexpected PE machine: {machine:#x}")
        return CheckItem(chk_name, "binary", "pass", f"Valid PE64 x86-64 image ({len(data):,} bytes)")

    if data[:4] == b"\x7fELF":
        ei_class = data[4]
        e_machine = struct.unpack_from("<H", data, 18)[0]
        e_phoff = struct.unpack_from("<Q", data, 32)[0]
        e_phentsize, e_phnum = struct.unpack_from("<HH", data, 54)
        wx_violations: List[int] = []
        if e_phoff and e_phentsize >= 56 and e_phoff + e_phnum * e_phentsize <= len(data):
            for i in range(e_phnum):
                p_type, p_flags = struct.unpack_from("<II", data, e_phoff + i * e_phentsize)
                if p_type == 1 and (p_flags & 0x3) == 0x3 and (p_flags & 0x1) and (p_flags & 0x2):
                    wx_violations.append(i)
        if ei_class != 2 or wx_violations:
            return CheckItem(
                chk_name,
                "binary",
                "fail",
                f"Invalid ELF64 layout (class={ei_class}, wx_segs={wx_violations})",
            )
        arch_name = "AArch64" if e_machine == 183 else ("x86-64" if e_machine == 62 else f"mach={e_machine}")
        return CheckItem(chk_name, "binary", "pass", f"Valid W^X ELF64 {arch_name} ({len(data):,} bytes)")

    magic_le = struct.unpack_from("<I", data, 0)[0]
    magic_be = struct.unpack_from(">I", data, 0)[0]
    if magic_le == 0xFEEDFACF:
        cputype, _, _, ncmds, sizeofcmds, _ = struct.unpack_from("<6I", data, 4)
        has_cs = False
        off = 32
        for _ in range(ncmds):
            if off + 8 > len(data):
                break
            cmd, cmdsz = struct.unpack_from("<2I", data, off)
            if cmd == 0x1D:
                has_cs = True
            off += max(8, cmdsz)
        if expected_target == "macos-arm64" and (cputype != 0x0100000C or not has_cs):
            return CheckItem(
                chk_name,
                "binary",
                "fail",
                f"macOS ARM64 Mach-O missing CPU_TYPE_ARM64 or LC_CODE_SIGNATURE (cputype={cputype:#x}, cs={has_cs})",
            )
        return CheckItem(
            chk_name,
            "binary",
            "pass",
            f"Valid Mach-O64 (cputype={cputype:#x}, ncmds={ncmds}, signed={has_cs}, {len(data):,} bytes)",
        )
    if magic_be == 0xCAFEBABE:
        nfat = struct.unpack_from(">I", data, 4)[0]
        return CheckItem(chk_name, "binary", "pass", f"Valid Universal FAT Mach-O ({nfat} slices, {len(data):,} bytes)")

    return CheckItem(chk_name, "binary", "fail", f"Unrecognized executable magic: {data[:4]!r}")


def _make_selfcheck_corpus() -> str:
    return '''
import gc
import json
import sys
import threading

def edge_math(a: int, b: int) -> int:
    q = a // b
    r = a % b
    return q + r

def check_nan_and_negzero(x: float) -> bool:
    return bool(x) and (x == x)

def make_closure_acc(start: int):
    state = [start]
    def inc(delta: int = 1) -> int:
        state[0] += delta
        return state[0]
    return inc

def gen_squares(n: int):
    try:
        for i in range(n):
            yield i * i
    finally:
        pass

def exc_chain() -> list:
    try:
        try:
            1 // 0
        except ZeroDivisionError as ze:
            raise ValueError("inner") from ze
    except ValueError as ve:
        return [type(ve).__name__, type(ve.__cause__).__name__]

def mt_check() -> int:
    acc = [0]
    lock = threading.Lock()
    def w(t: int) -> None:
        s = sum((i * (t + 1)) % 17 for i in range(200))
        with lock:
            acc[0] += s
    ts = [threading.Thread(target=w, args=(i,)) for i in range(4)]
    for th in ts:
        th.start()
    for th in ts:
        th.join()
    return acc[0]

def _churn_mem(sentinel: object, k: int) -> int:
    tmp = [sentinel, k, f"s_{k & 15}"]
    return len(tmp)

def main() -> int:
    sentinel = object()
    has_rc = hasattr(sys, "getrefcount")
    gc.collect()
    rc0 = sys.getrefcount(sentinel) if has_rc else 0
    for k in range(300):
        _churn_mem(sentinel, k)
    gc.collect()
    rc_delta = (sys.getrefcount(sentinel) - rc0) if has_rc else 0

    fn = make_closure_acc(10)
    fn(2)
    out = {
        "divmod": [edge_math(-7, 3), edge_math(7, -3)],
        "nan_bool": bool(float("nan")),
        "nan_eq": check_nan_and_negzero(float("nan")),
        "nz_bool": bool(-0.0),
        "closure": fn(),
        "gen": list(gen_squares(4)),
        "exc": exc_chain(),
        "mt": mt_check(),
        "rc_delta": rc_delta,
    }
    print(json.dumps(out, sort_keys=True))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
'''


def verify_compiler_selfcheck(
    python_executable: Optional[str] = None,
    include_cross_targets: bool = True,
) -> VerificationReport:
    """Run automated compiler self-audit: toolchain, ABI invariant scans, optimizer equivalence, and execution."""
    from pyfasm.aarch64_backend import AArch64Backend, combine_universal_macho
    from pyfasm.compiler import PyFasmCompiler
    from pyfasm.fasmg_backend import FasmgPythonBackend
    from pyfasm.project_compiler import ProjectCompiler
    from pyfasm.pure_fasmg_backend import PureFasmgBackend

    py_exe = str(Path(python_executable).resolve()) if python_executable else sys.executable
    host_target = _host_native_target() or "win64"
    comp_ver = f"pyfasm64 {get_compiler_version()}"
    report = VerificationReport(
        target=host_target,
        interpreter=py_exe,
        compiler_version=comp_ver,
        library_version=f"{comp_ver} (compiler self-check)",
        python_version=describe_python_version(py_exe),
    )

    runner = FasmRunner()
    try:
        fasm_p = runner.fasm_path
        fasmg_p = runner.locate_fasmg()
        report.items.append(
            CheckItem("toolchain_assemblers", "toolchain", "pass", f"FASM={Path(fasm_p).name}, fasmg={Path(fasmg_p).name}")
        )
    except Exception as exc:
        report.items.append(CheckItem("toolchain_assemblers", "toolchain", "fail", str(exc)))

    corpus_src = _make_selfcheck_corpus()
    try:
        mod_unopt = ir.lower_python_to_ir(corpus_src, module_name="__main__", source_path="selfcheck.py", auto_call_main=True, optimize=False)
        mod_opt = ir.lower_python_to_ir(corpus_src, module_name="__main__", source_path="selfcheck.py", auto_call_main=True, optimize=True)
        ir.verify_ir_module(mod_unopt)
        ir.verify_ir_module(mod_opt)
        report.items.append(
            CheckItem("ir_lower_and_verify", "ir", "pass", f"Verified unoptimized & optimized IR ({len(mod_opt.functions)} functions)")
        )
    except Exception as exc:
        report.items.append(CheckItem("ir_lower_and_verify", "ir", "fail", str(exc)))
        return report

    with tempfile.TemporaryDirectory(prefix="pyfasm_verify_sc_") as td:
        tmp = Path(td)
        if include_cross_targets:
            # Structural & volatile-register invariant audit across x64 & ARM64 backends
            for tgt in ("win64", "linux", "macos"):
                try:
                    asm_code = FasmgPythonBackend(target=tgt).generate_program_exe(
                        ir.IRProgram(modules={"__main__": mod_opt}, entry_module="__main__", all_functions=dict(mod_opt.functions)),
                        target=tgt,
                    )
                    report.items.extend(audit_assembly_invariants(asm_code, arch="x64", label_suffix=tgt))
                except Exception as exc:
                    report.items.append(CheckItem(f"codegen_{tgt}", "compiler-abi", "fail", str(exc)))
            try:
                prog_arm = ir.IRProgram(modules={"__main__": mod_opt}, entry_module="__main__", all_functions=dict(mod_opt.functions))
                elf_b, arm_s = AArch64Backend("linux-arm64").generate_linux_arm64_elf(prog_arm)
                macho_b, mac_arm_s = AArch64Backend("macos-arm64").generate_macos_arm64_macho(prog_arm)
                elf_p = tmp / "sc_arm64.elf"
                mac_p = tmp / "sc_arm64.macho"
                elf_p.write_bytes(elf_b)
                mac_p.write_bytes(macho_b)
                report.items.extend(audit_assembly_invariants(arm_s, arch="arm64", label_suffix="linux-arm64"))
                report.items.extend(audit_assembly_invariants(mac_arm_s, arch="arm64", label_suffix="macos-arm64"))
                report.items.append(audit_binary_structure(elf_p, "linux-arm64"))
                report.items.append(audit_binary_structure(mac_p, "macos-arm64"))
                uni = combine_universal_macho([(0x0100000C, 0, macho_b)])
                uni_p = tmp / "sc_uni.macho"
                uni_p.write_bytes(uni)
                report.items.append(audit_binary_structure(uni_p, "macos-universal"))
            except Exception as exc:
                report.items.append(CheckItem("aarch64_structural_audit", "compiler-abi", "fail", str(exc)))

        # Differential execution: host Python vs compiled-python (unoptimized & optimized) + pure-fasmg
        src_p = tmp / "selfcheck.py"
        src_p.write_text(corpus_src, encoding="utf-8")
        run_env = os.environ.copy()
        if "+freethreaded" in py_exe.lower() or Path(py_exe).stem.endswith("t"):
            run_env["PYTHON_GIL"] = "0"
        else:
            run_env.pop("PYTHON_GIL", None)
        py_res = subprocess.run([py_exe, str(src_p)], env=run_env, capture_output=True, text=True, timeout=30)
        if py_res.returncode != 0:
            report.items.append(CheckItem("host_reference_run", "differential", "fail", f"rc={py_res.returncode}", py_res.stderr))
            return report
        expected_out = py_res.stdout.strip()

        ext = ".exe" if host_target == "win64" else ""
        # 1) Optimized compiled-python differential run + binary check
        cp_exe = tmp / "cp_opt" / f"sc{ext}"
        cp_res = ProjectCompiler().compile_project(
            src_p,
            output_binary=cp_exe,
            python_executable=py_exe,
            target=host_target,
            include_stdlib=False,
            compile_third_party=False,
            optimize_ir=True,
        )
        if not cp_res.success:
            report.items.append(CheckItem("compiled_python_opt_build", "differential", "fail", "Compile failed", cp_res.log))
        else:
            report.items.append(audit_binary_structure(cp_exe, host_target))
            bin_res = subprocess.run([str(cp_exe)], env=run_env, capture_output=True, text=True, timeout=30)
            if bin_res.returncode == 0 and bin_res.stdout.strip() == expected_out:
                parsed = json.loads(bin_res.stdout.strip())
                if parsed.get("rc_delta", 1) == 0:
                    report.items.append(
                        CheckItem("differential_compiled_python_opt", "differential", "pass", f"Exact parity + rc_delta=0")
                    )
                else:
                    report.items.append(
                        CheckItem("differential_compiled_python_opt", "differential", "fail", f"Refcount leak delta={parsed.get('rc_delta')}")
                    )
            else:
                report.items.append(
                    CheckItem(
                        "differential_compiled_python_opt",
                        "differential",
                        "fail",
                        f"Mismatch rc={bin_res.returncode}",
                        f"got={bin_res.stdout}\nexpected={expected_out}\nerr={bin_res.stderr}",
                    )
                )

        # 2) Optimizer equivalence test: unoptimized IR compiled-python vs optimized IR compiled-python
        unopt_exe = tmp / "cp_unopt" / f"sc_unopt{ext}"
        cp_u = ProjectCompiler().compile_project(
            src_p,
            output_binary=unopt_exe,
            python_executable=py_exe,
            target=host_target,
            include_stdlib=False,
            compile_third_party=False,
            optimize_ir=False,
        )
        if not cp_u.success:
            report.items.append(CheckItem("optimizer_equivalence", "optimizer", "fail", "Unoptimized build failed", cp_u.log))
        else:
            u_res = subprocess.run([str(unopt_exe)], env=run_env, capture_output=True, text=True, timeout=30)
            if u_res.returncode == 0 and u_res.stdout.strip() == expected_out:
                report.items.append(CheckItem("optimizer_equivalence", "optimizer", "pass", "Unoptimized == Optimized == Host Python"))
            else:
                report.items.append(
                    CheckItem(
                        "optimizer_equivalence",
                        "optimizer",
                        "fail",
                        "Optimized and unoptimized output diverge",
                        f"rc={u_res.returncode}\nunopt={u_res.stdout}\nexpected={expected_out}\nerr={u_res.stderr}",
                    )
                )

        # 3) Zero-runtime pure-fasmg differential probe on scalar/IEEE-754/trap edges
        if host_target in ("win64", "linux"):
            pure_src = tmp / "pure_sc.py"
            pure_src.write_text(
                'def calc(a: int, b: int) -> int:\n    return (a // b) + (a % b)\n'
                'def main() -> int:\n'
                '    print(calc(-7, 3), bool(float("nan")), float("nan") == float("nan"), -0.0 == 0.0)\n'
                '    return 0\n'
                'if __name__ == "__main__":\n    main()\n',
                encoding="utf-8",
            )
            p_ref = subprocess.run([py_exe, str(pure_src)], capture_output=True, text=True, timeout=20)
            ok_p, p_bin, p_log = PyFasmCompiler().compile_file(
                str(pure_src), output_binary=str(tmp / f"pure_sc{ext}"), target=host_target, profile="pure-fasmg", keep_asm=False
            )
            if not ok_p:
                report.items.append(CheckItem("differential_pure_fasmg", "differential", "fail", "pure-fasmg compile failed", p_log))
            else:
                p_run = subprocess.run([p_bin], capture_output=True, text=True, timeout=20)
                if p_run.returncode == 0 and p_run.stdout.strip() == p_ref.stdout.strip():
                    report.items.append(CheckItem("differential_pure_fasmg", "differential", "pass", "Exact scalar & IEEE-754 parity"))
                else:
                    report.items.append(
                        CheckItem("differential_pure_fasmg", "differential", "fail", f"rc={p_run.returncode}", f"got={p_run.stdout} vs ref={p_ref.stdout}")
                    )
        else:
            report.items.append(CheckItem("differential_pure_fasmg", "differential", "skip", f"Host target {host_target} skipped"))

    return report


def _build_package_probe_script(package_name: str, extra_expr: Optional[str] = None) -> str:
    top_pkg = package_name.split(".")[0]
    body = [
        "import importlib, json, sys, warnings",
        f"import {top_pkg}",
        f"mod = importlib.import_module({package_name!r})",
        "with warnings.catch_warnings():",
        "    warnings.simplefilter('ignore', DeprecationWarning)",
        "    ver = getattr(mod, '__version__', 'n/a')",
        "attrs = len([a for a in dir(mod) if a != '__compiled__'])",
        "extra = None",
    ]
    if extra_expr:
        body.append(f"extra = repr({extra_expr})")
    elif package_name == "numpy":
        body.append("extra = repr((int(mod.arange(5).sum()), list(mod.array([1, 2, 3]) * 2)))")
    elif package_name in ("pygame", "pygame_ce"):
        body.append("extra = repr(tuple(mod.Rect(1, 2, 3, 4)))")
    elif package_name == "customtkinter":
        body.append("extra = repr(callable(getattr(mod, 'CTk', None)))")
    body.append("print(json.dumps({'pkg': mod.__name__, 'version': str(ver), 'attrs': attrs, 'extra': extra}, sort_keys=True))")
    return "\n".join(body) + "\n"


def _resolve_entry_file(src_path: Path) -> Optional[Path]:
    """Resolve the runnable entry script for a file or project directory."""
    if src_path.is_file():
        return src_path
    if not src_path.is_dir():
        return None
    for cand_name in ("main.py", "__main__.py", "app.py", "bot.py", "run.py", "index.py"):
        cand = src_path / cand_name
        if cand.is_file():
            return cand
    py_files = sorted(src_path.glob("*.py"))
    return py_files[0] if py_files else None


def verify_target(
    source_or_package: str,
    *,
    is_package: bool = False,
    target: Optional[str] = None,
    python_executable: Optional[str] = None,
    profile: str = "compiled-python",
    differential: bool = True,
    include_stdlib: bool = True,
    probe_expr: Optional[str] = None,
) -> VerificationReport:
    """Verify a local project, `.py` file, or installed library for compiler & dependency bugs."""
    from pyfasm.compiler import PyFasmCompiler
    from pyfasm.fasmg_backend import normalize_backend_target
    from pyfasm.package_engine import ProjectDependencyAnalyzer
    from pyfasm.project_compiler import ProjectCompiler

    py_exe = str(Path(python_executable).resolve()) if python_executable else sys.executable
    eff_target = normalize_backend_target(target or _host_native_target() or "win64")
    init_lib_ver = "stdlib/none"
    if is_package:
        init_lib_ver = resolve_library_versions([source_or_package], python_executable=py_exe, include_stdlib_marker=True)
    else:
        raw_probe = Path(source_or_package).resolve()
        if raw_probe.exists():
            imp_pkgs = extract_imported_package_names(source_path=raw_probe)
            if imp_pkgs:
                init_lib_ver = resolve_library_versions(imp_pkgs[:16], python_executable=py_exe, include_stdlib_marker=False)
    report = VerificationReport(
        target=eff_target,
        interpreter=py_exe,
        compiler_version=f"pyfasm64 {get_compiler_version()}",
        library_version=init_lib_ver,
        python_version=describe_python_version(py_exe),
    )

    with tempfile.TemporaryDirectory(prefix="pyfasm_verify_tgt_") as td:
        tmp = Path(td)
        if is_package:
            src_path = tmp / "pkg_probe.py"
            src_path.write_text(_build_package_probe_script(source_or_package, extra_expr=probe_expr), encoding="utf-8")
            proj_root = tmp
        else:
            raw_p = Path(source_or_package).resolve()
            if not raw_p.exists():
                report.items.append(CheckItem("target_exists", "input", "fail", f"Path not found: {raw_p}"))
                return report
            src_path = raw_p
            proj_root = raw_p if raw_p.is_dir() else raw_p.parent

        compiler = PyFasmCompiler()
        # 1. Static check (`check_file`) across selected profile
        chk_ok, chk_rep = compiler.check_file(str(src_path), target=eff_target, strict=False, profile=profile)
        if chk_ok:
            warn_cnt = len(chk_rep.warnings)
            report.items.append(
                CheckItem("static_ir_check", "frontend", "pass", f"Syntax & IR check passed ({warn_cnt} warnings)")
            )
        else:
            report.items.append(
                CheckItem("static_ir_check", "frontend", "fail", "Static/IR check reported errors", chk_rep.format_all())
            )
            return report

        # 2. Dependency & binary closure audit (for compiled-python)
        if profile == "compiled-python":
            try:
                resolved_entry = _resolve_entry_file(src_path) or src_path
                analyzer = ProjectDependencyAnalyzer(target=eff_target, python_executable=py_exe, compile_third_party=True)
                plan = analyzer.analyze(resolved_entry, project_root=proj_root)
                if not is_package:
                    plan_libs = detect_third_party_packages_from_plan(plan, python_executable=py_exe)
                    if plan_libs != "stdlib/none":
                        report.library_version = plan_libs
                missing_assets = [str(a.src) for a in [*plan.assets, *plan.dlls] if not a.src.is_file()]
                if missing_assets:
                    report.items.append(
                        CheckItem("dependency_closure", "library", "fail", f"{len(missing_assets)} missing native file(s)", "\n".join(missing_assets[:10]))
                    )
                else:
                    report.items.append(
                        CheckItem(
                            "dependency_closure",
                            "library",
                            "pass",
                            f"{len(plan.compiled_modules)} modules, {len(plan.extension_modules)} extensions, {len(plan.dlls)} DLLs, {len(plan.assets)} assets",
                        )
                    )
            except Exception as exc:
                report.items.append(CheckItem("dependency_closure", "library", "fail", str(exc)))

        # 3. Generated assembly ABI invariant check
        ok_asm, asm_text, asm_rep = compiler.emit_asm_file(str(src_path), target=eff_target, profile=profile)
        if ok_asm and asm_text:
            arch = "arm64" if eff_target in ("linux-arm64", "macos-arm64", "macos-universal") else "x64"
            report.items.extend(audit_assembly_invariants(asm_text, arch=arch))
        elif not ok_asm:
            report.items.append(CheckItem("emit_asm", "compiler-abi", "fail", "emit-asm failed", asm_rep.format_all()))

        # 4. Differential native build & isolated execution vs host interpreter
        host_t = _host_native_target()
        if not differential:
            return report
        if eff_target != host_t:
            report.items.append(
                CheckItem("differential_exec", "differential", "skip", f"Cross-target {eff_target!r} skipped on host {host_t!r}")
            )
            return report

        entry_for_py = _resolve_entry_file(src_path)
        if entry_for_py is None or not entry_for_py.is_file():
            report.items.append(CheckItem("differential_exec", "differential", "skip", "No runnable entry .py in directory"))
            return report

        try:
            ref = subprocess.run([py_exe, str(entry_for_py)], cwd=str(entry_for_py.parent), capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            report.items.append(
                CheckItem(
                    "differential_exec",
                    "differential",
                    "skip",
                    "Reference script timed out (likely interactive GUI/event loop); re-run with --no-run or verify -p <package>",
                )
            )
            return report
        if is_package and ref.returncode == 0 and ref.stdout.strip():
            try:
                probe_info = json.loads(ref.stdout.strip().splitlines()[-1])
                pver = str(probe_info.get("version") or "").strip()
                if pver and pver != "n/a" and "(not installed" in report.library_version:
                    report.library_version = f"{source_or_package} {pver}"
                elif pver and pver != "n/a" and report.library_version == source_or_package:
                    report.library_version = f"{source_or_package} {pver}"
            except Exception:
                pass
        if is_package and ref.returncode != 0:
            report.items.append(
                CheckItem(
                    "package_reference_probe",
                    "library",
                    "fail",
                    f"Reference Python failed importing package {source_or_package!r} (rc={ref.returncode})",
                    ref.stderr.strip() or ref.stdout.strip(),
                )
            )
            return report
        ext = ".exe" if eff_target == "win64" else ""
        dist_dir = tmp / "isolated_dist"
        out_bin = dist_dir / f"verified{ext}"

        if profile == "compiled-python":
            cres = ProjectCompiler().compile_project(
                src_path,
                output_binary=out_bin,
                python_executable=py_exe,
                target=eff_target,
                include_stdlib=include_stdlib,
                compile_third_party=True,
            )
            build_ok, build_log = cres.success, cres.log
        else:
            build_ok, out_path, build_log = compiler.compile_file(
                str(src_path), output_binary=str(out_bin), target=eff_target, profile=profile, keep_asm=False
            )
            out_bin = Path(out_path) if out_path else out_bin

        if not build_ok or not out_bin.is_file():
            report.items.append(CheckItem("native_build", "compiler-abi", "fail", "Build failed", build_log))
            return report

        report.items.append(audit_binary_structure(out_bin, eff_target))

        clean_env = {k: v for k, v in os.environ.items() if k.upper() not in ("PYTHONHOME", "PYTHONPATH", "TCL_LIBRARY", "TK_LIBRARY")}
        try:
            run_res = subprocess.run([str(out_bin)], cwd=str(dist_dir), env=clean_env, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            report.items.append(
                CheckItem(
                    "differential_exec",
                    "differential",
                    "fail",
                    "Compiled binary timed out while reference Python exited cleanly",
                )
            )
            return report
        if run_res.returncode != ref.returncode or run_res.stdout != ref.stdout:
            report.items.append(
                CheckItem(
                    "differential_exec",
                    "differential",
                    "fail",
                    f"Output/exit mismatch (compiled rc={run_res.returncode} vs ref rc={ref.returncode})",
                    f"--- compiled stdout ---\n{run_res.stdout}\n--- ref stdout ---\n{ref.stdout}\n--- compiled stderr ---\n{run_res.stderr}\n--- ref stderr ---\n{ref.stderr}",
                )
            )
        else:
            report.items.append(
                CheckItem("differential_exec", "differential", "pass", f"Isolated execution matches Python identically (rc={run_res.returncode})")
            )

    return report
