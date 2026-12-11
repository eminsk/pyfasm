import subprocess
import pytest

from pyfasm import PyFasmCompiler


def test_file_is_bound_to_defining_module_in_functions_and_initializers(tmp_path):
    helper = tmp_path / 'helper.py'
    helper.write_text('INITIAL = __file__\ndef location():\n    return __file__\n', encoding='utf-8')
    entry = tmp_path / 'main.py'
    entry.write_text('''from helper import location, INITIAL
def local(__file__: str):
    return __file__
def main():
    print(__file__)
    print(location())
    print(INITIAL)
    print(local("local-value"))
    return 0
''', encoding='utf-8')
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True, keep_asm=False)
    assert ok, log
    result = subprocess.run([binary], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [str(entry), str(helper), str(helper), 'local-value']


@pytest.mark.parametrize('name', ['local', 'proc', 'endp', 'endproc'])
def test_python_functions_can_use_fasm_macro_names(tmp_path, name):
    entry = tmp_path / 'main.py'
    entry.write_text(f'def {name}(value: int) -> int:\n    return value + 3\n'
                     f'def main():\n    print({name}(4))\n    return 0\n')
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True, keep_asm=False)
    assert ok, log
    result = subprocess.run([binary], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0 and result.stdout.strip() == '7', result.stderr


def test_explicit_file_global_assignment_takes_precedence(tmp_path):
    entry = tmp_path / 'main.py'
    entry.write_text('__file__ = "overridden"\ndef main():\n    print(__file__)\n    return 0\n')
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True, keep_asm=False)
    assert ok, log
    result = subprocess.run([binary], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0 and result.stdout.strip() == 'overridden', result.stderr
