"""
PyFASM64: Python-to-FASM x64 compiler and bundler for a checked native subset.
"""
from pyfasm import (
    __version__,
    PyFasmCompiler,
    ProjectBundler,
    CompilerDiagnostic,
    DiagnosticReport,
    PyFasmCompileError,
    FasmExporter,
    PeepholeOptimizer,
    optimize_fasm_code,
    main,
)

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
    "main",
]
