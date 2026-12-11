"""Native failures must not masquerade as successful values or corrupt stacks."""
import subprocess
import sys

import pytest

from pyfasm import PyFasmCompiler, PyFasmCompileError


def run_both(tmp_path, source):
    entry = tmp_path / 'main.py'
    entry.write_text(source, encoding='utf-8')
    expected = subprocess.run([sys.executable, str(entry)], capture_output=True, text=True, timeout=10)
    ok, binary, log = PyFasmCompiler().compile_file(str(entry), strict=True)
    assert ok, log
    actual = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    return expected, actual


@pytest.mark.parametrize('value', ['0', 'False', 'None', '""', '[]', '{}', 'set()', '()', '0.0', '-0.0'])
def test_assert_false_in_helper_stops_program(tmp_path, value):
    expected, actual = run_both(tmp_path, f'''
def helper():
    assert {value}
    print("unreachable helper")
def main():
    helper()
    print("unreachable main")
if __name__ == '__main__':
    main()
''')
    assert actual.returncode == expected.returncode == 1
    assert actual.stdout == expected.stdout == ''
    assert 'AssertionError' in actual.stderr


def test_assert_truthiness_and_lazy_message_match_cpython(tmp_path):
    expected, actual = run_both(tmp_path, '''
def message() -> int:
    print("message evaluated")
    return 42
class Empty:
    def __len__(self) -> int:
        return 0
class Full:
    def __bool__(self) -> bool:
        return True
def main():
    assert [1], message()
    assert {1: 2}, message()
    assert {1}, message()
    assert "yes", message()
    assert 1.5, message()
    assert Full(), message()
    try:
        assert [], message()
    except:
        print("caught list")
    try:
        assert Empty(), message()
    except:
        print("caught instance")
    print("done")
    return 0
if __name__ == '__main__':
    main()
''')
    assert actual.returncode == expected.returncode == 0
    assert actual.stdout == expected.stdout


@pytest.mark.parametrize('operator,zero', [(op, zero) for op in ['/', '//', '%'] for zero in ['0', '0.0', '-0.0']])
def test_zero_divisor_stops_program(tmp_path, operator, zero):
    expected, actual = run_both(tmp_path, f'''
def divide():
    zero = {zero}
    return 25 {operator} zero
def main():
    print(divide())
    print("unreachable")
if __name__ == '__main__':
    main()
''')
    assert actual.returncode == expected.returncode == 1
    assert actual.stdout == expected.stdout == ''
    assert 'ZeroDivisionError' in actual.stderr


def test_nested_local_handlers_restore_argument_and_expression_stacks(tmp_path):
    expected, actual = run_both(tmp_path, '''
def accept(a: int, b: int, c: int, d: int, e: int) -> int:
    return a + b + c + d + e
def main():
    zero = 0
    total = 0
    for index in range(100):
        try:
            try:
                print(accept(1, 2, 3, 4, 50 + 10 // zero))
            except:
                total += 1
                print(1 + (2 + (10 % zero)))
        except:
            total += 2
        finally:
            total += 3
    print(total)
    print(accept(1, 2, 3, 4, 5))
    try:
        print(1.0 + (5.0 / -0.0))
    except:
        print("caught float")
    return 0
if __name__ == '__main__':
    main()
''')
    assert actual.returncode == expected.returncode == 0
    assert actual.stdout == expected.stdout


@pytest.mark.parametrize('body', ['raise', 'raise StopIteration'])
def test_unhandled_raise_is_not_success(tmp_path, body):
    expected, actual = run_both(tmp_path, f'''
def helper():
    {body}
def main():
    helper()
    print("unreachable")
if __name__ == '__main__':
    main()
''')
    assert actual.returncode == expected.returncode == 1
    assert actual.stdout == expected.stdout == ''
    assert ('StopIteration' if 'StopIteration' in body else 'RuntimeError') in actual.stderr


@pytest.mark.parametrize('source', [
    'try:\n    assert False\nexcept dynamic_error_type:\n    print(1)\nexcept:\n    print(2)\n',
    'try:\n    assert False\nexcept Exception as error:\n    print(error)\n',
    'try:\n    return 3\nexcept:\n    pass\nfinally:\n    print(1)\n',
    'try:\n    yield 1\nexcept:\n    pass\n',
    pytest.param('try:\n    pass\nexcept* ValueError:\n    pass\n',
                 marks=pytest.mark.skipif(sys.version_info < (3, 11), reason='except* needs Python 3.11')),
    'raise StopIteration(3)\n',
    'raise StopIteration from None\n',
    'try:\n    raise ValueError\nexcept ((ValueError,),):\n    pass\n',
])
@pytest.mark.parametrize('strict', [False, True])
def test_unimplemented_exception_semantics_are_diagnosed(tmp_path, monkeypatch, source, strict):
    entry = tmp_path / 'main.py'
    source = 'def main():\n' + ''.join('    ' + line + '\n' for line in source.splitlines())
    entry.write_text(source, encoding='utf-8')
    compiler = PyFasmCompiler()
    ok, report = compiler.check_file(str(entry), strict=strict)
    assert not ok
    error = next(d for d in report.errors if d.code == 'E3005')
    assert error.file_path == str(entry)
    assert error.source_line and error.lineno and error.col_offset
    with pytest.raises(PyFasmCompileError):
        compiler.compile_source_to_asm(source, strict=strict)
    monkeypatch.setattr(compiler.fasm_runner, 'assemble', lambda *a, **k: pytest.fail('reached assembler'))
    ok, _, log = compiler.compile_file(str(entry), strict=strict)
    assert not ok and 'E3005' in log
    assert not entry.with_suffix('.exe').exists()


def test_loop_inside_finally_region_does_not_report_escaping_break(tmp_path):
    expected, actual = run_both(tmp_path, '''
def main():
    try:
        for index in range(3):
            if index == 1:
                break
        print(index)
    except:
        print("unexpected")
    finally:
        print("cleanup")
    return 0
if __name__ == '__main__':
    main()
''')
    assert actual.returncode == expected.returncode == 0
    assert actual.stdout == expected.stdout


def test_imported_exception_error_location(tmp_path):
    library = tmp_path / 'library.py'
    library.write_text('def helper():\n    try:\n        pass\n    except dynamic_error_type:\n        pass\n', encoding='utf-8')
    entry = tmp_path / 'main.py'
    entry.write_text('from library import helper\ndef main():\n    helper()\n', encoding='utf-8')
    ok, report = PyFasmCompiler().check_file(str(entry))
    assert not ok
    error = next(d for d in report.errors if d.code == 'E3005')
    assert error.file_path == str(library)
    assert error.lineno == 4
