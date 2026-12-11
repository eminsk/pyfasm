"""Unsupported operations must fail before producing a misleading executable."""
import subprocess
import sys

import pytest

from pyfasm import PyFasmCompileError, PyFasmCompiler


CASES = [
    ('def main():\n    return absent_helper(1)\n', 'E3001', 'absent_helper'),
    ('from pathlib import Path\ndef main():\n    return Path("hello")\n', 'E3001', 'Path'),
    ('import math\ndef main():\n    print(math.no_such_attribute)\n', 'E3003', 'math.no_such_attribute'),
    ('import math\ndef main():\n    return math.no_such_function(1)\n', 'E3003', 'math.no_such_function'),
    ('class Example:\n    pass\ndef main():\n    print(Example.missing)\n', 'E3003', 'Example.missing'),
    ('import json\ndef main():\n    json.dump({}, 1)\n', 'E3003', 'json.dump'),
    ('import random\ndef main():\n    random.shuffle([1, 2])\n', 'E3003', 'random.shuffle'),
]


@pytest.mark.parametrize('strict', [False, True])
@pytest.mark.parametrize('source,code,symbol', CASES)
def test_unsupported_operation_is_an_error_in_all_api_modes(tmp_path, monkeypatch, strict, source, code, symbol):
    compiler = PyFasmCompiler()
    entry = tmp_path / 'main.py'
    entry.write_text(source, encoding='utf-8')
    with pytest.raises(PyFasmCompileError):
        compiler.compile_source_to_asm(source, strict=strict)
    ok, report = compiler.check_file(str(entry), strict=strict)
    assert not ok
    diagnostic = next(d for d in report.errors if d.code == code)
    assert symbol in diagnostic.message
    assert diagnostic.file_path == str(entry)
    assert diagnostic.lineno and diagnostic.col_offset and diagnostic.source_line
    assert '--include-runtime' in diagnostic.hint

    def unexpected_assembly(*args, **kwargs):
        pytest.fail('Unsupported source reached the assembler')

    monkeypatch.setattr(compiler.fasm_runner, 'assemble', unexpected_assembly)
    ok, _, log = compiler.compile_file(str(entry), strict=strict)
    assert not ok and code in log
    assert not entry.with_suffix('.exe').exists()


def test_imported_module_error_retains_defining_location(tmp_path):
    module = tmp_path / 'library.py'
    module.write_text('import math\ndef bad():\n    return math.missing_value\n', encoding='utf-8')
    entry = tmp_path / 'main.py'
    entry.write_text('from library import bad\ndef main():\n    return bad()\n', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry))
    assert not ok
    diagnostic = next(d for d in report.errors if d.code == 'E3003')
    assert diagnostic.file_path == str(module)
    assert diagnostic.lineno == 3
    assert 'math.missing_value' in diagnostic.source_line


def test_supported_attributes_functions_and_closures_match_cpython(tmp_path):
    entry = tmp_path / 'main.py'
    entry.write_text('''
import math
class Base:
    value = 17
class Child(Base):
    pass
def make(offset: int):
    def add(value: int) -> int:
        return value + offset
    return add
def main():
    print(Child.value)
    print(int(math.pi * 100))
    function = make(5)
    print(function(9))
    return 0
if __name__ == '__main__':
    main()
''', encoding='utf-8')
    expected = subprocess.run([sys.executable, str(entry)], capture_output=True, text=True, check=True)
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True)
    assert ok, log
    actual = subprocess.run([binary], capture_output=True, text=True, timeout=15)
    assert actual.returncode == expected.returncode
    assert actual.stdout == expected.stdout
