"""Invalid Python scope/control-flow must not become a valid synthetic main."""
import pytest

from pyfasm import PyFasmCompileError, PyFasmCompiler


@pytest.mark.parametrize('source', [
    'return 1\n',
    'break\n',
    'continue\n',
    'yield 1\n',
    'def f(a, a):\n    return a\n',
    'def f():\n    print(value)\n    global value\n',
    'def f():\n    while False:\n        pass\n    else:\n        break\n',
    'def f():\n    return unknown(a=1, a=2)\n',
])
def test_invalid_python_rejected_with_source_location(tmp_path, source):
    entry = tmp_path / 'main.py'
    entry.write_text(source, encoding='utf-8')
    compiler = PyFasmCompiler()
    with pytest.raises(PyFasmCompileError) as error:
        compiler.compile_source_to_asm(source)
    assert any(d.code == 'E1001' for d in error.value.report.errors)
    ok, report = compiler.check_file(str(entry))
    assert not ok
    diagnostic = next(d for d in report.errors if d.code == 'E1001')
    assert diagnostic.file_path == str(entry)
    assert diagnostic.lineno and diagnostic.source_line
    ok, _, log = compiler.compile_file(str(entry))
    assert not ok and 'E1001' in log
    assert not entry.with_suffix('.exe').exists()


def test_invalid_imported_module_rejected_without_executing_it(tmp_path):
    sentinel = tmp_path / 'executed.txt'
    module = tmp_path / 'library.py'
    module.write_text(f'open({str(sentinel)!r}, "w").write("executed")\ndef f(a, a):\n    pass\n', encoding='utf-8')
    entry = tmp_path / 'main.py'
    entry.write_text('import library\ndef main():\n    return 0\n', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry))
    assert not ok
    diagnostic = next(d for d in report.errors if d.code == 'E1001')
    assert diagnostic.file_path == str(module)
    assert not sentinel.exists()
