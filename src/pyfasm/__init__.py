"""
PyFASM: Dual-ABI Python-to-FASM native AOT compiler & project bundler.
"""
__version__ = "2.7.1"

from pyfasm.compiler import PyFasmCompiler
from pyfasm.bundler import ProjectBundler
from pyfasm.diagnostics import CompilerDiagnostic, DiagnosticReport, PyFasmCompileError
from pyfasm.fasm_exporter import FasmExporter
from pyfasm.optimizer import PeepholeOptimizer, optimize_fasm_code
from pyfasm.verifier import CheckItem, VerificationReport, audit_assembly_invariants, audit_binary_structure, verify_compiler_selfcheck, verify_target
from pyfasm.cli import main

__all__ = [
    "__version__",
    "PyFasmCompiler",
    "ProjectBundler",
    "CompilerDiagnostic",
    "DiagnosticReport",
    "PyFasmCompileError",
    "FasmExporter",
    "PeepholeOptimizer",
    "optimize_fasm_code",
    "CheckItem",
    "VerificationReport",
    "audit_assembly_invariants",
    "audit_binary_structure",
    "verify_compiler_selfcheck",
    "verify_target",
    "main",
]
