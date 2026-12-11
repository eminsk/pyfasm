"""Binding errors must not silently discard or invent native arguments."""
import subprocess
import sys

import pytest

from pyfasm import PyFasmCompiler


@pytest.mark.parametrize('definition,call,reason', [
    ('def f(a: int):\n    return a', 'f()', 'Missing required'),
    ('def f(a: int):\n    return a', 'f(1, 2)', 'Too many positional'),
    ('def f(a: int):\n    return a', 'f(a=1, typo=2)', 'Unexpected keyword'),
    ('def f(a: int):\n    return a', 'f(1, a=2)', 'Multiple values'),
    ('def f(a: int, /):\n    return a', 'f(a=1)', 'Positional-only'),
    ('def f(a: int):\n    return a', 'f(**{"a": 1})', '**kwargs'),
    ('def f(a: int):\n    return a', 'f(*values)', 'dynamically unpacked'),
    ('def f(*args):\n    return 1', 'f(1)', 'variadic'),
    ('def f(**kwargs):\n    return 1', 'f(a=1)', 'variadic'),
    ('def f(*, a: int):\n    return a', 'f()', 'Missing required'),
    ('def f(*, a: int):\n    return a', 'f(2)', 'Too many positional'),
])
def test_invalid_or_unsupported_binding_rejected(tmp_path, definition, call, reason):
    entry = tmp_path / 'main.py'
    entry.write_text(definition + '\ndef main():\n    values = [1]\n    return ' + call + '\n', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry))
    assert not ok
    diagnostic = next(d for d in report.errors if d.code == 'E3004' and reason in d.message)
    assert diagnostic.file_path == str(entry)
    assert call in diagnostic.source_line


def test_valid_binding_literal_unpacking_and_methods_match_cpython(tmp_path):
    entry = tmp_path / 'main.py'
    entry.write_text('''
def f(a: int, /, b: int = 3) -> int:
    return a * 10 + b
class Calculator:
    def add(self, a: int, b: int = 5) -> int:
        return a + b
def main():
    print(f(2))
    print(f(2, b=7))
    print(f(*(2, 8)))
    print(f(*[3], b=9))
    calculator = Calculator()
    print(calculator.add(b=9, a=2))
    print(calculator.add(3))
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
