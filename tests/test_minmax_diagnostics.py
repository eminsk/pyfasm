import pytest

from pyfasm import PyFasmCompiler, PyFasmCompileError


@pytest.mark.parametrize("expression", [
    "max([1, 2], key=lambda x: -x)",
    "min([], default=7)",
    "max([1, 2], **options)",
])
def test_native_minmax_never_silently_ignores_keywords(expression):
    with pytest.raises(PyFasmCompileError) as error:
        PyFasmCompiler().compile_source_to_asm(
            "def main():\n    options = {}\n    print(" + expression + ")\n    return 0\n"
        )
    assert "E3002" in str(error.value)
    assert "--include-runtime" in str(error.value)
